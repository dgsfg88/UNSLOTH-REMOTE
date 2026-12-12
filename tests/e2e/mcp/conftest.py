"""Local wiring for the P4-10 gateway acceptance suite.

``gateway_support`` is imported by name, so this directory has to be on ``sys.path``
exactly like ``tests/integration/mcp`` does for its own support module. Nothing here
touches the network beyond the loopback listener a test starts itself.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SUITE_DIR = Path(__file__).resolve().parent

if str(_SUITE_DIR) not in sys.path:
    sys.path.insert(0, str(_SUITE_DIR))
