"""The untrusted-text pipeline: sanitising, secret scan, fingerprint and cards (§3.6)."""

from __future__ import annotations

import hashlib
import json
import re

import pytest

from unsloth_remote.mcp import text

# --------------------------------------------------------------------------- #
# Sanitising and sentinel neutralisation (M-7)
# --------------------------------------------------------------------------- #


def test_sanitise_strips_control_characters_but_keeps_newline_and_tab() -> None:
    dirty = "line one\nline\ttwo\x00\x07\x1b[31mred\x9b"
    cleaned = text.sanitise(dirty, max_chars=200)
    # The ESC/DEL bytes are removed; the plain "[31m" text stays inert (no parse_mode).
    assert cleaned == "line one\nline\ttwo[31mred"


def test_sanitise_strips_studio_sentinels_everywhere() -> None:
    dirty = "ok\n__MCP_UI__: hidden\n__MCP_IMAGES__: [x]\nafter"
    cleaned = text.sanitise(dirty, max_chars=200)
    assert "__MCP_UI__" not in cleaned
    assert "__MCP_IMAGES__" not in cleaned
    assert cleaned.startswith("ok")
    assert "after" in cleaned


def test_sanitise_normalises_unicode_and_caps_length() -> None:
    assert text.sanitise("e\u0301", max_chars=10) == "\u00e9"  # NFC
    assert len(text.sanitise("x" * 100, max_chars=10)) == 10


def test_strip_sentinels_is_idempotent_and_safe() -> None:
    assert text.strip_sentinels("plain") == "plain"
    assert text.strip_sentinels("__MCP_UI__:__MCP_UI__:") == ""


# --------------------------------------------------------------------------- #
# Secret-shape scan (B-2)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("token " + "urg_" + "a" * 43, "gateway_token"),
        ("key sk-unsloth-" + "b" * 32, "studio_api_key"),
        ("bot 123456789:" + "C" * 35, "telegram_bot_token"),
        # Split so this fixture is not itself a scanner hit in the repository scan.
        ("-----BEGIN RSA " + "PRIVATE KEY-----", "private_key"),
    ],
)
def test_scan_detects_the_four_builtin_shapes(value: str, expected: str) -> None:
    hit = text.scan_secret(value)
    assert hit is not None
    assert hit.pattern == expected


def test_scan_allows_ordinary_prose() -> None:
    prose = (
        "Training finished: 3 epochs, final loss 0.412, checkpoint saved. Nothing else to report."
    )
    assert text.scan_secret(prose) is None


def test_scan_detects_a_high_entropy_run_and_reports_length_only() -> None:
    secret = "Q2hhbmdlVGhpc1NlY3JldFZhbHVlMTIzNDU2Nzg5MA"
    hit = text.scan_secret(secret, min_length=32, entropy_bits_per_char=4.0)
    assert hit is not None
    assert hit.pattern == "high_entropy"
    assert hit.length == len(secret)


def test_scan_high_entropy_guard_can_be_tuned() -> None:
    secret = "Q2hhbmdlVGhpc1NlY3JldFZhbHVlMTIzNDU2Nzg5MA"
    assert text.scan_secret(secret, min_length=200) is None
    assert text.scan_secret(secret, entropy_bits_per_char=6.0) is None


def test_scan_extra_patterns_are_reported_as_extra_pattern() -> None:
    extra = [re.compile(r"internal-secret")]
    hit = text.scan_secret("prefix-internal-secret-42", extra_patterns=extra)
    assert hit is not None
    assert hit.pattern == "extra_pattern"


def test_shannon_entropy_bounds() -> None:
    assert text.shannon_entropy("") == 0.0
    assert text.shannon_entropy("aaaaaaaa") == 0.0
    assert text.shannon_entropy("ab") == pytest.approx(1.0)


# --------------------------------------------------------------------------- #
# Canonical fingerprint (§3.7.2)
# --------------------------------------------------------------------------- #


def test_canonical_json_is_sorted_and_compact() -> None:
    assert text.canonical_json({"b": 1, "a": None}) == '{"a":null,"b":1}'


def test_action_fingerprint_is_stable_and_sensitive_to_every_field() -> None:
    base = text.action_fingerprint(
        action="Delete 3 old checkpoints", summary="Frees 12 GB", details="D:/ckpt", risk="high"
    )
    assert base == text.action_fingerprint(
        action="Delete 3 old checkpoints", summary="Frees 12 GB", details="D:/ckpt", risk="high"
    )
    variants = [
        ("Delete 4 old checkpoints", "Frees 12 GB", "D:/ckpt", "high"),
        ("Delete 3 old checkpoints", "Frees 11 GB", "D:/ckpt", "high"),
        ("Delete 3 old checkpoints", "Frees 12 GB", None, "high"),
        ("Delete 3 old checkpoints", "Frees 12 GB", "D:/ckpt", "low"),
    ]
    for action_value, summary, details, risk in variants:
        assert (
            text.action_fingerprint(
                action=action_value, summary=summary, details=details, risk=risk
            )
            != base
        )


def test_action_fingerprint_matches_the_documented_construction() -> None:
    payload = {"action": "A" * 3, "summary": "s", "details": "d", "risk": "low"}
    expected = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    assert text.action_fingerprint(**payload) == expected  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# Card rendering and budget (B-1, M-8)
# --------------------------------------------------------------------------- #


def test_approval_card_has_the_frozen_line_order() -> None:
    card = text.render_approval_card(
        action="Delete 3 old checkpoints",
        summary="Frees 12 GB on the training disk.",
        details="D:/unsloth/checkpoints/run-7",
        risk="high",
        approval_id="apr_0000000000000001",
    )
    lines = card.split("\n")
    assert lines[0] == text.CARD_ATTRIBUTION
    assert lines[1] == "Action: Delete 3 old checkpoints"
    assert lines[2] == "Frees 12 GB on the training disk."
    assert lines[3] == "D:/unsloth/checkpoints/run-7"
    assert lines[4] == "Risk (declared by the agent, not verified): high"
    assert lines[5] == text.CARD_SCOPE_LINE
    assert lines[6] == "approval_id apr_0000000000000001"
    assert len(lines) == 7


def test_approval_card_omits_details_line_when_absent() -> None:
    card = text.render_approval_card(
        action="Restart training",
        summary="Resumes run 7.",
        details=None,
        risk="medium",
        approval_id="apr_0000000000000002",
    )
    assert "Resumes run 7.\nRisk" in card
    assert len(card.split("\n")) == 6


def test_approval_card_scope_line_is_the_frozen_sentence() -> None:
    assert "does not bind Studio's own tool approvals or execution" in text.CARD_SCOPE_LINE
    assert "performs no action itself" in text.CARD_SCOPE_LINE
    for forbidden in ("approve all", "remember", "always allow", "don't ask again"):
        assert forbidden not in text.CARD_SCOPE_LINE.lower()


def test_display_equals_fingerprint_tm76() -> None:
    action = "Delete 3 old checkpoints"
    summary = "Frees 12 GB on the training disk."
    details = "D:/unsloth/checkpoints/run-7"
    risk = "high"
    card = text.render_approval_card(
        action=action,
        summary=summary,
        details=details,
        risk=risk,
        approval_id="apr_0000000000000003",
    )
    lines = card.split("\n")
    recovered = {
        "action": lines[1].removeprefix("Action: "),
        "summary": lines[2],
        "details": lines[3],
        "risk": lines[4].removeprefix("Risk (declared by the agent, not verified): "),
    }
    assert recovered == {"action": action, "summary": summary, "details": details, "risk": risk}
    assert text.action_fingerprint(**recovered) == text.action_fingerprint(  # type: ignore[arg-type]
        action=action, summary=summary, details=details, risk=risk
    )


def test_approval_overflow_names_summary_then_details() -> None:
    limit = 600
    long_summary = text.approval_overflow_field(
        action="Do the thing",
        summary="s" * 1200,
        details=None,
        risk="low",
        approval_id="apr_0000000000000004",
        limit=limit,
    )
    assert long_summary == "summary"
    long_details = text.approval_overflow_field(
        action="Do the thing",
        summary="short",
        details="d" * 900,
        risk="low",
        approval_id="apr_0000000000000005",
        limit=limit,
    )
    assert long_details == "details"
    fits = text.approval_overflow_field(
        action="Do the thing",
        summary="short",
        details="brief",
        risk="low",
        approval_id="apr_0000000000000006",
        limit=limit,
    )
    assert fits is None


def test_question_card_contains_numbered_options_in_order() -> None:
    card = text.render_question_card(
        question="Which checkpoint should I keep?",
        options=("run-6 (best loss)", "run-7 (latest)"),
        question_id="qst_0000000000000001",
    )
    lines = card.split("\n")
    assert lines[0] == text.CARD_ATTRIBUTION
    assert lines[1] == "Which checkpoint should I keep?"
    assert lines[2] == "1. run-6 (best loss)"
    assert lines[3] == "2. run-7 (latest)"
    assert lines[4] == text.ANSWERS_ARE_DATA_LINE
    assert lines[5] == "question_id qst_0000000000000001"


def test_question_overflow_names_question_or_options() -> None:
    limit = 700
    assert (
        text.question_overflow_field(
            question="q" * 2000, options=(), question_id="qst_0000000000000002", limit=limit
        )
        == "question"
    )
    options = tuple("o" * 200 for _ in range(10))
    assert (
        text.question_overflow_field(
            question="short", options=options, question_id="qst_0000000000000003", limit=limit
        )
        == "options"
    )
    assert (
        text.question_overflow_field(
            question="short", options=("a", "b"), question_id="qst_0000000000000004", limit=limit
        )
        is None
    )


def test_card_sha256_is_the_digest_of_the_exact_card() -> None:
    card = text.render_question_card(question="Q?", options=(), question_id="qst_0000000000000005")
    assert text.card_sha256(card) == hashlib.sha256(card.encode()).hexdigest()
