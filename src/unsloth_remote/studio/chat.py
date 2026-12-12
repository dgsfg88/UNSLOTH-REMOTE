"""OpenAI-compatible chat: one completion, one SSE stream, close-to-cancel (task P4-3).

The only chat path in Unsloth Remote. It sends ``POST /v1/chat/completions`` twice —
once with ``stream=false`` for a whole answer and once with ``stream=true`` for deltas —
and it does nothing else: no tool loop, no MCP, no model load/unload, no ``/v1/responses``
or ``/v1/messages`` (``docs/STUDIO_API.md`` §3.3, §8).

Verified contract facts used (``STUDIO_API`` evidence ids in brackets)

* §4.1 (E10/E11) — ``model`` is **informational**: the resident model answers, and the
  first call after Studio start may *auto-load* that id (7.2 s observed). A downloaded id
  therefore answers; an unknown one is a ``404`` with ``error.code == "model_not_found"``,
  which is the only case mapped away from route drift (:class:`.errors.StudioError`).
* §4.2 (E11) — the non-streaming shape is ``{id, object, created, model, choices[0]
  {message{content, refusal, reasoning_content, tool_calls, audio}, finish_reason},
  usage{prompt_tokens, completion_tokens, total_tokens, *_details}}``. ``usage`` is always
  present there; ``content`` may be ``null``.
* §4.3 (E13/E14/E19) — the stream is ``text/event-stream``; every frame is one
  ``data: <json>`` line plus **one blank line**; no ``event:``/``id:`` lines; the first
  frame carries only ``delta.role``; the terminal chat frame carries ``finish_reason``;
  ``data: [DONE]`` follows it. A usage chunk exists **only** with
  ``stream_options.include_usage`` and has ``choices: []`` plus ``usage`` (and
  ``timings``) and arrives *before* ``[DONE]``. ``x-unsloth-monitor-id`` is per-request.
* §4.4 (E15) — closing the HTTP connection stops generation; there is **no** verified
  cancel route for this path (``POST /api/inference/cancel`` and ``cancel_id`` are
  declared but unexercised), so :meth:`ChatStream.aclose` is the whole cancel operation.
* §6.2 of ``docs/MCP_TOOLS.md`` — ``stream: true`` without ``X-Unsloth-Events: 1`` is
  rejected with a ``400`` as soon as Studio would have to ask the client something, so the
  header is sent on every stream request (value exactly ``"1"``).

Phone-chat policy (``docs/INTERFACES.md`` Q-4.8, FROZEN-2.0)

The phone path is **transport, not a tool loop**. Every request carries
``mcp_enabled: false`` and never carries ``tools``/``tool_choice``/``enable_tools``
(``STUDIO_API`` §9.2: ``enable_tools`` omitted is off). ``ChatRequest.mcp_enabled=True``
is refused instead of silently downgraded, because turning it on is a recorded contract
change (``INTERFACES`` §4.9.1 V-1) and would additionally require the streaming event
channel on every call. ``permission_mode="full"`` is refused (SR-39: it needs
``UNSLOTH_STUDIO_ALLOW_API_FULL_ACCESS`` and disables the sandbox).

Types

``ChatMessage``/``ChatRequest``/``ChatResult``/``ChatChunk``/``TokenUsage`` are the frozen
carriers of ``INTERFACES`` §4.2.4 and are **re-exported** here, not redefined, so a caller
imports them from either module and gets one type. :class:`ChatDelta` is new and local: the
parsed content of one SSE frame (role, text piece, finish reason, usage) before it becomes
a :class:`ChatChunk`; it also records the frame's ``id``/``model`` so the final
:class:`ChatResult` can carry them.

Known limit (change request for the orchestrator): the frozen :class:`ChatResult` has no
field for Studio's ``created`` epoch, so :func:`_parse_completion` validates that key and
then drops it. Adding ``created`` needs an ``INTERFACES`` §4.2.4 change note.

Streaming framing and failure behaviour

:meth:`StudioChat.stream` returns a :class:`ChatStream` that is opened lazily, so the
method itself is synchronous (the frozen protocol is ``def stream(...) ->
AsyncIterator[ChatChunk]``) and a caller can cancel before the first byte. Frames are
parsed incrementally: bytes are decoded by :class:`.api_client.StudioStream.aiter_lines`
(UTF-8 safe across chunk boundaries, line and total caps enforced) and reassembled here on
blank-line boundaries. A frame whose payload is not a JSON object, whose ``choices`` is not
an array, or whose ``delta``/``content``/``finish_reason``/``usage`` has the wrong type is
``studio_stream_error`` (``reason=payload_invalid``); a stream that ends without
``[DONE]`` is ``studio_stream_error`` (``reason=stream_interrupted``); accumulated text
over :data:`DEFAULT_MAX_CONTENT_CHARS` is ``studio_stream_error``
(``reason=stream_too_large``). No error carries a body, a header or the credential, and
``asyncio.CancelledError`` is never converted (cancelling the consuming task closes the
connection through the ``finally`` block, which is exactly the documented cancel).
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass
from json import JSONDecodeError
from json import loads as json_loads
from typing import TYPE_CHECKING, Any, Final, cast

from unsloth_remote.config import StudioSettings
from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.monitoring.logging import ComponentLogger, get_logger
from unsloth_remote.monitoring.logging import context as log_context
from unsloth_remote.ports import (
    ChatChunk,
    ChatMessage,
    ChatRequest,
    ChatResult,
    LoadedModel,
    Origin,
    TokenUsage,
)

from .api_client import StudioClient, StudioResponse, StudioStream
from .errors import (
    INTERNAL,
    REASON_PAYLOAD_INVALID,
    REASON_STREAM_INTERRUPTED,
    REASON_STREAM_OVERSIZE,
    STREAM_ERROR,
    StudioError,
)
from .models import StudioModels

if TYPE_CHECKING:  # pragma: no cover - typing only
    from unsloth_remote.ports import StudioChatClient

__all__ = [
    "CHAT_ROUTE",
    "DEFAULT_MAX_CONTENT_CHARS",
    "EVENTS_HEADER",
    "EVENTS_HEADER_VALUE",
    "MODEL_NOT_FOUND_CODE",
    "ROLES",
    "SSE_DONE",
    "SSE_MEDIA_TYPE",
    "ChatChunk",
    "ChatDelta",
    "ChatMessage",
    "ChatRequest",
    "ChatResult",
    "ChatStream",
    "SseFrameDecoder",
    "StudioChat",
    "StudioNoModelError",
    "TokenUsage",
]

#: §3.3/§4.2: the one chat route, OpenAI-compatible, Bearer-authenticated.
CHAT_ROUTE: Final[str] = "/v1/chat/completions"

#: §4.3 (E19): the response media type of a streamed answer.
SSE_MEDIA_TYPE: Final[str] = "text/event-stream"

#: §4.3: the terminal data payload. It is **not** JSON and must never be parsed.
SSE_DONE: Final[str] = "[DONE]"

#: ``MCP_TOOLS`` §6.2: ``UI_EVENTS_HEADER``; the value must be exactly ``"1"``.
EVENTS_HEADER: Final[str] = "X-Unsloth-Events"
EVENTS_HEADER_VALUE: Final[str] = "1"

#: §4.1: ``error.code`` that distinguishes "model not downloaded" from route drift.
MODEL_NOT_FOUND_CODE: Final[str] = "model_not_found"

#: The roles this path sends. ``tool`` arrives with the P4-5/P7 tool loop, not here.
ROLES: Final[frozenset[str]] = frozenset({"system", "user", "assistant"})

#: Cap on the text accumulated for one :class:`ChatResult`. No ``studio.*`` key exists for
#: it (§4.5.3), and a caller that only forwards deltas never accumulates at all; 2 M chars
#: is far above any verified answer (43 frames, 8.5 kB, E13) and still bounds memory.
DEFAULT_MAX_CONTENT_CHARS: Final[int] = 2_000_000

#: Sent on every stream request. ``X-Unsloth-Events`` is the confirm-gate event channel,
#: and ``Accept`` is the §4.5 client obligation for an SSE request.
_STREAM_HEADERS: Final[dict[str, str]] = {
    "Accept": SSE_MEDIA_TYPE,
    "Content-Type": "application/json",
    EVENTS_HEADER: EVENTS_HEADER_VALUE,
}

#: Event name of this module's own record; the per-attempt record is ``studio.request``.
_EVENT: Final[str] = "studio.chat"


# --------------------------------------------------------------------------- #
# Types
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class ChatDelta:
    """The parsed content of one SSE data frame (``STUDIO_API`` §4.3).

    Attributes:
        role: ``delta.role`` when the frame carried one (the first frame carries only
            ``"assistant"``), otherwise ``None``.
        content: the text piece of this frame, ``""`` when it carried none.
        finish_reason: ``choices[0].finish_reason`` on the terminal chat frame, otherwise
            ``None`` (``"stop"``, ``"length"`` … are llama.cpp stop reasons, §4.3).
        usage: the token counts of a usage chunk (only with
            ``stream_options.include_usage``), otherwise ``None``.
        created_id: the frame's ``id`` (``chatcmpl-`` + 12 hex) when present. Kept so the
            final :class:`ChatResult` can report it without a second parse.
        model_id: the frame's ``model`` echo when present.

    Failure modes: none; the type is a frozen value and never raises.
    """

    role: str | None = None
    content: str = ""
    finish_reason: str | None = None
    usage: TokenUsage | None = None
    created_id: str | None = None
    model_id: str | None = None


class _DoneFrame:
    """Internal marker for the terminal ``data: [DONE]`` payload."""

    __slots__ = ()


_DONE: Final[_DoneFrame] = _DoneFrame()


class StudioNoModelError(UnslothRemoteError):
    """Studio answered ``404 model_not_found`` for the id we asked for (§4.4.2).

    This is the remote twin of :class:`~unsloth_remote.studio.models.UnknownModelError`
    (a local catalog miss): Studio scanned its catalog and reported that the id is not
    downloaded (``STUDIO_API`` §4.1). Terminal — the owner must pick a downloaded model.

    Inputs:
        model_id: the id we sent; it comes from our own configuration, never from a
            response body.
        corr_id: the correlation id of the triggering request (§4.4.3).

    Outputs: a ``studio_no_model`` error with the fixed §4.4.2 sentence, whose ``{id}``
    placeholder renders the id. No response body, header or credential is stored.

    Failure modes: none.
    """

    retryable = False

    def __init__(self, model_id: str, *, corr_id: str | None = None) -> None:
        super().__init__(
            "studio_no_model",
            message="Studio has no downloaded model with this id",
            corr_id=corr_id,
            context={"id": model_id},
        )
        self.model_id = model_id


# --------------------------------------------------------------------------- #
# SSE parsing (pure; no I/O, no Studio context)
# --------------------------------------------------------------------------- #


class _ShapeError(Exception):
    """Internal marker: an untrusted payload did not have the verified shape.

    The message is written by this module, never derived from the body, so it cannot
    smuggle upstream text into an error or a log line.
    """


class _Oversize(_ShapeError):
    """Internal marker: the accumulated answer exceeded :data:`DEFAULT_MAX_CONTENT_CHARS`."""


def _object(payload: Any) -> dict[str, Any]:
    """Return a JSON object, or mark the payload invalid."""
    if not isinstance(payload, dict):
        raise _ShapeError("the payload is not a JSON object")
    return payload


def _optional_str(source: dict[str, Any], key: str) -> str | None:
    """Read an optional string field; a wrong type is shape drift, not a value."""
    value = source.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _ShapeError(f"'{key}' is not a string")
    return value


def _optional_int(source: dict[str, Any], key: str) -> int | None:
    """Read an optional integer field; ``bool`` is rejected even though it is an ``int``."""
    value = source.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise _ShapeError(f"'{key}' is not an integer")
    return value


def _usage(value: Any) -> TokenUsage | None:
    """Parse a Studio ``usage`` object into :class:`TokenUsage` (§4.2/§4.3).

    Args:
        value: the raw ``usage`` value, ``None`` when the frame/body had none.

    Returns:
        The three counts, or ``None`` when there is no usage object. The verified objects
        always carry ``prompt_tokens``, ``completion_tokens`` and ``total_tokens``; the
        ``*_details`` and ``timings`` members are ignored.

    Raises:
        _ShapeError: ``usage`` is not an object, or a count is missing, negative or not an
            integer.

    Failure modes: none beyond the documented raise; nothing is copied out of the object.
    """
    if value is None:
        return None
    body = _object(value)
    counts: list[int] = []
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        raw = body.get(key)
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            raise _ShapeError(f"usage.{key} is not a non-negative integer")
        counts.append(raw)
    return TokenUsage(prompt=counts[0], completion=counts[1], total=counts[2])


def _parse_frame(text: str) -> ChatDelta | None:
    """Parse one ``data:`` payload of a streamed answer.

    Args:
        text: the payload with the ``data:`` prefix removed and blank lines joined.

    Returns:
        A :class:`ChatDelta` for a chat chunk or a usage chunk, or ``None`` for a
        well-formed frame that carries neither (e.g. an ``X-Unsloth-Events`` control
        frame — **UNVERIFIED**: no control frame was observed on this path, so any frame
        without ``choices`` is skipped rather than guessed at).

    Raises:
        _ShapeError: the payload is not JSON, is not an object, or has a member the
            verified shape forbids (``choices`` not an array, ``delta`` not an object,
            ``content``/``finish_reason``/``role`` not a string, ``usage`` malformed).

    Failure modes: none beyond the documented raise; no body text is kept.
    """
    try:
        payload = json_loads(text)
    except (JSONDecodeError, UnicodeDecodeError, ValueError):
        raise _ShapeError("an SSE data frame is not JSON") from None
    body = _object(payload)
    usage = _usage(body.get("usage"))
    created_id = _optional_str(body, "id")
    model_id = _optional_str(body, "model")
    choices = body.get("choices")
    if choices is None:
        return ChatDelta(usage=usage, created_id=created_id, model_id=model_id) if usage else None
    if not isinstance(choices, list):
        raise _ShapeError("'choices' is not an array")
    if not choices:
        # The verified usage chunk: choices [] plus usage (E14).
        return ChatDelta(usage=usage, created_id=created_id, model_id=model_id) if usage else None
    choice = _object(choices[0])
    delta = choice.get("delta")
    if delta is not None and not isinstance(delta, dict):
        raise _ShapeError("'delta' is not an object")
    content = ""
    role: str | None = None
    if delta is not None:
        role = _optional_str(delta, "role")
        raw_content = delta.get("content")
        if raw_content is not None:
            if not isinstance(raw_content, str):
                raise _ShapeError("'delta.content' is not a string")
            content = raw_content
    finish_reason = _optional_str(choice, "finish_reason")
    return ChatDelta(
        role=role,
        content=content,
        finish_reason=finish_reason,
        usage=usage,
        created_id=created_id,
        model_id=model_id,
    )


class SseFrameDecoder:
    """Incremental parser for Studio's SSE framing (``STUDIO_API`` §4.3, §4.5).

    Feed it one **line** at a time (blank lines included) as produced by
    :meth:`~unsloth_remote.studio.api_client.StudioStream.aiter_lines`, and it returns the
    chat frame that a blank line completed. Nothing is buffered across frames: a frame is
    parsed as soon as its terminating blank line arrives.

    Args:
        None.

    Outputs:
        :meth:`feed` returns a :class:`ChatDelta`, the internal done marker, or ``None``.

    Failure modes: :meth:`feed` raises the private ``_ShapeError`` (mapped to
    ``studio_stream_error`` by :class:`ChatStream`), never a body value. The decoder keeps
    no reference to the response, the route or the credential.
    """

    __slots__ = ("_data", "_done")

    def __init__(self) -> None:
        self._data: list[str] = []
        self._done = False

    @property
    def done(self) -> bool:
        """``True`` once ``data: [DONE]`` was seen; everything after it is ignored."""
        return self._done

    def feed(self, line: str) -> ChatDelta | _DoneFrame | None:
        """Consume one line and return whatever it completed.

        Args:
            line: one line **without** its terminator; ``""`` is the frame boundary.

        Returns:
            ``None`` while a frame is incomplete (a ``data:`` line, a ``:`` keep-alive
            comment, ``event:``/``id:``/``retry:`` or any other field line, or a blank line
            that completed nothing), a :class:`ChatDelta` for a completed chat frame, or
            the internal done marker for ``data: [DONE]``.

        Raises:
            _ShapeError: a completed frame is malformed (see :func:`_parse_frame`), or a
                line is neither blank, a comment, a field nor a ``data:`` frame.

        Failure modes: after ``[DONE]`` every line is ignored and no further frame is
        parsed, so a hostile tail cannot become text.
        """
        if self._done:
            return None
        if line == "":
            return self._flush()
        if line.startswith("data:"):
            value = line[5:]
            self._data.append(value[1:] if value.startswith(" ") else value)
            return None
        if line.startswith(":"):
            return None
        if ":" in line:
            # event:/id:/retry: or an unknown field: valid SSE, not part of our contract.
            return None
        raise _ShapeError("an SSE line is neither blank, a field, nor a data frame")

    def _flush(self) -> ChatDelta | _DoneFrame | None:
        """Complete the pending frame at a blank line (nothing pending means nothing)."""
        if not self._data:
            return None
        payload = "\n".join(self._data)
        self._data.clear()
        if not payload.strip():
            # An empty payload carries no frame; a keep-alive must not fail the turn.
            return None
        if payload.strip() == SSE_DONE:
            self._done = True
            return _DONE
        return _parse_frame(payload)


# --------------------------------------------------------------------------- #
# Streaming handle
# --------------------------------------------------------------------------- #


class ChatStream:
    """One live streamed answer; :meth:`aclose` is the cancel operation (§4.4).

    Built by :meth:`StudioChat.stream` and opened lazily on the first
    ``__anext__``/``__aenter__``, so constructing it performs no I/O and cancelling before
    the first byte is free. Use it as an async iterator **or** (preferred) as an
    ``async with`` block, which always closes the connection:

    ``async with chat.stream(req, origin=origin) as stream: async for chunk in stream: …``

    Attributes (read-only properties): ``corr_id``, ``monitor_id``, ``model_id``,
    ``thread_id``, ``closed``, ``completed``, ``result``, ``content_chars``.

    Failure modes: iteration raises ``studio_stream_error`` for a broken connection, a
    malformed frame, an answer over the cap, or a stream that ends without ``[DONE]``;
    any non-2xx answer to the request itself raises the ordinary :class:`StudioError`
    taxonomy (or :class:`StudioNoModelError`) on the first step. Propagates
    :class:`asyncio.CancelledError` untouched, and the ``finally`` block still closes the
    response. No background task is created, so nothing can be leaked.
    """

    __slots__ = (
        "_body",
        "_chars",
        "_chunks",
        "_client",
        "_closed",
        "_completed",
        "_content",
        "_corr_id",
        "_created_id",
        "_decoder",
        "_ended",
        "_finish_reason",
        "_handle",
        "_log",
        "_max_content_chars",
        "_model_id",
        "_monitor_id",
        "_owner",
        "_read_timeout_s",
        "_req",
        "_result",
        "_status",
        "_usage",
    )

    def __init__(
        self,
        client: StudioClient,
        req: ChatRequest,
        *,
        body: dict[str, Any],
        origin: Origin,
        read_timeout_s: float,
        logger: ComponentLogger,
        max_content_chars: int,
        owner: StudioChat,
    ) -> None:
        self._client = client
        self._req = req
        self._body = body
        self._corr_id = origin.corr_id
        self._read_timeout_s = read_timeout_s
        self._log = logger
        self._max_content_chars = max_content_chars
        self._owner = owner
        self._decoder = SseFrameDecoder()
        self._chunks: AsyncGenerator[ChatChunk, None] | None = None
        self._handle: StudioStream | None = None
        self._status: int | None = None
        self._monitor_id: str | None = None
        self._model_id: str | None = None
        self._created_id: str | None = None
        self._content: list[str] = []
        self._chars = 0
        self._finish_reason: str | None = None
        self._usage: TokenUsage | None = None
        self._closed = False
        self._completed = False
        self._ended = False
        self._result: ChatResult | None = None

    # -- introspection ------------------------------------------------------ #

    @property
    def corr_id(self) -> str:
        """The correlation id of the triggering :class:`~unsloth_remote.ports.Origin`."""
        return self._corr_id

    @property
    def monitor_id(self) -> str | None:
        """Studio's ``x-unsloth-monitor-id``, once the response headers arrived."""
        return self._monitor_id

    @property
    def model_id(self) -> str:
        """The id the answer reports, falling back to the requested one (it is advisory)."""
        return self._model_id or self._req.model_id

    @property
    def thread_id(self) -> str | None:
        """The Studio ``thread_id`` this stream was opened for, when it had one."""
        return self._req.thread_id

    @property
    def closed(self) -> bool:
        """``True`` once this handle (and the connection) has been closed."""
        return self._closed

    @property
    def completed(self) -> bool:
        """``True`` only when the answer ended with ``[DONE]`` and a result was built."""
        return self._completed

    @property
    def result(self) -> ChatResult | None:
        """The assembled result, or ``None`` until the terminal frame arrived."""
        return self._result

    @property
    def content_chars(self) -> int:
        """How many content characters have been accumulated so far."""
        return self._chars

    # -- iteration ---------------------------------------------------------- #

    def __aiter__(self) -> ChatStream:
        """Return this handle (it is its own iterator)."""
        return self

    async def __anext__(self) -> ChatChunk:
        """Return the next delta chunk, or stop at a normal end.

        Raises:
            StudioError: ``studio_stream_error`` for a broken, malformed or truncated
                answer; :class:`StudioNoModelError` on the request itself.
            StopAsyncIteration: the answer ended with ``[DONE]``, or the handle was closed
                before/while iterating (cancellation is not an error).
        """
        if self._closed and self._chunks is None:
            raise StopAsyncIteration
        if self._chunks is None:
            self._chunks = self._run()
        return await self._chunks.__anext__()

    async def __aenter__(self) -> ChatStream:
        """Enter the block, opening the request so a failure surfaces here."""
        await self._open()
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        """Leave the block, always closing the connection (the cancel path)."""
        await self.aclose()
        return False

    async def aclose(self) -> None:
        """Close the connection and release the reader. Idempotent, never raises.

        This is the **whole** cancellation mechanism for this route: closing the stream
        stops generation on Studio's side (``STUDIO_API`` §4.4, E15) and no
        ``/api/inference/cancel`` call is made (that route is unverified).

        Returns:
            ``None`` once the response is closed and the reader is released.

        Failure modes: an error while closing a broken stream is swallowed so it cannot
        mask the real failure; :class:`asyncio.CancelledError` still propagates.
        """
        self._closed = True
        chunks = self._chunks
        if chunks is not None:
            try:
                await chunks.aclose()
            except RuntimeError:  # pragma: no cover - "already running" guard
                pass
        await self._close_handle()
        self._owner._forget(self)

    # -- internals ---------------------------------------------------------- #

    async def _open(self) -> StudioStream:
        """Send the streaming request once and return the live handle.

        Raises:
            StudioError: the ordinary typed taxonomy for a non-2xx answer.
            StudioNoModelError: the ``404 model_not_found`` case (§4.1).
        """
        if self._handle is not None:
            return self._handle
        if self._closed:
            raise RuntimeError("the chat stream is closed")
        try:
            handle = await self._client.stream(
                "POST",
                CHAT_ROUTE,
                json=self._body,
                headers=_STREAM_HEADERS,
                read_timeout_s=self._read_timeout_s,
                corr_id=self._corr_id,
            )
        except StudioError as exc:
            raise _translate(exc, self._req.model_id) from None
        self._handle = handle
        self._status = handle.status
        self._monitor_id = handle.monitor_id
        self._owner._remember(self)
        return handle

    async def _close_handle(self) -> None:
        """Close the live response, if one was opened."""
        handle = self._handle
        if handle is not None:
            await handle.aclose()

    async def _run(self) -> AsyncGenerator[ChatChunk, None]:
        """Open the request, parse frames and yield one chunk per informative frame."""
        with log_context(corr_id=self._corr_id):
            try:
                handle = await self._open()
                # ``aiter_lines`` is an async generator at runtime (it is declared as an
                # AsyncIterator), and this method owns closing it on every exit path.
                lines = cast("AsyncGenerator[str, None]", handle.aiter_lines())
                async with aclosing(lines):
                    async for line in lines:
                        frame = self._decoder.feed(line)
                        if frame is None:
                            continue
                        if isinstance(frame, _DoneFrame):
                            self._ended = True
                            break
                        chunk = self._absorb(frame)
                        if chunk is not None:
                            yield chunk
                    if not self._ended:
                        # A body without a final blank line still gets one flush.
                        tail = self._decoder.feed("")
                        if isinstance(tail, _DoneFrame):
                            self._ended = True
                        elif tail is not None:
                            chunk = self._absorb(tail)
                            if chunk is not None:
                                yield chunk
                    if not self._ended:
                        raise self._stream_error(
                            REASON_STREAM_INTERRUPTED,
                            "the answer stream ended without [DONE]",
                        )
                    self._result = self._build_result()
                    self._completed = True
                    self._logged_completion()
            except _Oversize as exc:
                raise self._stream_error(REASON_STREAM_OVERSIZE, str(exc)) from None
            except _ShapeError as exc:
                raise self._stream_error(REASON_PAYLOAD_INVALID, str(exc)) from None
            finally:
                await self._close_handle()

    def _absorb(self, frame: ChatDelta) -> ChatChunk | None:
        """Fold one frame into the running result and return the chunk to yield.

        Args:
            frame: the parsed frame.

        Returns:
            A :class:`ChatChunk` when the frame carried text, a finish reason or usage;
            ``None`` for a role-only frame, which is not a delta.

        Raises:
            _Oversize: the accumulated text passed :data:`DEFAULT_MAX_CONTENT_CHARS`.
        """
        if frame.model_id is not None:
            self._model_id = frame.model_id
        if frame.created_id is not None:
            self._created_id = frame.created_id
        if frame.finish_reason is not None:
            self._finish_reason = frame.finish_reason
        if frame.usage is not None:
            self._usage = frame.usage
        if frame.content:
            self._chars += len(frame.content)
            if self._chars > self._max_content_chars:
                raise _Oversize(
                    f"the streamed answer exceeded {self._max_content_chars} characters"
                )
            self._content.append(frame.content)
        if not frame.content and frame.finish_reason is None and frame.usage is None:
            return None
        return ChatChunk(
            delta_text=frame.content,
            finish_reason=frame.finish_reason,
            usage=frame.usage,
            monitor_id=self._monitor_id,
        )

    def _build_result(self) -> ChatResult:
        """Assemble the final :class:`ChatResult` from the accumulated frames."""
        return ChatResult(
            content="".join(self._content),
            finish_reason=self._finish_reason,
            usage=self._usage,
            model_id=self.model_id,
            monitor_id=self._monitor_id,
            created_id=self._created_id,
        )

    def _stream_error(self, reason: str, message: str) -> StudioError:
        """Build the terminal ``studio_stream_error`` for this stream."""
        return StudioError(
            STREAM_ERROR,
            method="POST",
            route=CHAT_ROUTE,
            status=self._status,
            corr_id=self._corr_id,
            reason=reason,
            message=message,
        )

    def _logged_completion(self) -> None:
        """Emit the one DEBUG record of a completed stream (counts only, never text)."""
        self._log.debug(
            _EVENT,
            stream=True,
            outcome="ok",
            route=CHAT_ROUTE,
            corr_id=self._corr_id,
            studio_monitor_id=self._monitor_id,
            chunks=len(self._content),
            content_chars=self._chars,
            usage_total=None if self._usage is None else self._usage.total,
        )


# --------------------------------------------------------------------------- #
# The chat service
# --------------------------------------------------------------------------- #


class StudioChat:
    """Non-streaming and streaming chat over one :class:`StudioClient` (§4.2.4).

    Args:
        client: the shared Studio transport (P4-1): auth, timeouts, capped bodies, the
            typed §4.4.2 errors and the ``x-unsloth-monitor-id`` capture.
        settings: the same frozen ``studio.*`` section the client was built from. Read for
            one value only, ``chat_first_token_timeout_s`` (§4.2.4: a first call may
            auto-load a model, so the read budget is load-scale), and used to build
            :class:`~unsloth_remote.studio.models.StudioModels` when it is not injected.
            ``mcp_enabled_in_chat`` is not read because config validation refuses ``true``;
            :func:`_request_body` sends ``mcp_enabled: false`` unconditionally (Q-4.8).
        logger: the component logger; defaults to ``get_logger("studio")``.
        models: the read-only model service used by :meth:`loaded_models`; built on the
            same client when omitted.
        max_content_chars: cap on the text accumulated for one streamed result.

    Outputs:
        An object with the four frozen methods (``complete``, ``stream``, ``cancel``,
        ``loaded_models``) plus the P4-3 aliases ``chat``/``stream_chat``. It owns no
        connection, no cache and no task.

    Failure modes:
        :meth:`complete` and :meth:`stream` raise only the Studio taxonomy,
        :class:`StudioNoModelError`, :class:`ValueError` for a request this path may not
        send (§4.2.1 programming error) or :class:`~unsloth_remote.config.ConfigError`
        never — the client already refused to exist without a key.
        :class:`asyncio.CancelledError` propagates untouched.
    """

    def __init__(
        self,
        client: StudioClient,
        settings: StudioSettings,
        *,
        logger: ComponentLogger | None = None,
        models: StudioModels | None = None,
        max_content_chars: int = DEFAULT_MAX_CONTENT_CHARS,
    ) -> None:
        if int(max_content_chars) < 1:
            raise ValueError("max_content_chars must be >= 1")
        self._client = client
        self._log = logger if logger is not None else get_logger("studio")
        self._models = models if models is not None else StudioModels(client, settings)
        self._max_content_chars = int(max_content_chars)
        self._first_token_timeout_s = float(settings.chat_first_token_timeout_s)
        self._streams: set[ChatStream] = set()

    @property
    def first_token_timeout_s(self) -> float:
        """Read budget for one chat request (§4.2.4, default 600 s)."""
        return self._first_token_timeout_s

    def __repr__(self) -> str:
        """Render a safe ``repr``: base URL and budget, never the key."""
        return (
            f"<StudioChat base_url={self._client.base_url!r} "
            f"first_token_timeout_s={self._first_token_timeout_s:g} "
            f"open_streams={len(self._streams)}>"
        )

    # -- non-streaming ------------------------------------------------------ #

    async def complete(self, req: ChatRequest, *, origin: Origin) -> ChatResult:
        """Send one non-streaming completion (``POST /v1/chat/completions``, §4.2).

        Args:
            req: the request; ``messages``/``model_id`` are required, every parameter is
                optional, and ``mcp_enabled`` must stay ``false`` (Q-4.8).
            origin: the triggering :class:`~unsloth_remote.ports.Origin`; its ``corr_id``
                becomes the correlation id of this request (§4.4.3).

        Returns:
            A :class:`ChatResult` with the answer text, ``finish_reason``, usage, the
            echoed model id, ``x-unsloth-monitor-id`` and the ``chatcmpl-`` id.

        Raises:
            ValueError: the request is one this path may not send (empty messages, an
                unknown role, ``mcp_enabled=True``, ``permission_mode="full"``, an image or
                artifact reference before P5, an out-of-range parameter). Raised before any
                I/O.
            StudioNoModelError: Studio answered ``404 model_not_found`` (§4.1).
            StudioError: any other typed failure — ``studio_auth_rejected`` (401/403),
                ``studio_route_missing`` (404/405/410), ``studio_validation`` (400/422),
                ``studio_conflict``/``studio_busy`` (409/429/503), ``studio_timeout``,
                ``studio_unavailable``, or ``internal``/``payload_invalid`` when the 2xx
                body does not match the verified shape.

        Failure modes: a POST is never retried (not idempotent), so a failed turn leaves
        nothing in flight; no response body, header or credential is copied into an error.
        """
        body = _request_body(req, stream=False)
        with log_context(corr_id=origin.corr_id):
            try:
                response = await self._client.post(
                    CHAT_ROUTE,
                    json=body,
                    read_timeout_s=self._first_token_timeout_s,
                    corr_id=origin.corr_id,
                )
            except StudioError as exc:
                raise _translate(exc, req.model_id) from None
            result = _parse_completion(response, req.model_id)
            self._logged_completion(
                corr_id=origin.corr_id,
                monitor_id=response.monitor_id,
                result=result,
            )
            return result

    async def chat(self, req: ChatRequest, *, origin: Origin) -> ChatResult:
        """Alias of :meth:`complete` (the P4-3 brief calls it ``chat()``)."""
        return await self.complete(req, origin=origin)

    # -- streaming ---------------------------------------------------------- #

    def stream(self, req: ChatRequest, *, origin: Origin) -> ChatStream:
        """Open a streamed completion; close the handle to cancel (``STUDIO_API`` §4.4).

        The request is validated here (synchronously, so a bad request fails before any
        I/O) and sent on the first ``__anext__``/``__aenter__``. Use it as
        ``async with chat.stream(req, origin=origin) as stream:`` so the connection is
        always closed.

        Args:
            req: the request; ``stream`` on the carrier is ignored — this method always sets
                ``stream: true``, and ``stream_options.include_usage`` follows
                ``req.include_usage``.
            origin: the triggering origin; its ``corr_id`` is propagated.

        Returns:
            A :class:`ChatStream` yielding :class:`ChatChunk` deltas and exposing
            ``.result`` once ``[DONE]`` arrived.

        Raises:
            ValueError: the request is one this path may not send (see :meth:`complete`).

        Failure modes: request-level failures surface on the first iteration; a mid-stream
        break is ``studio_stream_error`` and is never auto-retried.
        """
        body = _request_body(req, stream=True)
        return ChatStream(
            self._client,
            req,
            body=body,
            origin=origin,
            read_timeout_s=self._first_token_timeout_s,
            logger=self._log,
            max_content_chars=self._max_content_chars,
            owner=self,
        )

    def stream_chat(self, req: ChatRequest, *, origin: Origin) -> ChatStream:
        """Alias of :meth:`stream` (the P4-3 brief calls it ``stream_chat()``)."""
        return self.stream(req, origin=origin)

    # -- cancel / state ----------------------------------------------------- #

    async def cancel(self, thread_id: str) -> None:
        """Close every stream this client opened for ``thread_id``.

        Closing the connection is the only verified cancellation (``STUDIO_API`` §4.4,
        E15); ``POST /api/inference/cancel`` and ``cancel_id`` are unverified and are never
        called. A stream whose request did not carry ``thread_id`` cannot be addressed this
        way — the caller closes that handle itself.

        Args:
            thread_id: the Studio ``thread_id`` the streams were opened with.

        Returns:
            ``None``; nothing to cancel is a normal outcome.

        Failure modes: never raises for "nothing to cancel", and per-handle close errors are
        swallowed by :meth:`ChatStream.aclose`. Propagates
        :class:`asyncio.CancelledError`.
        """
        for stream in tuple(self._streams):
            if stream.thread_id == thread_id:
                await stream.aclose()

    async def loaded_models(self, *, corr_id: str | None = None) -> tuple[LoadedModel, ...]:
        """Return the resident models (``GET /api/inference/loaded-models``, §3.2).

        Args:
            corr_id: an optional correlation id; the client mints one when ``None``.

        Returns:
            The typed resident rows; empty when Studio is up with no model loaded.

        Raises:
            StudioError: the read failed (see
                :meth:`~unsloth_remote.studio.models.StudioModels.loaded_models`).

        Failure modes: this route does not report capability flags, so they stay ``None``.
        """
        return await self._models.loaded_models(corr_id=corr_id)

    # -- stream registry (used by ``cancel`` and the ``repr``) -------------- #

    def _remember(self, stream: ChatStream) -> None:
        """Register an opened stream so :meth:`cancel` can address it."""
        self._streams.add(stream)

    def _forget(self, stream: ChatStream) -> None:
        """Drop a closed stream from the registry (idempotent)."""
        self._streams.discard(stream)

    # -- logging ------------------------------------------------------------ #

    def _logged_completion(
        self,
        *,
        corr_id: str,
        monitor_id: str | None,
        result: ChatResult,
    ) -> None:
        """Emit the one DEBUG record of a completed completion (counts only, never text)."""
        self._log.debug(
            _EVENT,
            stream=False,
            outcome="ok",
            route=CHAT_ROUTE,
            corr_id=corr_id,
            studio_monitor_id=monitor_id,
            content_chars=len(result.content),
            usage_total=None if result.usage is None else result.usage.total,
        )


# --------------------------------------------------------------------------- #
# Request body (validated; the only place a payload field is chosen)
# --------------------------------------------------------------------------- #


def _request_body(req: ChatRequest, *, stream: bool) -> dict[str, Any]:
    """Build the ``ChatCompletionRequest`` body this module is allowed to send.

    Args:
        req: the frozen carrier.
        stream: ``True`` for the SSE path (sets ``stream: true`` and, when requested,
            ``stream_options.include_usage``).

    Returns:
        The JSON body: ``model``, ``messages``, ``stream`` and ``mcp_enabled: false``, plus
        the optional sampling fields that were set. It never contains ``tools``,
        ``tool_choice`` or ``enable_tools`` (``STUDIO_API`` §9.2: omitted is off).
        ``include_usage`` only applies when ``stream`` is true; a non-streaming answer
        reports usage unconditionally (E11).

    Raises:
        ValueError: empty ``messages``, an empty/non-string ``model_id``, a role outside
            :data:`ROLES`, a non-string message ``content``, ``mcp_enabled=True``
            (Q-4.8 contract change), ``permission_mode="full"`` (SR-39), or an out-of-range
            ``max_tokens``/``temperature``/``top_p``/``stop``. Also for ``image_base64`` or
            ``artifact_ids``, which arrive with P5-4/P5-8.

    Failure modes: none beyond the documented raise; no I/O happens here.
    """
    if not isinstance(req.model_id, str) or not req.model_id.strip():
        raise ValueError("model_id must be a non-empty string")
    if not req.messages:
        raise ValueError("messages must not be empty")
    if req.mcp_enabled:
        raise ValueError("mcp_enabled=True is a Q-4.8 contract change; the phone chat is tool-free")
    if req.permission_mode == "full":
        raise ValueError("permission_mode='full' is refused (SR-39)")

    messages: list[dict[str, str]] = []
    for message in req.messages:
        if message.role not in ROLES:
            raise ValueError(f"role must be one of {sorted(ROLES)}")
        if not isinstance(message.content, str):
            raise ValueError("message content must be a string")
        if message.artifact_ids:
            raise ValueError("artifact references arrive with P5-4/P5-8")
        if message.image_base64 is not None:
            raise ValueError("image input arrives with P5-4")
        messages.append({"role": message.role, "content": message.content})

    body: dict[str, Any] = {
        "model": req.model_id.strip(),
        "messages": messages,
        "stream": stream,
        # Q-4.8 frozen: the phone path is transport, not a Studio tool loop.
        "mcp_enabled": False,
    }
    if req.max_tokens is not None:
        if isinstance(req.max_tokens, bool) or not isinstance(req.max_tokens, int):
            raise ValueError("max_tokens must be an integer")
        if req.max_tokens < 1:
            raise ValueError("max_tokens must be >= 1")
        body["max_tokens"] = req.max_tokens
    if req.temperature is not None:
        if not 0.0 <= float(req.temperature) <= 2.0:
            raise ValueError("temperature must be within 0..2")
        body["temperature"] = float(req.temperature)
    if req.top_p is not None:
        if not 0.0 < float(req.top_p) <= 1.0:
            raise ValueError("top_p must be within (0, 1]")
        body["top_p"] = float(req.top_p)
    if req.stop:
        stops = tuple(req.stop)
        if any(not isinstance(item, str) or not item for item in stops):
            raise ValueError("stop must be a tuple of non-empty strings")
        body["stop"] = list(stops)
    if req.thread_id:
        body["thread_id"] = req.thread_id
    if req.permission_mode is not None:
        body["permission_mode"] = req.permission_mode
    if stream and req.include_usage:
        body["stream_options"] = {"include_usage": True}
    return body


# --------------------------------------------------------------------------- #
# Non-streaming parsing
# --------------------------------------------------------------------------- #


def _invalid(response: StudioResponse, detail: str) -> StudioError:
    """Build the ``internal``/``payload_invalid`` error for one malformed 2xx body."""
    return StudioError(
        INTERNAL,
        method=response.method,
        route=response.route,
        status=response.status,
        corr_id=response.corr_id,
        attempts=response.attempts,
        reason=REASON_PAYLOAD_INVALID,
        message=detail,
    )


def _parse_completion(response: StudioResponse, model_id: str) -> ChatResult:
    """Parse one non-streaming ``chat.completion`` (``STUDIO_API`` §4.2, E11).

    Args:
        response: the successful :class:`~unsloth_remote.studio.api_client.StudioResponse`.
        model_id: the requested id, used when Studio echoes nothing (``model`` is
            informational, §4.1).

    Returns:
        The :class:`ChatResult`. ``message.content: null`` becomes ``""`` (a valid empty
        answer); ``usage`` may be absent and is then ``None``.

    Raises:
        StudioError: ``internal``/``payload_invalid`` when the body is not the verified
            shape — including a ``tool_calls`` array, which would break the Q-4.8
            tool-free guarantee and is reported as drift rather than returned as an empty
            answer.

    Failure modes: the fixed messages name the violated member only; the body, the headers
    and the credential are never copied into the error. ``created`` is validated and then
    dropped: the frozen :class:`ChatResult` has no field for it.
    """
    try:
        body = _object(response.data)
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices:
            raise _ShapeError("the answer has no 'choices' array with one entry")
        choice = _object(choices[0])
        message = choice.get("message")
        if not isinstance(message, dict):
            raise _ShapeError("the first choice has no 'message' object")
        tool_calls = message.get("tool_calls")
        if tool_calls not in (None, []):
            raise _ShapeError("Studio returned tool calls on the tool-free chat path")
        content = message.get("content")
        if content is None:
            content = ""
        if not isinstance(content, str):
            raise _ShapeError("'message.content' is not a string")
        finish_reason = _optional_str(choice, "finish_reason")
        usage = _usage(body.get("usage"))
        created_id = _optional_str(body, "id")
        echoed = _optional_str(body, "model")
        _optional_int(body, "created")
        return ChatResult(
            content=content,
            finish_reason=finish_reason,
            usage=usage,
            model_id=echoed or model_id,
            monitor_id=response.monitor_id,
            created_id=created_id,
        )
    except _ShapeError as exc:
        raise _invalid(response, str(exc)) from None


def _translate(error: StudioError, model_id: str) -> Exception:
    """Map a ``404 model_not_found`` to ``studio_no_model``; pass anything else through.

    Args:
        error: the typed failure raised by the client.
        model_id: the id we sent (our own value, never a body field).

    Returns:
        The error to raise: :class:`StudioNoModelError` when Studio said the model is not
        downloaded (``STUDIO_API`` §4.1), otherwise the same :class:`StudioError`.

    Failure modes: none; the comparison uses the identifier-only envelope view, so no
    message text is inspected.
    """
    if error.status == 404 and error.upstream.code == MODEL_NOT_FOUND_CODE:
        return StudioNoModelError(model_id, corr_id=error.corr_id)
    return error


if TYPE_CHECKING:  # pragma: no cover - typing only, never executed

    def _frozen_protocol_conformance(chat: StudioChat) -> StudioChatClient:
        """Assert at type-check time that :class:`StudioChat` is the frozen §4.2.4 client."""
        return chat
