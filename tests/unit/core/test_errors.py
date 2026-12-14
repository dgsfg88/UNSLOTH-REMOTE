"""Unit tests for the shared error taxonomy (task P2-1c, ``docs/INTERFACES.md`` §4.4).

The tests are hermetic: no network, no credentials, no filesystem access beyond reading
this package's own source for the import check.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

import unsloth_remote.errors as errors_module
from unsloth_remote.errors import (
    ALL_ERROR_CODES,
    ERROR_SPECS,
    GATEWAY_CODES,
    GATEWAY_TRANSPORT_CODES,
    MAX_USER_MESSAGE_CHARS,
    AuditAppendError,
    ErrorSpec,
    GatewayBindError,
    GatewayProtocolError,
    GatewayTransportError,
    ToolError,
    UnslothRemoteError,
    error_for,
    gateway_code_for,
    is_gateway_code,
    to_tool_error,
)

pytestmark = pytest.mark.unit

CODE_RE = re.compile(r"^[a-z][a-z0-9_]*$")

#: §4.4.2 "Retryable = yes". Exactly these 15 codes; every other code is terminal.
RETRYABLE_CODES = frozenset(
    {
        "gateway_shutting_down",
        "rate_limited",
        "pending_limit_reached",
        "studio_unavailable",
        "studio_conflict",
        "studio_busy",
        "studio_timeout",
        "telegram_unavailable",
        "telegram_rate_limited",
        "media_quota_exceeded",
        "media_disk_full",
        "artifact_not_ready",
        "storage_unavailable",
        "storage_busy",
        "internal",
    }
)

#: §3.14.2 tool-level vocabulary, restated so a drifted registry fails this test.
GATEWAY_TOOL_CODES = frozenset(
    {
        "invalid_argument",
        "rate_limited",
        "pending_limit_reached",
        "telegram_unavailable",
        "telegram_rejected",
        "unknown_approval",
        "unknown_question",
        "approval_expired",
        "artifact_missing",
        "artifact_not_ready",
        "artifact_too_large",
        "artifact_checksum_mismatch",
        "workspace_root_not_configured",
        "workspace_path_not_found",
        "workspace_path_outside_root",
        "workspace_path_ambiguous",
        "workspace_path_not_regular",
        "workspace_path_symlink",
        "media_too_large",
        "media_type_rejected",
        "media_quota_exceeded",
        "media_disk_full",
        "storage_busy",
        "telegram_too_large",
        "studio_unavailable",
        "gateway_shutting_down",
        "internal",
    }
)

#: §3.14.2 "Retryable" column for the tool-level vocabulary.
GATEWAY_TOOL_RETRYABLE = frozenset(
    {
        "rate_limited",
        "pending_limit_reached",
        "telegram_unavailable",
        "artifact_not_ready",
        "media_quota_exceeded",
        "media_disk_full",
        "storage_busy",
        "studio_unavailable",
        "gateway_shutting_down",
        "internal",
    }
)

#: The 14 workspace/send codes of INTERFACES §3.7.7 (P7-7b).
WORKSPACE_SEND_CODES = frozenset(
    {
        "workspace_root_not_configured",
        "workspace_path_not_found",
        "workspace_path_outside_root",
        "workspace_path_ambiguous",
        "workspace_path_not_regular",
        "workspace_path_symlink",
        "media_too_large",
        "media_type_rejected",
        "media_quota_exceeded",
        "media_disk_full",
        "storage_busy",
        "telegram_unavailable",
        "telegram_rejected",
        "telegram_too_large",
    }
)

#: Retryable subset of the 14 workspace/send codes.
WORKSPACE_SEND_RETRYABLE = frozenset(
    {
        "media_quota_exceeded",
        "media_disk_full",
        "storage_busy",
        "telegram_unavailable",
    }
)

FAMILIES = frozenset(
    {
        "config",
        "lifecycle",
        "auth",
        "policy",
        "studio",
        "telegram",
        "media",
        "reservation",
        "storage",
        "audit",
        "internal",
    }
)

#: Application codes that can surface inside a gateway tool (§4.4.2 "Model code").
MAPPED_CODES = frozenset(
    {
        "gateway_shutting_down",
        "rate_limited",
        "pending_limit_reached",
        "secret_shaped_content",
        "invalid_argument",
        "studio_unavailable",
        "telegram_unavailable",
        "telegram_rejected",
        "telegram_rate_limited",
        "telegram_too_large",
        "media_too_large",
        "media_type_rejected",
        "media_quota_exceeded",
        "media_disk_full",
        "workspace_root_not_configured",
        "workspace_path_not_found",
        "workspace_path_outside_root",
        "workspace_path_ambiguous",
        "workspace_path_not_regular",
        "workspace_path_symlink",
        "unknown_approval",
        "unknown_question",
        "approval_expired",
        "artifact_missing",
        "artifact_not_ready",
        "artifact_too_large",
        "artifact_checksum_mismatch",
        "storage_unavailable",
        "storage_busy",
        "storage_constraint",
        "audit_append_failed",
        "internal",
    }
)

#: Substrings that must never appear in a model/owner-facing sentence (§3.14.2, §3.16).
FORBIDDEN_SENTENCE_FRAGMENTS = (
    "Traceback",
    'File "',
    "sk-unsloth-",
    "urg_",
    "Bearer ",
    "PRIVATE KEY",
    "\n",
    "\r",
    "\t",
)


# --------------------------------------------------------------------------- #
# Taxonomy shape: 56 rows / 58 codes (F-5 + P7-7b workspace/send codes)
# --------------------------------------------------------------------------- #


def test_registry_covers_58_unique_codes() -> None:
    assert len(ALL_ERROR_CODES) == 58
    assert len(set(ALL_ERROR_CODES)) == 58
    assert set(ALL_ERROR_CODES) == set(ERROR_SPECS)
    assert tuple(ERROR_SPECS) == ALL_ERROR_CODES


def test_every_code_matches_the_frozen_format() -> None:
    for code in ALL_ERROR_CODES:
        assert CODE_RE.match(code), code


def test_every_spec_matches_its_key_and_family() -> None:
    for code, spec in ERROR_SPECS.items():
        assert isinstance(spec, ErrorSpec)
        assert spec.code == code
        assert spec.family in FAMILIES, (code, spec.family)
        assert spec.user_message_template.strip(), code


def test_family_composition_matches_the_doc() -> None:
    counts: dict[str, int] = {}
    for spec in ERROR_SPECS.values():
        counts[spec.family] = counts.get(spec.family, 0) + 1
    assert counts == {
        "config": 5,
        "lifecycle": 2,
        "auth": 6,
        "policy": 5,
        "studio": 9,
        "telegram": 6,
        "media": 15,
        "reservation": 3,
        "storage": 5,
        "audit": 1,
        "internal": 1,
    }
    assert sum(counts.values()) == 58


def test_config_codes_match_the_config_module() -> None:
    from unsloth_remote import config

    config_codes = {
        config.CONFIG_INVALID,
        config.CONFIG_SECRET_MISSING,
        config.CONFIG_SECRET_COLLISION,
        config.CONFIG_LOOPBACK_REFUSED,
        config.CONFIG_SECRET_FILE_PERMISSIONS,
    }
    assert config_codes == {code for code in ALL_ERROR_CODES if code.startswith("config_")}


# --------------------------------------------------------------------------- #
# Retryable / terminal matrix
# --------------------------------------------------------------------------- #


def test_retryable_matrix_is_exact() -> None:
    retryable = {code for code, spec in ERROR_SPECS.items() if spec.retryable}
    assert retryable == RETRYABLE_CODES
    terminal = set(ALL_ERROR_CODES) - retryable
    assert len(terminal) == 43


@pytest.mark.parametrize("code", sorted(ALL_ERROR_CODES))
def test_error_carries_the_classification_of_its_code(code: str) -> None:
    error = error_for(code)
    spec = ERROR_SPECS[code]
    assert error.code == code
    assert error.retryable is spec.retryable
    assert error.is_terminal is (not spec.retryable)
    assert error.retry_after_s is None


# --------------------------------------------------------------------------- #
# Safe sentences (§4.4.1, §3.14.2, §3.16)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("code", sorted(ALL_ERROR_CODES))
def test_every_sentence_is_non_empty_short_and_safe(code: str) -> None:
    message = error_for(code).user_message
    assert message
    assert len(message) <= MAX_USER_MESSAGE_CHARS
    assert "{" not in message and "}" not in message
    for fragment in FORBIDDEN_SENTENCE_FRAGMENTS:
        assert fragment not in message, (code, fragment, message)


def test_sentence_renders_the_field_and_retry_hint() -> None:
    invalid = error_for("invalid_argument", field="summary", details={"constraint": "too long"})
    assert "summary" in invalid.user_message
    assert "too long" in invalid.user_message

    limited = error_for("rate_limited", retry_after_s=30)
    assert limited.user_message == "Rate limited; retry after 30s. Do not loop."


def test_missing_placeholders_still_produce_a_complete_sentence() -> None:
    message = error_for("media_too_large").user_message
    assert message.endswith(".")
    assert "{" not in message


def test_sentence_masks_secret_shapes_and_control_characters() -> None:
    secret_like = "urg_" + "a" * 40
    bot_like = "123456789:" + "b" * 35
    error = UnslothRemoteError(
        "invalid_argument",
        field="artifact_id",
        details={"constraint": f"got {secret_like} and {bot_like}\n\tnow"},
    )

    assert secret_like not in error.user_message
    assert bot_like not in error.user_message
    assert "***" in error.user_message
    assert "\n" not in error.user_message
    assert "\t" not in error.user_message
    assert len(error.user_message) <= MAX_USER_MESSAGE_CHARS


def test_sentence_is_truncated_at_the_frozen_limit() -> None:
    error = UnslothRemoteError("invalid_argument", field="f" * 1000)
    assert len(error.user_message) == MAX_USER_MESSAGE_CHARS


def test_explicit_user_message_is_sanitised() -> None:
    error = UnslothRemoteError("internal", user_message="line one\nline two\t" + "x" * 400)
    assert error.user_message.startswith("line one line two")
    assert len(error.user_message) <= MAX_USER_MESSAGE_CHARS


# --------------------------------------------------------------------------- #
# Base class shape (§4.4.1)
# --------------------------------------------------------------------------- #


def test_base_class_exposes_the_frozen_fields() -> None:
    error = UnslothRemoteError(
        "storage_busy",
        message="database is locked",
        field="storage",
        retry_after_s=5,
        correlation_id="corr_0123456789abcdef",
        details={"attempt": "2"},
    )

    assert error.code == "storage_busy"
    assert error.message == "database is locked"
    assert error.field == "storage"
    assert error.retryable is True
    assert error.retry_after_s == 5
    assert error.corr_id == "corr_0123456789abcdef"
    assert error.correlation_id == error.corr_id
    assert dict(error.details) == {"attempt": "2", "field": "storage"}
    assert dict(error.context) == {"attempt": "2", "field": "storage"}
    assert str(error) == "storage_busy: database is locked (field: storage)"
    assert isinstance(error, Exception)


def test_retryable_can_be_overridden_but_defaults_come_from_the_registry() -> None:
    assert UnslothRemoteError("internal").retryable is True
    assert UnslothRemoteError("internal", retryable=False).retryable is False
    assert UnslothRemoteError("studio_auth_rejected").retryable is False


def test_reraise_and_chaining_stay_stdlib_behaviour() -> None:
    try:
        try:
            raise ValueError("inner")
        except ValueError as exc:
            raise error_for("internal", message="outer") from exc
    except UnslothRemoteError as raised:
        assert isinstance(raised.__cause__, ValueError)
        assert "inner" not in raised.user_message


def test_malformed_code_is_a_programming_error() -> None:
    with pytest.raises(ValueError):
        UnslothRemoteError("Not A Code")
    with pytest.raises(ValueError):
        UnslothRemoteError("")


def test_unknown_but_well_formed_code_stays_safe() -> None:
    error = UnslothRemoteError("some_new_code", message="x")

    assert error.code == "some_new_code"
    assert error.retryable is False
    assert error.user_message == errors_module._UNKNOWN_CODE_SENTENCE
    assert "some_new_code" in str(error)


def test_error_for_rejects_an_unmapped_code() -> None:
    with pytest.raises(ValueError):
        error_for("config_unknown_key")


def test_error_for_returns_a_plain_taxonomy_error() -> None:
    error = error_for(
        "artifact_missing",
        message="id not found",
        correlation_id="corr_0123456789abcdef",
    )

    assert type(error) is UnslothRemoteError
    assert error.code == "artifact_missing"
    assert error.corr_id == "corr_0123456789abcdef"


# --------------------------------------------------------------------------- #
# Gateway mapping (§4.4.2 "Model code", §3.14.2)
# --------------------------------------------------------------------------- #


def test_gateway_vocabulary_matches_the_doc() -> None:
    assert GATEWAY_CODES == GATEWAY_TOOL_CODES
    assert len(GATEWAY_CODES) == 27


def test_workspace_send_codes_are_registered_and_direct_mapping() -> None:
    assert WORKSPACE_SEND_CODES <= set(ERROR_SPECS)
    assert WORKSPACE_SEND_CODES <= GATEWAY_CODES
    for code in sorted(WORKSPACE_SEND_CODES):
        spec = ERROR_SPECS[code]
        assert spec.retryable is (code in WORKSPACE_SEND_RETRYABLE), code
        assert gateway_code_for(code) == code
        tool_error = to_tool_error(error_for(code))
        assert tool_error.code == code
        assert tool_error.retryable is spec.retryable
        assert tool_error.message == error_for(code).user_message
        assert len(tool_error.message) <= MAX_USER_MESSAGE_CHARS
        assert "/" not in tool_error.message and "\\" not in tool_error.message
        assert (
            "workspace_roots" not in tool_error.message or code == "workspace_root_not_configured"
        )


def test_only_the_mapped_codes_map_to_a_tool_code() -> None:
    mapped = {code for code in ALL_ERROR_CODES if gateway_code_for(code) is not None}
    assert mapped == MAPPED_CODES
    for code in ALL_ERROR_CODES:
        value = gateway_code_for(code)
        if value is not None:
            assert is_gateway_code(value), (code, value)


def test_every_gateway_tool_code_is_reachable_from_an_application_code() -> None:
    produced = {gateway_code_for(code) for code in ALL_ERROR_CODES} - {None}
    assert produced == GATEWAY_CODES


def test_gateway_mapping_retryability_is_consistent() -> None:
    # `internal` is the catch-all bucket of §3.14.2 ("yes (once)"), so a terminal error
    # such as storage_constraint/audit_append_failed may map to it and keep its own
    # terminal classification. The implication therefore only holds in one direction.
    for code in ALL_ERROR_CODES:
        target = gateway_code_for(code)
        if target is None:
            continue
        if ERROR_SPECS[code].retryable:
            assert target in GATEWAY_TOOL_RETRYABLE, (code, target)
        if target != "internal":
            assert ERROR_SPECS[code].retryable is (target in GATEWAY_TOOL_RETRYABLE), (code, target)


def test_unknown_code_has_no_gateway_mapping() -> None:
    assert gateway_code_for("not_a_code") is None
    assert is_gateway_code("not_a_code") is False


def test_to_tool_error_uses_the_mapping_and_the_safe_sentence() -> None:
    tool_error = to_tool_error(error_for("secret_shaped_content"))

    assert isinstance(tool_error, ToolError)
    assert tool_error.code == "invalid_argument"
    assert tool_error.retryable is False
    assert tool_error.retry_after_s is None
    assert tool_error.message == error_for("secret_shaped_content").user_message


def test_to_tool_error_falls_back_to_internal_and_keeps_the_retry_hint() -> None:
    error = error_for("studio_auth_rejected", retry_after_s=7)
    tool_error = to_tool_error(error)

    assert tool_error.code == "internal"
    assert tool_error.retry_after_s == 7
    assert tool_error.message == error.user_message


def test_to_tool_error_never_raises_for_an_unknown_code() -> None:
    tool_error = to_tool_error(UnslothRemoteError("some_new_code", message="x"))
    assert tool_error.code == "internal"
    assert tool_error.message == errors_module._UNKNOWN_CODE_SENTENCE


# --------------------------------------------------------------------------- #
# Layer-specific subclasses (§4.4.1)
# --------------------------------------------------------------------------- #


def test_gateway_transport_error_carries_status_and_retry_after() -> None:
    error = GatewayTransportError("overloaded", 429, {"Retry-After": "5"})

    assert isinstance(error, UnslothRemoteError)
    assert error.code == "overloaded"
    assert error.status == 429
    assert error.retryable is True
    assert error.retry_after_s == 5
    assert len(error.user_message) <= MAX_USER_MESSAGE_CHARS


@pytest.mark.parametrize(
    ("code", "status", "retryable"),
    [
        ("unauthorized", 401, False),
        ("forbidden_host", 403, False),
        ("not_found", 404, False),
        ("method_not_allowed", 405, False),
        ("request_too_large", 413, False),
        ("unsupported_media_type", 415, False),
        ("session_limit", 429, True),
        ("gateway_shutting_down", 503, True),
    ],
)
def test_every_transport_code_is_classified(code: str, status: int, retryable: bool) -> None:
    error = GatewayTransportError(code, status)
    assert error.retryable is retryable
    assert error.code in GATEWAY_TRANSPORT_CODES


def test_transport_error_rejects_an_unknown_code_and_ignores_a_bad_retry_after() -> None:
    with pytest.raises(ValueError):
        GatewayTransportError("not_a_transport_code", 500)

    error = GatewayTransportError("unauthorized", 401, {"Retry-After": "Wed, 21 Oct 2026"})
    assert error.retry_after_s is None


def test_gateway_protocol_error_keeps_the_jsonrpc_code() -> None:
    error = GatewayProtocolError(-32602)

    assert error.jsonrpc_code == -32602
    assert error.code == "invalid_argument"
    assert error.retryable is False
    assert error.context["jsonrpc_code"] == "-32602"
    assert "{" not in error.user_message


def test_gateway_protocol_error_maps_internal_and_rejects_unknown_codes() -> None:
    internal = GatewayProtocolError(-32603)
    assert internal.code == "internal"
    assert internal.retryable is True

    with pytest.raises(ValueError):
        GatewayProtocolError(-1)


def test_bind_error_names_the_port_without_a_command_line() -> None:
    error = GatewayBindError(8790, process="other-studio")

    assert error.code == "gateway_bind_failed"
    assert error.retryable is False
    assert "8790" in error.user_message
    assert "other-studio" in error.user_message
    assert "8790" in error.context["port"]


def test_audit_append_error_is_terminal_and_says_nothing_was_applied() -> None:
    error = AuditAppendError()

    assert error.code == "audit_append_failed"
    assert error.retryable is False
    assert "not applied" in error.user_message
    assert to_tool_error(error).code == "internal"


# --------------------------------------------------------------------------- #
# Module hygiene: stdlib only (Q-4.1, §4.1.2)
# --------------------------------------------------------------------------- #


def _imported_roots(module_path: Path) -> set[str]:
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            roots.add((node.module or "").split(".")[0])
            if node.level:
                roots.add("<relative>")
    return roots


def test_errors_module_imports_nothing_from_the_package() -> None:
    source = Path(errors_module.__file__)
    roots = _imported_roots(source)

    assert "unsloth_remote" not in roots
    assert "<relative>" not in roots
    assert roots <= {
        "__future__",
        "re",
        "collections",
        "dataclasses",
        "types",
        "typing",
    }, roots


def test_errors_module_exposes_every_documented_name() -> None:
    for name in errors_module.__all__:
        assert hasattr(errors_module, name), name
    assert len(errors_module.__all__) == len(set(errors_module.__all__))
