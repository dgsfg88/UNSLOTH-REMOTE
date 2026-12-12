"""Settings KV, bounded event journal and persona tests (§4.6.2, Q-4.10/Q-4.12)."""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from unsloth_remote.errors import UnslothRemoteError
from unsloth_remote.ports import IdKind
from unsloth_remote.storage import Database
from unsloth_remote.storage.records import EventRecord

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------- #
# settings
# --------------------------------------------------------------------------- #


async def test_settings_roundtrip_is_canonical_json(database: Database) -> None:
    """Values are stored as deterministic JSON and decoded on read."""
    record = await database.settings_kv.set("studio.last_versions", {"b": 2, "a": 1}, now=10)
    assert record.value_json == '{"a":1,"b":2}'
    assert await database.settings_kv.get("studio.last_versions") == {"a": 1, "b": 2}
    again = await database.settings_kv.set("studio.last_versions", {"a": 1, "b": 3}, now=11)
    assert again.updated_at == 11
    assert await database.settings_kv.get("studio.last_versions") == {"a": 1, "b": 3}


async def test_settings_absent_key_is_none(database: Database) -> None:
    """An unknown key returns ``None`` rather than raising."""
    assert await database.settings_kv.get("missing.value") is None
    assert await database.settings_kv.get_record("missing.value") is None


async def test_settings_secret_shaped_keys_are_refused(database: Database) -> None:
    """§4.6.2: this table can never become a secret store (SR-07)."""
    for key in ("gateway_token", "telegram.bot_token", "studio.api_key", "db.password", "secret"):
        with pytest.raises(ValueError):
            await database.settings_kv.set(key, "value", now=1)
        with pytest.raises(ValueError):
            await database.settings_kv.get(key)


async def test_settings_key_bounds(database: Database) -> None:
    """An empty or over-long key is refused."""
    with pytest.raises(ValueError):
        await database.settings_kv.set("", 1, now=1)
    with pytest.raises(ValueError):
        await database.settings_kv.set("k" * 129, 1, now=1)


async def test_settings_get_all_with_prefix(database: Database) -> None:
    """``get_all`` can be restricted to a namespace and skips a corrupt row."""
    await database.settings_kv.set("studio.versions", {"studio": "0.1.933"}, now=1)
    await database.settings_kv.set("telegram.offset", 42, now=1)

    def _corrupt(conn: sa.Connection) -> None:
        conn.execute(
            sa.text(
                "INSERT INTO settings (key, value_json, updated_at, schema_version)"
                " VALUES ('broken.key', '{not json', 1, 1)"
            )
        )

    await database.write(_corrupt)
    everything = await database.settings_kv.get_all()
    assert everything["telegram.offset"] == 42
    assert "broken.key" not in everything
    studio_only = await database.settings_kv.get_all(prefix="studio.")
    assert set(studio_only) == {"studio.versions"}


# --------------------------------------------------------------------------- #
# events journal
# --------------------------------------------------------------------------- #


def _event(database: Database, *, seq: int, occurred_at: int, **overrides) -> EventRecord:
    """Build a journal row with frozen defaults plus any override."""
    fields = {
        "event_id": database.new_id(IdKind.EVENT),
        "name": "approval.decided",
        "seq": seq,
        "occurred_at": occurred_at,
        "corr_id": None,
        "causation_id": None,
        "origin_module": "security",
        "payload_json": '{"approval_id":"apr_0123456789abcdef"}',
        "created_at": occurred_at,
    }
    fields.update(overrides)
    return EventRecord(**fields)  # type: ignore[arg-type]


async def test_events_append_and_tail(database: Database) -> None:
    """The journal stores rows and returns the newest first."""
    await database.events_journal.append(_event(database, seq=1, occurred_at=100))
    await database.events_journal.append(_event(database, seq=2, occurred_at=200))
    assert await database.events_journal.count() == 2
    tail = await database.events_journal.tail(limit=1)
    assert len(tail) == 1
    assert tail[0].occurred_at == 200


async def test_events_prune_by_ttl(database: Database) -> None:
    """Rows older than ``events.journal_ttl_s`` are deleted (Q-4.12)."""
    await database.events_journal.append(_event(database, seq=1, occurred_at=1_000))
    await database.events_journal.append(_event(database, seq=2, occurred_at=9_000))
    deleted = await database.events_journal.prune(now=10_000, ttl_s=3_600, max_rows=0)
    assert deleted == 1
    remaining = await database.events_journal.tail(limit=10)
    assert [row.occurred_at for row in remaining] == [9_000]


async def test_events_prune_by_row_cap(database: Database) -> None:
    """The journal is also bounded by ``events.journal_max_rows``, newest kept."""
    for index in range(5):
        await database.events_journal.append(_event(database, seq=index, occurred_at=1_000 + index))
    deleted = await database.events_journal.prune(now=0, ttl_s=0, max_rows=2)
    assert deleted == 3
    remaining = await database.events_journal.tail(limit=10)
    assert [row.occurred_at for row in remaining] == [1_004, 1_003]


async def test_events_prune_is_idempotent(database: Database) -> None:
    """A second prune with the same bounds deletes nothing."""
    await database.events_journal.append(_event(database, seq=1, occurred_at=1))
    assert await database.events_journal.prune(now=10, ttl_s=1, max_rows=10) >= 1
    assert await database.events_journal.prune(now=10, ttl_s=1, max_rows=10) == 0


async def test_events_reject_negative_bounds(database: Database) -> None:
    """A negative bound is a programming error, not a silent no-op."""
    with pytest.raises(ValueError):
        await database.events_journal.prune(now=1, ttl_s=-1, max_rows=10)
    with pytest.raises(ValueError):
        await database.events_journal.prune(now=1, ttl_s=10, max_rows=-1)


async def test_event_payload_has_no_body_field(database: Database) -> None:
    """The journal schema has no column that could carry a message body."""
    import sqlalchemy as sa

    def _columns(conn: sa.Connection) -> tuple[str, ...]:
        return tuple(
            str(row[1]) for row in conn.execute(sa.text("PRAGMA table_info(events)")).all()
        )

    columns = await database.read(_columns)
    assert "payload_json" in columns
    for forbidden in ("content", "body", "message", "card_text", "answer_text"):
        assert forbidden not in columns


# --------------------------------------------------------------------------- #
# personas
# --------------------------------------------------------------------------- #


async def _persona(database: Database, *, slug: str, is_default: bool = False, **overrides):
    """Upsert a persona with frozen defaults plus any override."""
    fields = {
        "slug": slug,
        "display_name": slug.title(),
        "system_prompt": "You are helpful.",
        "params": {"temperature": 0.2, "top_p": 0.9, "max_tokens": 512},
        "enabled": True,
        "is_default": is_default,
        "now": 100,
    }
    fields.update(overrides)
    return await database.personas.upsert(**fields)  # type: ignore[arg-type]


async def test_persona_roundtrip_and_params(database: Database) -> None:
    """A persona stores a prompt plus sampling parameters and no model pin."""
    record = await _persona(database, slug="assistant", is_default=True)
    assert record.persona_id.startswith("per_")
    assert record.is_default is True
    assert record.enabled is True
    assert database.personas.decode_params(record) == {
        "max_tokens": 512,
        "temperature": 0.2,
        "top_p": 0.9,
    }
    assert await database.personas.get("assistant") is not None
    assert await database.personas.get(record.persona_id) is not None
    assert await database.personas.get("nope") is None


async def test_persona_slug_is_unique(database: Database) -> None:
    """Upserting the same slug updates the row instead of creating a second one."""
    first = await _persona(database, slug="developer")
    second = await _persona(database, slug="developer", display_name="Dev")
    assert second.persona_id == first.persona_id
    assert second.display_name == "Dev"
    assert await database.personas.count() == 1


async def test_exactly_one_default_is_enforced_by_the_index(database: Database) -> None:
    """``ux_personas_default`` makes "exactly one default" a database fact."""
    await _persona(database, slug="assistant", is_default=True)
    await _persona(database, slug="developer", is_default=True)
    default = await database.personas.default()
    assert default is not None
    assert default.slug == "developer"
    rows = await database.personas.list_all()
    assert [row.slug for row in rows] == ["assistant", "developer"]
    assert sum(1 for row in rows if row.is_default) == 1


async def test_set_default_swaps_atomically(database: Database) -> None:
    """Promoting a persona clears the previous default in one transaction."""
    assistant = await _persona(database, slug="assistant", is_default=True)
    developer = await _persona(database, slug="developer")
    assert await database.personas.set_default(developer.persona_id, now=200)
    refreshed = await database.personas.get_by_id(assistant.persona_id)
    assert refreshed is not None
    assert refreshed.is_default is False
    current = await database.personas.default()
    assert current is not None
    assert current.persona_id == developer.persona_id
    assert await database.personas.set_default("per_ffffffffffffffff", now=1) is False


async def test_persona_row_rejects_two_defaults_directly(database: Database) -> None:
    """Even a raw insert cannot create a second default."""
    import sqlalchemy as sa

    await _persona(database, slug="assistant", is_default=True)

    def _insert(conn: sa.Connection) -> None:
        conn.execute(
            sa.text(
                "INSERT INTO personas (persona_id, slug, display_name, system_prompt,"
                " params_json, model_id, enabled, is_default, created_at, updated_at,"
                " schema_version) VALUES ('per_00000000000000aa', 'other', 'Other', 'p',"
                " '{}', NULL, 1, 1, 1, 1, 1)"
            )
        )

    with pytest.raises(UnslothRemoteError) as excinfo:
        await database.write(_insert)
    assert excinfo.value.code == "storage_constraint"
