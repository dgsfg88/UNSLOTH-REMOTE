"""Health, liveness and readiness primitives (task P2-4, §4.2.9/§4.7/§3.7.6).

Two questions must never be confused (``ARCHITECTURE.md`` §7):

* **liveness** — "is this process able to answer at all?" A ``False`` here means
  shut down or restart; it is not a component verdict.
* **readiness** — "may I accept work right now?" A required component that is
  ``down`` (or ``unknown``, or stale beyond ``monitoring.health_ttl_s``) makes the
  process not-ready and the gateway answers ``503`` on ``/healthz``.

This module provides the primitives only. Component probes are **injected**
callables: Studio, Telegram, SQLite and disk checks belong to their own phases and
are wired by the composition root (P2-5). Nothing here performs network or file
I/O, so a caller can unit-test the whole registry with plain functions.

Shape
-----

* :class:`ComponentStatus` — the closed four-value verdict (``ok``, ``degraded``,
  ``down``, ``unknown``).
* :class:`CheckOutcome` — what an injected check returns: a status plus an optional
  §4.4.2 ``error_code``. It carries **no message text**, so a check cannot leak a
  path or a secret into the snapshot.
* :class:`ComponentHealth` — one component's verdict plus ``observed_at``,
  ``changed_at``, ``required``, ``stale`` and a consecutive-failure count.
* :class:`HealthSnapshot` — an immutable, sorted view with the aggregate status,
  ``ready`` and ``live``, and :meth:`HealthSnapshot.as_dict` for ``/healthz``.
* :class:`HealthRegistry` — the mutable state holder. The composition root creates
  one and injects it; there is no module-level singleton (§4.1.3).

Safety
------

* The snapshot carries names, statuses, error codes, counters and timestamps —
  never a path, a URL, a chat id or a secret (``SECURITY.md`` §1.3 lists
  ``/healthz`` as a forbidden sink).
* A check that raises is isolated: it degrades its own component to ``down`` with
  the exception's §4.4.2 ``code`` (or ``internal``) and the rest of the registry is
  unaffected. A check that times out is treated the same way.
* The registry is safe to use from several tasks and threads at once: a
  ``threading.RLock`` guards the state, concurrent :meth:`HealthRegistry.run` calls
  are allowed (last observation wins), and a returned snapshot never changes.
"""

from __future__ import annotations

import asyncio
import inspect
import re
import threading
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final, Protocol

from unsloth_remote.config import Settings

__all__ = [
    "DEFAULT_CHECK_TIMEOUT_S",
    "INTERNAL_ERROR_CODE",
    "CheckOutcome",
    "ComponentHealth",
    "ComponentStatus",
    "HealthCheck",
    "HealthRegistry",
    "HealthSnapshot",
]

#: §4.4.2 catch-all, used when a check fails without naming a taxonomy code.
INTERNAL_ERROR_CODE: Final[str] = "internal"

#: Default per-check budget for an async check (a sync check cannot be interrupted).
DEFAULT_CHECK_TIMEOUT_S: Final[float] = 30.0

#: ``^[a-z][a-z0-9_]{0,63}$``: a component name is a short slug, safe in JSON and logs.
_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{0,31}$")

#: §4.4.1: ``code`` is ``^[a-z][a-z0-9_]*$``.
_CODE_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class ComponentStatus(StrEnum):
    """The closed component verdict (§4.7).

    * ``ok`` — the component answered and is healthy.
    * ``degraded`` — it answers but something is impaired (a stale cache, a retry
      loop): the product still works, so readiness is unaffected.
    * ``down`` — it cannot serve; a required ``down`` fails readiness.
    * ``unknown`` — no observation yet, or the observation is older than
      ``monitoring.health_ttl_s``.
    """

    ok = "ok"
    degraded = "degraded"
    down = "down"
    unknown = "unknown"


@dataclass(frozen=True, slots=True)
class CheckOutcome:
    """What one injected check reports (§4.7).

    Attributes:
        status: the :class:`ComponentStatus` verdict.
        error_code: a §4.4.2 code when the verdict is not ``ok`` — a code, never a
            message, a path or an upstream body.

    Failure modes: :class:`ValueError` from the constructor when ``status`` is not a
    :class:`ComponentStatus` or ``error_code`` is not a §4.4.1 slug (a programming
    error, raised at registration/return time rather than silently accepted).
    """

    status: ComponentStatus
    error_code: str | None = None

    def __post_init__(self) -> None:
        """Reject a malformed verdict (see the class docstring)."""
        if not isinstance(self.status, ComponentStatus):
            raise ValueError("status must be a ComponentStatus")
        if self.error_code is not None and not _CODE_RE.match(self.error_code):
            raise ValueError("error_code must match ^[a-z][a-z0-9_]*$")

    @classmethod
    def ok(cls) -> CheckOutcome:
        """Return the healthy verdict.

        Returns: ``CheckOutcome(ComponentStatus.ok)``. Failure modes: none.
        """
        return cls(ComponentStatus.ok)

    @classmethod
    def degraded(cls, error_code: str | None = None) -> CheckOutcome:
        """Return an impaired-but-serving verdict.

        Args:
            error_code: optional §4.4.2 code (e.g. ``storage_busy``).

        Returns: the verdict. Failure modes: :class:`ValueError` for a bad code.
        """
        return cls(ComponentStatus.degraded, error_code)

    @classmethod
    def down(cls, error_code: str = INTERNAL_ERROR_CODE) -> CheckOutcome:
        """Return the not-serving verdict.

        Args:
            error_code: §4.4.2 code, ``internal`` by default.

        Returns: the verdict. Failure modes: :class:`ValueError` for a bad code.
        """
        return cls(ComponentStatus.down, error_code)

    @classmethod
    def unknown(cls, error_code: str | None = None) -> CheckOutcome:
        """Return the "cannot tell" verdict.

        Args:
            error_code: optional §4.4.2 code.

        Returns: the verdict. Failure modes: :class:`ValueError` for a bad code.
        """
        return cls(ComponentStatus.unknown, error_code)


class HealthCheck(Protocol):
    """An injected component probe (`§4.2.9`-style port, implemented by a feature module).

    A check is a plain callable — sync or async — that inspects its component and
    returns a :class:`CheckOutcome`. It must not raise for an expected failure
    (return ``down(code)`` instead), must not block for long, and must not perform a
    write. Raising is still safe: the registry isolates it as ``down`` with the
    exception's code, and a timeout is recorded the same way.
    """

    def __call__(self) -> CheckOutcome | Awaitable[CheckOutcome]:
        """Return the current verdict for one component.

        Inputs: none (the check closes over its own client/settings).

        Outputs: a :class:`CheckOutcome`, or an awaitable resolving to one.

        Failure modes: an exception is caught by the registry and recorded as a
        ``down`` verdict; :class:`asyncio.CancelledError` propagates and leaves the
        previous observation untouched.
        """
        ...


@dataclass(frozen=True, slots=True)
class ComponentHealth:
    """One component's immutable verdict plus its observation history (§4.7).

    Attributes:
        name: the registered slug (``storage``, ``studio``, ``telegram`` …).
        status: the verdict in force.
        error_code: §4.4.2 code, or ``None`` when ``ok``.
        required: whether a non-serving verdict fails readiness.
        observed_at: when this verdict was observed (UTC), or ``None`` before the
            first observation.
        changed_at: when ``status`` last changed (UTC).
        consecutive_failures: how many observations in a row were not ``ok``.
        stale: ``True`` when the verdict was downgraded to ``unknown`` because it is
            older than ``monitoring.health_ttl_s``.
    """

    name: str
    status: ComponentStatus
    error_code: str | None
    required: bool
    observed_at: datetime | None
    changed_at: datetime | None
    consecutive_failures: int
    stale: bool = False


@dataclass(frozen=True, slots=True)
class HealthSnapshot:
    """An immutable point-in-time view of every component (§4.7, §3.7.6).

    The snapshot is what ``/healthz`` and ``get_status`` may render. It contains no
    path, URL, chat id or secret by construction: every field is a name, a status, a
    §4.4.2 code, a counter or a timestamp.

    Inputs: built by :meth:`HealthRegistry.snapshot` only.
    Outputs: :meth:`component`, :meth:`as_dict`, plus the aggregate fields.
    Failure modes: none; the dataclass is frozen and every method is pure.
    """

    components: tuple[ComponentHealth, ...]
    status: ComponentStatus
    ready: bool
    live: bool
    generated_at: datetime
    started_at: datetime | None = None

    def component(self, name: str) -> ComponentHealth | None:
        """Look up one component by name.

        Args:
            name: the registered slug.

        Returns:
            The :class:`ComponentHealth`, or ``None`` when it is not registered.
            Failure modes: none.
        """
        for component in self.components:
            if component.name == name:
                return component
        return None

    def as_dict(self) -> dict[str, Any]:
        """Render the snapshot as the ``/healthz`` JSON body (§3.2.3).

        Returns:
            ``{"status", "ready", "live", "ts", "components", "uptime_s"?}`` where
            ``components`` maps a name to status, ``required``, ``error_code``,
            ``age_s``, ``stale`` and ``consecutive_failures``. No path, URL, chat id
            or secret is included.

        Failure modes: none; timestamps are UTC and already timezone-aware.
        """
        components: dict[str, Any] = {}
        for component in self.components:
            age_s: int | None = None
            if component.observed_at is not None:
                age_s = max(0, int((self.generated_at - component.observed_at).total_seconds()))
            components[component.name] = {
                "status": component.status.value,
                "required": component.required,
                "error_code": component.error_code,
                "age_s": age_s,
                "stale": component.stale,
                "consecutive_failures": component.consecutive_failures,
            }
        payload: dict[str, Any] = {
            "status": self.status.value,
            "ready": self.ready,
            "live": self.live,
            "ts": _iso(self.generated_at),
            "components": components,
        }
        if self.started_at is not None:
            payload["uptime_s"] = max(0, int((self.generated_at - self.started_at).total_seconds()))
        return payload


@dataclass(frozen=True, slots=True)
class _Slot:
    """One registration: the check, whether it is required and its timeout."""

    check: HealthCheck | None
    required: bool
    timeout_s: float


class HealthRegistry:
    """Mutable health state with injected checks; the source of every snapshot.

    One instance per process, created and injected by the composition root (P2-5).
    Registration happens at startup; :meth:`report` exists for a component that
    pushes its own verdict (the gateway reports its bind state that way).

    Inputs:
        now: injected UTC clock (``Clock`` in P2-5); defaults to
            ``datetime.now(timezone.utc)``.
        ttl_s: staleness bound, normally ``monitoring.health_ttl_s``; ``None``
            disables the downgrade.
        started_at: process start time for ``uptime_s``.

    Outputs: :meth:`register`, :meth:`report`, :meth:`run`, :meth:`snapshot`,
    :meth:`check_liveness`, :meth:`check_readiness`.

    Failure modes: :class:`ValueError` for a malformed component name, a duplicate
    registration, an unknown report target or a non-positive timeout — all
    programming errors at startup. Every probe failure is captured in the snapshot
    instead of raised.
    """

    __slots__ = ("_live", "_lock", "_now", "_slots", "_started_at", "_state", "_ttl_s")

    def __init__(
        self,
        *,
        now: Callable[[], datetime] | None = None,
        ttl_s: float | None = None,
        started_at: datetime | None = None,
    ) -> None:
        """Create an empty registry (see the class docstring)."""
        self._now = now or _utcnow
        self._ttl_s = ttl_s
        self._started_at = started_at
        self._lock = threading.RLock()
        self._slots: dict[str, _Slot] = {}
        self._state: dict[str, ComponentHealth] = {}
        self._live = True

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        now: Callable[[], datetime] | None = None,
        started_at: datetime | None = None,
    ) -> HealthRegistry:
        """Build a registry with ``monitoring.health_ttl_s`` as the staleness bound.

        Args:
            settings: the validated snapshot (only ``monitoring.*`` is read).
            now: injected UTC clock.
            started_at: process start time for ``uptime_s``.

        Returns:
            A registry with no checks registered.

        Failure modes: none.
        """
        return cls(now=now, ttl_s=float(settings.monitoring.health_ttl_s), started_at=started_at)

    # -- registration ------------------------------------------------------- #

    def register(
        self,
        name: str,
        check: HealthCheck | None = None,
        *,
        required: bool = True,
        timeout_s: float = DEFAULT_CHECK_TIMEOUT_S,
    ) -> None:
        """Register one component probe (or a push-only component).

        Args:
            name: component slug, ``^[a-z][a-z0-9_]{0,31}$``.
            check: the injected probe; ``None`` creates a push-only component that is
                updated through :meth:`report`.
            required: whether a ``down``/``unknown`` verdict fails readiness.
            timeout_s: budget for an async check; ignored for a sync one.

        Returns: ``None``.

        Failure modes:
            :class:`ValueError` for a malformed or duplicate name or a non-positive
            timeout. Registering the same name twice is refused so two modules cannot
            silently overwrite each other's verdict.
        """
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise ValueError("component name must match ^[a-z][a-z0-9_]{0,31}$")
        if not isinstance(timeout_s, int | float) or timeout_s <= 0:
            raise ValueError("timeout_s must be a positive number")
        with self._lock:
            if name in self._slots:
                raise ValueError(f"component {name!r} is already registered")
            self._slots[name] = _Slot(
                check=check, required=bool(required), timeout_s=float(timeout_s)
            )

    def unregister(self, name: str) -> bool:
        """Remove a component and its last verdict.

        Args:
            name: the registered slug.

        Returns:
            ``True`` when something was removed, ``False`` for an unknown name.

        Failure modes: none.
        """
        with self._lock:
            removed = self._slots.pop(name, None) is not None
            self._state.pop(name, None)
            return removed

    def report(self, name: str, outcome: CheckOutcome) -> ComponentHealth:
        """Publish a verdict observed elsewhere (the push path).

        Args:
            name: a registered component slug.
            outcome: the verdict; it carries a status and, at most, a code.

        Returns:
            The stored :class:`ComponentHealth`.

        Failure modes:
            :class:`ValueError` for an unknown name (a typo must be loud) or when
            ``outcome`` is not a :class:`CheckOutcome`.
        """
        if not isinstance(outcome, CheckOutcome):
            raise ValueError("outcome must be a CheckOutcome")
        with self._lock:
            if name not in self._slots:
                raise ValueError(f"component {name!r} is not registered")
        return self._apply(name, outcome, self._now())

    # -- probing ------------------------------------------------------------ #

    async def run(self) -> HealthSnapshot:
        """Run every registered check once and return the resulting snapshot.

        Inputs: none.

        Outputs:
            A :class:`HealthSnapshot` taken after the probes finished. Concurrent
            calls are allowed; the last observation of a component wins.

        Failure modes:
            None for a failing or timing-out check: it is isolated as ``down`` (with
            its §4.4.2 ``code`` or ``internal``) and the other components still run.
            :class:`asyncio.CancelledError` propagates, leaving earlier observations
            in place.
        """
        with self._lock:
            pending = [(name, slot) for name, slot in self._slots.items() if slot.check is not None]
        if pending:
            await asyncio.gather(*(self._run_check(name, slot) for name, slot in pending))
        return self.snapshot()

    def snapshot(self) -> HealthSnapshot:
        """Return the current immutable snapshot without performing I/O.

        Returns:
            A :class:`HealthSnapshot` with every registered component (sorted by
            name), the aggregate status, ``ready`` and ``live``. A verdict older than
            ``ttl_s`` is downgraded to ``unknown`` with ``stale=True``.

        Failure modes: none; a component that was never probed reports ``unknown``.
        """
        moment = self._now()
        with self._lock:
            slots = dict(self._slots)
            state = dict(self._state)
            live = self._live
        components: list[ComponentHealth] = []
        for name in sorted(slots):
            slot = slots[name]
            health = state.get(name)
            if health is None:
                components.append(
                    ComponentHealth(
                        name=name,
                        status=ComponentStatus.unknown,
                        error_code=None,
                        required=slot.required,
                        observed_at=None,
                        changed_at=None,
                        consecutive_failures=0,
                    )
                )
                continue
            if (
                self._ttl_s is not None
                and health.observed_at is not None
                and (moment - health.observed_at).total_seconds() > self._ttl_s
            ):
                health = replace(health, status=ComponentStatus.unknown, stale=True)
            components.append(health)
        required = [component for component in components if component.required]
        return HealthSnapshot(
            components=tuple(components),
            status=_aggregate(required, components),
            ready=live
            and not any(
                component.status in {ComponentStatus.down, ComponentStatus.unknown}
                for component in required
            ),
            live=live,
            generated_at=moment,
            started_at=self._started_at,
        )

    # -- lifecycle ---------------------------------------------------------- #

    def mark_started(self, started_at: datetime | None = None) -> None:
        """Mark the process live (and optionally record its start time).

        Args:
            started_at: UTC start time; keeps the previous value when ``None``.

        Returns: ``None``. Failure modes: none.
        """
        with self._lock:
            self._live = True
            if started_at is not None:
                self._started_at = started_at

    def mark_shutting_down(self) -> None:
        """Mark the process not live so ``/healthz`` stops advertising readiness.

        Returns: ``None``. Failure modes: none.
        """
        with self._lock:
            self._live = False

    def mark_stopped(self) -> None:
        """Mark the process stopped (liveness ``False``, readiness ``False``).

        Returns: ``None``. Failure modes: none.
        """
        with self._lock:
            self._live = False

    def check_liveness(self) -> bool:
        """Report whether the process is live.

        Returns:
            ``False`` once :meth:`mark_shutting_down`/:meth:`mark_stopped` ran.

        Failure modes: none; no I/O.
        """
        with self._lock:
            return self._live

    def check_readiness(self) -> bool:
        """Report whether the process may accept work right now.

        Returns:
            ``True`` when live and no required component is ``down`` or ``unknown``
            (a verdict staler than ``ttl_s`` counts as ``unknown``).

        Failure modes: none; no I/O.
        """
        return self.snapshot().ready

    # -- internals ---------------------------------------------------------- #

    async def _run_check(self, name: str, slot: _Slot) -> None:
        """Execute one check, isolate its failure and store the verdict."""
        check = slot.check
        if check is None:  # pragma: no cover - filtered by run()
            return
        try:
            result = check()
            if inspect.isawaitable(result):
                result = await asyncio.wait_for(result, slot.timeout_s)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a probe must never fail the loop
            self._apply(name, CheckOutcome.down(_code_from_exception(exc)), self._now())
            return
        outcome = result if isinstance(result, CheckOutcome) else CheckOutcome.down()
        self._apply(name, outcome, self._now())

    def _apply(self, name: str, outcome: CheckOutcome, moment: datetime) -> ComponentHealth:
        """Store one observation and return the resulting immutable record."""
        with self._lock:
            slot = self._slots.get(name)
            previous = self._state.get(name)
            required = slot.required if slot is not None else False
            changed_at: datetime | None
            if previous is None or previous.status is not outcome.status:
                changed_at = moment
            else:
                changed_at = previous.changed_at
            failures = (
                0
                if outcome.status is ComponentStatus.ok
                else (previous.consecutive_failures + 1 if previous is not None else 1)
            )
            health = ComponentHealth(
                name=name,
                status=outcome.status,
                error_code=outcome.error_code,
                required=required,
                observed_at=moment,
                changed_at=changed_at,
                consecutive_failures=failures,
            )
            self._state[name] = health
            return health


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _utcnow() -> datetime:
    """Return the current UTC time (default clock; never naive).

    Returns: an aware ``datetime``. Failure modes: none.
    """
    return datetime.now(UTC)


def _code_from_exception(exc: BaseException) -> str:
    """Extract a §4.4.2 code from an exception, falling back to ``internal``.

    Args:
        exc: the exception raised by a check (never formatted: its text may contain
            a path or a secret).

    Returns:
        ``exc.code`` when it is a valid slug, else :data:`INTERNAL_ERROR_CODE`.
        Failure modes: none.
    """
    code = getattr(exc, "code", None)
    if isinstance(code, str) and _CODE_RE.match(code):
        return code
    return INTERNAL_ERROR_CODE


def _aggregate(
    required: Iterable[ComponentHealth], components: Iterable[ComponentHealth]
) -> ComponentStatus:
    """Reduce component verdicts to the process-level status.

    Args:
        required: the components that gate readiness.
        components: every component (used to surface an optional component that is
            ``down`` as ``degraded``).

    Returns:
        ``down`` when a required component is down, ``unknown`` when a required
        component has no fresh observation, ``degraded`` when a required component is
        degraded or an optional one is down, otherwise ``ok``. An empty registry is
        ``unknown`` (nothing has been observed yet). Failure modes: none.
    """
    required_list = list(required)
    all_list = list(components)
    if not all_list:
        return ComponentStatus.unknown
    required_statuses = [component.status for component in required_list]
    if any(status is ComponentStatus.down for status in required_statuses):
        return ComponentStatus.down
    if any(status is ComponentStatus.unknown for status in required_statuses):
        return ComponentStatus.unknown
    if any(status is ComponentStatus.degraded for status in required_statuses):
        return ComponentStatus.degraded
    if any(component.status is ComponentStatus.down for component in all_list):
        return ComponentStatus.degraded
    return ComponentStatus.ok


def _iso(moment: datetime) -> str:
    """Render a UTC timestamp as ISO-8601 with ``Z`` (§9.1).

    Args:
        moment: an aware ``datetime``; a naive value is treated as UTC.

    Returns:
        ``2026-12-12T09:30:00Z``. Failure modes: none.
    """
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
