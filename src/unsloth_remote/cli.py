"""Console entry point for ``unsloth-remote`` (task P8-3b).

This is a thin synchronous wrapper around :func:`unsloth_remote.main.main`. It adds
only three things the console-script contract needs:

* a synchronous callable (``[project.scripts]`` invokes a sync function) that runs
  the async :func:`unsloth_remote.main.main` through :func:`asyncio.run` and exits
  with the code it returns;
* a clean ``KeyboardInterrupt`` exit (``130``) instead of a traceback for the user
  pressing ``Ctrl+C`` before the runtime's own signal handler is installed (or a
  second time during shutdown);
* ``--version``, which prints only the package version.

It never loads settings, reads a secret file, prints configuration or exposes any
other command. The runtime stack is imported lazily so ``--version`` works even when
an optional runtime import is broken, and the package import stays light
(``src/unsloth_remote/__init__.py``).

Exit codes
----------

========== ============================================================
``0``      the runtime started, handled a signal and stopped cleanly
``1``      a startup step failed (see ``unsloth_remote.main``)
``2``      the configuration was invalid before logging existed
``64``     unrecognized command-line argument (``EX_USAGE``)
``130``    interrupted with ``Ctrl+C`` before a clean shutdown
========== ============================================================
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Sequence
from typing import Final

from unsloth_remote import __version__

__all__ = [
    "EXIT_INTERRUPTED",
    "EXIT_OK",
    "EXIT_USAGE",
    "main",
]

#: The runtime exited cleanly (or ``--version`` answered).
EXIT_OK: Final[int] = 0

#: Unrecognized command-line argument (BSD ``sysexits.h`` ``EX_USAGE``). Chosen over
#: ``2`` so it cannot be confused with ``main``'s configuration-invalid code.
EXIT_USAGE: Final[int] = 64

#: Standard POSIX exit status for termination by ``SIGINT`` (128 + 2).
EXIT_INTERRUPTED: Final[int] = 130

_USAGE: Final[str] = "usage: unsloth-remote [--version]"


def _run_runtime() -> int:
    """Run the async runtime entry point and return its exit code.

    The import is intentionally deferred: ``--version`` must not pull in the
    lifecycle, Telegram or MCP stack, and a broken optional import must not stop
    version reporting. ``unsloth_remote.main.main`` is resolved on each call so
    tests can monkeypatch it.
    """
    import unsloth_remote.main as main_module

    return asyncio.run(main_module.main())


def main(argv: Sequence[str] | None = None) -> None:
    """Entry point for the ``unsloth-remote`` console script.

    Args:
        argv: Command-line arguments excluding the program name. ``None`` reads
            :data:`sys.argv`.

    Raises:
        SystemExit: Always, carrying ``main``'s exit code (or a documented code
            from the table above).
    """
    args = list(sys.argv[1:] if argv is None else argv)
    if args:
        if args == ["--version"]:
            print(__version__)
            raise SystemExit(EXIT_OK)
        print(f"unsloth-remote: unrecognized arguments. {_USAGE}", file=sys.stderr)
        raise SystemExit(EXIT_USAGE)

    try:
        code = _run_runtime()
    except KeyboardInterrupt:
        print("unsloth-remote: interrupted.", file=sys.stderr)
        raise SystemExit(EXIT_INTERRUPTED) from None
    raise SystemExit(code)
