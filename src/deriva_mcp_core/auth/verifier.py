from __future__ import annotations

"""Credenza token verifier for FastMCP HTTP transport.

Implements the mcp.server.auth.provider.TokenVerifier protocol. Passed to
FastMCP(token_verifier=CredenzaTokenVerifier(...)) so that FastMCP's built-in
auth layer handles bearer token extraction and 401 responses automatically.

On each request:
    1. FastMCP extracts the Authorization: Bearer <token> header and calls verify_token()
    2. verify_token() introspects the token via Credenza POST /introspect
    3. Validates the token is active and audience contains DERIVA_MCP_SERVER_RESOURCE,
       and that it satisfies DERIVA_MCP_CLIENT_REQUIRED_CLAIMS for its client
    4. Obtains a derived DERIVA-scoped token via the smart token cache (exchange on miss),
       unless DERIVA_MCP_PUBLIC_ONLY_CLIENTS makes the request public-only: then no
       exchange, an empty (anonymous) DERIVA credential, no mutations, and the user id
       <principal>#public
    5. Sets the per-request credential and mutation-allowed contextvars
    6. Returns an AccessToken; returning None causes FastMCP to issue a 401
"""
import logging
from typing import Any

from mcp.server.auth.provider import AccessToken

from .exchange import ExchangeError
from .introspect import IntrospectionError, TokenInactiveError
from .introspect_cache import IntrospectionCache
from .token_cache import DerivedTokenCache
from ..config import Settings
from ..context import (
    set_admin_allowed,
    set_current_bearer_token,
    set_current_credential,
    set_current_user_id,
    set_mutation_allowed,
)
from ..telemetry import audit_event

logger = logging.getLogger(__name__)

# Appended to the principal to form the user id of a public-only request: it keeps
# per-user caches apart from the same person's delegated access, and names both the
# caller and the access mode in every audit event.
PUBLIC_ONLY_SUFFIX = "#public"


def _claim_value(value: Any) -> Any:
    """The value to compare for one claim entry. Credenza renders groups and roles
    as {"id": ..., "display_name": ...} objects (Globus groups, for example); those
    compare by their id."""
    if isinstance(value, dict) and "id" in value:
        return value["id"]
    return value


def _satisfies_claim_spec(payload: dict[str, Any], claim_spec: dict[str, Any]) -> bool:
    """Return True if payload satisfies all entries in claim_spec.

    Each key in claim_spec is a claim name; the value is the required scalar or
    list of accepted values. Multiple keys use AND semantics (all must match).
    List required values use OR semantics (any one match is sufficient).

    Matching rules per entry:
      - required is a list: actual must equal one of the required values, OR if
        actual is itself a list, it must contain at least one required value.
      - required is a scalar: actual must equal it, OR if actual is a list it
        must contain the required value.
      - an actual value that is an object with an "id" (a Credenza group or role
        entry) is compared by its id.
    """
    for claim_name, required in claim_spec.items():
        actual = payload.get(claim_name)
        if actual is None:
            return False
        actual = [_claim_value(v) for v in actual] if isinstance(actual, list) else _claim_value(actual)
        if isinstance(required, list):
            if isinstance(actual, list):
                if not any(v in actual for v in required):
                    return False
            else:
                if actual not in required:
                    return False
        else:
            if isinstance(actual, list):
                if required not in actual:
                    return False
            elif actual != required:
                return False
    return True


class CredenzaTokenVerifier:
    """TokenVerifier implementation that validates tokens via Credenza introspection.

    Passed to FastMCP(token_verifier=CredenzaTokenVerifier(...)) at server startup.
    FastMCP calls verify_token() on every authenticated request; returning None
    causes FastMCP to respond with 401 automatically.
    """

    def __init__(
        self,
        settings: Settings,
        token_cache: DerivedTokenCache,
        introspect_cache: IntrospectionCache,
    ) -> None:
        self._settings = settings
        self._token_cache = token_cache
        self._introspect_cache = introspect_cache

    def _client_permitted(self, payload: dict[str, Any], principal: str) -> bool:
        """Apply client_required_claims: False (and an audit event) when the token's
        client has a requirement the payload does not satisfy, or when requirements
        are configured but the payload does not say which client the token is for."""
        requirements = self._settings.client_required_claims
        if not requirements:
            return True
        client_id = payload.get("client_id")
        if not client_id:
            logger.warning(
                "Refusing token for principal=%s: client_required_claims is set but the "
                "introspection response has no client_id",
                principal,
            )
            audit_event("client_claim_denied", principal=principal, reason="no_client_id")
            return False
        spec = requirements.get(client_id)
        if spec is None or _satisfies_claim_spec(payload, spec):
            return True
        audit_event(
            "client_claim_denied", principal=principal, client_id=client_id, reason="claim_mismatch"
        )
        return False

    def _public_only(self, payload: dict[str, Any]) -> bool:
        """Apply public_only_clients: True when the token's client is listed and the
        caller does not satisfy that client's full_access spec. With rules configured,
        a token without a client_id is treated as public-only (fail safe)."""
        rules = self._settings.public_only_clients
        if not rules:
            return False
        client_id = payload.get("client_id")
        if not client_id:
            return True
        rule = rules.get(client_id)
        if rule is None:
            return False
        full_access = rule.get("full_access")
        return not (full_access and _satisfies_claim_spec(payload, full_access))

    async def verify_token(self, token: str) -> AccessToken | None:
        """Validate a bearer token and set the per-request DERIVA credential.

        Returns an AccessToken on success, or None to trigger a 401 response.
        All failures (inactive token, audience mismatch, exchange failure) return None.
        """
        # Step 1: introspect the token via Credenza (cached)
        try:
            result = await self._introspect_cache.get(token)
        except TokenInactiveError:
            audit_event("token_inactive")
            return None
        except (IntrospectionError, Exception):
            logger.warning("Token introspection failed", exc_info=True)
            audit_event("token_introspection_failed")
            return None

        # Principal is always derived from the MCP-token introspection result
        principal = f"{result.iss}/{result.sub}" if result.iss else result.sub

        # Step 2: validate the audience
        if self._settings.server_resource not in result.aud:
            logger.debug(
                "Token audience mismatch: expected %s in %s",
                self._settings.server_resource,
                result.aud,
            )
            audit_event("token_audience_mismatch", principal=principal)
            return None

        # Step 2a: apply the requirement of the client the token was issued to, if any,
        # before spending a token exchange on a caller that will be refused
        if not self._client_permitted(result.payload, principal):
            return None

        # Step 2b: a public-only client (unless the caller has full access through it)
        # gets no derived token: its DERIVA calls run as anonymous.
        public_only = self._public_only(result.payload)

        if public_only:
            # Step 3/4 (public-only): empty DERIVA credential, no bearer token kept (so a
            # background task cannot exchange it either), and a distinct user id so
            # per-user caches (schema views, RAG visibility, tasks) never mix this view
            # with the same person's delegated one. The id still names the caller.
            derived_token = None
            set_current_credential({})
            set_current_user_id(f"{principal}{PUBLIC_ONLY_SUFFIX}")
            set_current_bearer_token(None)
        else:
            # Step 3: obtain a DERIVA-scoped derived token via the cache
            try:
                derived_token = await self._token_cache.get(principal, token)
            except (ExchangeError, Exception):
                logger.warning("Token exchange failed for principal=%s", principal, exc_info=True)
                audit_event("token_exchange_failed", principal=principal)
                return None

            # Step 4: set the per-request credential, user identity, and bearer token.
            set_current_credential({"bearer-token": derived_token})
            set_current_user_id(principal)
            set_current_bearer_token(token)

        # Step 5: evaluate mutation claim if configured. Public-only requests never mutate.
        claim_spec = self._settings.mutation_required_claim
        if public_only:
            set_mutation_allowed(False)
        elif claim_spec is not None:
            allowed = _satisfies_claim_spec(result.payload, claim_spec)
            set_mutation_allowed(allowed)
        else:
            set_mutation_allowed(True)

        # Step 6: evaluate admin claim. Unlike mutation, this fails closed --
        # an unconfigured admin_required_claim denies admin-only tools rather
        # than permitting them, since there is no prior behavior to preserve.
        admin_claim_spec = self._settings.admin_required_claim
        if admin_claim_spec is not None:
            set_admin_allowed(_satisfies_claim_spec(result.payload, admin_claim_spec))
        else:
            set_admin_allowed(False)

        display = result.payload.get("email") or result.payload.get("preferred_username") or result.sub
        access = "public" if public_only else "delegated"
        logger.debug(
            "Authenticated: principal=%s display=%s aud=%s access=%s", principal, display, result.aud, access
        )
        audit_event("token_verified", display=display, access=access)

        return AccessToken(
            # A public-only request has no DERIVA token; carry the MCP token instead.
            token=derived_token if derived_token is not None else token,
            client_id=principal,
            scopes=[],
            expires_at=result.exp,
            resource=self._settings.server_resource,
        )