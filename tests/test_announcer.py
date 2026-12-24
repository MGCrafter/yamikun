"""Announcer: neue Beiträge genau einmal posten, auch bei Fehlern und wechselnden Feeds."""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from cogs import announcer
from cogs.announcer import MAX_POSTS_PER_POLL, AnnouncerCog
from db import Database
from discord_stubs import GUILD_ID, Interaction, channel, http_error, make_guild, member, role

FEED_URL = "https://example.test/feed.xml"


def rss(*names) -> bytes:
    items = "".join(
        f"<item><title>Titel {n}</title><guid>{n}</guid><link>https://example.test/{n}</link></item>" for n in names
    )
    return f"<rss><channel>{items}</channel></rss>".encode()


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Cog mit echter DB. ``posted`` zeichnet die geposteten Links auf."""
    db = Database(str(tmp_path / "feeds.db"))
    db.set_announce_channel(GUILD_ID, 300)
    guild = make_guild(
        [role(5, 1, mentionable=True), role(6, 2), role(7, 3, discord.Permissions(mention_everyone=True))],
        [member(42), member(43, 7)], [channel(300)],
    )
    cog = AnnouncerCog(SimpleNamespace(db=db, get_guild=lambda gid: guild if gid == GUILD_ID else None))
    send = AsyncMock()
    monkeypatch.setattr(discord.abc.Messageable, "send", send)

    async def poll(*names):
        cog._fetch = AsyncMock(return_value=rss(*names))
        before = send.await_count
        await AnnouncerCog.poll_loop.coro(cog)
        return [call.args[0].rsplit("/", 1)[-1] for call in send.await_args_list[before:]]

    async def add(*names):
        cog._fetch = AsyncMock(return_value=rss(*names))
        await AnnouncerCog.announce_add.callback(cog, Interaction(guild.get_member(42), guild), FEED_URL)

    yield SimpleNamespace(cog=cog, db=db, guild=guild, send=send, poll=poll, add=add)
    db.close()


# --- Alte Beiträge ------------------------------------------------------------

@pytest.mark.asyncio
async def test_new_entries_are_posted_once_oldest_first(world):
    await world.add("c", "b", "a")
    assert await world.poll("c", "b", "a") == []
    assert await world.poll("e", "d", "c", "b") == ["d", "e"]
    assert await world.poll("e", "d", "c", "b") == []


@pytest.mark.asyncio
async def test_deleted_newest_entry_does_not_repeat_old_ones(world):
    await world.add("d", "c", "b")
    # Das neueste Video ist weg, dafür rückt am Ende ein älteres nach.
    assert await world.poll("c", "b", "a") == []
    assert await world.poll("e", "c", "b", "a") == ["e"]


@pytest.mark.asyncio
async def test_outdated_copy_of_the_feed_is_ignored(world):
    await world.add("c", "b", "a")
    assert await world.poll("d", "c", "b") == ["d"]
    assert await world.poll("c", "b", "a") == []
    assert await world.poll("d", "c", "b") == []


@pytest.mark.asyncio
async def test_feed_that_only_shows_its_latest_entry_still_works(world):
    await world.add("a")
    assert await world.poll("b") == ["b"]
    assert await world.poll("a") == []


@pytest.mark.asyncio
async def test_known_ids_stay_bounded(world, monkeypatch):
    monkeypatch.setattr(announcer, "MAX_KNOWN_IDS", 4)
    await world.add("b", "a")
    for new in ("c", "d", "e", "f"):
        assert await world.poll(new, "b", "a") == [new]
    feed_id = world.db.all_feeds()[0]["id"]
    assert world.db.get_feed_known_ids(feed_id) == ["f", "b", "a", "e"]


# --- Bestehende Datenbanken ---------------------------------------------------

def test_existing_feed_table_gets_the_new_column_without_losing_rows(tmp_path):
    path = str(tmp_path / "old.db")
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE feeds (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, "
            "feed_url TEXT NOT NULL, label TEXT, kind TEXT NOT NULL DEFAULT 'rss', last_entry_id TEXT)"
        )
        conn.execute("INSERT INTO feeds (guild_id, feed_url, last_entry_id) VALUES (1, 'x', 'c')")
    conn.close()
    db = Database(path)
    row = db.all_feeds()[0]
    assert row["last_entry_id"] == "c" and db.get_feed_known_ids(row["id"]) is None
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("last_id,feed,expected", [
    ("c", ("c", "b", "a"), []),
    ("c", ("d", "c", "b", "a"), ["d"]),
    ("weg", ("c", "b", "a"), []),
    (None, ("c", "b", "a"), []),
])
async def test_old_row_never_announces_old_entries(world, last_id, feed, expected):
    world.db.add_feed(GUILD_ID, FEED_URL, None, "rss", last_id)
    assert await world.poll(*feed) == expected
    assert await world.poll(*feed) == []
    assert await world.poll("neu", *feed) == ["neu"]


# --- Fehler beim Posten -------------------------------------------------------

@pytest.mark.asyncio
async def test_error_on_second_post_does_not_repeat_the_first(world):
    await world.add("a")
    world.send.side_effect = [None, http_error(500)]
    assert await world.poll("c", "b", "a") == ["b", "c"]
    world.send.side_effect = None
    assert await world.poll("c", "b", "a") == ["c"]
    assert await world.poll("c", "b", "a") == []


@pytest.mark.asyncio
async def test_missing_permission_keeps_only_the_newest_entries_pending(world, caplog):
    await world.add("a0")
    world.send.side_effect = http_error(403, discord.Forbidden)
    names = ["a0"]
    for number in range(1, 9):
        names.insert(0, f"a{number}")
        await world.poll(*names)
    assert sum("Announce-Channel" in record.getMessage() for record in caplog.records) == 1
    world.send.side_effect = None
    assert await world.poll(*names) == [f"a{number}" for number in range(9 - MAX_POSTS_PER_POLL, 9)]
    assert await world.poll(*names) == []
    # Nach einer erfolgreichen Zustellung wird ein neues Problem wieder gemeldet.
    world.send.side_effect = http_error(403, discord.Forbidden)
    await world.poll("a9", *names)
    assert sum("Announce-Channel" in record.getMessage() for record in caplog.records) == 2


@pytest.mark.asyncio
async def test_entry_rejected_by_discord_does_not_block_later_ones(world):
    await world.add("a")
    world.send.side_effect = [http_error(400), None]
    assert await world.poll("c", "b", "a") == ["b", "c"]
    assert await world.poll("c", "b", "a") == []


@pytest.mark.asyncio
async def test_entries_wait_while_the_server_is_unavailable(world):
    await world.add("a")
    guild, world.cog.bot.get_guild = world.cog.bot.get_guild, lambda gid: None
    assert await world.poll("b", "a") == []
    world.cog.bot.get_guild = guild
    assert await world.poll("b", "a") == ["b"]


@pytest.mark.asyncio
async def test_entries_without_announce_channel_are_not_posted_later(world):
    await world.add("a")
    world.db.set_announce_channel(GUILD_ID, None)
    assert await world.poll("b", "a") == []
    world.db.set_announce_channel(GUILD_ID, 300)
    assert await world.poll("b", "a") == []


# --- Erwähnungen und lange Listen ---------------------------------------------

@pytest.mark.asyncio
async def test_feed_posts_never_mention_anyone(world):
    await world.add("a")
    await world.poll("b", "a")
    mentions = world.send.await_args.kwargs["allowed_mentions"]
    assert mentions.to_dict() == discord.AllowedMentions.none().to_dict()


@pytest.mark.asyncio
@pytest.mark.parametrize("user_id,everyone,roles", [(42, False, [5]), (43, True, [5, 6])])
async def test_manual_post_only_mentions_what_the_member_may_mention(world, user_id, everyone, roles):
    interaction = Interaction(world.guild.get_member(user_id), world.guild)
    await AnnouncerCog.announce_post.callback(
        world.cog, interaction, "https://example.test/x", "@everyone <@&5> <@&6>")
    mentions = world.send.await_args.kwargs["allowed_mentions"]
    assert mentions.everyone is everyone and [r.id for r in mentions.roles] == roles


@pytest.mark.asyncio
async def test_long_feed_list_is_split(world):
    for number in range(20):
        world.db.add_feed(GUILD_ID, f"https://example.test/{number}/" + "x" * 150, f"Label {number}", "rss", None)
    interaction = Interaction(world.guild.get_member(42), world.guild)
    await AnnouncerCog.announce_list.callback(world.cog, interaction)
    texts = [text for _kind, text, _kwargs in interaction.sent]
    assert len(texts) > 1 and all(len(text) <= 2000 for text in texts)
    assert all(f'„Label {number}"' in "\n".join(texts) for number in range(20))
    assert all(kwargs["ephemeral"] for _kind, _text, kwargs in interaction.sent)
