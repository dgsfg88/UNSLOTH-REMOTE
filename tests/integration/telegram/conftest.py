"""Expose the P7-3 card test fakes to the integration wiring tests.

``tests/unit/telegram/card_support.py`` holds the recording bot, fake services and
structured logger used by both the unit and integration suites; pytest only puts a
test file's own directory on ``sys.path``, so the unit directory is added here
instead of duplicating the fakes (same approach as ``tests/integration/security``).
"""

from __future__ import annotations

import sys
from pathlib import Path

_SUPPORT_DIR = Path(__file__).resolve().parents[2] / "unit" / "telegram"

if str(_SUPPORT_DIR) not in sys.path:
    sys.path.insert(0, str(_SUPPORT_DIR))
