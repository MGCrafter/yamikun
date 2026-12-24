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


def message(world, content, name="Jessy", bot=False, *, mid=0, channel_id=300):
    author = type("Author", (), {"id": 42, "bot": bot, "__str__": lambda self: name})()
    return SimpleNamespace(
        id=mid, guild=world.guild, author=author, channel=world.guild.get_channel_or_thread(channel_id), content=content)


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
    """So räumen andere Bots Nachrichten auf, die älter als 14 Tage sind."""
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


# --- Bearbeitete Nachrichten --------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("before,after,expected", [
    ("alt", "neu", ["Vorher: alt", "Nachher: neu"]),
    ("alt", "", ["Vorher: alt", "Nachher: —"]),
    ("x" * 950, "NEUER TEXT", ["Vorher: xxx", "Nachher: NEUER TEXT"]),
    ("kurz", "y" * 2000, ["Vorher: kurz", "Nachher: yyy"]),
    ("a" * 1900 + " ALT", "a" * 1900 + " NEU", ["a ALT", "a NEU"]),  # Änderung ganz am Ende
    ("a" * 1900 + " ALT", "a" * 1900, ["a ALT", "Nachher: … a"]),
])
async def test_edit_shows_old_and_new_text(world, before, after, expected):
    await world.cog.on_message_edit(message(world, before), message(world, after))
    (entry,) = world.entries()
    old, new = entry["detail"].split("\n")
    assert old.startswith("Vorher: ") and new.startswith("Nachher: ")
    assert expected[0] in old and expected[1] in new
    assert world.send.await_args.kwargs["embed"].fields[0].value == entry["detail"]


# --- Private Threads ----------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("channel_id,hidden", [(300, False), (400, True), (401, False)])
async def test_text_from_private_threads_stays_out_of_the_log(world, channel_id, hidden):
    make_thread(world.guild, 401, 300, private=False)
    secret = message(world, "geheim", mid=5, channel_id=channel_id)
    await world.cog.on_message_delete(secret)
    await world.cog.on_message_edit(secret, message(world, "auch geheim", mid=5, channel_id=channel_id))
    await world.cog.on_raw_bulk_message_delete(SimpleNamespace(
        message_ids={5, 6}, channel_id=channel_id, guild_id=GUILD_ID, cached_messages=[secret]))
    entries = world.entries()
    assert [e["event_type"] for e in entries] == ["message_bulk_delete", "message_edit", "message_delete"]
    assert all(f"<#{channel_id}>" in e["summary"] for e in entries)
    assert all(("geheim" in e["detail"]) is not hidden for e in entries)
    shown = [str(call.kwargs["embed"].to_dict()) for call in world.send.await_args_list]
    assert len(shown) == 3 and all(("geheim" in text) is not hidden for text in shown)


@pytest.mark.asyncio
async def test_text_from_an_unknown_channel_is_treated_like_a_private_one(world):
    unknown = message(world, "geheim")
    unknown.channel = discord.PartialMessageable(world.guild._state, 402, GUILD_ID)
    await world.cog.on_message_delete(unknown)
    assert "geheim" not in world.entries()[0]["detail"]


def test_ticket_texts_saved_by_older_versions_are_not_shown_any_more(world):
    world.db.create_ticket(400, GUILD_ID, 300, 42, None, "Support", 1, 0.0)
    for channel_id in (300, 400):
        world.db.add_audit_log(GUILD_ID, "messages", "message_delete", "gelöscht", channel_id=channel_id, detail="geheim")
    world.db.add_audit_log(GUILD_ID, "members", "warning_add", "verwarnt", channel_id=400, detail="Grund: Spam")
    for entries in (world.entries(), world.db.list_audit_log(GUILD_ID, "messages")):
        details = {(e["event_type"], e["channel_id"]): e["detail"] for e in entries}
        assert details["message_delete", 300] == "geheim" and "geheim" not in details["message_delete", 400]
    assert world.entries()[0]["detail"] == "Grund: Spam"


# --- Lange Texte --------------------------------------------------------------

@pytest.mark.asyncio
async def test_very_long_summary_still_reaches_the_channel(world):
    roles = [SimpleNamespace(name="r" * 90) for _ in range(100)]
    member = lambda *roles: type("M", (), {
        "id": 42, "guild": world.guild, "nick": None, "roles": list(roles), "__str__": lambda self: "Jessy"})()
    await world.cog.on_member_update(member(), member(*roles))
    assert len(world.send.await_args.kwargs["embed"].description) <= 4096


@pytest.mark.asyncio
async def test_audit_channel_can_be_a_thread(world):
    """Das WebPanel nimmt auch Threads an, AutoMod hat dort schon immer gemeldet."""
    world.db.set_audit_channel(GUILD_ID, 400)
    await world.cog.on_message_delete(message(world, "Hallo"))
    assert world.send.await_count == 1
