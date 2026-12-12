"""The monitoring package's frozen surface: exports, import matrix and dataclass shape.

§4.8.9 asks every module for one test that it imports nothing outside the §4.1.2
matrix; a single "no cycle" check would miss the expensive kind of drift (a
foundation module quietly importing a feature).
"""

from __future__ import annotations

import ast
import dataclasses
import inspect
from pathlib import Path

import pytest

import unsloth_remote.monitoring as monitoring_package
from unsloth_remote.monitoring import health, logging, redaction
from unsloth_remote.monitoring.health import (
    CheckOutcome,
    ComponentHealth,
    ComponentStatus,
    HealthSnapshot,
)
from unsloth_remote.monitoring.logging import BODY_FIELDS, CONTEXT_FIELDS, LOG_FIELDS

pytestmark = pytest.mark.unit

PACKAGE_ROOT = Path(inspect.getfile(monitoring_package)).parent

#: §4.1.2: ``monitoring`` may import ``config``, ``errors`` and ``ports`` only.
ALLOWED_PACKAGE_IMPORTS = {"config", "errors", "ports"}


def _package_imports(module_path: Path) -> set[str]:
    """Return the ``unsloth_remote.<name>`` modules one file imports (absolute form)."""
    tree = ast.parse(module_path.read_text(encoding="utf-8"), filename=str(module_path))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[0] == "unsloth_remote" and len(parts) > 1:
                    imported.add(parts[1])
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                # Relative import inside the package: a sibling module, never a feature.
                continue
            assert node.module is not None
            parts = node.module.split(".")
            if parts[0] == "unsloth_remote" and len(parts) > 1:
                imported.add(parts[1])
    return imported


@pytest.mark.parametrize(
    "module_path",
    sorted(path for path in PACKAGE_ROOT.glob("*.py")),
    ids=lambda path: Path(path).name,
)
def test_the_package_imports_only_the_allowed_modules(module_path: Path) -> None:
    """No monitoring module imports ``telegram``, ``mcp``, ``studio``, ``media`` or friends."""
    imported = _package_imports(Path(module_path))
    assert imported <= ALLOWED_PACKAGE_IMPORTS, imported - ALLOWED_PACKAGE_IMPORTS


def test_every_exported_name_exists() -> None:
    """``__all__`` is the public surface and every entry resolves."""
    for name in monitoring_package.__all__:
        assert hasattr(monitoring_package, name), name


def test_the_expected_names_are_exported() -> None:
    """The P2-4 contract names are reachable from the package root."""
    expected = {
        "ComponentLogger",
        "HealthRegistry",
        "HealthSnapshot",
        "LoggingSetup",
        "Redactor",
        "configure_logging",
        "get_logger",
        "redact_text",
        "bind_context",
    }
    assert expected <= set(monitoring_package.__all__)


@pytest.mark.parametrize(
    "carrier", [CheckOutcome, ComponentHealth, HealthSnapshot], ids=lambda cls: cls.__name__
)
def test_health_carriers_are_frozen_slots_dataclasses(carrier: type) -> None:
    """A snapshot and its parts are immutable value objects, safe to share."""
    assert dataclasses.is_dataclass(carrier)
    params = carrier.__dataclass_params__  # type: ignore[attr-defined]
    assert params.frozen is True
    assert carrier.__slots__  # type: ignore[attr-defined]


def test_component_status_is_the_closed_four_value_enum() -> None:
    """§4.7: exactly ``ok``, ``degraded``, ``down``, ``unknown``."""
    assert {member.value for member in ComponentStatus} == {"ok", "degraded", "down", "unknown"}
    with pytest.raises(ValueError):
        ComponentStatus("ready")


def test_no_health_carrier_carries_a_path_url_or_secret_field() -> None:
    """SECURITY §1.3: ``/healthz`` is a forbidden sink, so no carrier names one."""
    forbidden = {"path", "url", "chat_id", "token", "secret", "password", "traceback"}
    for carrier in (CheckOutcome, ComponentHealth, HealthSnapshot):
        field_names = {field.name for field in dataclasses.fields(carrier)}
        assert not (field_names & forbidden), (carrier, field_names & forbidden)


def test_body_and_context_field_sets_are_the_documented_ones() -> None:
    """The body policy and the correlation whitelist are explicit, not inferred."""
    assert {"text", "card_text", "answer", "question", "prompt", "caption"} <= BODY_FIELDS
    assert {"corr_id", "causation_id", "origin_module", "tool", "token_id"} <= CONTEXT_FIELDS
    # A body must never be importable as a correlation field.
    assert not (BODY_FIELDS & CONTEXT_FIELDS)
    # Ids and measurements are pipeline fields, not bodies.
    assert not ({"corr_id", "approval_id", "latency_ms", "error_code"} & BODY_FIELDS)


def test_log_field_order_starts_with_the_required_six() -> None:
    """§4.8.3 opens with ``ts, level, logger, msg`` plus the component tag."""
    assert LOG_FIELDS[:6] == ("ts", "level", "logger", "component", "msg", "event")


def test_logging_module_exposes_no_module_level_handler() -> None:
    """Nothing attaches a handler at import time; only :func:`configure_logging` does."""
    import logging as stdlib_logging

    assert stdlib_logging.getLogger("unsloth_remote").handlers == []


def test_modules_are_documented() -> None:
    """Every module states its contract in its docstring (AGENTS.md rule 10)."""
    for module in (health, logging, redaction):
        assert (module.__doc__ or "").strip()
