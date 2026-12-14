"""Expose the unit test fakes and media fixture builders to the integration tests.

``tests/unit/telegram/card_support.py`` and ``upload_support.py`` hold the recording
bots and loggers used by both the unit and integration suites; ``tests/unit/media``
holds ``media_support`` and its database/store helpers. pytest only puts a test file's
own directory on ``sys.path``, so the sibling support directories are added here
instead of duplicating the fakes (same approach as ``tests/integration/security``).
"""

from __future__ import annotations

import sys
from pathlib import Path

_TESTS_DIR = Path(__file__).resolve().parents[2]

for _support_dir in (
    _TESTS_DIR / "unit" / "telegram",
    _TESTS_DIR / "unit" / "media",
    _TESTS_DIR / "fixtures" / "media",
):
    if str(_support_dir) not in sys.path:
        sys.path.insert(0, str(_support_dir))
