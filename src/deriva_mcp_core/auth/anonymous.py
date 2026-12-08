from __future__ import annotations

"""ASGI middleware for optional-auth (allow-anonymous) mode.

When DERIVA_MCP_ALLOW_ANONYMOUS=true, requests are allowed with or without a
bearer token:
  - With a valid token: normal Credenza validation and derived-token exchange,
    same as standard auth-required mode.  verify_token() sets the per-request
    credential and user-id contextvars as usual.
  - With no Authorization header: anonymous access.  Empty credential dict {}
    is set so all DERIVA calls proceed without credentials (public/anonymous
    catalog access).  mutation_allowed is set to False so anonymous users
    cannot execute mutating tools even when the kill-switch is off.
  - With an invalid/expired token: 401 response.  A client that sends a token
    must send a valid one -- a bad token is not silently downgraded to anonymous.
  - With a token present but no verifier configured (anonymous-only deployment):
    401 with an informative message.

In mixed mode (Credenza configured) with DERIVA_MCP_ANONYMOUS_KEY set, a tokenless
request is served anonymously only when it carries the key in the
X-Deriva-Anonymous-Key header (see Settings.anonymous_key); the chatbot sends it for
its anonymous sessions. Any other
tokenless request gets 401 with an RFC 9728 WWW-Authenticate challenge naming the
protected resource metadata, so an OAuth client starts its login instead of using the
server anonymously. /health and /.well-known/ paths never need the key.
"""

import hmac
import logging
from typing import Any

from starlette.responses import PlainTextResponse

from ..context import set_current_credential, set_current_user_id, set_mutation_allowed
from ..telemetry import audit_event

ANONYMOUS_KEY_HEADER = b"x-deriva-anonymous-key"

# Paths a client must reach before it can authenticate (discovery) or that probes use.
_UNGATED_PREFIXES = ("/.well-known/",)
_UNGATED_PATHS = ("/health",)

logger = logging.getLogger(__name__)


class AnonymousPermitMiddleware:
    """ASGI middleware that permits unauthenticated requests in allow-anonymous mode.

    Intended for use with FastMCP when DERIVA_MCP_ALLOW_ANONYMOUS=true.  The
    FastMCP instance must be created WITHOUT token_verifier/auth (i.e. no
    RequireAuthMiddleware active); this middleware takes over all auth decisions.

    Starlette usage (after mcp.streamable_http_app() returns a Starlette app)::

        app = mcp.streamable_http_app()
        app.add_middleware(AnonymousPermitMiddleware, verifier=verifier_or_none)

    Equivalently, use build_http_app() from server.py which handles this
    automatically based on whether allow_anonymous is configured.
    """

    def __init__(
        self,
        app: Any,
        verifier: Any = None,
        anonymous_key: str | None = None,
        resource_metadata_url: str | None = None,
    ) -> None:
        """Args:
            app: The inner ASGI application.
            verifier: CredenzaTokenVerifier instance, or None for anonymous-only
                mode (no Credenza configured).  When None any provided bearer
                token is rejected.
            anonymous_key: When set, a tokenless request is served anonymously only
                if its X-Deriva-Anonymous-Key header equals this value
                (Settings.effective_anonymous_key()). None serves every tokenless
                request anonymously.
            resource_metadata_url: RFC 9728 protected resource metadata URL, named in
                the WWW-Authenticate header of 401 responses so OAuth clients can
                discover the authorization server.
        """
        self.app = app
        self._verifier = verifier
        self._anonymous_key = anonymous_key.encode() if anonymous_key else None
        self._resource_metadata_url = resource_metadata_url

    def _unauthorized(self, error: str, description: str) -> PlainTextResponse:
        parts = [f'error="{error}"', f'error_description="{description}"']
        if self._resource_metadata_url:
            parts.append(f'resource_metadata="{self._resource_metadata_url}"')
        return PlainTextResponse(
            "Unauthorized", status_code=401, headers={"WWW-Authenticate": f"Bearer {', '.join(parts)}"}
        )

    def _anonymous_permitted(self, scope: Any) -> bool:
        if self._anonymous_key is None:
            return True
        path = scope.get("path", "")
        if path in _UNGATED_PATHS or path.startswith(_UNGATED_PREFIXES):
            return True
        presented = _header(scope, ANONYMOUS_KEY_HEADER)
        return presented is not None and hmac.compare_digest(presented, self._anonymous_key)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            token: str | None = _extract_bearer_token(scope)

            if token is not None:
                if self._verifier is None:
                    logger.warning(
                        "allow_anonymous mode: bearer token provided but no verifier configured"
                    )
                    response = PlainTextResponse(
                        "Authentication is not configured on this server", status_code=401
                    )
                    await response(scope, receive, send)
                    return

                result = await self._verifier.verify_token(token)
                if result is None:
                    response = self._unauthorized("invalid_token", "Authentication failed")
                    await response(scope, receive, send)
                    return
                # verify_token() already set credential, user_id, and mutation_allowed
                # contextvars -- nothing more to do for the authenticated path.
            elif not self._anonymous_permitted(scope):
                # Tokenless and without the anonymous key: ask the client to log in.
                response = self._unauthorized("invalid_token", "Authentication required")
                await response(scope, receive, send)
                return
            else:
                # No Authorization header -- anonymous request.
                set_current_credential({})
                set_current_user_id("anonymous")
                set_mutation_allowed(False)
                # Skip audit for health probes to avoid log noise
                path = scope.get("path", "")
                if path != "/health":
                    audit_event("anonymous_access")

        await self.app(scope, receive, send)


def _header(scope: Any, name: bytes) -> bytes | None:
    """Return the first value of the named (lowercase) header, or None."""
    for key, value in scope.get("headers", []):
        if key.lower() == name:
            return value
    return None


def _extract_bearer_token(scope: Any) -> str | None:
    """Return the Bearer token from the Authorization header, or None if absent."""
    for name, value in scope.get("headers", []):
        if name.lower() == b"authorization":
            decoded = value.decode("latin-1")
            if decoded.lower().startswith("bearer "):
                return decoded[7:]
            break
    return None
