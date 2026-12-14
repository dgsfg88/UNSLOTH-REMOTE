"""Make the shared fakes/fixtures importable from the P7-5 journey suite.

``journey_support`` reuses the P4-10 gateway constants/fakes (``gateway_support``)
and the inert media fixture builders (``fixture_builders``), so both directories
must be on ``sys.path``. Nothing here touches the network beyond the ephemeral
loopback listener a journey test starts itself.
"""

from __future__ import annotations

import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_E2E = _HERE.parent
_TESTS = _E2E.parent

for _directory in (
    _HERE,
    _E2E / "mcp",
    _TESTS / "fixtures" / "media",
):
    if str(_directory) not in sys.path:
        sys.path.insert(0, str(_directory))
