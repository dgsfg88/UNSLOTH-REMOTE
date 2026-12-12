"""Chunking and the plain-text send path (task P3-5).

Everything here is offline: the "bot" is a recorder, the clock is a counter and the
wait function only records how long it was asked to wait. Nothing sleeps, nothing
reaches the Bot API, and no credential exists.
"""

from __future__ import annotations

import warnings
from datetime import timedelta
from typing import Any

import pytest
from telegram.error import Forbidden, NetworkError, RetryAfter
from telegram.warnings import PTBDeprecationWarning
from telegram_support import OWNER_CHAT_ID, FakeClock

from unsloth_remote.telegram.messages import (
    DEFAULT_CHUNK_CHARS,
    FLOODED_TEXT,
    RETRY_AFTER_MAX_WAIT_S,
    TELEGRAM_MAX_MESSAGE_CHARS,
    THROTTLED_TEXT,
    chunk_text,
    deliver_text,
    retry_after_seconds,
)
from unsloth_remote.telegram.rate_limit import RateLimiter

pytestmark = pytest.mark.unit


def retry_after(seconds: float) -> RetryAfter:
    """Build a ``RetryAfter`` without PTB 22.8's construction-time deprecation noise."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", PTBDeprecationWarning)
        return RetryAfter(timedelta(seconds=seconds))


class ScriptedBot:
    """Record every call and raise one scripted failure per call, in order.

    Args:
        *failures: one entry per call. ``None`` succeeds; an exception is raised
            instead of recording a delivered message (the call is still recorded,
            because that is how a failure is observable).
    """

    def __init__(self, *failures: BaseException | None) -> None:
        """Create the recorder (see the class docstring)."""
        self.calls: list[dict[str, Any]] = []
        self._failures = list(failures)

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> object:
        """Record one call, then raise the scripted failure for it, if any."""
        self.calls.append({"chat_id": chat_id, "text": text, **kwargs})
        failure = self._failures.pop(0) if self._failures else None
        if failure is not None:
            raise failure
        return object()

    @property
    def texts(self) -> list[str]:
        """Every body passed to the API, delivered or refused."""
        return [call["text"] for call in self.calls]


class Waits:
    """A ``sleep`` replacement that records the requested delay instead of waiting."""

    def __init__(self) -> None:
        """Create the recorder. Failure modes: none."""
        self.durations: list[float] = []

    async def __call__(self, seconds: float) -> None:
        """Record one wait."""
        self.durations.append(seconds)


def limiter(*, burst: int, per_minute: int = 60) -> RateLimiter:
    """Build a limiter over a frozen clock, so no test ever advances real time."""
    return RateLimiter(burst=burst, per_minute=per_minute, clock=FakeClock())


# --------------------------------------------------------------------------- #
# The limits themselves
# --------------------------------------------------------------------------- #


def test_the_hard_limit_is_the_documented_bot_api_ceiling() -> None:
    """4096 is Telegram's ``sendMessage.text`` limit; our default keeps headroom."""
    assert TELEGRAM_MAX_MESSAGE_CHARS == 4096
    assert DEFAULT_CHUNK_CHARS <= 4000
    assert DEFAULT_CHUNK_CHARS < TELEGRAM_MAX_MESSAGE_CHARS


def test_an_out_of_range_limit_is_refused() -> None:
    """A limit the Bot API would reject is a programming error, not a send."""
    for bad in (0, -1, TELEGRAM_MAX_MESSAGE_CHARS + 1):
        with pytest.raises(ValueError):
            chunk_text("text", bad)
    # The ceiling itself is legal.
    assert chunk_text("text", TELEGRAM_MAX_MESSAGE_CHARS) == ("text",)


# --------------------------------------------------------------------------- #
# Chunking: shapes that must not change
# --------------------------------------------------------------------------- #


def test_empty_and_whitespace_only_text_produce_no_message() -> None:
    """Nothing to say is not a message (and never an empty one)."""
    assert chunk_text("", 100) == ()
    assert chunk_text("   \n\n\t ", 4) == ()
    assert chunk_text("\n", 1) == ()


def test_a_short_message_is_returned_verbatim() -> None:
    """A message that fits is never re-flowed: no strip, no re-wrap, no split."""
    for text in ("short", "two\nlines", "  padded  ", "emoji 😀 ok", "x" * 4000):
        assert chunk_text(text, 4000) == (text,)


def test_a_message_exactly_at_the_limit_is_one_piece_and_one_more_is_two() -> None:
    """The boundary is inclusive on the piece and exclusive on the whole message."""
    assert chunk_text("x" * 100, 100) == ("x" * 100,)
    pieces = chunk_text("x" * 101, 100)
    assert [len(piece) for piece in pieces] == [100, 1]


def test_every_piece_respects_the_limit_and_nothing_is_lost() -> None:
    """A long prose answer keeps its words, its order and the size bound."""
    paragraph = "word " * 400
    text = "\n\n".join(f"Paragraph {index}. {paragraph}".strip() for index in range(4))
    pieces = chunk_text(text, 500)
    assert len(pieces) > 1
    assert all(0 < len(piece) <= 500 for piece in pieces)
    assert all(piece == piece.strip() for piece in pieces)
    assert " ".join(" ".join(pieces).split()) == " ".join(text.split())


def test_a_paragraph_boundary_is_preferred() -> None:
    """The first cut lands after the first paragraph, not inside it."""
    first = "first paragraph " * 10
    text = first + "\n\n" + "second paragraph " * 10
    pieces = chunk_text(text, 200)
    assert pieces[0] == first.strip()
    assert " ".join(" ".join(pieces).split()) == " ".join(text.split())


def test_a_newline_boundary_is_used_when_no_paragraph_fits() -> None:
    """Without a blank line, the cut lands at the line break."""
    text = "line one\n" + "line two " * 40
    pieces = chunk_text(text, 100)
    assert pieces[0] == "line one"
    assert all(len(piece) <= 100 for piece in pieces)


def test_a_sentence_boundary_is_used_when_no_newline_fits() -> None:
    """One long line still breaks between sentences rather than mid-word."""
    text = ("A sentence ends here. " * 30).strip()
    pieces = chunk_text(text, 100)
    assert pieces[0].endswith(".")
    assert all(len(piece) <= 100 for piece in pieces)
    assert " ".join(" ".join(pieces).split()) == " ".join(text.split())


def test_a_word_boundary_is_used_when_no_sentence_fits() -> None:
    """Text without terminator or newline still breaks at a space."""
    text = "word " * 60
    pieces = chunk_text(text, 100)
    assert all(len(piece) <= 100 for piece in pieces)
    assert all(not piece.endswith(" ") for piece in pieces)


def test_an_unbroken_token_is_hard_cut_so_delivery_progresses() -> None:
    """A 9000-character token becomes 4000 + 4000 + 1000, in order."""
    pieces = chunk_text("x" * 9000, 4000)
    assert [len(piece) for piece in pieces] == [4000, 4000, 1000]
    assert "".join(pieces) == "x" * 9000


# --------------------------------------------------------------------------- #
# Chunking: characters that must not be broken
# --------------------------------------------------------------------------- #


def test_an_emoji_is_never_split() -> None:
    """Astral code points survive the cut: no piece holds half a character."""
    text = "😀" * 60
    for width in (1, 2, 3, 7, 25):
        pieces = chunk_text(text, width)
        assert "".join(pieces) == text
        assert all(len(piece) <= width for piece in pieces)
    # A zero-width-joiner sequence is ordinary text to this layer: it may be cut
    # between code points (grapheme shaping is the client's business), but nothing is
    # lost and the order is kept.
    family = "👩‍👩‍👧‍👦" * 20
    pieces = chunk_text(family, 11)
    assert "".join(pieces) == family


def test_a_utf16_surrogate_pair_is_never_split() -> None:
    """A lone high surrogate must never end a piece or start the next one.

    Python 3 strings hold code points, so a "pair" only appears when text was
    decoded with ``surrogatepass``; the transport still refuses to cut between the
    two units, because Telegram would reject the resulting invalid UTF-8.
    """
    text = "\ud83d\ude00" * 30
    for width in (2, 3, 7, 10):
        pieces = chunk_text(text, width)
        assert "".join(pieces) == text
        for piece in pieces:
            assert not ("\ud800" <= piece[-1] <= "\udbff")
            assert not ("\udc00" <= piece[0] <= "\udfff")


# --------------------------------------------------------------------------- #
# deliver_text: rendering, order, no parse_mode
# --------------------------------------------------------------------------- #


async def test_one_short_message_is_sent_as_plain_text() -> None:
    """No ``parse_mode``, previews off, exactly one call (§4.8.7 L-4)."""
    bot = ScriptedBot()
    assert await deliver_text(bot, OWNER_CHAT_ID, "hello", limit=4000) is True
    [call] = bot.calls
    assert call["text"] == "hello"
    assert call["parse_mode"] is None
    assert call["disable_web_page_preview"] is True


async def test_a_long_body_is_split_in_order() -> None:
    """Every piece is delivered once, in order, under the configured limit."""
    text = "\n\n".join(f"Paragraph {index}. " + "word " * 30 for index in range(5))
    bot = ScriptedBot()
    assert await deliver_text(bot, OWNER_CHAT_ID, text, limit=120) is True
    assert len(bot.texts) > 1
    assert all(len(body) <= 120 for body in bot.texts)
    assert " ".join(" ".join(bot.texts).split()) == " ".join(text.split())
    assert all(call["parse_mode"] is None for call in bot.calls)


async def test_a_missing_chat_or_an_empty_body_sends_nothing() -> None:
    """There is nowhere to reply, or nothing to say; no call is made."""
    bot = ScriptedBot()
    assert await deliver_text(bot, None, "hello") is False
    assert await deliver_text(bot, OWNER_CHAT_ID, "") is False
    assert await deliver_text(bot, OWNER_CHAT_ID, " \n\t ") is False
    assert bot.calls == []


# --------------------------------------------------------------------------- #
# deliver_text: the per-chat bucket
# --------------------------------------------------------------------------- #


async def test_the_bucket_allows_the_burst_and_then_throttles_with_a_fixed_sentence() -> None:
    """The body is dropped, one fixed sentence is sent instead, and nothing sleeps."""
    waits = Waits()
    bot = ScriptedBot()
    bucket = limiter(burst=1)

    assert await deliver_text(bot, OWNER_CHAT_ID, "first", limiter=bucket, sleep=waits) is True
    assert await deliver_text(bot, OWNER_CHAT_ID, "second", limiter=bucket, sleep=waits) is False

    assert bot.texts == ["first", THROTTLED_TEXT]
    assert waits.durations == []
    assert len(bucket) == 1


async def test_each_chunk_spends_one_token() -> None:
    """A long answer is metered per message, not per call."""
    bucket = limiter(burst=2, per_minute=60)
    bot = ScriptedBot()
    text = "\n\n".join("word " * 30 for _ in range(6))
    assert await deliver_text(bot, OWNER_CHAT_ID, text, limit=100, limiter=bucket) is False
    # Two pieces fit the burst, the third is refused and answered with the notice.
    assert len(bot.calls) == 3
    assert bot.texts[-1] == THROTTLED_TEXT


# --------------------------------------------------------------------------- #
# deliver_text: RetryAfter
# --------------------------------------------------------------------------- #


async def test_a_short_retry_after_is_waited_out_once_and_the_message_is_delivered() -> None:
    """Telegram's own delay is honoured, then exactly one retry is attempted."""
    waits = Waits()
    bot = ScriptedBot(retry_after(2), None)
    assert await deliver_text(bot, OWNER_CHAT_ID, "hello", sleep=waits) is True
    assert waits.durations == [2.0]
    assert bot.texts == ["hello", "hello"]
    assert len(bot.calls) == 2


async def test_a_long_retry_after_is_not_waited_for_and_is_surfaced_once() -> None:
    """A minute-long flood window is not slept inside a handler."""
    waits = Waits()
    bot = ScriptedBot(retry_after(3600))
    assert await deliver_text(bot, OWNER_CHAT_ID, "hello", sleep=waits) is False
    assert waits.durations == []
    assert bot.texts == ["hello", FLOODED_TEXT]


async def test_a_second_retry_after_is_not_retried_again() -> None:
    """One retry total: the second refusal surfaces the fixed sentence and stops."""
    waits = Waits()
    bot = ScriptedBot(retry_after(1), retry_after(1))
    assert await deliver_text(bot, OWNER_CHAT_ID, "hello", sleep=waits) is False
    assert waits.durations == [1.0]
    assert bot.texts == ["hello", "hello", FLOODED_TEXT]
    assert len(bot.calls) == 3


async def test_no_wait_ever_exceeds_the_bound() -> None:
    """Every observed delay is inside ``RETRY_AFTER_MAX_WAIT_S``."""
    waits = Waits()
    bot = ScriptedBot(retry_after(RETRY_AFTER_MAX_WAIT_S), None)
    assert await deliver_text(bot, OWNER_CHAT_ID, "hello", sleep=waits) is True
    assert waits.durations == [RETRY_AFTER_MAX_WAIT_S]
    assert all(0 < wait <= RETRY_AFTER_MAX_WAIT_S for wait in waits.durations)


async def test_retry_after_seconds_reads_the_delay_without_the_deprecated_accessor() -> None:
    """The delay is read from the timedelta PTB 22.8 stores, not ``.retry_after``."""
    error = retry_after(3)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert retry_after_seconds(error) == 3.0
    assert [item for item in caught if item.category is PTBDeprecationWarning] == []
    # Public attribute fallback (a future release that drops the private slot).
    assert retry_after_seconds(type("E", (), {"retry_after": 7})()) == 7.0
    assert retry_after_seconds(object()) is None


# --------------------------------------------------------------------------- #
# deliver_text: other failures
# --------------------------------------------------------------------------- #


async def test_any_other_send_failure_is_reported_never_raised() -> None:
    """A forbidden chat is a normal outcome (§4.2.8), and no retry is attempted."""
    bot = ScriptedBot(Forbidden("bot was blocked by the user"), None)
    assert await deliver_text(bot, OWNER_CHAT_ID, "hello") is False
    assert bot.texts == ["hello"]


async def test_a_network_failure_is_not_retried_and_does_not_raise() -> None:
    """Only ``RetryAfter`` is retried; a network error is left to the next turn."""
    bot = ScriptedBot(NetworkError("connection reset"))
    assert await deliver_text(bot, OWNER_CHAT_ID, "hello") is False
    assert len(bot.calls) == 1


async def test_a_failed_notice_is_swallowed() -> None:
    """The throttling notice is best-effort: Telegram may refuse that one too."""
    bot = ScriptedBot(retry_after(3600), Forbidden("blocked"))
    assert await deliver_text(bot, OWNER_CHAT_ID, "hello") is False
    assert bot.texts == ["hello", FLOODED_TEXT]
