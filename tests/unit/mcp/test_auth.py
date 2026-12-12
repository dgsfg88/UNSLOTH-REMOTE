"""Gateway bearer-token authority: constant-time check, rotation, audit (§3.4)."""

from __future__ import annotations

import hmac
import re

import pytest
from mcp_support import TOKEN, TOKEN_PREVIOUS, RecordingAudit

from unsloth_remote.mcp import gateway_auth
from unsloth_remote.mcp.gateway_auth import GatewayTokenAuthority, token_id


def _authority(**kwargs: object) -> GatewayTokenAuthority:
    return GatewayTokenAuthority(TOKEN, **kwargs)  # type: ignore[arg-type]


def test_missing_header_is_rejected_without_an_id() -> None:
    outcome = _authority().verify(None)
    assert outcome.ok is False
    assert outcome.token_id is None
    assert outcome.reason == "missing"


@pytest.mark.parametrize(
    "header",
    ["Bearer " + TOKEN_PREVIOUS, "Basic " + TOKEN, TOKEN, "Bearer", "bearer ", "Bearer sk-x"],
)
def test_malformed_or_wrong_headers_are_rejected(header: str) -> None:
    assert _authority().verify(header).ok is False


def test_correct_token_is_accepted_and_identified_by_id_only() -> None:
    outcome = _authority().verify(f"Bearer {TOKEN}")
    assert outcome.ok is True
    assert outcome.token_id == token_id(TOKEN)
    assert TOKEN not in outcome.token_id


def test_token_id_shape_is_frozen() -> None:
    assert re.fullmatch(r"tok_[0-9a-f]{12}", token_id(TOKEN))
    # Never a prefix of the secret, and never reversible by inspection.
    assert TOKEN[4:16] not in token_id(TOKEN)


def test_both_generations_are_always_compared_without_short_circuit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """L-2: the previous-token comparison must not be skipped when the current matches."""
    calls: list[bytes] = []
    real = hmac.compare_digest

    def counting(a: bytes, b: bytes) -> bool:
        calls.append(a)
        return real(a, b)

    monkeypatch.setattr(gateway_auth.hmac, "compare_digest", counting)
    authority = _authority()
    assert authority.verify(f"Bearer {TOKEN}").ok is True
    assert len(calls) == 2
    calls.clear()
    assert authority.verify(f"Bearer {TOKEN_PREVIOUS}").ok is False
    assert len(calls) == 2


def test_previous_token_is_accepted_inside_the_grace_window() -> None:
    clocks = iter([100.0, 100.0, 200.0])
    authority = GatewayTokenAuthority(
        TOKEN,
        previous=TOKEN_PREVIOUS,
        rotation_grace_s=600,
        mono=lambda: next(clocks, 200.0),
    )
    assert authority.verify(f"Bearer {TOKEN_PREVIOUS}").ok is True
    assert authority.grace_elapsed is False


def test_previous_token_is_rejected_after_the_grace_window() -> None:
    now = [100.0]
    authority = GatewayTokenAuthority(
        TOKEN,
        previous=TOKEN_PREVIOUS,
        rotation_grace_s=600,
        mono=lambda: now[0],
    )
    assert authority.verify(f"Bearer {TOKEN_PREVIOUS}").ok is True
    now[0] = 100.0 + 601
    assert authority.verify(f"Bearer {TOKEN_PREVIOUS}").ok is False
    assert authority.verify(f"Bearer {TOKEN}").ok is True


def test_rotation_grace_zero_revokes_immediately() -> None:
    authority = GatewayTokenAuthority(TOKEN, previous=TOKEN_PREVIOUS, rotation_grace_s=0)
    assert authority.grace_elapsed is True
    assert authority.verify(f"Bearer {TOKEN_PREVIOUS}").ok is False


def test_rotate_demotes_the_old_token_and_audits_ids_only() -> None:
    audit = RecordingAudit()
    authority = _authority(audit=audit)
    authority.rotate(current=TOKEN_PREVIOUS, previous=TOKEN, rotation_grace_s=600)
    assert authority.verify(f"Bearer {TOKEN_PREVIOUS}").ok is True
    assert authority.verify(f"Bearer {TOKEN}").ok is True
    rows = audit.rows("gateway.token_rotated")
    assert len(rows) == 1
    assert rows[0]["old_token_id"] == token_id(TOKEN)
    assert rows[0]["new_token_id"] == token_id(TOKEN_PREVIOUS)
    assert TOKEN not in repr(rows[0])
    assert TOKEN_PREVIOUS not in repr(rows[0])


def test_revoke_drops_the_previous_generation_at_once() -> None:
    audit = RecordingAudit()
    authority = GatewayTokenAuthority(
        TOKEN, previous=TOKEN_PREVIOUS, rotation_grace_s=600, audit=audit
    )
    assert authority.verify(f"Bearer {TOKEN_PREVIOUS}").ok is True
    authority.revoke()
    assert authority.verify(f"Bearer {TOKEN_PREVIOUS}").ok is False
    assert authority.verify(f"Bearer {TOKEN}").ok is True
    assert audit.rows("gateway.token_revoked")[0]["old_token_id"] == token_id(TOKEN_PREVIOUS)


def test_failure_audit_reports_the_presented_id_and_no_secret() -> None:
    audit = RecordingAudit()
    _authority(audit=audit).verify(f"Bearer {TOKEN_PREVIOUS}", peer="127.0.0.1")
    rows = audit.rows("gateway.auth_failed")
    assert len(rows) == 1
    assert rows[0]["token_id"] == token_id(TOKEN_PREVIOUS)
    assert rows[0]["peer"] == "127.0.0.1"
    assert rows[0]["reason"] == "mismatch"
    assert TOKEN_PREVIOUS not in repr(rows[0])


def test_a_raising_audit_hook_never_breaks_authentication() -> None:
    def boom(event: str, fields: object) -> None:
        raise RuntimeError("audit down")

    authority = GatewayTokenAuthority(TOKEN, audit=boom)  # type: ignore[arg-type]
    assert authority.verify(f"Bearer {TOKEN}").ok is True
    assert authority.verify(f"Bearer {TOKEN_PREVIOUS}").ok is False


@pytest.mark.parametrize(
    "current",
    ["", "urg_short", "x" * 60, "sk-unsloth-" + "a" * 40],
)
def test_a_weak_configuration_is_refused_at_construction(current: str) -> None:
    with pytest.raises(ValueError):
        GatewayTokenAuthority(current)


def test_a_short_previous_token_is_refused() -> None:
    with pytest.raises(ValueError):
        GatewayTokenAuthority(TOKEN, previous="urg_short")


def test_rotation_validates_the_new_generation() -> None:
    authority = _authority()
    with pytest.raises(ValueError):
        authority.rotate(current="urg_short", previous=TOKEN, rotation_grace_s=600)
    with pytest.raises(ValueError):
        authority.rotate(
            current="not-a-gateway-token-" + "a" * 40,
            previous=None,
            rotation_grace_s=600,
        )
