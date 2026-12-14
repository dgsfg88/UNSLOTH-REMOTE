"""Make the programmatic media fixture builders importable from unit tests."""

from __future__ import annotations

import sys
from pathlib import Path

_FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "media"

if str(_FIXTURE_DIR) not in sys.path:
    sys.path.insert(0, str(_FIXTURE_DIR))
