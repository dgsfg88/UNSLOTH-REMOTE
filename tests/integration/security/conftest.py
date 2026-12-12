"""Make the shared P7-2 support module importable, and register its fixtures.

The fixtures (frozen clock, deterministic ids, real temporary SQLite, fake card sender)
live in ``tests/unit/security/approval_support.py`` so both suites drive the same fakes;
pytest only puts a test file's own directory on ``sys.path``, so the unit directory is
added here explicitly instead of being copied. The three imported names are fixture
functions: they are re-exported for this directory, which is why the unused-import warning
is silenced deliberately.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SUPPORT_DIR = Path(__file__).resolve().parents[2] / "unit" / "security"

if str(_SUPPORT_DIR) not in sys.path:
    sys.path.insert(0, str(_SUPPORT_DIR))

from approval_support import clock, harness, ids  # noqa: E402,F401 - pytest fixtures
