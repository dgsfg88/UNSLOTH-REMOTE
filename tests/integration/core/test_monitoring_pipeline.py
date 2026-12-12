"""Monitoring integration: redaction in JSON logs, body policy, readiness on shutdown.

Acceptance criterion 6 of task P2-6 and ``SECURITY.md`` §9.2: a configured secret can
never reach a log line or an exception sentence, a message body is absent above DEBUG,
and a stopped runtime advertises neither readiness nor liveness.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from core_support import (
    build_settings,
    event_tasks,
    make_runtime,
    notify_event,
    read_jsonl,
    until,
)

from unsloth_remote.config import Settings
from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.events import EventFactory
from unsloth_remote.lifecycle import Runtime, RuntimePhase
from unsloth_remote.monitoring.clock import ManualClock
from unsloth_remote.monitoring.health import ComponentStatus
from unsloth_remote.monitoring.ids import SequenceIdGenerator
from unsloth_remote.monitoring.logging import get_logger

pytestmark = pytest.mark.integration

#: Fake secrets that satisfy the §4.8.5 shapes; they exist only to prove masking.
TELEGRAM_TOKEN = "123456789:" + "A" * 35
STUDIO_KEY = "sk-unsloth-" + "b" * 32
GATEWAY_TOKEN = "urg_" + "c" * 40


def _runtime_with_secrets(tmp_path: Path, **kwargs: object) -> tuple[Runtime, Settings]:
    settings = build_settings(
        tmp_path,
        secrets={
            "telegram": TELEGRAM_TOKEN,
            "studio": STUDIO_KEY,
            "gateway": GATEWAY_TOKEN,
        },
        **kwargs,  # type: ignore[arg-type]
    )
    runtime = make_runtime(settings, clock=ManualClock(), ids=SequenceIdGenerator(), cwd=tmp_path)
    return runtime, settings


async def test_configured_secrets_never_reach_the_json_log(tmp_path: Path) -> None:
    runtime, settings = _runtime_with_secrets(tmp_path)
    await runtime.start()
    try:
        logger = get_logger("gateway")
        logger.info(
            "gateway.notify.sent",
            msg=f"delivered using {TELEGRAM_TOKEN}",
            token_id="tok_000000000001",
            text="the notification body must never be logged at INFO",
        )
        logger.warning("gateway.auth_rejected", msg=f"Bearer {GATEWAY_TOKEN}")
        logger.error(
            "gateway.dispatch_failed",
            msg="upstream failed",
            exc=RuntimeError(f"connection refused while using {STUDIO_KEY}"),
            task_id="task-1",
            token=STUDIO_KEY,
        )
        logger.error(
            "gateway.storage_failed",
            msg="storage is unavailable",
            exc=UnslothRemoteError("storage_unavailable", message="database file is closed"),
        )
    finally:
        await runtime.stop()

    raw = settings.logging.file.read_text(encoding="utf-8")
    assert TELEGRAM_TOKEN not in raw
    assert STUDIO_KEY not in raw
    assert GATEWAY_TOKEN not in raw
    assert "***" in raw

    records = read_jsonl(settings.logging.file)
    by_event = {str(record["event"]): record for record in records if "event" in record}
    assert "gateway.notify.sent" in by_event
    assert "gateway.dispatch_failed" in by_event

    sent = by_event["gateway.notify.sent"]
    assert sent["level"] == "INFO"
    assert sent["component"] == "gateway"
    assert sent["token_id"] == "tok_000000000001"
    assert "text" not in sent
    assert "body" not in sent
    assert "prompt" not in sent
    assert sent["bodies_stripped"] is True

    rejected = by_event["gateway.auth_rejected"]
    assert rejected["msg"] == "***"

    failed = by_event["gateway.dispatch_failed"]
    assert failed["token"] == "***"
    assert str(failed["exception"]).startswith("RuntimeError:")
    assert "***" in str(failed["exception"])
    assert "Traceback" not in str(failed["exception"])

    storage_failed = by_event["gateway.storage_failed"]
    assert storage_failed["error_code"] == "storage_unavailable"
    assert "database file is closed" in str(storage_failed["exception"])


async def test_a_body_is_logged_only_at_debug_when_explicitly_enabled(
    tmp_path: Path,
) -> None:
    runtime, settings = _runtime_with_secrets(tmp_path, log_level="DEBUG", log_message_bodies=True)
    await runtime.start()
    try:
        logger = get_logger("gateway")
        logger.debug("gateway.body.debug", msg="debug body", text="hello body")
        logger.info("gateway.body.info", msg="info body", text="info body", prompt="p")
        logger.debug("gateway.body.long", msg="long body", text="x" * 600)
    finally:
        await runtime.stop()

    records = {str(record["event"]): record for record in read_jsonl(settings.logging.file)}
    debug = records["gateway.body.debug"]
    assert debug["level"] == "DEBUG"
    assert debug["text"] == "hello body"

    info = records["gateway.body.info"]
    assert info["level"] == "INFO"
    assert "text" not in info
    assert "prompt" not in info
    assert info["bodies_stripped"] is True

    long_body = records["gateway.body.long"]
    assert long_body["text"].endswith("...")
    assert len(long_body["text"]) <= 503


async def test_health_snapshot_carries_no_path_or_secret_and_shutdown_clears_readiness(
    tmp_path: Path,
) -> None:
    runtime, _settings = _runtime_with_secrets(tmp_path)
    await runtime.start()
    try:
        assert runtime.phase is RuntimePhase.RUNNING
        snapshot = await runtime.health()
        assert snapshot.ready is True
        assert runtime.health_registry.check_readiness() is True
        assert runtime.health_registry.check_liveness() is True

        body = json.dumps(snapshot.as_dict())
        assert str(tmp_path) not in body
        assert TELEGRAM_TOKEN not in body
        assert STUDIO_KEY not in body
        assert GATEWAY_TOKEN not in body
    finally:
        await runtime.stop()

    assert runtime.phase is RuntimePhase.STOPPED
    assert runtime.health_registry.check_readiness() is False
    assert runtime.health_registry.check_liveness() is False

    after = await runtime.health()
    assert after.ready is False
    assert after.live is False
    assert after.status is ComponentStatus.down
    storage = after.component("storage")
    assert storage is not None
    assert storage.status is ComponentStatus.down
    assert storage.error_code == "storage_unavailable"
    assert str(tmp_path) not in json.dumps(after.as_dict())


async def test_readiness_is_false_as_soon_as_shutdown_begins(
    tmp_path: Path,
) -> None:
    """The process must stop advertising readiness before storage is closed."""
    runtime, settings = _runtime_with_secrets(tmp_path, shutdown_grace_s=1)
    await runtime.start()
    bus = runtime.bus
    assert bus is not None

    gate = asyncio.Event()
    entered = asyncio.Event()

    async def slow(event: object) -> None:
        entered.set()
        await gate.wait()

    bus.subscribe("gateway.notify.requested", slow)
    factory = EventFactory(clock=runtime.clock, ids=runtime.ids)
    bus.publish(notify_event(factory))
    await asyncio.wait_for(entered.wait(), 2.0)

    stopping = asyncio.create_task(runtime.stop())
    try:
        await until(lambda: runtime.health_registry.check_readiness() is False)
        assert runtime.health_registry.check_liveness() is False
        # The database is still open: readiness dropped first, storage closes later.
        assert runtime.db is not None
    finally:
        gate.set()
        await asyncio.wait_for(stopping, 5.0)

    assert runtime.phase is RuntimePhase.STOPPED
    assert runtime.db is None
    assert event_tasks() == set()
    assert settings.app.shutdown_grace_s == 1
