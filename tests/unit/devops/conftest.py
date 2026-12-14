"""Shared fixtures for the devops script tests (task P7-4b).

The registration helper lives in ``scripts/`` (not an installed package), so it is
loaded by path once per session. No fixture touches the network, a real Studio or
a real secret.
"""

from __future__ import annotations

import importlib.util
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
REGISTER_SCRIPT = REPO_ROOT / "scripts" / "register_studio_gateway.py"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("register_studio_gateway", REGISTER_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def register_script() -> Iterator[ModuleType]:
    """The loaded ``scripts/register_studio_gateway.py`` module."""
    yield _load_script()
