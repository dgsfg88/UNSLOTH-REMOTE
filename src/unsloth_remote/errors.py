"""Shared error taxonomy for Unsloth Remote (task P2-1c, contract ``docs/INTERFACES.md``).

This module is the single source of truth for the *application* error taxonomy of
``docs/INTERFACES.md`` §4.4 (FROZEN-2.0): one :class:`ErrorSpec` per §4.4.2 code row,
the retryable/terminal classification, a short model-facing sentence (<= 300 chars,
fixed vocabulary, no secret/path/stack), and the mapping to the gateway tool-level
codes of §3.14.2.

Layer model (§3.14 / §4.4.1)

* **transport** — the eight HTTP error strings of §3.14.1, raised as
  :class:`GatewayTransportError`.
* **JSON-RPC protocol** — the six codes of §3.14.1, raised as
  :class:`GatewayProtocolError`.
* **tool level** — the §3.14.2 codes carried by :class:`ToolError` on a successful
  HTTP/JSON-RPC response with ``isError: true``, mapped from an application code by
  :func:`to_tool_error`.

The eight HTTP codes and the six JSON-RPC codes are *not* restated as application
codes; §3.14.1 owns them (§4.4.1), and this module only fixes how they are raised.

Hard rules encoded here

* ``ports.py`` and ``errors.py`` import nothing from the package (Q-4.1). This file
  imports the standard library only, so it can be imported by every module.
* A user-facing sentence never contains a token, chat id, path, SQL, exception
  class, stack trace, upstream body or internal hostname (§3.14.2, §3.16). The
  renderer therefore strips control characters, collapses whitespace, masks the
  four secret shapes of §3.16 as a last-resort guard, and truncates at 300 chars.
* An unknown code is never invented at a call site: :func:`error_for` rejects a code
  that §4.4.2 does not define (a programming error, §4.2.1). Constructing
  :class:`UnslothRemoteError` directly with an unknown code stays safe (it renders
  the generic ``internal`` sentence) so a downstream subclass cannot turn a typo
  into a crash on the error path.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

__all__ = [
    "ALL_ERROR_CODES",
    "ERROR_SPECS",
    "GATEWAY_CODES",
    "GATEWAY_TRANSPORT_CODES",
    "MAX_USER_MESSAGE_CHARS",
    "AuditAppendError",
    "ErrorSpec",
    "GatewayBindError",
    "GatewayProtocolError",
    "GatewayTransportError",
    "ToolError",
    "UnslothRemoteError",
    "error_for",
    "gateway_code_for",
    "is_gateway_code",
    "to_tool_error",
]

#: §3.16 / §4.4.1: a model-facing sentence is at most 300 characters.
MAX_USER_MESSAGE_CHARS: Final[int] = 300

#: §4.4.1: ``code`` is ``^[a-z][a-z0-9_]*$``, stable and part of the contract.
_CODE_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]*$")

#: Placeholders the §4.4.2 sentence templates may use.
_PLACEHOLDER_RE: Final[re.Pattern[str]] = re.compile(r"\{([a-z_]+)\}")

_CONTROL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

#: §3.16 redaction shapes, duplicated on purpose: ``errors.py`` cannot import
#: ``monitoring/redaction.py`` (Q-4.1) and it is the last writer of a model-facing
#: sentence, so it masks a leaked credential even if redaction was bypassed.
_SECRET_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"urg_[A-Za-z0-9_-]{20,}"),
    re.compile(r"sk-unsloth-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\d{6,12}:[A-Za-z0-9_-]{30,}"),
    re.compile(r"Bearer\s+\S+"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)

#: Values substituted when a template placeholder was not supplied by the caller.
#: They exist only so a degenerate message stays grammatical; a normal raise site
#: always supplies the number or name the sentence refers to.
_PLACEHOLDER_FALLBACKS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "field": "an unspecified setting",
        "name": "an unspecified secret",
        "key": "this setting",
        "port": "8790",
        "process": "another process",
        "route": "that route",
        "id": "that id",
        "code": "an unspecified error",
        "version": "the pending version",
        "retry_after": "a few seconds",
        "size": "an unspecified number of",
        "limit": "the configured limit",
        "constraint": "the value does not satisfy the schema",
    }
)

#: Sentence used for a code that §4.4.2 does not define.
_UNKNOWN_CODE_SENTENCE: Final[str] = (
    "An internal error occurred. Retry once; if it repeats, tell the owner."
)

#: §3.14.1 transport codes: the eight HTTP error strings. Only the ones §3.14.1 marks
#: retryable are retryable; ``unauthorized`` is "retry after fixing the token", which
#: is not an automatic retry.
_TRANSPORT_RETRYABLE: Final[Mapping[str, bool]] = MappingProxyType(
    {
        "unauthorized": False,
        "forbidden_origin": False,
        "forbidden_host": False,
        "forbidden_peer": False,
        "not_found": False,
        "method_not_allowed": False,
        "request_too_large": False,
        "unsupported_media_type": False,
        "session_limit": True,
        "overloaded": True,
        "gateway_shutting_down": True,
    }
)

#: Safe sentences for the transport layer. They are never model-facing (§3.14.1) and
#: deliberately carry no detail, so no oracle is created (TM-02, TM-04, TM-05).
_TRANSPORT_SENTENCES: Final[Mapping[str, str]] = MappingProxyType(
    {
        "unauthorized": "The gateway rejected this request.",
        "forbidden_origin": "The gateway refused the request origin.",
        "forbidden_host": "The gateway refused the request host.",
        "forbidden_peer": "The gateway refused the request peer.",
        "not_found": "No such endpoint.",
        "method_not_allowed": "That method is not allowed on this endpoint.",
        "request_too_large": "The request body is too large.",
        "unsupported_media_type": "The request content type is not supported.",
        "session_limit": "The gateway is at its session limit.",
        "overloaded": "The gateway is overloaded.",
        "gateway_shutting_down": "The gateway is restarting.",
    }
)

#: §4.4.1: the six JSON-RPC codes and the application code each is raised as. §3.14.1
#: owns the codes; the derivation below is this module's frozen reading of them, since
#: a JSON-RPC code is an integer and ``UnslothRemoteError.code`` must match
#: ``^[a-z][a-z0-9_]*$``.
_JSONRPC_CODES: Final[Mapping[int, str]] = MappingProxyType(
    {
        -32700: "invalid_argument",
        -32600: "invalid_argument",
        -32601: "invalid_argument",
        -32602: "invalid_argument",
        -32603: "internal",
    }
)


@dataclass(frozen=True, slots=True)
class ErrorSpec:
    """One row of the frozen §4.4.2 taxonomy.

    Attributes:
        code: stable application code matching ``^[a-z][a-z0-9_]*$``.
        family: §4.4.2 "Family" column (``config``, ``lifecycle``, ``auth``, ``policy``,
            ``studio``, ``telegram``, ``media``, ``reservation``, ``storage``,
            ``audit``, ``internal``).
        retryable: §4.4.2 "Retryable" column. ``True`` means a bounded retry can
            succeed without a human changing anything.
        user_message_template: the §4.4.2 model/user-facing sentence, with
            ``{placeholder}`` slots rendered by :func:`_render_user_message`.
        gateway_code: the §3.14.2 tool-level code this error maps to, or ``None``
            when §4.4.2's "Model code" column is "—" (the error cannot surface inside
            a gateway tool).

    Failure modes: none; the type is a frozen value and performs no I/O.
    """

    code: str
    family: str
    retryable: bool
    user_message_template: str
    gateway_code: str | None = None


# --------------------------------------------------------------------------- #
# §4.4.2 — the complete taxonomy: 56 rows covering 58 codes
# --------------------------------------------------------------------------- #

_SPEC_ROWS: Final[tuple[ErrorSpec, ...]] = (
    # ---- config ---------------------------------------------------------- #
    ErrorSpec(
        code="config_invalid",
        family="config",
        retryable=False,
        user_message_template="Configuration is invalid: {field}. Fix it and restart.",
    ),
    ErrorSpec(
        code="config_secret_missing",
        family="config",
        retryable=False,
        user_message_template=("A required secret is not set: {name}. Add it to the secret file."),
    ),
    ErrorSpec(
        code="config_secret_collision",
        family="config",
        retryable=False,
        user_message_template=("Two secrets have the same value. Generate a new gateway token."),
    ),
    ErrorSpec(
        code="config_loopback_refused",
        family="config",
        retryable=False,
        user_message_template=("{key} must point at 127.0.0.1. Remote hosts are not supported."),
    ),
    ErrorSpec(
        code="config_secret_file_permissions",
        family="config",
        retryable=False,
        user_message_template=("The secret file is readable by other users. Fix its permissions."),
    ),
    # ---- lifecycle ------------------------------------------------------- #
    ErrorSpec(
        code="gateway_bind_failed",
        family="lifecycle",
        retryable=False,
        user_message_template="Port {port} is already in use by {process}. Stop it and restart.",
    ),
    ErrorSpec(
        code="gateway_shutting_down",
        family="lifecycle",
        retryable=True,
        user_message_template="The gateway is restarting; retry in {retry_after}.",
        gateway_code="gateway_shutting_down",
    ),
    # ---- auth ------------------------------------------------------------ #
    ErrorSpec(
        code="unauthorized",
        family="auth",
        retryable=False,
        user_message_template="The gateway rejected this request.",
    ),
    ErrorSpec(
        code="forbidden_peer",
        family="auth",
        retryable=False,
        user_message_template="The gateway refused the request peer.",
    ),
    ErrorSpec(
        code="forbidden_host",
        family="auth",
        retryable=False,
        user_message_template="The gateway refused the request host.",
    ),
    ErrorSpec(
        code="forbidden_origin",
        family="auth",
        retryable=False,
        user_message_template="The gateway refused the request origin.",
    ),
    ErrorSpec(
        code="forbidden_actor",
        family="auth",
        retryable=False,
        user_message_template="This user is not allowed to do that.",
    ),
    ErrorSpec(
        code="not_authorised",
        family="auth",
        retryable=False,
        user_message_template="Not authorised.",
    ),
    # ---- policy ---------------------------------------------------------- #
    ErrorSpec(
        code="rate_limited",
        family="policy",
        retryable=True,
        user_message_template="Rate limited; retry after {retry_after}. Do not loop.",
        gateway_code="rate_limited",
    ),
    ErrorSpec(
        code="pending_limit_reached",
        family="policy",
        retryable=True,
        user_message_template="Too many pending requests; retry after {retry_after}.",
        gateway_code="pending_limit_reached",
    ),
    ErrorSpec(
        code="secret_shaped_content",
        family="policy",
        retryable=False,
        user_message_template=(
            "The text looks like it contains a credential; nothing was sent. "
            "Remove it and call again."
        ),
        gateway_code="invalid_argument",
    ),
    ErrorSpec(
        code="invalid_argument",
        family="policy",
        retryable=False,
        user_message_template=(
            "Error: invalid argument '{field}': {constraint}. Correct it and call again."
        ),
        gateway_code="invalid_argument",
    ),
    ErrorSpec(
        code="callback_rejected",
        family="policy",
        retryable=False,
        user_message_template="That button is no longer valid.",
    ),
    # ---- studio ---------------------------------------------------------- #
    ErrorSpec(
        code="studio_unavailable",
        family="studio",
        retryable=True,
        user_message_template=(
            "Studio is not reachable on 127.0.0.1:8888; start it and I will keep checking."
        ),
        gateway_code="studio_unavailable",
    ),
    ErrorSpec(
        code="studio_auth_rejected",
        family="studio",
        retryable=False,
        user_message_template="Studio rejected the API key. Create a new key in Settings > API.",
    ),
    ErrorSpec(
        code="studio_route_missing",
        family="studio",
        retryable=False,
        user_message_template=(
            "This Studio version does not expose {route}. See docs/INTEGRATION.md."
        ),
    ),
    ErrorSpec(
        code="studio_no_model",
        family="studio",
        retryable=False,
        user_message_template=(
            "No model is loaded and {id} is not downloaded. Pick one from /v1/models."
        ),
    ),
    ErrorSpec(
        code="studio_validation",
        family="studio",
        retryable=False,
        user_message_template=(
            "Studio rejected the request shape ({field}). This is a bug; report it."
        ),
    ),
    ErrorSpec(
        code="studio_conflict",
        family="studio",
        retryable=True,
        user_message_template="Studio is busy ({code}); retry in {retry_after}.",
    ),
    ErrorSpec(
        code="studio_busy",
        family="studio",
        retryable=True,
        user_message_template="Studio is busy; retry in {retry_after}.",
    ),
    ErrorSpec(
        code="studio_timeout",
        family="studio",
        retryable=True,
        user_message_template=(
            "Studio did not answer in time. A first call may still be loading a model."
        ),
    ),
    ErrorSpec(
        code="studio_stream_error",
        family="studio",
        retryable=False,
        user_message_template="The answer stream broke. Send the message again.",
    ),
    # ---- telegram -------------------------------------------------------- #
    ErrorSpec(
        code="telegram_unavailable",
        family="telegram",
        retryable=True,
        user_message_template=(
            "Telegram is not reachable; nothing was delivered. Retry once, then use the PC."
        ),
        gateway_code="telegram_unavailable",
    ),
    ErrorSpec(
        code="telegram_rejected",
        family="telegram",
        retryable=False,
        user_message_template=(
            "Telegram rejected the message; the owner must start the bot again. Do not retry."
        ),
        gateway_code="telegram_rejected",
    ),
    ErrorSpec(
        code="telegram_rate_limited",
        family="telegram",
        retryable=True,
        user_message_template="Telegram rate limit; retry after {retry_after}.",
        gateway_code="telegram_unavailable",
    ),
    ErrorSpec(
        code="telegram_conflict",
        family="telegram",
        retryable=False,
        user_message_template="Another bot instance is polling this token. Stop it.",
    ),
    ErrorSpec(
        code="telegram_payload_invalid",
        family="telegram",
        retryable=False,
        user_message_template=("The message could not be rendered. This is a bug; report it."),
    ),
    ErrorSpec(
        code="telegram_too_large",
        family="telegram",
        retryable=False,
        user_message_template=(
            "The file exceeds Telegram's upload limit. Do not retry; tell the owner."
        ),
        gateway_code="telegram_too_large",
    ),
    # ---- media ----------------------------------------------------------- #
    ErrorSpec(
        code="media_too_large",
        family="media",
        retryable=False,
        user_message_template="The file is {size} bytes; the limit is {limit}.",
        gateway_code="media_too_large",
    ),
    ErrorSpec(
        code="media_type_rejected",
        family="media",
        retryable=False,
        user_message_template="That file type is not accepted.",
        gateway_code="media_type_rejected",
    ),
    ErrorSpec(
        code="media_quarantined",
        family="media",
        retryable=False,
        user_message_template="The file was rejected by validation.",
    ),
    ErrorSpec(
        code="media_quota_exceeded",
        family="media",
        retryable=True,
        user_message_template="The media store is full; clean up and retry.",
        gateway_code="media_quota_exceeded",
    ),
    ErrorSpec(
        code="media_disk_full",
        family="media",
        retryable=True,
        user_message_template="Not enough disk space; nothing was stored.",
        gateway_code="media_disk_full",
    ),
    ErrorSpec(
        code="workspace_root_not_configured",
        family="media",
        retryable=False,
        user_message_template=(
            "No workspace root is configured or usable. Ask the owner to set media.workspace_roots."
        ),
        gateway_code="workspace_root_not_configured",
    ),
    ErrorSpec(
        code="workspace_path_not_found",
        family="media",
        retryable=False,
        user_message_template="The workspace file was not found inside the configured root.",
        gateway_code="workspace_path_not_found",
    ),
    ErrorSpec(
        code="workspace_path_outside_root",
        family="media",
        retryable=False,
        user_message_template="The path is outside the configured workspace roots.",
        gateway_code="workspace_path_outside_root",
    ),
    ErrorSpec(
        code="workspace_path_ambiguous",
        family="media",
        retryable=False,
        user_message_template="A relative path is ambiguous with multiple workspace roots.",
        gateway_code="workspace_path_ambiguous",
    ),
    ErrorSpec(
        code="workspace_path_not_regular",
        family="media",
        retryable=False,
        user_message_template="The workspace path is not a regular file.",
        gateway_code="workspace_path_not_regular",
    ),
    ErrorSpec(
        code="workspace_path_symlink",
        family="media",
        retryable=False,
        user_message_template="The workspace path is a link or reparse point.",
        gateway_code="workspace_path_symlink",
    ),
    # ---- reservation ----------------------------------------------------- #
    ErrorSpec(
        code="unknown_approval",
        family="reservation",
        retryable=False,
        user_message_template=(
            "Unknown or already closed approval id. Request a new approval; do not retry this id."
        ),
        gateway_code="unknown_approval",
    ),
    ErrorSpec(
        code="unknown_question",
        family="reservation",
        retryable=False,
        user_message_template=("Unknown or closed question id. Ask again without question_id."),
        gateway_code="unknown_question",
    ),
    ErrorSpec(
        code="approval_expired",
        family="reservation",
        retryable=False,
        user_message_template=(
            "This approval expired; request a new one if the action is still needed."
        ),
        gateway_code="approval_expired",
    ),
    # ---- media (artifact ids; §4.4.2 groups them under media) ------------ #
    ErrorSpec(
        code="artifact_missing",
        family="media",
        retryable=False,
        user_message_template="Artifact not found. Do not guess ids.",
        gateway_code="artifact_missing",
    ),
    ErrorSpec(
        code="artifact_not_ready",
        family="media",
        retryable=True,
        user_message_template="Artifact is not ready; retry after {retry_after}.",
        gateway_code="artifact_not_ready",
    ),
    ErrorSpec(
        code="artifact_too_large",
        family="media",
        retryable=False,
        user_message_template=("Artifact is {size} bytes; the limit is {limit}. Do not retry."),
        gateway_code="artifact_too_large",
    ),
    ErrorSpec(
        code="artifact_checksum_mismatch",
        family="media",
        retryable=False,
        user_message_template="Artifact failed its integrity check and was not sent.",
        gateway_code="artifact_checksum_mismatch",
    ),
    # ---- storage --------------------------------------------------------- #
    ErrorSpec(
        code="storage_unavailable",
        family="storage",
        retryable=True,
        user_message_template="Storage is temporarily unavailable; retry in {retry_after}.",
        gateway_code="internal",
    ),
    ErrorSpec(
        code="storage_busy",
        family="storage",
        retryable=True,
        user_message_template="Storage is busy; retry in {retry_after}.",
        gateway_code="storage_busy",
    ),
    ErrorSpec(
        code="storage_corrupt",
        family="storage",
        retryable=False,
        user_message_template="The database failed its integrity check. Restore from backup.",
    ),
    ErrorSpec(
        code="storage_migration_failed",
        family="storage",
        retryable=False,
        user_message_template=("A database migration failed: {version}. Nothing was changed."),
    ),
    ErrorSpec(
        code="storage_constraint",
        family="storage",
        retryable=False,
        user_message_template=("A storage invariant was violated. This is a bug; report it."),
        gateway_code="internal",
    ),
    # ---- audit ----------------------------------------------------------- #
    ErrorSpec(
        code="audit_append_failed",
        family="audit",
        retryable=False,
        user_message_template=("The action could not be recorded safely, so it was not applied."),
        gateway_code="internal",
    ),
    # ---- internal -------------------------------------------------------- #
    ErrorSpec(
        code="internal",
        family="internal",
        retryable=True,
        user_message_template=("Internal error. Retry once; if it repeats, tell the owner."),
        gateway_code="internal",
    ),
)

#: Frozen lookup of every application code (§4.4.2). Read-only by construction.
ERROR_SPECS: Final[Mapping[str, ErrorSpec]] = MappingProxyType(
    {spec.code: spec for spec in _SPEC_ROWS}
)

#: Every application code in registry order; 58 codes over 56 rows (§4.4.2 / F-5).
ALL_ERROR_CODES: Final[tuple[str, ...]] = tuple(spec.code for spec in _SPEC_ROWS)

#: §3.14.2 tool-level vocabulary (27 codes; the 12 v1.1-proposed workspace/send codes
#: were added under P7-7b/ADR-004). Adding one is a §3 change.
GATEWAY_CODES: Final[frozenset[str]] = frozenset(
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

#: §3.14.1 transport error strings. Adding one is a §3.14.1 change.
GATEWAY_TRANSPORT_CODES: Final[frozenset[str]] = frozenset(_TRANSPORT_RETRYABLE)


# --------------------------------------------------------------------------- #
# Rendering a safe, model-facing sentence (§4.4.1, §3.14.2, §3.16)
# --------------------------------------------------------------------------- #


def _sanitise_user_message(text: str) -> str:
    """Make one sentence safe to show the owner or the model.

    Inputs: any string, typically a rendered §4.4.2 template.
    Outputs: the same sentence with control characters removed, whitespace
    collapsed to single spaces, the §3.16 secret shapes replaced by ``***`` and the
    result truncated to :data:`MAX_USER_MESSAGE_CHARS` characters.
    Failure modes: none; the function never raises and never performs I/O.
    """
    cleaned = _CONTROL_RE.sub("", text)
    cleaned = " ".join(cleaned.split())
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub("***", cleaned)
    return cleaned[:MAX_USER_MESSAGE_CHARS]


def _render_user_message(
    spec: ErrorSpec | None,
    *,
    field: str | None,
    context: Mapping[str, str],
    retry_after_s: int | None,
) -> str:
    """Render the §4.4.2 sentence for one code.

    Inputs: the registry entry (``None`` for an unknown code), the offending field
    name, the redacted context mapping and the retry hint.
    Outputs: a single safe sentence of at most :data:`MAX_USER_MESSAGE_CHARS`
    characters. Missing placeholders fall back to a neutral phrase, so a message is
    always complete.
    Failure modes: none; the renderer never raises.
    """
    if spec is None:
        return _UNKNOWN_CODE_SENTENCE
    values: dict[str, str] = {key: str(value) for key, value in context.items()}
    if field is not None:
        values.setdefault("field", field)
        values.setdefault("name", field)
        values.setdefault("key", field)
    if retry_after_s is not None:
        values["retry_after"] = f"{int(retry_after_s)}s"

    def substitute(match: re.Match[str]) -> str:
        name = match.group(1)
        return values.get(name) or _PLACEHOLDER_FALLBACKS.get(name, "unknown")

    return _sanitise_user_message(_PLACEHOLDER_RE.sub(substitute, spec.user_message_template))


# --------------------------------------------------------------------------- #
# Base exception (§4.4.1)
# --------------------------------------------------------------------------- #


class UnslothRemoteError(Exception):
    """Base of every application error in the §4.4 taxonomy.

    Attributes:
        code: stable application code (§4.4.1, ``^[a-z][a-z0-9_]*$``).
        message: internal one-line description for the log and the audit row. It must
            never contain a secret; it is not shown to the model.
        retryable: ``True`` when a bounded retry can succeed without a human change.
        retry_after_s: seconds the caller should wait, or ``None`` when unknown.
        corr_id: the correlation id of the trigger (§4.4.3); ``correlation_id`` is an
            accepted alias of the same value.
        field: the offending field/key name when the failure names one; mirrored into
            ``context["field"]``.
        context: redacted string mapping of ids and enums only — never a body, a
            token, a path or a chat id in a model-facing position.
        user_message: the fixed §4.4.2 sentence, <= 300 chars, safe to show; some
            subclasses (``config.ConfigError``) override it with their own wording.

    Inputs: one taxonomy code (or the subclass default), plus the optional detail
    fields above; ``correlation_id``/``details`` are aliases of ``corr_id``/
    ``context`` so both spellings used by callers resolve to one value.

    Outputs: an exception whose ``str()`` is ``"<code>: <message>"`` with the field
    appended when known, and whose ``user_message`` is always populated.

    Failure modes: constructing with a malformed code raises :class:`ValueError` (a
    programming error, §4.2.1). An unknown but well-formed code is accepted and
    renders the generic internal sentence, so the error path never raises.
    """

    #: Class-level defaults so a subclass can pin both without repeating ``__init__``.
    code: str = "internal"
    retryable: bool = False

    def __init__(
        self,
        code: str | None = None,
        *,
        message: str = "",
        field: str | None = None,
        retryable: bool | None = None,
        retry_after_s: int | None = None,
        user_message: str | None = None,
        corr_id: str | None = None,
        correlation_id: str | None = None,
        context: Mapping[str, str] | None = None,
        details: Mapping[str, str] | None = None,
    ) -> None:
        resolved_code = code if code is not None else type(self).code
        if not _CODE_RE.match(resolved_code):
            raise ValueError(
                f"error code {resolved_code!r} must match ^[a-z][a-z0-9_]*$ "
                "(docs/INTERFACES.md 4.4.1)"
            )
        spec = ERROR_SPECS.get(resolved_code)

        merged: dict[str, str] = {}
        for source in (context, details):
            if source:
                merged.update({str(key): str(value) for key, value in source.items()})
        if field is not None:
            merged.setdefault("field", field)

        self.code = resolved_code
        self.message = message
        self.field = field
        if retryable is None:
            self.retryable = spec.retryable if spec is not None else type(self).retryable
        else:
            self.retryable = retryable
        self.retry_after_s = retry_after_s
        self.corr_id = corr_id if corr_id is not None else correlation_id
        self.context: dict[str, str] = merged
        if user_message is not None:
            self._user_message = _sanitise_user_message(user_message)
        else:
            self._user_message = _render_user_message(
                spec, field=field, context=merged, retry_after_s=retry_after_s
            )
        rendered = f"{resolved_code}: {message}" if message else resolved_code
        if field is not None:
            rendered = f"{rendered} (field: {field})"
        super().__init__(rendered)

    @property
    def correlation_id(self) -> str | None:
        """Alias of :attr:`corr_id` (§4.4.3). Reads the same value; never raises."""
        return self.corr_id

    @property
    def details(self) -> Mapping[str, str]:
        """Read-only view of :attr:`context` (alias used by the task brief)."""
        return MappingProxyType(self.context)

    @property
    def user_message(self) -> str:
        """The fixed owner/model-facing sentence (<= 300 chars, no secret/path/stack)."""
        return self._user_message

    @property
    def is_terminal(self) -> bool:
        """``True`` when the error is classified terminal (the negation of retryable)."""
        return not self.retryable


class GatewayBindError(UnslothRemoteError):
    """Startup refusal when the gateway port or host cannot be bound (§3.2.1, TM-07).

    Inputs: ``port`` (the requested port) and ``process`` (an optional owner name for
    the message, never a command line).
    Outputs: a ``gateway_bind_failed`` error; ``retryable`` is ``False`` because the
    contract forbids a silent fallback port.
    Failure modes: none.
    """

    code = "gateway_bind_failed"
    retryable = False

    def __init__(
        self, port: int, *, process: str | None = None, corr_id: str | None = None
    ) -> None:
        super().__init__(
            "gateway_bind_failed",
            message=f"gateway port {port} is already bound",
            context={"port": str(port)},
            user_message=(
                f"Port {port} is already in use by {process or 'another process'}. "
                "Stop it and restart."
            ),
            corr_id=corr_id,
        )


class GatewayTransportError(UnslothRemoteError):
    """One §3.14.1 HTTP-layer failure, carrying the status and headers.

    Inputs: ``code`` (a §3.14.1 transport string), ``status`` (the HTTP status) and
    the optional response ``headers`` (only ``Retry-After`` is read).
    Outputs: an error whose ``retryable`` follows §3.14.1 and whose ``retry_after_s``
    is parsed from ``Retry-After`` when it is a whole number.
    Failure modes: an unknown transport code raises :class:`ValueError` (programming
    error); a malformed ``Retry-After`` is ignored rather than raised.
    """

    def __init__(
        self,
        code: str,
        status: int,
        headers: Mapping[str, str] | None = None,
        *,
        correlation_id: str | None = None,
    ) -> None:
        if code not in GATEWAY_TRANSPORT_CODES:
            raise ValueError(f"{code!r} is not a §3.14.1 transport code")
        retry_after_s: int | None = None
        if headers:
            raw = headers.get("Retry-After") or headers.get("retry-after")
            if raw is not None and str(raw).strip().isdigit():
                retry_after_s = int(str(raw).strip())
        super().__init__(
            code,
            message=f"transport error status={status}",
            retryable=_TRANSPORT_RETRYABLE[code],
            retry_after_s=retry_after_s,
            user_message=_TRANSPORT_SENTENCES[code],
            correlation_id=correlation_id,
            context={"status": str(status)},
        )
        self.status = status


class GatewayProtocolError(UnslothRemoteError):
    """One §3.14.1 JSON-RPC protocol failure.

    Inputs: ``jsonrpc_code`` — one of ``-32700``, ``-32600``, ``-32601``, ``-32602``,
    ``-32603``.
    Outputs: an error whose ``jsonrpc_code`` is preserved and whose application
    ``code`` is derived from the §3.14.1 table (parse/invalid/method/params are
    ``invalid_argument``; ``-32603`` is ``internal``).
    Failure modes: a code outside the six raises :class:`ValueError` (programming
    error, §3.14.1); nothing else raises.
    """

    def __init__(self, jsonrpc_code: int, *, correlation_id: str | None = None) -> None:
        mapped = _JSONRPC_CODES.get(jsonrpc_code)
        if mapped is None:
            raise ValueError(f"{jsonrpc_code!r} is not a §3.14.1 JSON-RPC code")
        super().__init__(
            mapped,
            message=f"json-rpc protocol error {jsonrpc_code}",
            correlation_id=correlation_id,
            context={"jsonrpc_code": str(jsonrpc_code)},
            user_message="The gateway could not understand the request.",
        )
        self.jsonrpc_code = jsonrpc_code


class AuditAppendError(UnslothRemoteError):
    """Tier-1 audit append failed, so the operation must fail too (§4.2.7, §4.8.4).

    Inputs: ``message`` (internal description; never a body) and an optional
    correlation id.
    Outputs: an ``audit_append_failed`` error. It is terminal: retrying the same
    operation would need the same unauditable decision.
    Failure modes: none.
    """

    code = "audit_append_failed"
    retryable = False

    def __init__(
        self, message: str = "audit append failed", *, correlation_id: str | None = None
    ) -> None:
        super().__init__("audit_append_failed", message=message, correlation_id=correlation_id)


@dataclass(frozen=True, slots=True)
class ToolError:
    """The §3.14.1 tool-level error object (``structuredContent.error``).

    Attributes:
        code: a §3.14.2 code.
        message: the model-facing sentence, <= 300 chars, no secret/path/stack.
        retryable: whether the model may retry the same call.
        retry_after_s: optional wait hint; omitted from the wire object when ``None``.

    Failure modes: none; constructing or comparing never raises.
    """

    code: str
    message: str
    retryable: bool
    retry_after_s: int | None = None


# --------------------------------------------------------------------------- #
# Mapping helpers (§4.4.2 "Model code" column, §3.14.2)
# --------------------------------------------------------------------------- #


def is_gateway_code(code: str) -> bool:
    """Report whether ``code`` is one of the 15 §3.14.2 tool-level codes.

    Inputs: any string. Outputs: ``True``/``False``; never raises.
    """
    return code in GATEWAY_CODES


def gateway_code_for(code: str) -> str | None:
    """Return the §3.14.2 code an application code maps to.

    Inputs: an application code from §4.4.2 (or any string).
    Outputs: the mapped §3.14.2 code, or ``None`` when §4.4.2's "Model code" column is
    "—" or the code is unknown. Never raises.
    """
    spec = ERROR_SPECS.get(code)
    return None if spec is None else spec.gateway_code


def to_tool_error(error: UnslothRemoteError) -> ToolError:
    """Convert an application error into the §3.14.1 tool-level error object.

    Inputs: any :class:`UnslothRemoteError`.
    Outputs: a :class:`ToolError` whose ``code`` is the §3.14.2 mapping (falling back
    to ``internal`` when the application code has no tool-level mapping) and whose
    ``message`` is the already-sanitised ``user_message``.
    Failure modes: none; the function never raises, because a tool result must always
    be produced (§3.6.1 rule 2).
    """
    mapped = error.code if error.code in GATEWAY_CODES else gateway_code_for(error.code)
    if mapped is None:
        mapped = "internal"
    return ToolError(
        code=mapped,
        message=_sanitise_user_message(error.user_message),
        retryable=error.retryable,
        retry_after_s=error.retry_after_s,
    )


def error_for(
    code: str,
    *,
    message: str = "",
    field: str | None = None,
    retry_after_s: int | None = None,
    user_message: str | None = None,
    correlation_id: str | None = None,
    details: Mapping[str, str] | None = None,
) -> UnslothRemoteError:
    """Build the taxonomy error for ``code`` with the frozen defaults.

    Inputs: a §4.4.2 code plus the optional detail fields of
    :class:`UnslothRemoteError`.
    Outputs: an :class:`UnslothRemoteError` carrying the retryability, the safe
    sentence and the ``retry_after_s`` of that code.
    Failure modes: raises :class:`ValueError` when ``code`` is not in §4.4.2 — an
    unmapped code must be a §4.4 change, never a runtime surprise.
    """
    if code not in ERROR_SPECS:
        raise ValueError(f"{code!r} is not a docs/INTERFACES.md 4.4.2 error code")
    return UnslothRemoteError(
        code,
        message=message,
        field=field,
        retry_after_s=retry_after_s,
        user_message=user_message,
        correlation_id=correlation_id,
        details=details,
    )
