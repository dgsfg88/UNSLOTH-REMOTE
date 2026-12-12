"""The single HTTP transport to a local Unsloth Studio (task P4-1).

Every Studio call in Unsloth Remote goes through :class:`StudioClient`: one
``httpx.AsyncClient``, one Bearer credential, explicit connect/read/write/pool
timeouts, bounded idempotent-only retries, typed errors from the frozen taxonomy
(``docs/INTERFACES.md`` §4.4.2) and one redacted structured record per attempt. No
endpoint-specific shape lives here: P4-2 (models), P4-3 (chat), P4-4 (jobs) and P4-6
(health) build on this seam.

Verified contract facts used (``docs/STUDIO_API.md``, ADR-001)

* §2.1 — the only credential is ``Authorization: Bearer sk-unsloth-…``. ``X-API-Key``
  is also accepted by Studio but we standardise on ``Authorization``, and the value
  comes from :class:`pydantic.SecretStr` (`studio.api_key`), never from the URL.
* §2.2 — the error envelopes differ per family: ``{"error":{…}}`` on ``/v1``,
  ``{"detail":"…"}`` on ``/api`` and a ``detail`` array for FastAPI validation; a
  ``/v1`` schema violation is **400**, not 422. The bridge therefore maps by status
  and keeps only identifiers from the body (:mod:`.errors`).
* §4.3/§4.5 — a streamed answer is ``text/event-stream`` (one ``data: <json>`` line
  per blank-line-terminated frame, terminal ``data: [DONE]``) and
  ``x-unsloth-monitor-id`` is Studio's per-request correlation id. The client does no
  SSE parsing (P4-3 owns the frames) but hands out line-iterating, size-capped,
  closeable handles and surfaces the monitor id.
* §4.4 — closing the connection is the documented cancellation, so the stream handle
  must close cleanly and never needs ``POST /api/inference/cancel``.
* §4.1/§5.3 — the first chat call may auto-load a model and the first ``/v1/models``
  may scan folders for minutes, so the **read** timeout is per request
  (`read_timeout_s=`), not a client-wide constant.

Retry policy (brief §4, §4.2.4)

* only ``GET``/``HEAD`` requests **and** only while not streaming;
* only ``429``, ``502``, ``503`` and ``504``;
* at most ``studio.max_retries`` retries (0–3), so at most 4 attempts;
* exponential backoff (0.25 s doubling, capped at 5 s) with jitter, or the value
  Studio sent in ``Retry-After`` when it is a whole number of seconds;
* the whole retry sequence is bounded by ``retry_budget_s`` (default 30 s): when the
  next delay would overrun it, the error is raised instead of slept;
* ``400``/``401``/``403``/``404``/``409`` are never retried, and a transport failure
  (connect/timeout) is never retried here — P4-6 owns transport-level reconnect with
  backoff, and a retried read timeout could re-run a 600 s catalog scan;
* :class:`asyncio.CancelledError` propagates untouched: it is never converted into a
  ``StudioError`` and never swallowed by a backoff sleep.

Why ``send(stream=True)`` even for a normal request
---------------------------------------------------

``send(stream=True)`` then reading through :meth:`httpx.Response.aiter_bytes` is the
only way to enforce :data:`DEFAULT_MAX_RESPONSE_BYTES`: ``send()`` without ``stream``
would buffer an unbounded body before this module ever sees it (AGENTS.md: "Cap
response sizes and stream chunks"). The cap is checked against ``Content-Length``
first and re-checked on every chunk.

Observability

One record per attempt, event ``studio.request``, fields ``method``, ``route``,
``status``, ``latency_ms``, ``corr_id``, ``attempt``, ``outcome``, ``error_code`` and
``studio_monitor_id`` (§4.8.3 names the monitor field ``studio_monitor_id``). Level:
``DEBUG`` for a successful attempt, ``WARNING`` for an attempt that will be retried,
``ERROR`` for the attempt that ends the request. No header, no body, no token and no
raw exception is ever passed to the logger; the correlation id is also bound into the
logging context for the duration of the request.
"""

from __future__ import annotations

import codecs
import random
import re
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping
from contextlib import aclosing
from dataclasses import dataclass
from json import JSONDecodeError
from json import loads as json_loads
from typing import Any, Final, Literal, overload

import httpx

from unsloth_remote.config import (
    CONFIG_SECRET_MISSING,
    SECRET_STUDIO_API_KEY,
    ConfigError,
    StudioSettings,
)
from unsloth_remote.monitoring.clock import SystemClock
from unsloth_remote.monitoring.ids import SystemIdGenerator
from unsloth_remote.monitoring.logging import ComponentLogger, get_logger
from unsloth_remote.monitoring.logging import context as log_context
from unsloth_remote.ports import Clock, IdGenerator, IdKind

from .errors import (
    INTERNAL,
    REASON_CONNECT,
    REASON_PAYLOAD_INVALID,
    REASON_PAYLOAD_OVERSIZE,
    REASON_STREAM_INTERRUPTED,
    REASON_STREAM_OVERSIZE,
    REASON_TIMEOUT_CONNECT,
    REASON_TIMEOUT_POOL,
    REASON_TIMEOUT_READ,
    REASON_TIMEOUT_WRITE,
    REASON_TRANSPORT,
    STREAM_ERROR,
    TIMEOUT,
    UNAVAILABLE,
    StudioError,
    error_for_status,
)

__all__ = [
    "DEFAULT_MAX_RESPONSE_BYTES",
    "DEFAULT_MAX_STREAM_BYTES",
    "DEFAULT_MAX_STREAM_LINE_BYTES",
    "DEFAULT_RETRY_BUDGET_S",
    "RETRYABLE_STATUSES",
    "StudioClient",
    "StudioResponse",
    "StudioStream",
]

#: Event name of the per-attempt record (§4.8.3 ``event``).
_EVENT: Final[str] = "studio.request"

#: Sent on every request; identifies the bridge in Studio's API monitor.
_USER_AGENT: Final[str] = "unsloth-remote-studio-client/1"

_DEFAULT_ACCEPT: Final[str] = "application/json"

#: Cap for one non-stream response body. §4.5.3 has no ``studio.*`` key for it, so it
#: is a module default; the largest verified body is ``/api/inference/status`` at
#: 12,219 B and ``/v1/props`` at 9,916 B, so 8 MiB is generous (STUDIO_API §3.2/§3.5).
DEFAULT_MAX_RESPONSE_BYTES: Final[int] = 8 * 1024 * 1024

#: Cap for one *streamed* response, counted as bytes are yielded (never buffered).
DEFAULT_MAX_STREAM_BYTES: Final[int] = 32 * 1024 * 1024

#: Cap for one streamed line/frame. Observed SSE frames are ~200 B (STUDIO_API §4.3);
#: 1 MiB tolerates a large tool-call frame while keeping a hostile stream bounded.
DEFAULT_MAX_STREAM_LINE_BYTES: Final[int] = 1024 * 1024

#: Cap for an error body read on the non-2xx path (only identifiers are parsed).
_ERROR_BODY_CAP_BYTES: Final[int] = 128 * 1024

#: §4.2.4/§4.5.3: only these statuses are worth another idempotent attempt. ``500`` is
#: deliberately absent — a server bug is not "transient" and the brief §4 lists exactly
#: these four (see the report for the deviation note).
RETRYABLE_STATUSES: Final[frozenset[int]] = frozenset({429, 502, 503, 504})

_IDEMPOTENT_METHODS: Final[frozenset[str]] = frozenset({"GET", "HEAD"})
_ALLOWED_METHODS: Final[frozenset[str]] = frozenset(
    {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"}
)

_BACKOFF_BASE_S: Final[float] = 0.25
_BACKOFF_CAP_S: Final[float] = 5.0
#: Jitter keeps a retry storm from synchronising; the low bound is 50 % of the delay.
_JITTER_LOW: Final[float] = 0.5
#: A ``Retry-After`` longer than this is not slept; the error is raised instead.
_RETRY_AFTER_SLEEP_CAP_S: Final[float] = 60.0
#: Bound for the whole retry sequence, so one call cannot hang for minutes.
DEFAULT_RETRY_BUDGET_S: Final[float] = 30.0

#: §4.5.3 defines no ``studio.write_timeout_s``/``studio.pool_timeout_s``: these are
#: module defaults, overridable at construction. Adding a key is a §4.5.3 change.
_DEFAULT_WRITE_TIMEOUT_S: Final[float] = 30.0
_DEFAULT_POOL_TIMEOUT_S: Final[float] = 5.0
_DEFAULT_MAX_CONNECTIONS: Final[int] = 8
_DEFAULT_MAX_KEEPALIVE_CONNECTIONS: Final[int] = 4

#: Caller headers that would replace the credential or corrupt the framing. A caller
#: may add ``Accept``, ``Content-Type`` or ``X-Unsloth-Events``, nothing here.
_FORBIDDEN_HEADERS: Final[frozenset[str]] = frozenset(
    {"authorization", "content-length", "cookie", "host", "proxy-authorization", "x-api-key"}
)

_MAX_ROUTE_CHARS: Final[int] = 200
_MONITOR_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_.:-]{1,96}$")

#: Refused in a request path: a CR/LF would be a header-injection attempt, a NUL or a
#: tab is never a legitimate route character.
_CONTROL_CHARS: Final[frozenset[str]] = frozenset("\r\n\t\x00")

_QueryParams = Mapping[str, str | int | float | bool]


class _Oversized(Exception):
    """Internal marker: the response body exceeded the configured cap."""


class _Malformed(Exception):
    """Internal marker: a 2xx body was not the JSON we expected."""


class _Truncated(Exception):
    """Internal marker: the transport broke while a normal body was being read."""


def _monitor_id(headers: httpx.Headers) -> str | None:
    """Read Studio's per-request correlation id from a response.

    Args:
        headers: the response headers.

    Returns:
        The ``x-unsloth-monitor-id`` value when it is a short identifier, otherwise
        ``None`` (STUDIO_API §4.3: a correlation id, not a secret).

    Failure modes: none; an unexpected value is dropped rather than logged.
    """
    raw = headers.get("x-unsloth-monitor-id")
    if raw is None:
        return None
    candidate = raw.strip()
    return candidate if _MONITOR_ID_RE.fullmatch(candidate) else None


def _retry_after_s(headers: httpx.Headers) -> int | None:
    """Parse ``Retry-After`` as a whole number of seconds.

    Args:
        headers: the response headers.

    Returns:
        The value when it is a non-negative integer, otherwise ``None``. The
        HTTP-date form is not parsed: no verified Studio route emits it, and a
        malformed or hostile header must not decide a sleep.

    Failure modes: none; anything unparsable is ignored.
    """
    raw = headers.get("retry-after")
    if raw is None:
        return None
    text = raw.strip()
    if not text or not text.isdigit():
        return None
    return min(int(text), 86400)


@dataclass(frozen=True, slots=True)
class StudioResponse:
    """One successful (2xx) Studio answer, fully read and closed.

    Attributes:
        status: the HTTP status (2xx).
        data: the parsed JSON document, ``None`` for an empty body, or the raw
            ``bytes`` when the request used ``expect_json=False``.
        headers: the response headers as ``(name, value)`` pairs, lower-case names.
        corr_id: the correlation id of this request (§4.4.3).
        method: the HTTP method that was sent.
        route: the route without query string or fragment.
        attempts: how many attempts it took (1 when no retry was needed).
        latency_ms: wall time of the successful attempt in milliseconds.
        monitor_id: ``x-unsloth-monitor-id``, Studio's own correlation id.

    Failure modes: none; the type is a frozen value over primitives.
    """

    status: int
    data: Any
    headers: tuple[tuple[str, str], ...]
    corr_id: str
    method: str
    route: str
    attempts: int
    latency_ms: int
    monitor_id: str | None = None

    def header(self, name: str) -> str | None:
        """Return one header value, case-insensitively.

        Args:
            name: the header name to look up.

        Returns:
            The first matching value, or ``None``.

        Failure modes: none.
        """
        wanted = name.strip().lower()
        for key, value in self.headers:
            if key.lower() == wanted:
                return value
        return None

    @property
    def ok(self) -> bool:
        """``True`` when the status is 2xx (the only status this object is built for)."""
        return 200 <= self.status <= 299


class StudioStream:
    """A live Studio response that is never buffered as a whole.

    Returned by :meth:`StudioClient.stream` (or ``request(..., stream=True)``) so P4-3
    can consume an SSE answer frame by frame. The handle owns the underlying
    :class:`httpx.Response`; :meth:`aclose` — or leaving the ``async with`` block —
    closes the connection, which is the documented cancellation (STUDIO_API §4.4).

    Args:
        response: the live, unread httpx response.
        method: the HTTP method that was sent.
        route: the route without query string or fragment.
        corr_id: the correlation id of this request.
        monitor_id: Studio's ``x-unsloth-monitor-id`` when present.
        max_total_bytes: cap on the whole stream.
        max_line_bytes: cap on one line produced by :meth:`aiter_lines`, measured in
            decoded characters (a UTF-8 character is at most four bytes, so the byte
            bound is at most four times this value).

    Failure modes: :meth:`aiter_bytes` and :meth:`aiter_lines` raise
    ``studio_stream_error`` when the connection breaks or a cap is exceeded, and
    propagate :class:`asyncio.CancelledError` untouched while closing the response.
    """

    __slots__ = (
        "_closed",
        "_corr_id",
        "_max_line_bytes",
        "_max_total_bytes",
        "_method",
        "_monitor_id",
        "_received",
        "_response",
        "_route",
    )

    def __init__(
        self,
        response: httpx.Response,
        *,
        method: str,
        route: str,
        corr_id: str,
        monitor_id: str | None,
        max_total_bytes: int,
        max_line_bytes: int,
    ) -> None:
        self._response = response
        self._method = method
        self._route = route
        self._corr_id = corr_id
        self._monitor_id = monitor_id
        self._max_total_bytes = max_total_bytes
        self._max_line_bytes = max_line_bytes
        self._received = 0
        self._closed = False

    @property
    def status(self) -> int:
        """The HTTP status of the stream (always 2xx — an error is raised instead)."""
        return self._response.status_code

    @property
    def headers(self) -> httpx.Headers:
        """The live response headers (read-only by convention)."""
        return self._response.headers

    @property
    def corr_id(self) -> str:
        """The correlation id of this request."""
        return self._corr_id

    @property
    def route(self) -> str:
        """The route, without query string or fragment."""
        return self._route

    @property
    def monitor_id(self) -> str | None:
        """Studio's own correlation id when the response carried a valid one."""
        return self._monitor_id

    @property
    def bytes_received(self) -> int:
        """How many body bytes have been yielded so far."""
        return self._received

    @property
    def closed(self) -> bool:
        """``True`` once :meth:`aclose` ran (or the response was closed elsewhere)."""
        return self._closed or self._response.is_closed

    def header(self, name: str) -> str | None:
        """Return one header value, case-insensitively (``None`` when absent)."""
        return self._response.headers.get(name)

    async def aiter_bytes(self) -> AsyncGenerator[bytes, None]:
        """Yield the body in transport chunks, closing the stream at the end.

        Yields:
            Each chunk exactly as the transport produced it; empty chunks are
            skipped. Nothing is accumulated, so memory stays bounded by one chunk.

        Raises:
            StudioError: ``studio_stream_error`` when the connection breaks
                mid-stream or the total cap is exceeded.

        Failure modes: :class:`asyncio.CancelledError` propagates; the ``finally``
        block still closes the response, which is the documented cancellation.
        """
        try:
            async for chunk in self._response.aiter_bytes():
                self._received += len(chunk)
                if self._received > self._max_total_bytes:
                    raise self._stream_error(
                        REASON_STREAM_OVERSIZE,
                        f"stream exceeded {self._max_total_bytes} bytes",
                    )
                if chunk:
                    yield chunk
        except (httpx.HTTPError, httpx.StreamError):
            raise self._stream_error(REASON_STREAM_INTERRUPTED, "stream interrupted") from None
        finally:
            await self.aclose()

    async def aiter_lines(self) -> AsyncIterator[str]:
        """Yield the body line by line (SSE frames split on blank lines).

        Lines are decoded as UTF-8 incrementally, so a multi-byte character split
        across two transport chunks is still correct. The terminator (``\\n`` or
        ``\\r\\n``) is removed and **blank lines are yielded as ``""``**, because an
        SSE frame boundary is a blank line (STUDIO_API §4.3).

        Yields:
            One line per iteration, without its terminator.

        Raises:
            StudioError: ``studio_stream_error`` on a broken connection, on a line
                longer than the configured cap, or on the total cap.

        Failure modes: :class:`asyncio.CancelledError` propagates; the response is
        always closed.
        """
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        pending = ""
        source = self.aiter_bytes()
        try:
            async with aclosing(source) as chunks:
                async for chunk in chunks:
                    pending += decoder.decode(chunk)
                    while True:
                        index = pending.find("\n")
                        if index < 0:
                            break
                        line = pending[:index]
                        pending = pending[index + 1 :]
                        if len(line) > self._max_line_bytes:
                            raise self._stream_error(
                                REASON_STREAM_OVERSIZE,
                                f"stream line exceeded {self._max_line_bytes} characters",
                            )
                        yield line[:-1] if line.endswith("\r") else line
                    if len(pending) > self._max_line_bytes:
                        raise self._stream_error(
                            REASON_STREAM_OVERSIZE,
                            f"stream line exceeded {self._max_line_bytes} characters",
                        )
            pending += decoder.decode(b"", True)
            if pending:
                if len(pending) > self._max_line_bytes:
                    raise self._stream_error(
                        REASON_STREAM_OVERSIZE,
                        f"stream line exceeded {self._max_line_bytes} characters",
                    )
                yield pending[:-1] if pending.endswith("\r") else pending
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        """Close the response. Idempotent; a failure to close is swallowed.

        Returns:
            ``None`` once the underlying response is closed.

        Failure modes: none; an error while closing a broken stream is ignored so it
        cannot mask the real failure, while :class:`asyncio.CancelledError` still
        propagates.
        """
        if self._closed:
            return
        self._closed = True
        try:
            await self._response.aclose()
        except Exception:  # noqa: BLE001 - closing a broken stream must not raise
            return

    async def __aenter__(self) -> StudioStream:
        """Enter the ``async with`` block and return this handle."""
        return self

    async def __aexit__(self, *exc_info: object) -> Literal[False]:
        """Leave the ``async with`` block, always closing the response."""
        await self.aclose()
        return False

    def _stream_error(self, reason: str, message: str) -> StudioError:
        """Build the terminal ``studio_stream_error`` for this handle."""
        return StudioError(
            STREAM_ERROR,
            method=self._method,
            route=self._route,
            status=self._response.status_code,
            corr_id=self._corr_id,
            reason=reason,
            message=message,
        )


class StudioClient:
    """The one HTTP client that talks to the local Unsloth Studio.

    Args:
        settings: the ``studio.*`` section of the frozen settings tree. ``base_url``
            is already validated as loopback and path-free (§4.5.4) and ``api_key``
            is a :class:`~pydantic.SecretStr`.
        clock: the injected :class:`~unsloth_remote.ports.Clock`; backoff and latency
            are measured on its monotonic reading. Tests inject ``ManualClock`` so no
            test sleeps.
        logger: the component logger; defaults to ``get_logger("studio")``.
        ids: the injected :class:`~unsloth_remote.ports.IdGenerator`, used to mint one
            ``corr_`` id per request (§4.4.3).
        transport: an ``httpx`` transport, so tests can pass
            :class:`httpx.MockTransport`; production passes ``None``.
        rand: the jitter source in ``[0, 1]``; defaults to :func:`random.random`.
        max_response_bytes: cap for one non-stream body.
        max_stream_bytes: cap for one streamed body.
        max_stream_line_bytes: cap for one streamed line, in decoded characters.
        retry_budget_s: upper bound on the whole retry sequence.
        write_timeout_s: write timeout (no ``studio.*`` key exists; see the header).
        pool_timeout_s: connection-pool wait timeout (same).
        max_connections: httpx connection limit.
        max_keepalive_connections: httpx keep-alive limit.

    Outputs:
        An object owning exactly one :class:`httpx.AsyncClient`; call
        :meth:`aclose` (or use it as an ``async with`` context) to release it.

    Failure modes:
        :class:`~unsloth_remote.config.ConfigError` (``config_secret_missing``) when
        ``studio.api_key`` is unset — constructing a client that would send an
        unauthenticated request is refused at startup, not at the first call.
        :class:`ValueError` for an out-of-range argument (a programming error,
        §4.2.1). Every later failure is a :class:`StudioError` from §4.4.2.
    """

    def __init__(
        self,
        settings: StudioSettings,
        *,
        clock: Clock | None = None,
        logger: ComponentLogger | None = None,
        ids: IdGenerator | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        rand: Callable[[], float] | None = None,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        max_stream_bytes: int = DEFAULT_MAX_STREAM_BYTES,
        max_stream_line_bytes: int = DEFAULT_MAX_STREAM_LINE_BYTES,
        retry_budget_s: float = DEFAULT_RETRY_BUDGET_S,
        write_timeout_s: float = _DEFAULT_WRITE_TIMEOUT_S,
        pool_timeout_s: float = _DEFAULT_POOL_TIMEOUT_S,
        max_connections: int = _DEFAULT_MAX_CONNECTIONS,
        max_keepalive_connections: int = _DEFAULT_MAX_KEEPALIVE_CONNECTIONS,
    ) -> None:
        if settings.api_key is None:
            raise ConfigError(
                CONFIG_SECRET_MISSING,
                field=SECRET_STUDIO_API_KEY,
                message="required secret is not set; provide it before building the client",
            )
        for name, value in (
            ("max_response_bytes", max_response_bytes),
            ("max_stream_bytes", max_stream_bytes),
            ("max_stream_line_bytes", max_stream_line_bytes),
            ("max_connections", max_connections),
        ):
            if int(value) < 1:
                raise ValueError(f"{name} must be >= 1")
        if retry_budget_s < 0 or write_timeout_s <= 0 or pool_timeout_s <= 0:
            raise ValueError("timeouts and the retry budget must be positive")

        self._settings = settings
        self._clock = clock if clock is not None else SystemClock()
        self._log = logger if logger is not None else get_logger("studio")
        self._ids = ids if ids is not None else SystemIdGenerator()
        self._rand = rand if rand is not None else _default_rand
        self._max_response_bytes = int(max_response_bytes)
        self._max_stream_bytes = int(max_stream_bytes)
        self._max_stream_line_bytes = int(max_stream_line_bytes)
        self._retry_budget_s = float(retry_budget_s)
        self._connect_timeout_s = float(settings.connect_timeout_s)
        self._read_timeout_s = float(settings.read_timeout_s)
        self._write_timeout_s = float(write_timeout_s)
        self._pool_timeout_s = float(pool_timeout_s)
        self._closed = False
        #: The credential lives here and in the httpx client only. It is not in
        #: ``__repr__``, not in a log field and not in an error message.
        self._auth_headers: dict[str, str] = {
            "Authorization": f"Bearer {settings.api_key.get_secret_value()}",
        }
        self._client = httpx.AsyncClient(
            base_url=settings.base_url,
            headers={"Accept": _DEFAULT_ACCEPT, "User-Agent": _USER_AGENT},
            timeout=self._timeout(self._read_timeout_s),
            limits=httpx.Limits(
                max_connections=int(max_connections),
                max_keepalive_connections=int(max_keepalive_connections),
            ),
            transport=transport,
            follow_redirects=False,
        )

    # -- introspection ------------------------------------------------------ #

    @property
    def base_url(self) -> str:
        """The configured Studio base URL (loopback, no path, validated by config)."""
        return self._settings.base_url

    @property
    def closed(self) -> bool:
        """``True`` once :meth:`aclose` ran."""
        return self._closed

    def __repr__(self) -> str:
        """Render a safe ``repr``: base URL, timeouts and state, never the key."""
        return (
            f"<StudioClient base_url={self.base_url!r} "
            f"connect_timeout_s={self._connect_timeout_s:g} "
            f"read_timeout_s={self._read_timeout_s:g} "
            f"max_retries={self._settings.max_retries} closed={self._closed}>"
        )

    # -- lifecycle ---------------------------------------------------------- #

    async def __aenter__(self) -> StudioClient:
        """Enter the ``async with`` block and return this client."""
        return self

    async def __aexit__(self, *exc_info: object) -> Literal[False]:
        """Leave the ``async with`` block, always closing the client."""
        await self.aclose()
        return False

    async def aclose(self) -> None:
        """Close the underlying ``httpx.AsyncClient``.

        Returns:
            ``None``. Calling it twice is a no-op, so a shutdown path may call it
            defensively.

        Failure modes: none; the close is idempotent and an already-closed client
        simply returns.
        """
        if self._closed:
            return
        self._closed = True
        await self._client.aclose()

    # -- request API -------------------------------------------------------- #

    @overload
    async def request(
        self,
        method: str,
        path: str,
        *,
        params: _QueryParams | None = None,
        json: Any = None,
        headers: Mapping[str, str] | None = None,
        stream: Literal[False] = False,
        read_timeout_s: float | None = None,
        expect_json: bool = True,
        corr_id: str | None = None,
    ) -> StudioResponse: ...

    @overload
    async def request(
        self,
        method: str,
        path: str,
        *,
        params: _QueryParams | None = None,
        json: Any = None,
        headers: Mapping[str, str] | None = None,
        stream: Literal[True],
        read_timeout_s: float | None = None,
        expect_json: bool = True,
        corr_id: str | None = None,
    ) -> StudioStream: ...

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: _QueryParams | None = None,
        json: Any = None,
        headers: Mapping[str, str] | None = None,
        stream: bool = False,
        read_timeout_s: float | None = None,
        expect_json: bool = True,
        corr_id: str | None = None,
    ) -> StudioResponse | StudioStream:
        """Send one request to Studio and return the parsed answer.

        Args:
            method: ``GET``, ``HEAD``, ``POST``, ``PUT``, ``PATCH`` or ``DELETE``
                (case-insensitive).
            path: a **path**, e.g. ``/v1/models``. An absolute URL is refused so the
                credential can never be sent to another host.
            params: query parameters; ``None`` values are dropped.
            json: a JSON-serialisable body, or ``None`` for no body.
            headers: extra headers merged over the defaults. ``Authorization``,
                ``X-API-Key``, ``Cookie``, ``Host``, ``Content-Length`` and
                ``Proxy-Authorization`` are refused (the credential has one source).
            stream: ``True`` returns a live :class:`StudioStream`; ``False`` reads,
                caps and closes the body and returns a :class:`StudioResponse`.
            read_timeout_s: per-request read timeout, for the load-scale routes
                (``studio.catalog_read_timeout_s`` / ``studio.chat_first_token_timeout_s``).
            expect_json: ``False`` returns the capped body as ``bytes`` instead of
                parsing it.
            corr_id: a correlation id from an upstream trigger; minted when ``None``.

        Returns:
            A :class:`StudioResponse` (``stream=False``) or a :class:`StudioStream`
            (``stream=True``).

        Raises:
            StudioError: the typed §4.4.2 failure (see :mod:`.errors` for the table).
            ValueError: a refused method, an absolute URL, a forbidden header or a
                closed client — programming errors (§4.2.1).
            asyncio.CancelledError: propagated untouched.

        Failure modes: a 2xx body that is not JSON is ``internal``/
        ``payload_invalid``; a body over the cap is ``internal``/``payload_oversize``;
        a connect failure is ``studio_unavailable`` and a timeout is
        ``studio_timeout``; a mid-stream break is ``studio_stream_error``.
        """
        self._require_open()
        http_method = self._http_method(method)
        route = self._route(path)
        merged = self._merged_headers(headers)
        query = self._query(params)
        timeout = self._timeout(read_timeout_s)
        cid = corr_id if corr_id is not None else self._ids.new(IdKind.CORRELATION)
        retryable_method = http_method in _IDEMPOTENT_METHODS and not stream
        retries = int(self._settings.max_retries) if retryable_method else 0
        max_attempts = 1 + retries
        attempt = 0
        started = self._clock.monotonic()
        with log_context(corr_id=cid):
            while True:
                attempt += 1
                attempt_started = self._clock.monotonic()
                request = self._client.build_request(
                    http_method,
                    path,
                    params=query,
                    json=json,
                    headers=merged,
                    timeout=timeout,
                )
                try:
                    response = await self._client.send(request, stream=True, follow_redirects=False)
                except httpx.TimeoutException as exc:
                    raise self._fail(
                        StudioError(
                            TIMEOUT,
                            method=http_method,
                            route=route,
                            corr_id=cid,
                            attempts=attempt,
                            reason=self._timeout_reason(exc),
                        ),
                        latency_ms=self._elapsed_ms(attempt_started),
                        corr_id=cid,
                        attempt=attempt,
                    ) from None
                except httpx.HTTPError as exc:
                    raise self._fail(
                        StudioError(
                            UNAVAILABLE,
                            method=http_method,
                            route=route,
                            corr_id=cid,
                            attempts=attempt,
                            reason=(
                                REASON_CONNECT
                                if isinstance(exc, httpx.ConnectError)
                                else REASON_TRANSPORT
                            ),
                        ),
                        latency_ms=self._elapsed_ms(attempt_started),
                        corr_id=cid,
                        attempt=attempt,
                    ) from None

                latency_ms = self._elapsed_ms(attempt_started)
                status = response.status_code
                monitor_id = _monitor_id(response.headers)
                if 200 <= status <= 299:
                    if stream:
                        handle = StudioStream(
                            response,
                            method=http_method,
                            route=route,
                            corr_id=cid,
                            monitor_id=monitor_id,
                            max_total_bytes=self._max_stream_bytes,
                            max_line_bytes=self._max_stream_line_bytes,
                        )
                        self._log_attempt(
                            "debug",
                            method=http_method,
                            route=route,
                            status=status,
                            latency_ms=latency_ms,
                            corr_id=cid,
                            attempt=attempt,
                            error_code=None,
                            outcome="ok",
                            monitor_id=monitor_id,
                        )
                        return handle
                    try:
                        body = await self._read_capped(response, self._max_response_bytes)
                        data = self._decode(body, expect_json)
                    except _Oversized:
                        raise self._fail(
                            StudioError(
                                INTERNAL,
                                method=http_method,
                                route=route,
                                status=status,
                                corr_id=cid,
                                attempts=attempt,
                                reason=REASON_PAYLOAD_OVERSIZE,
                            ),
                            latency_ms=latency_ms,
                            corr_id=cid,
                            attempt=attempt,
                            status=status,
                            monitor_id=monitor_id,
                        ) from None
                    except _Truncated:
                        raise self._fail(
                            StudioError(
                                UNAVAILABLE,
                                method=http_method,
                                route=route,
                                status=status,
                                corr_id=cid,
                                attempts=attempt,
                                reason=REASON_TRANSPORT,
                            ),
                            latency_ms=latency_ms,
                            corr_id=cid,
                            attempt=attempt,
                            status=status,
                            monitor_id=monitor_id,
                        ) from None
                    except _Malformed:
                        raise self._fail(
                            StudioError(
                                INTERNAL,
                                method=http_method,
                                route=route,
                                status=status,
                                corr_id=cid,
                                attempts=attempt,
                                reason=REASON_PAYLOAD_INVALID,
                            ),
                            latency_ms=latency_ms,
                            corr_id=cid,
                            attempt=attempt,
                            status=status,
                            monitor_id=monitor_id,
                        ) from None
                    self._log_attempt(
                        "debug",
                        method=http_method,
                        route=route,
                        status=status,
                        latency_ms=latency_ms,
                        corr_id=cid,
                        attempt=attempt,
                        error_code=None,
                        outcome="ok",
                        monitor_id=monitor_id,
                    )
                    return StudioResponse(
                        status=status,
                        data=data,
                        headers=tuple(response.headers.multi_items()),
                        corr_id=cid,
                        method=http_method,
                        route=route,
                        attempts=attempt,
                        latency_ms=latency_ms,
                        monitor_id=monitor_id,
                    )

                body = await self._read_prefix(response, _ERROR_BODY_CAP_BYTES)
                error = error_for_status(
                    status,
                    body,
                    method=http_method,
                    route=route,
                    corr_id=cid,
                    attempts=attempt,
                    retry_after_s=_retry_after_s(response.headers),
                )
                if status in RETRYABLE_STATUSES and attempt < max_attempts:
                    delay = self._retry_delay(attempt, error.retry_after_s)
                    if self._clock.monotonic() - started + delay <= self._retry_budget_s:
                        self._log_attempt(
                            "warning",
                            method=http_method,
                            route=route,
                            status=status,
                            latency_ms=latency_ms,
                            corr_id=cid,
                            attempt=attempt,
                            error_code=error.code,
                            outcome="retry",
                            monitor_id=monitor_id,
                            retry_after_s=error.retry_after_s,
                        )
                        await self._clock.sleep_until(self._clock.monotonic() + delay)
                        continue
                raise self._fail(
                    error,
                    latency_ms=latency_ms,
                    corr_id=cid,
                    attempt=attempt,
                    status=status,
                    monitor_id=monitor_id,
                    retry_after_s=error.retry_after_s,
                )

    async def get(
        self,
        path: str,
        *,
        params: _QueryParams | None = None,
        headers: Mapping[str, str] | None = None,
        read_timeout_s: float | None = None,
        expect_json: bool = True,
        corr_id: str | None = None,
    ) -> StudioResponse:
        """Send a ``GET`` and return the parsed answer (retryable, idempotent)."""
        return await self.request(
            "GET",
            path,
            params=params,
            headers=headers,
            read_timeout_s=read_timeout_s,
            expect_json=expect_json,
            corr_id=corr_id,
        )

    async def post(
        self,
        path: str,
        *,
        json: Any = None,
        params: _QueryParams | None = None,
        headers: Mapping[str, str] | None = None,
        read_timeout_s: float | None = None,
        expect_json: bool = True,
        corr_id: str | None = None,
    ) -> StudioResponse:
        """Send a ``POST`` with an optional JSON body (never retried: not idempotent)."""
        return await self.request(
            "POST",
            path,
            params=params,
            json=json,
            headers=headers,
            read_timeout_s=read_timeout_s,
            expect_json=expect_json,
            corr_id=corr_id,
        )

    async def stream(
        self,
        method: str,
        path: str,
        *,
        params: _QueryParams | None = None,
        json: Any = None,
        headers: Mapping[str, str] | None = None,
        read_timeout_s: float | None = None,
        corr_id: str | None = None,
    ) -> StudioStream:
        """Open a live stream and return a closeable handle for P4-3.

        Args:
            method: the HTTP method (``POST`` for chat completions).
            path: the route, e.g. ``/v1/chat/completions``.
            params: query parameters; ``None`` values are dropped.
            json: the JSON body (for chat, the request document with ``stream: true``).
            headers: extra headers; ``Accept: text/event-stream`` is normally added
                here by the caller.
            read_timeout_s: per-request read timeout; use the first-token budget for
                the first call after Studio start.
            corr_id: a correlation id from the upstream trigger.

        Returns:
            A :class:`StudioStream`; close it with :meth:`StudioStream.aclose` or an
            ``async with`` block. Nothing is buffered and no retry is attempted.

        Raises:
            StudioError: any non-2xx answer is read, classified and raised before the
                handle is returned.

        Failure modes: see :meth:`request`; a break after the handle is returned
        surfaces as ``studio_stream_error`` from the iterator.
        """
        handle = await self.request(
            method,
            path,
            params=params,
            json=json,
            headers=headers,
            stream=True,
            read_timeout_s=read_timeout_s,
            corr_id=corr_id,
        )
        return handle

    # -- internals ---------------------------------------------------------- #

    def _require_open(self) -> None:
        """Refuse a request on a closed client (a programming error, §4.2.1)."""
        if self._closed:
            raise ValueError("the Studio client is closed; build a new one")

    @staticmethod
    def _http_method(method: str) -> str:
        """Normalise and validate the HTTP method.

        Raises:
            ValueError: the method is not one of the six this bridge uses.
        """
        candidate = method.strip().upper()
        if candidate not in _ALLOWED_METHODS:
            raise ValueError(f"unsupported HTTP method: {candidate or '<empty>'}")
        return candidate

    @staticmethod
    def _route(path: str) -> str:
        """Validate the request path and return the log-safe route.

        Args:
            path: the route as the caller passed it.

        Returns:
            The path without query string or fragment, capped for a log field.

        Raises:
            ValueError: the path is empty, absolute (``http…``/``//host``), does not
                start with ``/``, or contains a control character. An absolute URL is
                refused so the Bearer token can never be sent to a host other than
                ``studio.base_url``.
        """
        candidate = path.strip()
        if not candidate:
            raise ValueError("path must not be empty")
        if _CONTROL_CHARS.intersection(candidate):
            raise ValueError("path must not contain control characters")
        lowered = candidate.lower()
        if "://" in lowered or lowered.startswith("//"):
            raise ValueError("path must be relative to studio.base_url, not an absolute URL")
        if not candidate.startswith("/"):
            raise ValueError("path must start with '/'")
        route = candidate.split("?", 1)[0].split("#", 1)[0]
        return route[:_MAX_ROUTE_CHARS]

    def _merged_headers(self, extra: Mapping[str, str] | None) -> dict[str, str]:
        """Merge caller headers over the credential and the defaults.

        Args:
            extra: caller-supplied headers, or ``None``.

        Returns:
            The headers to send: the Bearer credential plus any caller value.

        Raises:
            ValueError: the caller tried to set a header that would replace the
                credential or corrupt the framing (see :data:`_FORBIDDEN_HEADERS`).
        """
        if not extra:
            return dict(self._auth_headers)
        for name in extra:
            if not isinstance(name, str) or not name.strip():
                raise ValueError("header names must be non-empty strings")
            if name.strip().lower() in _FORBIDDEN_HEADERS:
                raise ValueError(f"header {name.strip()!r} cannot be overridden by a caller")
        merged = dict(self._auth_headers)
        merged.update({name: value for name, value in extra.items()})
        return merged

    @staticmethod
    def _query(params: _QueryParams | None) -> dict[str, str] | None:
        """Drop ``None`` values and stringify a query mapping (``None`` when empty)."""
        if not params:
            return None
        encoded = {str(key): str(value) for key, value in params.items() if value is not None}
        return encoded or None

    def _timeout(self, read_timeout_s: float | None) -> httpx.Timeout:
        """Build the explicit connect/read/write/pool timeout for one request.

        Args:
            read_timeout_s: an override for this request, or ``None`` for
                ``studio.read_timeout_s``.

        Returns:
            An :class:`httpx.Timeout` with all four phases set.

        Raises:
            ValueError: a non-positive override.
        """
        read = self._read_timeout_s if read_timeout_s is None else float(read_timeout_s)
        if read <= 0:
            raise ValueError("read_timeout_s must be positive")
        return httpx.Timeout(
            connect=self._connect_timeout_s,
            read=read,
            write=self._write_timeout_s,
            pool=self._pool_timeout_s,
        )

    async def _read_capped(self, response: httpx.Response, cap: int) -> bytes:
        """Read a success body, refusing anything over ``cap``, and close it.

        Args:
            response: the live response (opened with ``stream=True``).
            cap: the maximum accepted body size in bytes.

        Returns:
            The complete body.

        Raises:
            _Oversized: the announced or actual size exceeds ``cap``.
            _Truncated: the transport broke while the body was arriving.

        Failure modes: the response is always closed.
        """
        try:
            return await self._read_body(response, cap)
        except (httpx.HTTPError, httpx.StreamError):
            raise _Truncated from None
        finally:
            await response.aclose()

    async def _read_prefix(self, response: httpx.Response, cap: int) -> bytes:
        """Read at most ``cap`` bytes of an error body and close the response.

        Args:
            response: the live response.
            cap: the maximum number of bytes to keep; anything larger is discarded
                because a truncated JSON document cannot be parsed.

        Returns:
            The body prefix, or ``b""`` when the body is over the cap or the connection
            broke.

        Failure modes: the response is always closed. An oversized error body is
        discarded rather than raised: a truncated JSON document cannot be parsed, so
        the status alone decides the code in that case (the verified error envelopes are
        a few hundred bytes, ``STUDIO_API`` §2.2).
        """
        try:
            try:
                return await self._read_body(response, cap)
            except _Oversized:
                return b""
        except (httpx.HTTPError, httpx.StreamError):
            return b""
        finally:
            await response.aclose()

    async def _read_body(self, response: httpx.Response, cap: int) -> bytes:
        """Stream a body into memory, enforcing ``cap`` per chunk.

        Args:
            response: the live response.
            cap: the maximum accepted size in bytes.

        Returns:
            The complete body.

        Raises:
            _Oversized: ``Content-Length`` announces more than ``cap``, or the chunks
                exceed it.
        """
        announced = response.headers.get("content-length")
        if announced is not None:
            try:
                if int(announced) > cap:
                    raise _Oversized
            except ValueError:
                pass
        buffer = bytearray()
        async for chunk in response.aiter_bytes():
            if len(buffer) + len(chunk) > cap:
                raise _Oversized
            buffer += chunk
        return bytes(buffer)

    @staticmethod
    def _decode(body: bytes, expect_json: bool) -> Any:
        """Decode a success body as JSON when the caller expects JSON.

        Args:
            body: the capped body.
            expect_json: ``False`` returns the bytes untouched.

        Returns:
            The parsed JSON document, ``None`` for an empty body, or ``bytes``.

        Raises:
            _Malformed: the body is not valid UTF-8 JSON.
        """
        if not expect_json:
            return body
        if not body.strip():
            return None
        try:
            return json_loads(body)
        except (JSONDecodeError, UnicodeDecodeError, ValueError):
            raise _Malformed from None

    def _retry_delay(self, attempt: int, retry_after_s: int | None) -> float:
        """Compute the delay before the next attempt.

        Args:
            attempt: the 1-based number of the attempt that just failed.
            retry_after_s: the value Studio sent, or ``None``.

        Returns:
            Seconds to wait: ``Retry-After`` when it is usable (capped at
            :data:`_RETRY_AFTER_SLEEP_CAP_S`), otherwise an exponentially growing,
            jittered backoff.

        Failure modes: none; the jitter source is clamped to ``[0, 1]``.
        """
        if retry_after_s is not None:
            return min(float(retry_after_s), _RETRY_AFTER_SLEEP_CAP_S)
        backoff = min(_BACKOFF_CAP_S, _BACKOFF_BASE_S * float(2 ** (attempt - 1)))
        jitter = min(max(float(self._rand()), 0.0), 1.0)
        return backoff * (_JITTER_LOW + (1.0 - _JITTER_LOW) * jitter)

    @staticmethod
    def _timeout_reason(exc: httpx.TimeoutException) -> str:
        """Name the timeout phase for the ``reason`` token."""
        if isinstance(exc, httpx.ConnectTimeout):
            return REASON_TIMEOUT_CONNECT
        if isinstance(exc, httpx.WriteTimeout):
            return REASON_TIMEOUT_WRITE
        if isinstance(exc, httpx.PoolTimeout):
            return REASON_TIMEOUT_POOL
        return REASON_TIMEOUT_READ

    def _elapsed_ms(self, started: float) -> int:
        """Milliseconds elapsed on the injected monotonic clock (never negative)."""
        return max(0, int((self._clock.monotonic() - started) * 1000))

    def _fail(
        self,
        error: StudioError,
        *,
        latency_ms: int,
        corr_id: str,
        attempt: int,
        status: int | None = None,
        monitor_id: str | None = None,
        retry_after_s: int | None = None,
    ) -> StudioError:
        """Log the attempt that ends the request and return its error.

        Args:
            error: the typed failure, already built.
            latency_ms: the attempt's wall time.
            corr_id: the request correlation id.
            attempt: the 1-based attempt number.
            status: the HTTP status, or ``None`` for a transport failure.
            monitor_id: Studio's correlation id when the response carried one.
            retry_after_s: the hint Studio sent, when there is one.

        Returns:
            The same error, so a call site reads ``raise self._fail(...) from None``
            and the record and the exception can never drift apart.

        Failure modes: none.
        """
        self._log_attempt(
            "error",
            method=error.method,
            route=error.route,
            status=status,
            latency_ms=latency_ms,
            corr_id=corr_id,
            attempt=attempt,
            error_code=error.code,
            outcome="error",
            monitor_id=monitor_id,
            retry_after_s=retry_after_s,
        )
        return error

    def _log_attempt(
        self,
        level: str,
        *,
        method: str,
        route: str,
        latency_ms: int,
        corr_id: str,
        attempt: int,
        error_code: str | None,
        outcome: str,
        status: int | None = None,
        monitor_id: str | None = None,
        retry_after_s: int | None = None,
    ) -> None:
        """Emit the one structured record of an attempt (§4.8.3).

        Args:
            level: ``"debug"`` (success), ``"warning"`` (will retry) or ``"error"``.
            method: the HTTP method.
            route: the route without query string.
            latency_ms: the attempt's wall time.
            corr_id: the request correlation id.
            attempt: the 1-based attempt number.
            error_code: the §4.4.2 code, or ``None`` on success.
            outcome: ``"ok"``, ``"retry"`` or ``"error"``.
            status: the HTTP status, or ``None`` for a transport failure.
            monitor_id: Studio's correlation id, logged as ``studio_monitor_id``.
            retry_after_s: the hint Studio sent, when there is one.

        Returns:
            ``None``.

        Failure modes: none; the logger redacts and never raises. No header, body or
        token is passed here by construction.
        """
        payload: dict[str, Any] = {
            "method": method,
            "route": route,
            "attempt": attempt,
            "latency_ms": latency_ms,
            "corr_id": corr_id,
            "outcome": outcome,
            "error_code": error_code,
        }
        if status is not None:
            payload["status"] = status
        if monitor_id is not None:
            payload["studio_monitor_id"] = monitor_id
        if retry_after_s is not None:
            payload["retry_after_s"] = retry_after_s
        if level == "error":
            self._log.error(_EVENT, **payload)
        elif level == "warning":
            self._log.warning(_EVENT, **payload)
        else:
            self._log.debug(_EVENT, **payload)


def _default_rand() -> float:
    """Return a uniform jitter value in ``[0, 1)`` (the production jitter source)."""
    return random.random()
