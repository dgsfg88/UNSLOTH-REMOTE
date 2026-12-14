"""Process entry point for the core platform (task P2-5, extended by P3-1b).

This module is deliberately tiny: it loads settings, builds one
:class:`~unsloth_remote.lifecycle.Runtime`, waits for a shutdown signal and stops it.
It contains **no** feature wiring of its own — the Telegram transport, the Studio
chat/monitoring ports, the upstream MCP gateway with its services and the media
store/artifact egress plus its cleanup sweeper are built and stopped by the
:class:`Runtime` (P3-1b, P3-4b, P5-8c, P7-4a), so this file never grows into a second
implementation of them. ``lifecycle`` is the one module allowed to construct the
Studio client and the media/uploader services; this entry point only starts and stops
the runtime, so it does not import ``unsloth_remote.studio`` or ``unsloth_remote.media``
itself.

There is no console script and no package entry point yet (that is P8). Run it as::

    python -m unsloth_remote.main

Exit codes
----------

========== ============================================================
``0``      started, handled a shutdown signal, stopped cleanly
``1``      startup failed (the runtime rolled back; the log names the step)
``2``      configuration was invalid before logging existed
========== ============================================================

Returning an exit code instead of raising keeps the behaviour testable and gives the
installer/service wrapper one stable contract. Nothing here prints a secret: a
configuration failure prints :attr:`UnslothRemoteError.user_message`, a fixed sentence
from ``docs/INTERFACES.md`` §4.4.2.

The frozen ``app.started`` **event** (``events/types.py``) is deliberately not
published here. Its payload asserts the gateway tool count and Studio reachability,
neither of which exists yet; publishing it from a platform with no listener would be a
false claim (AGENTS.md rule 8). The phase that binds the gateway emits it, exactly as
``ARCHITECTURE.md`` §1.4 step 10 requires.
"""

from __future__ import annotations

import asyncio
import signal
import sys
from types import FrameType
from typing import Any, Final

from unsloth_remote.config import Settings
from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.lifecycle import Runtime
from unsloth_remote.monitoring.logging import ComponentLogger, get_logger

__all__ = [
    "EXIT_CONFIG_INVALID",
    "EXIT_OK",
    "EXIT_STARTUP_FAILED",
    "main",
]

#: Everything started and stopped as intended.
EXIT_OK: Final[int] = 0

#: A startup step failed; the runtime rolled back and logged the step.
EXIT_STARTUP_FAILED: Final[int] = 1

#: The configuration could not be loaded, so no logging pipeline exists yet.
EXIT_CONFIG_INVALID: Final[int] = 2

_LOG: Final[ComponentLogger] = get_logger("main")


async def _wait_for_shutdown() -> None:
    """Block until ``SIGINT`` or ``SIGTERM`` asks the process to stop.

    Inputs: none.
    Outputs: ``None`` when one of the two signals arrives.

    Failure modes: none surfaced. On a platform where the event loop cannot install a
    handler (Windows before ``ProactorEventLoop`` fallbacks, some service hosts) it
    falls back to :func:`signal.signal`; if neither works the coroutine simply waits,
    and shutdown then comes from the task being cancelled or the process being
    terminated. Previous handlers are always restored.
    """
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    previous_loop: dict[signal.Signals, Any] = {}
    previous_signal: dict[signal.Signals, Any] = {}
    installed: list[signal.Signals] = []

    def _from_signal(_signum: int, _frame: FrameType | None) -> None:
        loop.call_soon_threadsafe(stop.set)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            previous_loop[sig] = signal.getsignal(sig)
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
            continue
        except (NotImplementedError, RuntimeError, ValueError):
            pass
        try:
            previous_signal[sig] = signal.signal(sig, _from_signal)
            installed.append(sig)
        except (ValueError, OSError):
            previous_loop.pop(sig, None)

    try:
        await stop.wait()
    finally:
        for sig in installed:
            if sig in previous_loop:
                try:
                    loop.remove_signal_handler(sig)
                except (NotImplementedError, RuntimeError, ValueError):
                    pass
            if sig in previous_signal:
                try:
                    signal.signal(sig, previous_signal[sig])
                except (ValueError, OSError, TypeError):
                    pass


async def main(settings: Settings | None = None) -> int:
    """Run the core platform until a shutdown signal, then stop it.

    Args:
        settings: an already validated snapshot (tests and embedding). ``None`` loads
            it once through :func:`~unsloth_remote.config.load_settings`.

    Returns:
        The process exit code: :data:`EXIT_OK`, :data:`EXIT_STARTUP_FAILED` or
        :data:`EXIT_CONFIG_INVALID`.

    Failure modes:
        Never raises for an expected failure: a configuration error, a failed startup
        step and a failed shutdown are mapped to an exit code (the runtime logs the
        detail itself whenever the logging pipeline exists). Propagates
        :class:`asyncio.CancelledError` after stopping the runtime, because a cancelled
        entry point is not a normal exit.
    """
    try:
        runtime = Runtime(settings)
    except UnslothRemoteError as exc:
        # Logging is not configured yet (step 2 never ran), so the owner-facing
        # sentence goes to stderr. It is a fixed template, never a value.
        print(f"unsloth-remote: {exc.user_message}", file=sys.stderr)
        return EXIT_CONFIG_INVALID

    try:
        await runtime.start()
    except asyncio.CancelledError:
        await runtime.stop()
        raise
    except BaseException as exc:  # noqa: BLE001 - the entry point maps every failure
        code = getattr(exc, "code", "internal")
        print(f"unsloth-remote: startup failed ({code}).", file=sys.stderr)
        await runtime.stop()
        return EXIT_STARTUP_FAILED

    _LOG.info(
        "app.running",
        phase=runtime.phase.value,
        schema_version=None if runtime.db is None else runtime.db.schema_version,
        journal_enabled=None if runtime.journal is None else runtime.journal.enabled,
        steps=len(runtime.steps),
        telegram=runtime.telegram_state,
        gateway=getattr(runtime, "gateway_state", "unknown"),
    )
    try:
        await _wait_for_shutdown()
    finally:
        await runtime.stop()
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover - exercised by the installer only
    raise SystemExit(asyncio.run(main()))
