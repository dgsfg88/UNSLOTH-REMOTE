"""Monitoring foundation: structured logging, mandatory redaction, health (P2-4).

``monitoring`` is a shared foundation module (§4.1.1/§4.1.2): it may import
``config``, ``errors`` and ``ports``, and no feature module beyond that. Feature
modules import *it*; it never imports a feature.

What is here
------------

* :mod:`.redaction` — :class:`Redactor`: the six §4.8.5 secret shapes, the configured
  secret values, credential-named mapping keys, and a bounded, idempotent
  :meth:`Redactor.value` for nested structures.
* :mod:`.logging` — the JSON record pipeline (§4.8.3): ``configure_logging`` builds
  the structlog + ``ProcessorFormatter`` chain with redaction, the body policy and
  UTC ``ts``; :func:`ComponentLogger` is the call-site API; ``bind_context`` carries
  ``corr_id``/``causation_id``.
* :mod:`.health` — :class:`HealthRegistry`/:class:`HealthSnapshot` with injected
  checks, the four-value component verdict, ``ready``/``live`` and a ``/healthz``
  body. No network, no file I/O.

Deliberately not here yet: ``clock.py`` (``Clock``/``IdGenerator`` implementations,
Q-4.5) and ``correlation.py``. They are declared in ``ports.py`` and belong to the
composition-root work; P2-4's brief covers logging, redaction and health only.
"""

from __future__ import annotations

from .health import (
    DEFAULT_CHECK_TIMEOUT_S,
    INTERNAL_ERROR_CODE,
    CheckOutcome,
    ComponentHealth,
    ComponentStatus,
    HealthCheck,
    HealthRegistry,
    HealthSnapshot,
)
from .logging import (
    BODY_CAP_CHARS,
    BODY_FIELDS,
    CONTEXT_FIELDS,
    LOG_FIELDS,
    MSG_CAP_CHARS,
    ROOT_LOGGER_NAME,
    ComponentLogger,
    LoggingSetup,
    bind_context,
    clear_context,
    configure_logging,
    context,
    get_logger,
)
from .redaction import (
    DEFAULT_MAX_DEPTH,
    DEFAULT_MAX_ITEMS,
    DEFAULT_MAX_TEXT_CHARS,
    MASK,
    MAX_SCAN_CHARS,
    MIN_MASKABLE_SECRET_CHARS,
    Redactor,
    default_redactor,
    redact_exception,
    redact_text,
    redact_value,
)

__all__ = [
    "BODY_CAP_CHARS",
    "BODY_FIELDS",
    "CONTEXT_FIELDS",
    "DEFAULT_CHECK_TIMEOUT_S",
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_MAX_ITEMS",
    "DEFAULT_MAX_TEXT_CHARS",
    "INTERNAL_ERROR_CODE",
    "LOG_FIELDS",
    "MASK",
    "MAX_SCAN_CHARS",
    "MIN_MASKABLE_SECRET_CHARS",
    "MSG_CAP_CHARS",
    "ROOT_LOGGER_NAME",
    "CheckOutcome",
    "ComponentHealth",
    "ComponentLogger",
    "ComponentStatus",
    "HealthCheck",
    "HealthRegistry",
    "HealthSnapshot",
    "LoggingSetup",
    "Redactor",
    "bind_context",
    "clear_context",
    "configure_logging",
    "context",
    "default_redactor",
    "get_logger",
    "redact_exception",
    "redact_text",
    "redact_value",
]
