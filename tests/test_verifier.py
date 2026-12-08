"""Unit tests for CredenzaTokenVerifier."""

from __future__ import annotations

import logging
import time

import pytest

from deriva_mcp_core.auth.introspect_cache import IntrospectionCache
from deriva_mcp_core.auth.token_cache import DerivedTokenCache
from deriva_mcp_core.auth.verifier import CredenzaTokenVerifier, _satisfies_claim_spec
from deriva_mcp_core.config import Settings
from deriva_mcp_core.context import (
    _admin_allowed,
    _current_credential,
    _current_user_id,
    _mutation_allowed,
)

_TOKEN = "mcp-bearer-token"
_SUB = "user@example.org"
_ISS = "https://credenza.example.org"
_DERIVED = "derived-token"
_EXP = int(time.time()) + 3600


def _introspect_url(s: Settings) -> str:
    return f"{s.credenza_url}/introspect"


def _token_url(s: Settings) -> str:
    return f"{s.credenza_url}/token"


def _make_verifier(settings: Settings) -> CredenzaTokenVerifier:
    return CredenzaTokenVerifier(
        settings,
        DerivedTokenCache(settings),
        IntrospectionCache(settings),
    )


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


async def test_verify_token_success(httpx_mock, test_settings):
    httpx_mock.add_response(
        url=_introspect_url(test_settings),
        json={
            "active": True,
            "sub": _SUB,
            "iss": _ISS,
            "aud": [test_settings.server_resource],
            "exp": _EXP,
        },
    )
    httpx_mock.add_response(
        url=_token_url(test_settings),
        json={"access_token": _DERIVED, "expires_in": 1800},
    )
    access_token = await _make_verifier(test_settings).verify_token(_TOKEN)
    assert access_token is not None
    assert access_token.token == _DERIVED
    assert access_token.client_id == f"{_ISS}/{_SUB}"
    assert access_token.expires_at == _EXP
    assert access_token.resource == test_settings.server_resource


async def test_verify_token_sets_credential(httpx_mock, test_settings):
    """verify_token() sets the per-request contextvar with the derived token."""
    httpx_mock.add_response(
        url=_introspect_url(test_settings),
        json={
            "active": True,
            "sub": _SUB,
            "iss": _ISS,
            "aud": [test_settings.server_resource],
            "exp": _EXP,
        },
    )
    httpx_mock.add_response(
        url=_token_url(test_settings),
        json={"access_token": _DERIVED, "expires_in": 1800},
    )
    verifier = _make_verifier(test_settings)
    await verifier.verify_token(_TOKEN)
    assert _current_credential.get() == {"bearer-token": _DERIVED}


async def test_verify_token_sets_user_id(httpx_mock, test_settings):
    """verify_token() sets the per-request user_id contextvar with iss/sub from the MCP token."""
    httpx_mock.add_response(
        url=_introspect_url(test_settings),
        json={
            "active": True,
            "sub": _SUB,
            "iss": _ISS,
            "aud": [test_settings.server_resource],
            "exp": _EXP,
        },
    )
    httpx_mock.add_response(
        url=_token_url(test_settings),
        json={"access_token": _DERIVED, "expires_in": 1800},
    )
    verifier = _make_verifier(test_settings)
    await verifier.verify_token(_TOKEN)
    # Principal must come from the MCP-token introspection, not the derived token.
    assert _current_user_id.get() == f"{_ISS}/{_SUB}"


async def test_verify_token_logs_principal(httpx_mock, test_settings, caplog):
    """verify_token() emits an INFO audit log with principal and display name."""
    httpx_mock.add_response(
        url=_introspect_url(test_settings),
        json={
            "active": True,
            "sub": _SUB,
            "iss": _ISS,
            "email": "user@example.org",
            "aud": [test_settings.server_resource],
            "exp": _EXP,
        },
    )
    httpx_mock.add_response(
        url=_token_url(test_settings),
        json={"access_token": _DERIVED, "expires_in": 1800},
    )
    # The audit logger has propagate=False so caplog's root handler cannot see
    # its records. Temporarily attach caplog's handler directly and set the
    # level (default is WARNING in tests since init_audit_logger is not called).
    audit_log = logging.getLogger("deriva_mcp_core.telemetry.audit.logger")
    audit_log.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.INFO, logger="deriva_mcp_core.telemetry.audit.logger"):
            with caplog.at_level(logging.INFO, logger="deriva_mcp_core.auth.verifier"):
                await _make_verifier(test_settings).verify_token(_TOKEN)
    finally:
        audit_log.removeHandler(caplog.handler)
    assert any(f"{_ISS}/{_SUB}" in r.message for r in caplog.records)
    assert any("user@example.org" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# Rejection cases -- all should return None (FastMCP issues 401)
# ---------------------------------------------------------------------------


async def test_verify_token_inactive_returns_none(httpx_mock, test_settings):
    httpx_mock.add_response(
        url=_introspect_url(test_settings),
        json={"active": False},
    )
    result = await _make_verifier(test_settings).verify_token(_TOKEN)
    assert result is None


async def test_verify_token_introspect_http_error_returns_none(httpx_mock, test_settings):
    httpx_mock.add_response(url=_introspect_url(test_settings), status_code=500)
    result = await _make_verifier(test_settings).verify_token(_TOKEN)
    assert result is None


async def test_verify_token_aud_mismatch_returns_none(httpx_mock, test_settings):
    httpx_mock.add_response(
        url=_introspect_url(test_settings),
        json={
            "active": True,
            "sub": _SUB,
            "aud": ["urn:some-other-resource"],
            "exp": _EXP,
        },
    )
    result = await _make_verifier(test_settings).verify_token(_TOKEN)
    assert result is None
    # Exchange should NOT have been called
    assert len(httpx_mock.get_requests()) == 1


async def test_verify_token_exchange_failure_returns_none(httpx_mock, test_settings):
    httpx_mock.add_response(
        url=_introspect_url(test_settings),
        json={
            "active": True,
            "sub": _SUB,
            "iss": _ISS,
            "aud": [test_settings.server_resource],
            "exp": _EXP,
        },
    )
    httpx_mock.add_response(url=_token_url(test_settings), status_code=400)
    result = await _make_verifier(test_settings).verify_token(_TOKEN)
    assert result is None


# ---------------------------------------------------------------------------
# Mutation claim: _satisfies_claim_spec unit tests
# ---------------------------------------------------------------------------


def test_claim_spec_list_required_list_actual_match():
    assert _satisfies_claim_spec(
        {"groups": ["deriva-mcp-mutator", "users"]},
        {"groups": ["deriva-mcp-mutator"]},
    )


def test_claim_spec_list_required_list_actual_no_match():
    assert not _satisfies_claim_spec(
        {"groups": ["users"]},
        {"groups": ["deriva-mcp-mutator"]},
    )


def test_claim_spec_list_required_scalar_actual_match():
    assert _satisfies_claim_spec(
        {"role": "admin"},
        {"role": ["admin", "user"]},
    )


def test_claim_spec_list_required_scalar_actual_no_match():
    assert not _satisfies_claim_spec(
        {"role": "guest"},
        {"role": ["admin", "user"]},
    )


def test_claim_spec_scalar_required_scalar_actual_match():
    assert _satisfies_claim_spec({"mcp_can_mutate": True}, {"mcp_can_mutate": True})


def test_claim_spec_scalar_required_scalar_actual_no_match():
    assert not _satisfies_claim_spec({"mcp_can_mutate": False}, {"mcp_can_mutate": True})


def test_claim_spec_missing_claim_returns_false():
    assert not _satisfies_claim_spec({}, {"groups": ["deriva-mcp-mutator"]})


def test_claim_spec_multiple_keys_all_must_match():
    payload = {"groups": ["mcp-mutator"], "tier": "premium"}
    assert _satisfies_claim_spec(payload, {"groups": ["mcp-mutator"], "tier": "premium"})
    assert not _satisfies_claim_spec(payload, {"groups": ["mcp-mutator"], "tier": "basic"})


_GLOBUS_GROUP = "https://auth.globus.org/3938e0d0-ed35-11e5-8641-22000ab4b42b"


def test_claim_spec_matches_group_objects_by_id():
    """Credenza renders Globus groups as {"id", "display_name"} objects."""
    payload = {
        "groups": [
            {"id": "https://auth.globus.org/other", "display_name": "Other"},
            {"id": _GLOBUS_GROUP, "display_name": "FaceBase Curators"},
        ]
    }
    assert _satisfies_claim_spec(payload, {"groups": [_GLOBUS_GROUP]})
    assert _satisfies_claim_spec(payload, {"groups": _GLOBUS_GROUP})
    assert not _satisfies_claim_spec(payload, {"groups": ["https://auth.globus.org/nope"]})


def test_claim_spec_mixed_strings_and_group_objects():
    payload = {"groups": ["plain-group", {"id": _GLOBUS_GROUP, "display_name": "G"}]}
    assert _satisfies_claim_spec(payload, {"groups": ["plain-group"]})
    assert _satisfies_claim_spec(payload, {"groups": [_GLOBUS_GROUP]})


# ---------------------------------------------------------------------------
# Mutation claim: verify_token sets _mutation_allowed contextvar
# ---------------------------------------------------------------------------


def _introspect_payload(**extra):
    return {
        "active": True,
        "sub": _SUB,
        "iss": _ISS,
        "aud": ["urn:deriva:rest:service:mcp"],
        "exp": _EXP,
        **extra,
    }


async def test_verify_token_sets_mutation_allowed_true_when_claim_matches(
    httpx_mock, test_settings
):
    settings = Settings(
        **{**test_settings.model_dump(), "mutation_required_claim": {"groups": ["mcp-mutators"]}}
    )
    httpx_mock.add_response(
        url=_introspect_url(settings),
        json=_introspect_payload(groups=["mcp-mutators", "users"]),
    )
    httpx_mock.add_response(
        url=_token_url(settings), json={"access_token": _DERIVED, "expires_in": 1800}
    )
    await CredenzaTokenVerifier(
        settings, DerivedTokenCache(settings), IntrospectionCache(settings)
    ).verify_token(_TOKEN)
    assert _mutation_allowed.get() is True


async def test_verify_token_sets_mutation_allowed_false_when_claim_missing(
    httpx_mock, test_settings
):
    settings = Settings(
        **{**test_settings.model_dump(), "mutation_required_claim": {"groups": ["mcp-mutators"]}}
    )
    httpx_mock.add_response(
        url=_introspect_url(settings),
        json=_introspect_payload(),  # no groups claim
    )
    httpx_mock.add_response(
        url=_token_url(settings), json={"access_token": _DERIVED, "expires_in": 1800}
    )
    await CredenzaTokenVerifier(
        settings, DerivedTokenCache(settings), IntrospectionCache(settings)
    ).verify_token(_TOKEN)
    assert _mutation_allowed.get() is False


async def test_verify_token_sets_mutation_allowed_true_when_no_claim_configured(
    httpx_mock, test_settings
):
    httpx_mock.add_response(
        url=_introspect_url(test_settings),
        json=_introspect_payload(),
    )
    httpx_mock.add_response(
        url=_token_url(test_settings), json={"access_token": _DERIVED, "expires_in": 1800}
    )
    await _make_verifier(test_settings).verify_token(_TOKEN)
    assert _mutation_allowed.get() is True


# ---------------------------------------------------------------------------
# Admin claim: verify_token sets _admin_allowed contextvar
# ---------------------------------------------------------------------------


async def test_verify_token_sets_admin_allowed_true_when_claim_matches(httpx_mock, test_settings):
    settings = Settings(
        **{**test_settings.model_dump(), "admin_required_claim": {"groups": ["mcp-admins"]}}
    )
    httpx_mock.add_response(
        url=_introspect_url(settings),
        json=_introspect_payload(groups=["mcp-admins", "users"]),
    )
    httpx_mock.add_response(
        url=_token_url(settings), json={"access_token": _DERIVED, "expires_in": 1800}
    )
    await CredenzaTokenVerifier(
        settings, DerivedTokenCache(settings), IntrospectionCache(settings)
    ).verify_token(_TOKEN)
    assert _admin_allowed.get() is True


async def test_verify_token_sets_admin_allowed_false_when_claim_missing(httpx_mock, test_settings):
    settings = Settings(
        **{**test_settings.model_dump(), "admin_required_claim": {"groups": ["mcp-admins"]}}
    )
    httpx_mock.add_response(
        url=_introspect_url(settings),
        json=_introspect_payload(),  # no groups claim
    )
    httpx_mock.add_response(
        url=_token_url(settings), json={"access_token": _DERIVED, "expires_in": 1800}
    )
    await CredenzaTokenVerifier(
        settings, DerivedTokenCache(settings), IntrospectionCache(settings)
    ).verify_token(_TOKEN)
    assert _admin_allowed.get() is False


async def test_verify_token_sets_admin_allowed_false_when_no_claim_configured(
    httpx_mock, test_settings
):
    """Unlike mutation_allowed, admin_allowed fails closed when unconfigured."""
    httpx_mock.add_response(
        url=_introspect_url(test_settings),
        json=_introspect_payload(),
    )
    httpx_mock.add_response(
        url=_token_url(test_settings), json={"access_token": _DERIVED, "expires_in": 1800}
    )
    await _make_verifier(test_settings).verify_token(_TOKEN)
    assert _admin_allowed.get() is False


# ---------------------------------------------------------------------------
# Per-client requirement: client_required_claims
# ---------------------------------------------------------------------------

_CLIENT_RULES = {"claude-connector": {"groups": [_GLOBUS_GROUP]}}


def _client_gated_settings(test_settings: Settings) -> Settings:
    return Settings(**{**test_settings.model_dump(), "client_required_claims": _CLIENT_RULES})


def _gated_payload(test_settings: Settings, **extra):
    return {
        "active": True,
        "sub": _SUB,
        "iss": _ISS,
        "aud": [test_settings.server_resource],
        "exp": _EXP,
        **extra,
    }


def _capture_audit(caplog):
    """The audit logger does not propagate; attach caplog's handler directly."""
    audit_log = logging.getLogger("deriva_mcp_core.telemetry.audit.logger")
    audit_log.addHandler(caplog.handler)
    return audit_log


async def test_client_rule_permits_member(httpx_mock, test_settings):
    settings = _client_gated_settings(test_settings)
    httpx_mock.add_response(
        url=_introspect_url(settings),
        json=_gated_payload(
            settings,
            client_id="claude-connector",
            groups=[{"id": _GLOBUS_GROUP, "display_name": "FaceBase"}],
        ),
    )
    httpx_mock.add_response(
        url=_token_url(settings), json={"access_token": _DERIVED, "expires_in": 1800}
    )
    access_token = await _make_verifier(settings).verify_token(_TOKEN)
    assert access_token is not None
    assert access_token.token == _DERIVED


async def test_client_rule_refuses_non_member_without_exchange(httpx_mock, test_settings, caplog):
    settings = _client_gated_settings(test_settings)
    httpx_mock.add_response(
        url=_introspect_url(settings),
        json=_gated_payload(
            settings,
            client_id="claude-connector",
            groups=[{"id": "https://auth.globus.org/other", "display_name": "Other"}],
        ),
    )
    audit_log = _capture_audit(caplog)
    try:
        with caplog.at_level(logging.INFO, logger="deriva_mcp_core.telemetry.audit.logger"):
            assert await _make_verifier(settings).verify_token(_TOKEN) is None
    finally:
        audit_log.removeHandler(caplog.handler)
    assert len(httpx_mock.get_requests()) == 1  # no token exchange
    assert any("client_claim_denied" in r.getMessage() for r in caplog.records)


async def test_client_rule_does_not_apply_to_other_clients(httpx_mock, test_settings):
    """The chatbot's users are unaffected by the Claude connector's rule."""
    settings = _client_gated_settings(test_settings)
    httpx_mock.add_response(
        url=_introspect_url(settings),
        json=_gated_payload(settings, client_id="deriva-chatbot"),
    )
    httpx_mock.add_response(
        url=_token_url(settings), json={"access_token": _DERIVED, "expires_in": 1800}
    )
    assert await _make_verifier(settings).verify_token(_TOKEN) is not None


async def test_client_rule_refuses_token_without_client_id(httpx_mock, test_settings):
    """With rules configured, a token whose client is unknown is refused (fail closed)."""
    settings = _client_gated_settings(test_settings)
    httpx_mock.add_response(
        url=_introspect_url(settings),
        json=_gated_payload(settings, groups=[{"id": _GLOBUS_GROUP, "display_name": "G"}]),
    )
    assert await _make_verifier(settings).verify_token(_TOKEN) is None
    assert len(httpx_mock.get_requests()) == 1


async def test_no_client_rules_ignores_missing_client_id(httpx_mock, test_settings):
    httpx_mock.add_response(
        url=_introspect_url(test_settings), json=_gated_payload(test_settings)
    )
    httpx_mock.add_response(
        url=_token_url(test_settings), json={"access_token": _DERIVED, "expires_in": 1800}
    )
    assert await _make_verifier(test_settings).verify_token(_TOKEN) is not None


def test_client_required_claims_from_env(monkeypatch):
    monkeypatch.setenv(
        "DERIVA_MCP_CLIENT_REQUIRED_CLAIMS",
        '{"claude-connector": {"groups": ["' + _GLOBUS_GROUP + '"]}}',
    )
    settings = Settings(_env_file=None)
    assert settings.client_required_claims == _CLIENT_RULES


# ---------------------------------------------------------------------------
# Public-only clients: authenticated and audited, but DERIVA calls run anonymously
# ---------------------------------------------------------------------------

_APPROVED_GROUP = "https://auth.globus.org/approved"
_PUBLIC_RULES = {
    "deriva-chatbot": {},
    "claude-connector": {"full_access": {"groups": [_APPROVED_GROUP]}},
}


def _public_only_settings(test_settings: Settings, **extra) -> Settings:
    return Settings(**{**test_settings.model_dump(), "public_only_clients": _PUBLIC_RULES, **extra})


async def _verify_public(settings, httpx_mock, payload):
    """Verify a token for a request expected to be public-only: no exchange is mocked,
    so an attempted exchange fails the test (pytest-httpx refuses unregistered requests)."""
    httpx_mock.add_response(url=_introspect_url(settings), json=payload)
    return await _make_verifier(settings).verify_token(_TOKEN)


async def test_public_only_client_runs_anonymously(httpx_mock, test_settings):
    from deriva_mcp_core.context import _current_bearer_token

    settings = _public_only_settings(
        test_settings,
        mutation_required_claim=None,
        admin_required_claim={"groups": ["mcp-admins"]},
    )
    payload = _gated_payload(settings, client_id="deriva-chatbot", groups=["mcp-admins"])
    access_token = await _verify_public(settings, httpx_mock, payload)
    assert access_token is not None
    assert access_token.client_id == f"{_ISS}/{_SUB}"
    assert len(httpx_mock.get_requests()) == 1  # introspection only, no token exchange
    assert _current_credential.get() == {}
    assert _current_user_id.get() == f"{_ISS}/{_SUB}#public"
    assert _current_bearer_token.get() is None  # background tasks cannot exchange it
    assert _mutation_allowed.get() is False  # even with no mutation claim configured
    assert _admin_allowed.get() is True  # admin tools are governed by the admin claim only


async def test_public_only_client_without_full_access_claim(httpx_mock, test_settings):
    settings = _public_only_settings(test_settings)
    payload = _gated_payload(settings, client_id="claude-connector", groups=[{"id": "https://auth.globus.org/other"}])
    assert await _verify_public(settings, httpx_mock, payload) is not None
    assert _current_credential.get() == {}
    assert _current_user_id.get().endswith("#public")


async def test_public_only_client_full_access_claim_gets_delegation(httpx_mock, test_settings):
    settings = _public_only_settings(test_settings)
    httpx_mock.add_response(
        url=_introspect_url(settings),
        json=_gated_payload(settings, client_id="claude-connector", groups=[{"id": _APPROVED_GROUP, "display_name": "A"}]),
    )
    httpx_mock.add_response(url=_token_url(settings), json={"access_token": _DERIVED, "expires_in": 1800})
    access_token = await _make_verifier(settings).verify_token(_TOKEN)
    assert access_token.token == _DERIVED
    assert _current_credential.get() == {"bearer-token": _DERIVED}
    assert _current_user_id.get() == f"{_ISS}/{_SUB}"
    assert _mutation_allowed.get() is True


async def test_unlisted_client_gets_delegation(httpx_mock, test_settings):
    settings = _public_only_settings(test_settings)
    httpx_mock.add_response(url=_introspect_url(settings), json=_gated_payload(settings, client_id="deriva-cli"))
    httpx_mock.add_response(url=_token_url(settings), json={"access_token": _DERIVED, "expires_in": 1800})
    await _make_verifier(settings).verify_token(_TOKEN)
    assert _current_credential.get() == {"bearer-token": _DERIVED}
    assert _current_user_id.get() == f"{_ISS}/{_SUB}"


async def test_public_only_rules_treat_missing_client_id_as_public(httpx_mock, test_settings):
    settings = _public_only_settings(test_settings)
    payload = _gated_payload(settings, groups=[{"id": _APPROVED_GROUP}])
    assert await _verify_public(settings, httpx_mock, payload) is not None
    assert _current_credential.get() == {}


async def test_public_only_audit_records_access_mode(httpx_mock, test_settings, caplog):
    settings = _public_only_settings(test_settings)
    audit_log = _capture_audit(caplog)
    try:
        with caplog.at_level(logging.INFO, logger="deriva_mcp_core.telemetry.audit.logger"):
            await _verify_public(settings, httpx_mock, _gated_payload(settings, client_id="deriva-chatbot"))
    finally:
        audit_log.removeHandler(caplog.handler)
    verified = [r.msg for r in caplog.records if isinstance(r.msg, dict) and r.msg.get("event") == "token_verified"]
    assert verified  # caplog may see the record more than once
    assert all(v["access"] == "public" for v in verified)
    assert all(v["principal"] == f"{_ISS}/{_SUB}#public" for v in verified)


async def test_client_rule_still_refuses_before_public_only(httpx_mock, test_settings):
    """The per-client requirement is applied first: a refused caller gets nothing."""
    settings = _public_only_settings(test_settings, client_required_claims=_CLIENT_RULES)
    payload = _gated_payload(settings, client_id="claude-connector", groups=[{"id": "https://auth.globus.org/other"}])
    assert await _verify_public(settings, httpx_mock, payload) is None


def test_public_only_clients_from_env(monkeypatch):
    monkeypatch.setenv(
        "DERIVA_MCP_PUBLIC_ONLY_CLIENTS",
        '{"deriva-chatbot": {}, "claude-connector": {"full_access": {"groups": ["' + _APPROVED_GROUP + '"]}}}',
    )
    assert Settings(_env_file=None).public_only_clients == _PUBLIC_RULES


@pytest.mark.parametrize("rules, message", [
    ({"c": []}, "valid dictionary"),  # pydantic's own type check
    ({"c": {"full_acess": {"groups": ["g"]}}}, "unknown keys"),
    ({"c": {"full_access": {}}}, "non-empty claim_spec"),
    ({"c": {"full_access": ["g"]}}, "non-empty claim_spec"),
])
def test_public_only_clients_rejects_malformed(rules, message):
    with pytest.raises(ValueError, match=message):
        Settings(_env_file=None, public_only_clients=rules)
