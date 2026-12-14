"""Structured JSON logging with mandatory redaction (task P2-4, §4.8.3, SR-34).

The record shape is frozen by ``docs/INTERFACES.md`` §4.8.3 and the level rules by
``SECURITY.md`` §9.2. This module is the only place where a log record is built and
rendered, so those rules cannot drift per module.

Record fields
-------------

Every line is one JSON object with these keys, in this order::

    ts, level, logger, component, msg, event, corr_id, causation_id, origin_module,
    tool, token_id, mcp_session_id, task_id, approval_id, question_id,
    notification_id, artifact_id, send_id, studio_monitor_id, latency_ms,
    outcome, error_code, exception

* ``ts`` — UTC ISO-8601 with ``Z`` and milliseconds (``SECURITY.md`` §9.1).
* ``level`` — upper-case ``DEBUG``/``INFO``/``WARNING``/``ERROR``/``CRITICAL``.
* ``logger`` — the stdlib logger name (``unsloth_remote.mcp.tools``).
* ``component`` — the module component (``mcp``, ``events``, ``main`` …). It is how
  a log line is attributed without parsing ``logger``.
* ``msg`` — the human sentence; ``event`` — the stable dotted event name supplied by
  the caller (``gateway.approval_decided``). ``event`` is optional in §4.8.3, so a
  plain stdlib ``logger.info("…")`` yields ``msg`` only.
* correlation and id fields are present only when they were bound (§4.8.3 says
  "when present"); every ``None`` is dropped rather than emitted as ``null``.
  ``origin_module`` and the record ids come from :func:`bind_context`, which accepts
  only :data:`CONTEXT_FIELDS`; a record taken outside an ``Origin`` omits them.
* ``error_code`` — a §4.4.2 code; a logged :class:`~unsloth_remote.errors.UnslothRemoteError`
  contributes its own ``code`` automatically.
* ``exception`` — ``"<ClassName>: <redacted message>"``; never a raw traceback.

Body policy (§4.8.3, ``SECURITY.md`` §9.2)
------------------------------------------

A field named in :data:`BODY_FIELDS` (``text``, ``body``, ``card_text``, ``answer``,
``question``, ``prompt``, ``caption``, …) is **removed** unless the level is ``DEBUG``
*and* message bodies are enabled. When enabled it is capped at :data:`BODY_CAP_CHARS`
and still redacted. The configuration key is the frozen ``gateway.log_message_bodies``
(§4.5.3/§3.17, default ``False``); the P2-4 brief's ``logging.log_message_bodies``
name resolves to it because ``logging.*`` has no such key.

Redaction (§4.8.5)
------------------

Every record passes through :class:`~unsloth_remote.monitoring.redaction.Redactor`
before rendering, and :class:`ComponentLogger` redacts its own arguments first, so a
secret cannot reach a sink even if the structlog pipeline is not configured yet. The
redactor is built from the settings snapshot (all four configured secrets plus
``security.redaction_extra_patterns``) by :func:`configure_logging`.

Two paths, one pipeline
-----------------------

* :func:`get_logger` returns a :class:`ComponentLogger` (structlog native call).
* Existing modules call ``logging.getLogger(__name__)`` directly (``config``,
  ``events``, ``storage``). Those "foreign" records get the same processors through
  ``ProcessorFormatter(foreign_pre_chain=…)``, including any ``extra=`` fields.

Startup order matters: :func:`configure_logging` is step 2 of the
``ARCHITECTURE.md`` §3.5 sequence, before any other component logs. Before it runs,
:class:`ComponentLogger` still redacts (pattern-only) but has no handler.

Third-party loggers (P8-2a)
---------------------------

``httpx``, ``httpcore``, ``telegram``/``telegram.ext`` and ``urllib3`` format
request URLs containing credentials (for example a Telegram bot token or a Studio
querystring) directly in their own records. Those records are foreign to the
``unsloth_remote`` logger tree, so without a boundary they would propagate to the
root logger (or to ``logging.lastResort``) and bypass redaction. :func:`configure_logging`
therefore installs a guard on :data:`GUARDED_LOGGER_NAMES`:

* ``propagate = False``, so no root handler (including one installed later by
  ``logging.basicConfig()``) ever sees their records;
* a floor of :data:`THIRD_PARTY_LOG_FLOOR` (``WARNING``, or a stricter pre-existing
  handler level), so INFO/DEBUG request lines are dropped before formatting;
* the same redacted handlers as our own records (or a ``NullHandler`` when no sink
  is configured), so a WARNING+ record is rendered only after :class:`Redactor`.

:meth:`LoggingSetup.close` restores the original handler/propagation/level state.
"""

from __future__ import annotations

import logging
import sys
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, TextIO

import structlog
from structlog.stdlib import ProcessorFormatter
from structlog.typing import EventDict, Processor, WrappedLogger

from unsloth_remote.config import Settings

from .redaction import Redactor, default_redactor

__all__ = [
    "BODY_CAP_CHARS",
    "BODY_FIELDS",
    "CONTEXT_FIELDS",
    "GUARDED_LOGGER_NAMES",
    "LOG_FIELDS",
    "MSG_CAP_CHARS",
    "ROOT_LOGGER_NAME",
    "THIRD_PARTY_LOG_FLOOR",
    "ComponentLogger",
    "LoggingSetup",
    "bind_context",
    "clear_context",
    "configure_logging",
    "context",
    "get_logger",
]

#: Parent logger this module owns. Children (``unsloth_remote.<component>``) inherit
#: its handlers; ``propagate`` is switched off so a host application's root config
#: cannot add a second, unredacted sink.
ROOT_LOGGER_NAME: Final[str] = "unsloth_remote"

#: Third-party loggers that can put a credential-bearing URL or header into a record.
#: Each is guarded by :func:`configure_logging` (P8-2a): no propagation, a WARNING floor
#: and the shared redacted handlers. ``telegram.ext`` is a child of ``telegram``; it is
#: listed explicitly so the guard does not rely on ancestor traversal alone.
GUARDED_LOGGER_NAMES: Final[tuple[str, ...]] = (
    "httpx",
    "httpcore",
    "telegram",
    "telegram.ext",
    "urllib3",
)

#: Lowest level a guarded third-party logger may emit. A stricter pre-existing level
#: (``ERROR``, ``CRITICAL``) is preserved; anything below this is dropped.
THIRD_PARTY_LOG_FLOOR: Final[int] = logging.WARNING

#: Cap for the human sentence of a record (never a message body, §4.8.3).
MSG_CAP_CHARS: Final[int] = 2000

#: Cap for a DEBUG message body when ``gateway.log_message_bodies`` is on.
BODY_CAP_CHARS: Final[int] = 500

#: Fields that are message bodies and are therefore barred above DEBUG (§4.8.3).
BODY_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "answer",
        "args",
        "artifact_body",
        "body",
        "caption",
        "card_text",
        "content",
        "details",
        "message_text",
        "prompt",
        "question",
        "result",
        "summary",
        "text",
    }
)

#: Context keys :func:`bind_context` accepts. They are the §4.8.3/§3.18 correlation
#: fields; anything else would turn a log line into a body carrier.
CONTEXT_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "approval_id",
        "artifact_id",
        "causation_id",
        "corr_id",
        "mcp_session_id",
        "notification_id",
        "origin_module",
        "question_id",
        "send_id",
        "studio_monitor_id",
        "task_id",
        "token_id",
        "tool",
    }
)

#: §4.8.3 field order. The renderer sorts every record into this order first, so a
#: log diff between versions stays readable.
LOG_FIELDS: Final[tuple[str, ...]] = (
    "ts",
    "level",
    "logger",
    "component",
    "msg",
    "event",
    "corr_id",
    "causation_id",
    "origin_module",
    "tool",
    "token_id",
    "mcp_session_id",
    "task_id",
    "approval_id",
    "question_id",
    "notification_id",
    "artifact_id",
    "send_id",
    "studio_monitor_id",
    "latency_ms",
    "outcome",
    "error_code",
    "exception",
)

#: Caller-supplied keys the pipeline owns: a field may never overwrite them.
_RESERVED_FIELD_KEYS: Final[frozenset[str]] = frozenset(
    {"component", "event", "level", "logger", "msg", "ts"}
)

#: Fields whose values are code-supplied tokens and are therefore not redacted. The
#: message carrier (``event``) and ``msg`` are deliberately **not** exempt: a foreign
#: stdlib record puts its rendered message in ``event`` before the final processor
#: renames it, and that text can contain a URL with a credential.
_REDACTION_EXEMPT_KEYS: Final[frozenset[str]] = frozenset({"component", "level", "logger", "ts"})

#: structlog/ProcessorFormatter internals that must be dropped before rendering.
_INTERNAL_KEYS: Final[frozenset[str]] = frozenset(
    {"_event_name", "_from_structlog", "_logger", "_name", "_record", "positional_args"}
)

#: Standard ``LogRecord`` attributes: a "foreign" record's ``extra=`` keys are the
#: ones outside this set (structlog's ProcessorFormatter does not copy them itself).
_LOG_RECORD_ATTRS: Final[frozenset[str]] = frozenset(
    vars(logging.LogRecord(name="", level=0, pathname="", lineno=0, msg="", args=(), exc_info=None))
).union({"asctime", "message"})

_LEVEL_VALUES: Final[Mapping[str, int]] = {
    "CRITICAL": logging.CRITICAL,
    "DEBUG": logging.DEBUG,
    "ERROR": logging.ERROR,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
}

_STRUCTLOG_METHODS: Final[Mapping[int, str]] = {
    logging.DEBUG: "debug",
    logging.INFO: "info",
    logging.WARNING: "warning",
    logging.ERROR: "error",
    logging.CRITICAL: "critical",
}


# --------------------------------------------------------------------------- #
# Process-wide runtime holder
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class _Runtime:
    """The immutable redaction/body policy in force, replaced as a whole (never mutated)."""

    redactor: Redactor
    bodies_enabled: bool = False
    level: int = logging.INFO


_DEFAULT_RUNTIME: Final[_Runtime] = _Runtime(redactor=default_redactor())
_STATE_LOCK: Final[threading.Lock] = threading.Lock()
_RUNTIME: _Runtime = _DEFAULT_RUNTIME


def _runtime() -> _Runtime:
    """Return the current immutable runtime policy.

    Returns: the snapshot in force (the default pattern-only policy before
    :func:`configure_logging`). Failure modes: none.
    """
    return _RUNTIME


def _set_runtime(runtime: _Runtime) -> None:
    """Swap the runtime policy atomically.

    Args:
        runtime: the new immutable policy.

    Returns: ``None``. Failure modes: none.
    """
    global _RUNTIME
    with _STATE_LOCK:
        _RUNTIME = runtime


# --------------------------------------------------------------------------- #
# Processors (all pure, bounded, never raising)
# --------------------------------------------------------------------------- #


def _merge_foreign_extras(
    logger: WrappedLogger, method_name: str, event_dict: EventDict
) -> EventDict:
    """Copy a plain-stdlib record's ``extra=`` fields into the event dict.

    ``ProcessorFormatter`` builds a four-key dict for "foreign" (non-structlog)
    records and drops ``extra``. ``config`` and ``events`` call
    ``logging.getLogger(__name__).warning("…", extra={...})``, so without this step
    their structured fields would silently disappear.

    Args:
        logger: unused wrapped logger.
        method_name: unused method name.
        event_dict: the record dict; ``_record`` is present for foreign records.

    Returns:
        The same dict, with non-standard record attributes merged in (existing
        keys win). Failure modes: none.
    """
    record = event_dict.get("_record")
    if not isinstance(record, logging.LogRecord):
        return event_dict
    for key, value in vars(record).items():
        if key in _LOG_RECORD_ATTRS:
            continue
        event_dict.setdefault(key, value)
    return event_dict


def _add_level(logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
    """Normalise the level to the upper-case token of §4.8.3.

    Args:
        logger: unused wrapped logger.
        method_name: structlog method or lower-cased level name.
        event_dict: the record dict (may already carry ``level``).

    Returns:
        The same dict with ``level`` as ``DEBUG``…``CRITICAL``. Failure modes: none.
    """
    level = event_dict.get("level")
    if not isinstance(level, str) or not level:
        record = event_dict.get("_record")
        level = getattr(record, "levelname", None) or method_name or "INFO"
    event_dict["level"] = str(level).upper()
    return event_dict


def _add_component(logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
    """Ensure ``component`` is present, deriving it from the logger name.

    Args:
        logger: unused wrapped logger.
        method_name: unused method name.
        event_dict: the record dict.

    Returns:
        The same dict with ``component`` set to the module segment
        (``unsloth_remote.events.bus`` → ``events``). Failure modes: none.
    """
    component = event_dict.get("component")
    if isinstance(component, str) and component:
        return event_dict
    record = event_dict.get("_record")
    name = getattr(record, "name", None)
    if not isinstance(name, str) or not name:
        name = getattr(logger, "name", None)
    if not isinstance(name, str) or not name:
        name = "app"
    if name.startswith(f"{ROOT_LOGGER_NAME}."):
        name = name[len(ROOT_LOGGER_NAME) + 1 :]
    event_dict["component"] = name.split(".")[0] or "app"
    return event_dict


def _add_timestamp(now: Callable[[], datetime]) -> Processor:
    """Build the processor that writes ``ts`` as UTC ISO-8601 with ``Z``.

    Args:
        now: injected clock; the default is ``datetime.now(timezone.utc)``.

    Returns:
        A processor writing ``ts`` with millisecond precision, e.g.
        ``2026-12-12T09:30:00.123Z`` (``SECURITY.md`` §9.1). A naive clock value is
        treated as UTC rather than raising on the log path. Failure modes: none.
    """

    def _apply(logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
        moment = now()
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        event_dict["ts"] = (
            moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        )
        return event_dict

    return _apply


def _apply_body_policy(bodies_enabled: bool) -> Processor:
    """Build the processor that enforces the §4.8.3 body rule.

    Args:
        bodies_enabled: whether ``gateway.log_message_bodies`` is on.

    Returns:
        A processor that removes every :data:`BODY_FIELDS` entry unless the level is
        ``DEBUG`` and bodies are enabled, in which case a string body is capped at
        :data:`BODY_CAP_CHARS` before redaction runs. A dropped body is reported as
        ``bodies_stripped: true`` so the size question is still answerable without
        the text. Failure modes: none.
    """

    def _apply(logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
        level = str(event_dict.get("level", "")).upper()
        keep = bodies_enabled and level == "DEBUG"
        stripped = False
        for key in list(event_dict):
            if key not in BODY_FIELDS:
                continue
            value = event_dict.pop(key)
            if not keep:
                stripped = True
                continue
            if isinstance(value, str) and len(value) > BODY_CAP_CHARS:
                event_dict[key] = value[:BODY_CAP_CHARS] + "..."
            else:
                event_dict[key] = value
        if stripped:
            event_dict["bodies_stripped"] = True
        return event_dict

    return _apply


def _redact_fields(redactor: Redactor) -> Processor:
    """Build the processor that redacts every non-pipeline field.

    Args:
        redactor: the configured redactor.

    Returns:
        A processor applying :meth:`Redactor.value` to every value except ``ts``,
        ``level``, ``logger`` and ``component`` (code-supplied tokens) and the
        structlog internals. Failure modes: none.
    """

    def _apply(logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
        for key in list(event_dict):
            if key in _REDACTION_EXEMPT_KEYS or key in {"_record", "_from_structlog"}:
                continue
            event_dict[key] = redactor.value(event_dict[key])
        return event_dict

    return _apply


def _render_exception(redactor: Redactor) -> Processor:
    """Build the processor that turns ``exc_info`` into a redacted one-liner.

    Args:
        redactor: the configured redactor.

    Returns:
        A processor that pops ``exc_info``/``stack_info`` and writes ``exception``
        (and ``error_code`` when the exception is an ``UnslothRemoteError``). No raw
        ``str(exc)`` or traceback ever reaches a sink. Failure modes: none.
    """

    def _apply(logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
        exc_info = event_dict.pop("exc_info", None)
        event_dict.pop("stack_info", None)
        if not exc_info:
            return event_dict
        exc = _as_exception(exc_info)
        if exc is None:
            return event_dict
        event_dict["exception"] = redactor.exception(exc)
        code = getattr(exc, "code", None)
        if (
            "error_code" not in event_dict
            and isinstance(code, str)
            and code
            and code.islower()
            and code.replace("_", "").isalnum()
        ):
            event_dict["error_code"] = code
        return event_dict

    return _apply


def _as_exception(exc_info: object) -> BaseException | None:
    """Extract an exception instance from an ``exc_info`` value.

    Args:
        exc_info: ``True``, a ``(type, value, tb)`` tuple, or an exception instance.

    Returns:
        The exception, or ``None`` when nothing is being handled. Failure modes: none.
    """
    if isinstance(exc_info, BaseException):
        return exc_info
    if (
        isinstance(exc_info, tuple)
        and len(exc_info) == 3
        and isinstance(exc_info[1], BaseException)
    ):
        return exc_info[1]
    if exc_info is True:
        _type, value, _tb = sys.exc_info()
        return value
    return None


def _drop_none(logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
    """Remove fields whose value is ``None`` (absent, not ``null``, per §4.8.3).

    Args:
        logger: unused wrapped logger.
        method_name: unused method name.
        event_dict: the record dict.

    Returns:
        The same dict without ``None`` values. Failure modes: none.
    """
    for key in [key for key, value in event_dict.items() if value is None]:
        del event_dict[key]
    return event_dict


def _pre_chain(
    *, now: Callable[[], datetime], redactor: Redactor, bodies_enabled: bool
) -> list[Processor]:
    """Assemble the ordered processor chain shared by both logging paths.

    Args:
        now: injected clock used for ``ts``.
        redactor: the configured redactor.
        bodies_enabled: whether message bodies may be logged at DEBUG.

    Returns:
        The chain: context → foreign extras → level → logger → component → timestamp →
        body policy → exception → redaction → ``None`` removal. Body truncation runs
        *before* redaction so a masked value can never be cut in half, and the
        exception is rendered *before* redaction so ``exc_info`` is not flattened into
        a string. Failure modes: none.
    """
    return [
        structlog.contextvars.merge_contextvars,
        _merge_foreign_extras,
        structlog.stdlib.add_log_level,
        _add_level,
        structlog.stdlib.add_logger_name,
        _add_component,
        _add_timestamp(now),
        _apply_body_policy(bodies_enabled),
        _render_exception(redactor),
        _redact_fields(redactor),
        _drop_none,
    ]


def _rename_message_fields(
    logger: WrappedLogger, method_name: str, event_dict: EventDict
) -> EventDict:
    """Map structlog's positional message to ``msg`` and ``_event_name`` to ``event``.

    Args:
        logger: unused wrapped logger.
        method_name: unused method name.
        event_dict: the record dict after ``wrap_for_formatter``.

    Returns:
        The same dict with the §4.8.3 names. An explicit ``msg`` field wins; the
        positional argument is then only a fallback. Failure modes: none.
    """
    message = event_dict.pop("event", None)
    if "msg" not in event_dict and message is not None:
        event_dict["msg"] = message
    event_name = event_dict.pop("_event_name", None)
    if event_name is not None:
        event_dict["event"] = event_name
    return event_dict


def _strip_internal(logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
    """Remove structlog plumbing and any ``_``-prefixed key before rendering.

    Args:
        logger: unused wrapped logger.
        method_name: unused method name.
        event_dict: the record dict.

    Returns:
        The same dict with only public fields. Failure modes: none.
    """
    for key in list(event_dict):
        if key in _INTERNAL_KEYS or key.startswith("_"):
            del event_dict[key]
    return event_dict


def _canonical_order(logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
    """Reorder a record into the §4.8.3 field order, then alphabetical extras.

    Args:
        logger: unused wrapped logger.
        method_name: unused method name.
        event_dict: the record dict.

    Returns:
        A new dict whose key order is :data:`LOG_FIELDS` first. Failure modes: none.
    """
    ordered: EventDict = {key: event_dict[key] for key in LOG_FIELDS if key in event_dict}
    for key in sorted(key for key in event_dict if key not in ordered):
        ordered[key] = event_dict[key]
    return ordered


def _renderer(output_format: str) -> Processor:
    """Return the final renderer for the configured ``logging.format``.

    Args:
        output_format: ``"json"`` (forced in prod, SR-34) or ``"text"`` (dev only).

    Returns:
        ``JSONRenderer`` or a colourless ``ConsoleRenderer``. Redaction has already
        run in both cases. Failure modes: none.
    """
    if output_format == "text":
        return structlog.dev.ConsoleRenderer(colors=False)
    return structlog.processors.JSONRenderer(ensure_ascii=False)


def _build_formatter(
    output_format: str, *, now: Callable[[], datetime], redactor: Redactor, bodies_enabled: bool
) -> ProcessorFormatter:
    """Build one ``ProcessorFormatter`` (one per handler: it keeps per-record state).

    Args:
        output_format: ``"json"`` or ``"text"``.
        now: injected clock.
        redactor: the configured redactor.
        bodies_enabled: whether bodies may appear at DEBUG.

    Returns:
        A formatter that renders both structlog-native and plain-stdlib records
        through the same chain. Failure modes: none.
    """
    return ProcessorFormatter(
        processors=[
            _rename_message_fields,
            _strip_internal,
            _canonical_order,
            _renderer(output_format),
        ],
        foreign_pre_chain=_pre_chain(now=now, redactor=redactor, bodies_enabled=bodies_enabled),
        keep_exc_info=False,
        keep_stack_info=False,
    )


# --------------------------------------------------------------------------- #
# Public logger handle
# --------------------------------------------------------------------------- #


class ComponentLogger:
    """A component-scoped logger that enforces the frozen record policy.

    Call sites pass the stable dotted event name first (``"gateway.approval_decided"``)
    and an optional human sentence as ``msg=``. Fields are redacted here *and* in the
    pipeline, so an unconfigured structlog default cannot leak a secret.

    Inputs: a component name (``mcp``, ``events``, ``main`` …), optionally with bound
    fields. Outputs: methods that never raise on the logging path.

    Failure modes: none. A non-string or empty event name is coerced to
    ``"unnamed"``; a field named ``ts``/``level``/``logger``/``msg``/``component`` is
    dropped instead of overriding the pipeline; a body field is dropped unless
    bodies are enabled at DEBUG.
    """

    __slots__ = ("_bound", "_component", "_logger")

    def __init__(self, component: str, *, bound: Mapping[str, Any] | None = None) -> None:
        """Create the logger handle.

        Args:
            component: module component name; empty or non-string becomes ``"app"``.
            bound: fields bound to every record (already redacted on emit).

        Failure modes: none.
        """
        name = component if isinstance(component, str) and component.strip() else "app"
        self._component = name.strip().split(".")[0][:32] or "app"
        self._logger = structlog.stdlib.get_logger(f"{ROOT_LOGGER_NAME}.{name.strip()}")
        self._bound = dict(bound or {})

    @property
    def component(self) -> str:
        """The component every record of this handle is tagged with."""
        return self._component

    def bind(self, **fields: Any) -> ComponentLogger:
        """Return a new handle with extra fields bound to every record.

        Args:
            **fields: fields to add (redacted at emit time).

        Returns:
            A new :class:`ComponentLogger`; this instance is unchanged.
            Failure modes: none.
        """
        merged = {**self._bound, **fields}
        return ComponentLogger(self._component, bound=merged)

    def debug(self, event: str, *, msg: str | None = None, **fields: Any) -> None:
        """Emit a DEBUG record. Args: event name, optional ``msg``, fields. Never raises."""
        self._emit(logging.DEBUG, event, msg, fields)

    def info(self, event: str, *, msg: str | None = None, **fields: Any) -> None:
        """Emit an INFO record. Args: event name, optional ``msg``, fields. Never raises."""
        self._emit(logging.INFO, event, msg, fields)

    def warning(self, event: str, *, msg: str | None = None, **fields: Any) -> None:
        """Emit a WARNING record. Args: event name, optional ``msg``, fields. Never raises."""
        self._emit(logging.WARNING, event, msg, fields)

    def error(
        self,
        event: str,
        *,
        msg: str | None = None,
        exc: BaseException | None = None,
        **fields: Any,
    ) -> None:
        """Emit an ERROR record with a redacted exception, if any.

        Args:
            event: stable dotted event name.
            msg: optional human sentence.
            exc: optional exception; rendered as ``exception`` (never a raw string).
            **fields: structured fields.

        Failure modes: none.
        """
        self._emit(logging.ERROR, event, msg, fields, exc=exc)

    def exception(
        self,
        event: str,
        *,
        msg: str | None = None,
        exc: BaseException | None = None,
        **fields: Any,
    ) -> None:
        """Emit an ERROR record for a handled exception.

        Args:
            event: stable dotted event name.
            msg: optional human sentence.
            exc: the exception; defaults to the one currently being handled.
            **fields: structured fields.

        Failure modes: none.
        """
        target = exc
        if target is None:
            _type, value, _tb = sys.exc_info()
            target = value
        self._emit(logging.ERROR, event, msg, fields, exc=target)

    def _emit(
        self,
        level: int,
        event: str,
        msg: str | None,
        fields: Mapping[str, Any],
        *,
        exc: BaseException | None = None,
    ) -> None:
        """Build the redacted payload and hand it to structlog (never raises)."""
        runtime = _runtime()
        redactor = runtime.redactor
        event_name = redactor.text(_event_text(event), max_chars=200)
        message = event_name if msg is None else redactor.text(msg, max_chars=MSG_CAP_CHARS)
        payload: dict[str, Any] = {"component": self._component, "_event_name": event_name}
        for key, value in {**self._bound, **fields}.items():
            if not isinstance(key, str) or key in _RESERVED_FIELD_KEYS:
                continue
            payload[key] = redactor.value(value)
        payload = _strip_bodies(level, runtime.bodies_enabled, payload)
        if exc is not None:
            payload["exc_info"] = exc
        method = _STRUCTLOG_METHODS.get(level, "info")
        try:
            getattr(self._logger, method)(message, **payload)
        except Exception:  # noqa: BLE001 - logging must never break the caller
            return


def _event_text(event: object) -> str:
    """Coerce an event name to a short non-empty string.

    Args:
        event: the caller's event name.

    Returns:
        The name, or ``"unnamed"``. Failure modes: none.
    """
    if isinstance(event, str) and event.strip():
        return event.strip()[:200]
    return "unnamed"


def _strip_bodies(level: int, bodies_enabled: bool, payload: dict[str, Any]) -> dict[str, Any]:
    """Apply :data:`BODY_FIELDS` policy to a payload before it reaches structlog.

    Args:
        level: the record level.
        bodies_enabled: whether bodies may appear at DEBUG.
        payload: the redacted field dict.

    Returns:
        The same dict with body fields removed (or capped at DEBUG). The pipeline
        applies the same rule again; doing it here keeps an unconfigured structlog
        default from printing a body. Failure modes: none.
    """
    keep = bodies_enabled and level == logging.DEBUG
    stripped = False
    for key in list(payload):
        if key not in BODY_FIELDS:
            continue
        value = payload.pop(key)
        if not keep:
            stripped = True
            continue
        if isinstance(value, str) and len(value) > BODY_CAP_CHARS:
            payload[key] = value[:BODY_CAP_CHARS] + "..."
        else:
            payload[key] = value
    if stripped:
        payload["bodies_stripped"] = True
    return payload


def get_logger(component: str) -> ComponentLogger:
    """Return the logger handle for one component.

    Args:
        component: module component (``"mcp"``, ``"telegram"``, ``"main"`` …).

    Returns:
        A :class:`ComponentLogger`; cheap to create, so modules may keep one at
        module scope. Failure modes: none.
    """
    return ComponentLogger(component)


# --------------------------------------------------------------------------- #
# Correlation context
# --------------------------------------------------------------------------- #


def bind_context(**fields: Any) -> None:
    """Bind correlation fields to the current task/thread context.

    Args:
        **fields: any of :data:`CONTEXT_FIELDS` (``corr_id``, ``causation_id``,
            ``origin_module``, ``tool``, ``token_id``, ``approval_id`` …). Unknown
            keys are ignored so a log line cannot become a body carrier.

    Returns: ``None``. Failure modes: none.
    """
    accepted = {key: value for key, value in fields.items() if key in CONTEXT_FIELDS}
    if accepted:
        structlog.contextvars.bind_contextvars(**accepted)


def clear_context() -> None:
    """Drop every bound correlation field for the current context.

    Returns: ``None``. Failure modes: none.
    """
    structlog.contextvars.clear_contextvars()


@contextmanager
def context(**fields: Any) -> Any:
    """Scope correlation fields to one block, restoring the previous state on exit.

    Args:
        **fields: see :func:`bind_context`.

    Yields:
        ``None``.

    Failure modes: none; an exception inside the block still restores the previous
    context.
    """
    accepted = {key: value for key, value in fields.items() if key in CONTEXT_FIELDS}
    if not accepted:
        yield None
        return
    with structlog.contextvars.bound_contextvars(**accepted):
        yield None


# --------------------------------------------------------------------------- #
# Third-party logger guards (P8-2a)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class _GuardOriginal:
    """The pre-guard state of one third-party logger, restored on close."""

    level: int
    propagate: bool
    handlers: tuple[logging.Handler, ...]


@dataclass(frozen=True, slots=True)
class _GuardInstallation:
    """The handlers one :func:`configure_logging` attached to a guarded logger."""

    name: str
    handlers: tuple[logging.Handler, ...]


_GUARD_LOCK: Final[threading.Lock] = threading.Lock()
_GUARD_ORIGINALS: dict[str, _GuardOriginal] = {}


def _install_guards(handlers: Sequence[logging.Handler]) -> tuple[_GuardInstallation, ...]:
    """Isolate credential-bearing third-party loggers from the root logger.

    Args:
        handlers: the already-configured, redacting handlers of our own pipeline;
            they are shared with each guarded logger so a WARNING+ record is rendered
            by the same redacting formatter.

    Returns:
        One :class:`_GuardInstallation` per guarded logger. A ``NullHandler`` is
        always attached so no record can fall through to ``logging.lastResort``.

    Failure modes: none. The first installation remembers the logger's original
    handlers/level/propagate so :func:`_restore_guards` can put them back; repeated
    calls replace the previous guard without losing that original.
    """
    installs: list[_GuardInstallation] = []
    with _GUARD_LOCK:
        for name in GUARDED_LOGGER_NAMES:
            logger = logging.getLogger(name)
            if name not in _GUARD_ORIGINALS:
                _GUARD_ORIGINALS[name] = _GuardOriginal(
                    level=logger.level,
                    propagate=logger.propagate,
                    handlers=tuple(logger.handlers),
                )
            for existing in list(logger.handlers):
                logger.removeHandler(existing)
            original = _GUARD_ORIGINALS[name]
            logger.setLevel(max(original.level, THIRD_PARTY_LOG_FLOOR))
            logger.propagate = False
            null_handler = logging.NullHandler()
            null_handler._ur_guard = True  # type: ignore[attr-defined]
            attached: list[logging.Handler] = [null_handler]
            logger.addHandler(null_handler)
            for handler in handlers:
                if handler not in attached:
                    logger.addHandler(handler)
                    attached.append(handler)
            installs.append(_GuardInstallation(name=name, handlers=tuple(attached)))
    return tuple(installs)


def _restore_guards(installs: Sequence[_GuardInstallation]) -> None:
    """Detach the guard handlers and restore the original logger state.

    Args:
        installs: the installations returned by :func:`_install_guards`.

    Returns:
        ``None``.

    Failure modes: none; a missing original (a second setup already restored the
    logger) leaves the logger detached from this setup's guard handlers only.
    """
    with _GUARD_LOCK:
        for installation in installs:
            logger = logging.getLogger(installation.name)
            for handler in installation.handlers:
                logger.removeHandler(handler)
                if getattr(handler, "_ur_guard", False):
                    try:
                        handler.close()
                    except Exception:  # noqa: BLE001 - closing a guard cannot fail shutdown
                        pass
            original = _GUARD_ORIGINALS.pop(installation.name, None)
            if original is None:
                continue
            logger.setLevel(original.level)
            logger.propagate = original.propagate
            for handler in original.handlers:
                if handler not in logger.handlers:
                    logger.addHandler(handler)


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


class LoggingSetup:
    """The handlers and levels :func:`configure_logging` installed.

    The composition root keeps one instance for the process lifetime and calls
    :meth:`close` on shutdown; the hot-reload path calls :meth:`set_level` for
    ``logging.level``/``logging.console`` (§4.5.5).

    Inputs: built by :func:`configure_logging` only.
    Outputs: :meth:`set_level`, :meth:`close`, plus read-only inspection attributes.
    Failure modes: none; closing twice is a no-op.
    """

    __slots__ = ("_closed", "_file_path", "_guards", "_handlers", "_logger")

    def __init__(
        self,
        logger: logging.Logger,
        handlers: Iterable[logging.Handler],
        *,
        file_path: Path | None,
        guards: Sequence[_GuardInstallation] = (),
    ) -> None:
        """Wrap the installed handlers (called by :func:`configure_logging`)."""
        self._logger = logger
        self._handlers = list(handlers)
        self._file_path = file_path
        self._guards = tuple(guards)
        self._closed = False

    @property
    def level(self) -> int:
        """The configured numeric level."""
        return self._logger.level

    @property
    def console_enabled(self) -> bool:
        """Whether a console handler is attached."""
        return any(getattr(handler, "_ur_console", False) for handler in self._handlers)

    @property
    def file_path(self) -> Path | None:
        """The log file in use, or ``None`` when file output is unavailable."""
        return self._file_path

    @property
    def handlers(self) -> tuple[logging.Handler, ...]:
        """The attached handlers (console first, then file)."""
        return tuple(self._handlers)

    def set_level(self, level: str | int) -> None:
        """Change the level of the parent logger and of every attached handler.

        Args:
            level: a name (``DEBUG``…``CRITICAL``) or a numeric level.

        Returns: ``None``.

        Failure modes: :class:`ValueError` for an unknown name; a closed setup is a
        no-op.
        """
        numeric = _level_value(level)
        if self._closed:
            return
        self._logger.setLevel(numeric)
        for handler in self._handlers:
            handler.setLevel(numeric)

    def close(self) -> None:
        """Detach and close every handler, restore third-party guards, reset structlog.

        Returns: ``None``. Failure modes: none; a second call does nothing.
        """
        if self._closed:
            return
        self._closed = True
        _restore_guards(self._guards)
        self._guards = ()
        for handler in self._handlers:
            self._logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:  # noqa: BLE001 - a closing handler cannot fail shutdown
                pass
        self._handlers.clear()
        self._logger.setLevel(logging.NOTSET)
        self._logger.propagate = True
        structlog.reset_defaults()
        _set_runtime(_DEFAULT_RUNTIME)


def _level_value(level: str | int) -> int:
    """Translate a level name or number into a numeric level.

    Args:
        level: ``"DEBUG"``…``"CRITICAL"`` (case-insensitive) or a number.

    Returns:
        The numeric level.

    Raises:
        ValueError: the name is unknown or the number is not a known level.
    """
    if isinstance(level, int) and not isinstance(level, bool):
        return level
    name = str(level).strip().upper()
    numeric = _LEVEL_VALUES.get(name)
    if numeric is None:
        raise ValueError(f"unknown log level: {name!r}")
    return numeric


def _configured_secrets(settings: Settings) -> tuple[str, ...]:
    """Collect the four configured secret values for exact-match masking.

    Args:
        settings: the validated settings snapshot.

    Returns:
        The non-empty plain values of ``telegram.bot_token``, ``studio.api_key``,
        ``gateway.token`` and ``gateway.token_previous``. They are handed straight to
        :class:`Redactor` and never logged, formatted or returned to a caller.
    """
    values: list[str] = []
    for candidate in (
        settings.telegram.bot_token,
        settings.studio.api_key,
        settings.gateway.token,
        settings.gateway.token_previous,
    ):
        if candidate is None:
            continue
        try:
            raw = candidate.get_secret_value()
        except Exception:  # noqa: BLE001 - a masking source must never fail startup logging
            continue
        if raw:
            values.append(raw)
    return tuple(values)


def _default_file_handler(path: Path) -> logging.Handler:
    """Create the file handler seam (rotation is a P8 concern).

    Args:
        path: the configured ``logging.file`` inside ``app.log_dir``.

    Returns:
        A ``FileHandler`` writing UTF-8 JSON lines. The parent directory is created
        when missing.

    Failure modes: :class:`OSError` when the directory or file cannot be created;
    :func:`configure_logging` degrades to console-only instead of failing startup.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    return logging.FileHandler(path, mode="a", encoding="utf-8", delay=False)


def configure_logging(
    settings: Settings,
    *,
    redactor: Redactor | None = None,
    console_stream: TextIO | None = None,
    file_handler_factory: Callable[[Path], logging.Handler] | None = None,
    file_output: bool = True,
    now: Callable[[], datetime] | None = None,
) -> LoggingSetup:
    """Install the JSON logging pipeline and return its handle.

    Inputs:
        settings: the validated snapshot; ``logging.level``, ``logging.format``,
            ``logging.console``, ``logging.file`` and ``gateway.log_message_bodies``
            are honoured.
        redactor: override for the redactor (tests, or a caller that already built
            one). By default a redactor is built from the four configured secrets and
            ``security.redaction_extra_patterns``.
        console_stream: stream for the console handler (``sys.stderr`` by default).
        file_handler_factory: seam for P8 rotation; receives the log path and must
            return an unformatted handler.
        file_output: set ``False`` to skip the file sink entirely (tests, ``--list``
            style commands).
        now: injected clock used for ``ts``.

    Outputs:
        A :class:`LoggingSetup` with the attached handlers.

    Failure modes:
        * A settings-independent failure (bad level, unusable extra pattern) raises
          :class:`ValueError` — a startup programming error.
        * An :class:`OSError` while opening the log file degrades to console-only and
          records one WARNING; it never aborts startup, because losing the file sink
          must not stop the bot.

    Calling it again replaces the previous handlers, which is what the hot-reload
    path (§4.5.5) needs.
    """
    clock = now or (lambda: datetime.now(UTC))
    effective_redactor = redactor or Redactor(
        secrets=_configured_secrets(settings),
        extra_patterns=settings.security.redaction_extra_patterns,
    )
    level = _level_value(settings.logging.level)
    bodies_enabled = bool(settings.gateway.log_message_bodies)
    _set_runtime(_Runtime(redactor=effective_redactor, bodies_enabled=bodies_enabled, level=level))

    chain = _pre_chain(now=clock, redactor=effective_redactor, bodies_enabled=bodies_enabled)
    structlog.configure(
        processors=[*chain, ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        context_class=dict,
        cache_logger_on_first_use=False,
    )

    parent = logging.getLogger(ROOT_LOGGER_NAME)
    for existing in list(parent.handlers):
        parent.removeHandler(existing)
        try:
            existing.close()
        except Exception:  # noqa: BLE001 - a previous handler must not block startup
            pass
    parent.setLevel(level)
    parent.propagate = False

    handlers: list[logging.Handler] = []
    if settings.logging.console:
        console = logging.StreamHandler(console_stream or sys.stderr)
        console.setLevel(level)
        console.setFormatter(
            _build_formatter(
                settings.logging.format,
                now=clock,
                redactor=effective_redactor,
                bodies_enabled=bodies_enabled,
            )
        )
        console._ur_console = True  # type: ignore[attr-defined]
        parent.addHandler(console)
        handlers.append(console)

    file_path: Path | None = None
    if file_output:
        factory = file_handler_factory or _default_file_handler
        try:
            file_handler = factory(settings.logging.file)
        except OSError as exc:
            file_handler = None
            reason = exc.strerror or type(exc).__name__
            logging.getLogger(f"{ROOT_LOGGER_NAME}.monitoring").warning(
                "log file unavailable; console only (%s)", reason
            )
        if file_handler is not None:
            file_handler.setLevel(level)
            file_handler.setFormatter(
                _build_formatter(
                    settings.logging.format,
                    now=clock,
                    redactor=effective_redactor,
                    bodies_enabled=bodies_enabled,
                )
            )
            parent.addHandler(file_handler)
            handlers.append(file_handler)
            file_path = settings.logging.file

    guards = _install_guards(handlers)
    return LoggingSetup(parent, handlers, file_path=file_path, guards=guards)
