"""Make fixture builders and unit support importable from integration tests."""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
for _directory in (_ROOT / "fixtures" / "media", _ROOT / "unit" / "media"):
    if str(_directory) not in sys.path:
        sys.path.insert(0, str(_directory))
