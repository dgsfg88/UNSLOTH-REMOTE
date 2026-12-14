"""P7-5 journey scenarios 1, 4, 5 and 8: notify, send_file, ask_user, secret scan.

Every test drives the **real** loopback MCP gateway and storage-backed services
over a **real** MCP ``ClientSession``; only the Telegram seams are recording fakes.
"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

import fixture_builders as fb
import pytest
from gateway_support import TOKEN, record_text
from journey_support import (
    OWNER_CHAT_ID,
    OWNER_USER_ID,
    audit_rows,
    capture_product_logs,
    journey_session,
    open_journey,
    seed_artifact,
    text_and_structured,
    wait_for_card,
)

from unsloth_remote.ports import (
    DeliveryStatus,
    NotifyLevel,
    QuestionRequest,
)
from unsloth_remote.security import QUESTION_ANSWERED, QUESTION_REQUESTED

pytestmark = pytest.mark.e2e


# --------------------------------------------------------------------------- #
# Scenario 1 — notify_user
# --------------------------------------------------------------------------- #


async def test_scenario_1_notify_user_delivers_sanitised_text_once_without_log_leaks(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    body_canary = "P7-5-NOTIFY-CANARY"
    raw_message = f"{body_canary} training  step 3/10\x07"
    with capture_product_logs() as records:
        async with open_journey(tmp_path) as h:
            async with journey_session(h) as session:
                result = await session.call_tool(
                    "notify_user",
                    {
                        "message": raw_message,
                        "level": "progress",
                        "task_id": "train-run-7",
                        "dedupe_key": "run-7-step-3",
                    },
                )
                repeated = await session.call_tool(
                    "notify_user",
                    {
                        "message": raw_message,
                        "level": "progress",
                        "task_id": "train-run-7",
                        "dedupe_key": "run-7-step-3",
                    },
                )
            text, structured = text_and_structured(result)
            repeated_text, repeated_structured = text_and_structured(repeated)

            assert result.is_error is False
            assert text.startswith("Delivered. notification_id ntf_")
            assert structured["status"] == "delivered"
            assert structured["dedupe_key"] == "run-7-step-3"
            assert structured["server_time"] is not None

            # Same dedupe_key returns the first notification_id and sends nothing again.
            assert repeated_text == text
            assert repeated_structured["notification_id"] == structured["notification_id"]
            assert len(h.notifications.requests) == 1
            delivered = h.notifications.requests[0]
            assert delivered.owner_chat_id == OWNER_CHAT_ID
            assert delivered.level is NotifyLevel.progress
            assert delivered.task_id == "train-run-7"
            assert delivered.dedupe_key == "run-7-step-3"
            assert delivered.text == f"{body_canary} training  step 3/10"
            assert delivered.notification_id == structured["notification_id"]
            assert h.cards.presented == []
            assert h.uploader.calls == []

    output = capfd.readouterr()
    stdlib_text = "\n".join(record_text(record) for record in records)
    everything = "\n".join([stdlib_text, output.out, output.err])
    assert "gateway.started" in everything
    assert TOKEN not in everything
    assert body_canary not in everything


# --------------------------------------------------------------------------- #
# Scenario 4 — send_file
# --------------------------------------------------------------------------- #


async def test_scenario_4_send_file_seeds_real_png_pdf_and_rejects_unknown_or_foreign(
    tmp_path: Path,
) -> None:
    png = fb.tiny_png()
    pdf = fb.tiny_pdf()
    png_sha = hashlib.sha256(png).hexdigest()
    pdf_sha = hashlib.sha256(pdf).hexdigest()
    async with open_journey(tmp_path) as h:
        png_record = await seed_artifact(h, png, declared_name="holiday.png")
        pdf_record = await seed_artifact(h, pdf, declared_name="report.pdf")
        foreign_record = await seed_artifact(
            h, png, owner_chat_id=OWNER_CHAT_ID + 1, declared_name="foreign.png"
        )
        async with journey_session(h) as session:
            png_result = await session.call_tool(
                "send_file",
                {
                    "artifact_id": png_record.artifact_id,
                    "caption": "Checkpoint preview\x07",
                    "kind": "document",  # advisory only: stored metadata decides
                },
            )
            pdf_result = await session.call_tool(
                "send_file", {"artifact_id": pdf_record.artifact_id, "kind": "document"}
            )
            unknown_result = await session.call_tool(
                "send_file", {"artifact_id": "art_" + "A" * 22}
            )
            foreign_result = await session.call_tool(
                "send_file", {"artifact_id": foreign_record.artifact_id}
            )

        png_text, png_structured = text_and_structured(png_result)
        assert png_result.is_error is False
        assert png_text.startswith("Delivered. send_id snd_")
        assert png_structured["status"] == "delivered"
        assert png_structured["size_bytes"] == len(png)
        assert png_structured["sha256"] == png_sha
        assert png_structured["kind"] == "image"
        assert png_structured["caption"] == "Checkpoint preview"

        pdf_text, pdf_structured = text_and_structured(pdf_result)
        assert pdf_result.is_error is False
        assert pdf_text.startswith("Delivered. send_id snd_")
        assert pdf_structured["status"] == "delivered"
        assert pdf_structured["size_bytes"] == len(pdf)
        assert pdf_structured["sha256"] == pdf_sha
        assert pdf_structured["kind"] == "document"
        assert pdf_structured["caption"] is None

        assert len(h.uploader.calls) == 2
        first, second = h.uploader.calls
        for call, data, digest in ((first, png, png_sha), (second, pdf, pdf_sha)):
            assert call.chat_id == OWNER_CHAT_ID
            assert call.payload == data
            assert call.handle_size_bytes == len(data)
            assert call.handle_sha256 == digest
            assert call.handle_detected_mime == call.mime
            assert call.handle_has_path is False
            assert hashlib.sha256(call.payload).hexdigest() == call.handle_sha256
        assert first.mime == "image/png"
        assert first.filename == f"{png_record.artifact_id}.png"
        assert first.caption == "Checkpoint preview"
        assert second.mime == "application/pdf"
        assert second.filename == f"{pdf_record.artifact_id}.pdf"
        assert second.caption is None

        for failure in (unknown_result, foreign_result):
            failure_text, failure_structured = text_and_structured(failure)
            assert failure.is_error is True
            assert failure_structured["error"]["code"] == "artifact_missing"
            assert failure_text.startswith("Error: artifact not found")
        assert len(h.uploader.calls) == 2


# --------------------------------------------------------------------------- #
# Scenario 5 — ask_user (free text + options)
# --------------------------------------------------------------------------- #


async def test_scenario_5_ask_user_free_text_and_options_resume_without_second_card(
    tmp_path: Path,
) -> None:
    async with open_journey(tmp_path) as h:
        async with journey_session(h) as session:
            free_task = asyncio.create_task(
                session.call_tool(
                    "ask_user", {"question": "Continue the training run?", "timeout_s": 60}
                )
            )
            free_card = await wait_for_card(h, 1)
            assert isinstance(free_card, QuestionRequest)
            assert free_card.option_count == 0
            free_id = free_card.question_id
            free_answer = await h.questions.answer(
                free_id,
                text="yes, go ahead",
                choice_index=None,
                choice_text=None,
                decided_by=OWNER_USER_ID,
            )
            assert free_answer is not None
            assert free_answer.delivery is DeliveryStatus.first

            free_result = await asyncio.wait_for(free_task, timeout=5.0)
            free_text, free_structured = text_and_structured(free_result)
            assert free_result.is_error is False
            assert free_text.startswith(f"Answered. question_id {free_id}")
            assert free_structured["status"] == "answered"
            assert free_structured["question_id"] == free_id
            assert free_structured["answer"] == {
                "text": "yes, go ahead",
                "choice_index": None,
                "choice_text": None,
            }
            assert free_structured["delivery"] == "first"
            assert free_structured["replay"] is False

            resumed = await session.call_tool(
                "ask_user",
                {
                    "question": "Continue the training run?",
                    "question_id": free_id,
                    "timeout_s": 60,
                },
            )
            resumed_text, resumed_structured = text_and_structured(resumed)
            assert resumed.is_error is False
            assert resumed_structured["status"] == "answered"
            assert resumed_structured["question_id"] == free_id
            assert resumed_structured["delivery"] == "repeat"
            assert resumed_structured["replay"] is True
            assert "Already reported; do not act twice." in resumed_text
            assert len(h.cards.presented) == 1

            option_task = asyncio.create_task(
                session.call_tool(
                    "ask_user",
                    {
                        "question": "Which checkpoint should I keep?",
                        "options": ["Keep checkpoint 100", "Keep checkpoint 200"],
                        "timeout_s": 60,
                    },
                )
            )
            option_card = await wait_for_card(h, 2)
            assert isinstance(option_card, QuestionRequest)
            assert option_card.option_count == 2
            assert "Keep checkpoint 100" in option_card.card_text
            assert "Keep checkpoint 200" in option_card.card_text
            option_id = option_card.question_id
            option_answer = await h.questions.answer(
                option_id,
                text=None,
                choice_index=1,
                choice_text="Keep checkpoint 200",
                decided_by=OWNER_USER_ID,
            )
            assert option_answer is not None

            option_result = await asyncio.wait_for(option_task, timeout=5.0)
            option_text, option_structured = text_and_structured(option_result)
            assert option_result.is_error is False
            assert option_text.startswith(f"Answered. question_id {option_id}")
            assert "chose 2" in option_text
            assert option_structured["status"] == "answered"
            assert option_structured["answer"]["text"] is None
            assert option_structured["answer"]["choice_index"] == 1
            assert option_structured["answer"]["choice_text"] == "Keep checkpoint 200"
            assert option_structured["delivery"] == "first"

            option_resumed = await session.call_tool(
                "ask_user",
                {
                    "question": "Which checkpoint should I keep?",
                    "question_id": option_id,
                    "timeout_s": 60,
                },
            )
            _, option_resumed_structured = text_and_structured(option_resumed)
            assert option_resumed_structured["status"] == "answered"
            assert option_resumed_structured["delivery"] == "repeat"
            assert len(h.cards.presented) == 2

        rows = await audit_rows(h)
        for qid in (free_id, option_id):
            requested = [
                row for row in rows if row.event == QUESTION_REQUESTED and row.question_id == qid
            ]
            answered = [
                row for row in rows if row.event == QUESTION_ANSWERED and row.question_id == qid
            ]
            assert len(requested) == 1
            assert len(answered) == 1


# --------------------------------------------------------------------------- #
# Scenario 8 — secret-shaped content and redaction
# --------------------------------------------------------------------------- #


async def test_scenario_8_secret_shaped_argument_is_refused_and_never_seen_by_ports_or_logs(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    body_canary = "P7-5-SECRET-CANARY"
    secret_text = f"mistakenly pasted {TOKEN} {body_canary}"
    with capture_product_logs() as records:
        async with open_journey(tmp_path) as h:
            async with journey_session(h) as session:
                notify = await session.call_tool("notify_user", {"message": secret_text})
                approval = await session.call_tool(
                    "request_approval",
                    {
                        "action": "Run deployment",
                        "summary": secret_text,
                        "timeout_s": 60,
                    },
                )
                question = await session.call_tool(
                    "ask_user", {"question": secret_text, "timeout_s": 60}
                )
                send = await session.call_tool(
                    "send_file",
                    {"artifact_id": "art_" + "A" * 22, "caption": secret_text},
                )

            for result in (notify, approval, question, send):
                text, structured = text_and_structured(result)
                assert result.is_error is True
                assert structured["error"]["code"] == "invalid_argument"
                assert "that looks like a credential" in text
                assert TOKEN not in text
                assert body_canary not in text

            assert h.notifications.requests == []
            assert h.cards.attempted == []
            assert h.cards.presented == []
            assert h.uploader.calls == []
            assert await h.approvals.created_since(0) == 0
            assert await h.approvals.pending_count() == 0
            assert await h.questions.created_since(0) == 0
            assert await h.questions.pending_count() == 0
            rows = await audit_rows(h)
            assert rows == ()
            for row in rows:
                rendered = repr(row)
                assert TOKEN not in rendered
                assert body_canary not in rendered

    output = capfd.readouterr()
    stdlib_text = "\n".join(record_text(record) for record in records)
    everything = "\n".join([stdlib_text, output.out, output.err])
    assert "gateway.started" in everything
    assert "gateway.secret_shaped_content" in everything
    assert TOKEN not in everything
    assert body_canary not in everything
