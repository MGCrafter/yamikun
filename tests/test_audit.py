"""Audit-Log: gelöschte Nachrichten ohne Lücken und ohne doppelte Einträge."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from cogs import audit
from cogs.audit import AuditCog
from db import Database
from discord_stubs import GUILD_ID, channel, make_guild, make_thread


@pytest.fixture
def world(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "audit.db"))
    guild = make_guild(channels=[channel(300, name="chat"), channel(301, name="logs")])
    make_thread(guild, 400, 300)
    db.set_audit_channel(GUILD_ID, 301)
    send = AsyncMock()
    monkeypatch.setattr(discord.abc.Messageable, "send", send)
    monkeypatch.setattr(audit, "UNKNOWN_DELETE_WAIT", 0.02, raising=False)
    cog = AuditCog(SimpleNamespace(db=db, get_guild=lambda gid: guild if gid == GUILD_ID else None))
    yield SimpleNamespace(cog=cog, db=db, guild=guild, send=send, entries=lambda: db.list_audit_log(GUILD_ID))
    db.close()


def message(world, content, name="Jessy", bot=False):
    author = type("Author", (), {"id": 42, "bot": bot, "__str__": lambda self: name})()
    return SimpleNamespace(guild=world.guild, author=author, channel=world.guild.get_channel(300), content=content)


def deleted(cached=None, channel_id=300, guild_id=GUILD_ID):
    return SimpleNamespace(message_id=1, channel_id=channel_id, guild_id=guild_id, cached_message=cached)


@pytest.mark.asyncio
async def test_cached_message_is_logged_once_with_its_content(world):
    cached = message(world, "Hallo")
    await asyncio.gather(world.cog.on_raw_message_delete(deleted(cached)), world.cog.on_message_delete(cached))
    assert [(e["event_type"], e["detail"]) for e in world.entries()] == [("message_delete", "Hallo")]


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_id", [300, 400, 401])
async def test_uncached_message_is_logged_with_unknown_content(world, channel_id):
    await world.cog.on_raw_message_delete(deleted(channel_id=channel_id))
    (entry,) = world.entries()
    assert (entry["event_type"], entry["channel_id"], entry["actor_id"]) == ("message_delete", channel_id, None)
    assert f"<#{channel_id}>" in entry["summary"] and "unbekannt" in entry["detail"]
    assert world.send.await_count == 1


@pytest.mark.asyncio
async def test_messages_outside_of_known_servers_are_ignored(world):
    await world.cog.on_raw_message_delete(deleted(guild_id=None))
    await world.cog.on_raw_message_delete(deleted(guild_id=555))
    await world.cog.on_raw_bulk_message_delete(
        SimpleNamespace(message_ids={1, 2}, channel_id=300, guild_id=None, cached_messages=[]))
    assert world.entries() == []


@pytest.mark.asyncio
async def test_many_single_deletions_of_old_messages_become_one_entry(world):
    """/purge löscht Nachrichten älter als 14 Tage einzeln."""
    await asyncio.gather(
        *(world.cog.on_raw_message_delete(deleted()) for _ in range(30)),
        world.cog.on_raw_message_delete(deleted(channel_id=400)),
    )
    assert sorted((e["channel_id"], "30" in e["summary"]) for e in world.entries()) == [(300, True), (400, False)]
    await world.cog.on_raw_message_delete(deleted())
    assert len(world.entries()) == 3


@pytest.mark.asyncio
async def test_bulk_delete_writes_one_summary(world):
    cached = [message(world, f"Text {number}") for number in range(3)] + [message(world, "")]
    await world.cog.on_raw_bulk_message_delete(SimpleNamespace(
        message_ids=set(range(50)), channel_id=300, guild_id=GUILD_ID, cached_messages=cached))
    (entry,) = world.entries()
    assert (entry["category"], entry["event_type"], entry["channel_id"]) == ("messages", "message_bulk_delete", 300)
    assert "50" in entry["summary"] and "<#300>" in entry["summary"]
    assert "Jessy: Text 0" in entry["detail"] and "46" in entry["detail"]
    assert world.send.await_count == 1


@pytest.mark.asyncio
async def test_bulk_delete_detail_fits_into_the_embed(world):
    cached = [message(world, "x" * 500) for _ in range(100)]
    await world.cog.on_raw_bulk_message_delete(SimpleNamespace(
        message_ids=set(range(100)), channel_id=300, guild_id=GUILD_ID, cached_messages=cached))
    (entry,) = world.entries()
    assert len(entry["detail"]) <= 1024 and "weitere" in entry["detail"]
    assert entry["detail"].count("Jessy: ") > 3


@pytest.mark.asyncio
async def test_bulk_delete_respects_the_disabled_category(world):
    world.db.set_audit_setting(GUILD_ID, "messages", False)
    await world.cog.on_raw_bulk_message_delete(SimpleNamespace(
        message_ids={1, 2}, channel_id=300, guild_id=GUILD_ID, cached_messages=[]))
    await world.cog.on_raw_message_delete(deleted())
    assert world.entries() == []
