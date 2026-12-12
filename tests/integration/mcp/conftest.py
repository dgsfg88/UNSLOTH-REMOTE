"""Make the gateway fakes importable from the integration suite.

The fake ports and the ASGI harness live in ``tests/unit/mcp/mcp_support.py``. Both
suites drive the *same* gateway code against the *same* fakes on purpose: an integration
test should only add a transport, not a second set of expectations. pytest puts each test
file's own directory on ``sys.path``, so the unit support module has to be added here
explicitly instead of being copied.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SUPPORT_DIR = Path(__file__).resolve().parents[2] / "unit" / "mcp"

if str(_SUPPORT_DIR) not in sys.path:
    sys.path.insert(0, str(_SUPPORT_DIR))
