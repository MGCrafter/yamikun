"""Announcer: neue Beiträge genau einmal posten, auch bei Fehlern und wechselnden Feeds."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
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


def dated(*numbers, form="rss") -> bytes:
    """Feed mit Datum in genau dieser Reihenfolge. Größere Zahlen sind neuer."""
    day = lambda n: datetime(2024, 1, 1, tzinfo=timezone.utc) + timedelta(days=n)
    if form == "atom":
        entries = "".join(
            f"<entry><id>{n}</id><title>T</title><updated>2030-01-01T00:00:00Z</updated>"
            f"<published>{day(n).isoformat()}</published><link href='https://example.test/{n}'/></entry>" for n in numbers
        )
        return f"<feed xmlns='http://www.w3.org/2005/Atom'>{entries}</feed>".encode()
    items = "".join(
        f"<item><guid>{n}</guid><link>https://example.test/{n}</link><pubDate>{format_datetime(day(n))}</pubDate></item>"
        for n in numbers
    )
    return f"<rss><channel>{items}</channel></rss>".encode()


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Cog mit echter DB. ``posted`` zeichnet die geposteten Links auf."""
    db = Database(str(tmp_path / "feeds.db"))
    db.set_announce_channel(GUILD_ID, 300)
    guild = make_guild(
        [role(5, 1, mentionable=True), role(6, 2), role(7, 3, discord.Permissions(mention_everyone=True))],
        [member(42), member(43, 7)],
        [channel(300), channel(301, overwrites=[(42, 1, {}, {"send_messages": True})]),
         channel(302, overwrites=[(42, 1, {}, {"view_channel": True})])],
    )
    cog = AnnouncerCog(SimpleNamespace(db=db, get_guild=lambda gid: guild if gid == GUILD_ID else None))
    send = AsyncMock()
    monkeypatch.setattr(discord.abc.Messageable, "send", send)

    async def poll(*names, content=None):
        cog._fetch = AsyncMock(return_value=content or rss(*names))
        before = send.await_count
        await AnnouncerCog.poll_loop.coro(cog)
        return [call.args[0].rsplit("/", 1)[-1] for call in send.await_args_list[before:]]

    async def add(*names, content=None):
        cog._fetch = AsyncMock(return_value=content or rss(*names))
        interaction = Interaction(guild.get_member(42), guild)
        await AnnouncerCog.announce_add.callback(cog, interaction, FEED_URL)
        return interaction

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


# --- Leere, umgekehrt sortierte und falsche Quellen ---------------------------

@pytest.mark.asyncio
async def test_first_entry_of_a_source_that_was_empty_is_announced(world):
    assert "✅" in (await world.add()).text
    assert await world.poll() == []
    assert await world.poll("a") == ["a"]
    assert await world.poll("a") == []
    assert await world.poll("b", "a") == ["b"]


@pytest.mark.asyncio
async def test_failed_first_post_of_an_empty_source_is_repeated(world):
    await world.add()
    world.send.side_effect = http_error(403, discord.Forbidden)
    await world.poll("a")
    await world.poll()  # vorübergehend wieder leer
    world.send.side_effect = None
    assert await world.poll("a") == ["a"]
    assert await world.poll("a") == []


@pytest.mark.asyncio
async def test_source_that_was_only_empty_by_mistake_does_not_flood_the_channel(world):
    await world.add()
    old = [f"alt{number}" for number in range(15)]
    assert await world.poll(*old) == []
    assert await world.poll("neu", *old) == ["neu"]


@pytest.mark.asyncio
async def test_temporarily_empty_source_keeps_its_known_entries(world):
    await world.add("b", "a")
    assert await world.poll() == []
    assert await world.poll("c", "b", "a") == ["c"]


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["rss", "atom"])
async def test_feed_sorted_oldest_first_announces_new_entries(world, form):
    await world.add(content=dated(1, 2, 3, form=form))
    assert await world.poll(content=dated(1, 2, 3, form=form)) == []
    assert await world.poll(content=dated(1, 2, 3, 4, 5, form=form)) == ["4", "5"]
    # Fällt vorn ein alter Beitrag weg, zählt hinten trotzdem nur der neue.
    assert await world.poll(content=dated(2, 3, 4, 5, 6, form=form)) == ["6"]
    assert await world.poll(content=dated(2, 3, 4, 5, 6, form=form)) == []


@pytest.mark.asyncio
async def test_pinned_old_entry_does_not_turn_the_order_around(world):
    await world.add(content=dated(1, 9, 8, 7))
    assert await world.poll(content=dated(1, 9, 7, 6)) == []  # 8 gelöscht, 6 nachgerückt
    assert await world.poll(content=dated(1, 10, 9, 7)) == ["10"]


@pytest.mark.asyncio
@pytest.mark.parametrize("start", [("1",), ("1", "2", "3")])
async def test_feed_without_dates_that_grows_at_its_end_announces_new_entries(world, start):
    await world.add(*start)
    assert await world.poll(*start) == []
    assert await world.poll(*start, "4") == ["4"]
    assert await world.poll(*start, "4") == []
    world.send.side_effect = http_error(403, discord.Forbidden)
    await world.poll(*start, "4", "5")
    world.send.side_effect = None
    assert await world.poll(*start, "4", "5", "6") == ["5", "6"]


@pytest.mark.asyncio
async def test_feed_without_dates_that_is_known_to_grow_at_its_end_may_add_several_at_once(world):
    await world.add("1", "2", "3")
    assert await world.poll("1", "2", "3", "4") == ["4"]
    assert await world.poll("1", "2", "3", "4") == []
    assert await world.poll("1", "2", "3", "4", "5", "6", "7") == ["5", "6", "7"]


@pytest.mark.asyncio
@pytest.mark.parametrize("start", [("c",), ("c", "b", "a")])
@pytest.mark.parametrize("older", [2, 5, 10])  # auch wenn der Feed nur etwas länger eingestellt wird
async def test_feed_without_dates_that_suddenly_shows_its_archive_stays_silent(world, start, older):
    await world.add(*start)
    archive = [f"alt{number}" for number in range(older)]
    assert await world.poll(*start, *archive) == []
    assert await world.poll("d", *start, *archive[:-1]) == ["d"]


@pytest.mark.asyncio
@pytest.mark.parametrize("saved_before_the_update", [True, False])
@pytest.mark.parametrize("same_date", [True, False])
@pytest.mark.parametrize("total", [101, 103, 105])
async def test_long_feed_without_usable_dates_keeps_its_oldest_entries_quiet(
    world, total, same_date, saved_before_the_update
):
    """Der Bot merkt sich nur die obersten 100. Der Rest steht unten, ist aber nicht neu."""
    def feed(newest):
        content = rss(*range(newest, 0, -1))
        date = b"<pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate>"
        return content.replace(b"</guid>", b"</guid>" + date) if same_date else content

    if saved_before_the_update:
        feed_id = world.db.add_feed(GUILD_ID, FEED_URL, None, "rss", None)
        world.db.set_feed_known_ids(feed_id, [str(number) for number in range(total, total - 100, -1)])
    else:
        await world.add(content=feed(total))
    assert await world.poll(content=feed(total)) == []
    assert await world.poll(content=feed(total + 1)) == [str(total + 1)]
    assert await world.poll(content=feed(total + 1)) == []


@pytest.mark.asyncio
async def test_feed_without_dates_stays_quiet_when_it_outgrows_the_known_ids(world):
    feed_id = world.db.add_feed(GUILD_ID, FEED_URL, None, "rss", None)
    world.db.set_feed_known_ids(feed_id, [str(number) for number in range(299, 0, -1)])
    for newest in range(300, 304):
        assert await world.poll(*range(newest, 0, -1)) == [str(newest)]
        assert await world.poll(*range(newest, 0, -1)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("dates", [
    (3, 1, 5, 2, 7, 4), (3, 5), (1, 2, 3), tuple(range(1, 30)),  # nach letzter Aktivität oder Bearbeitung sortiert
])
async def test_new_entry_at_the_top_always_counts_whatever_the_other_dates_say(world, dates):
    await world.add(content=dated(*dates))
    assert await world.poll(content=dated(99, *dates)) == ["99"]
    assert await world.poll(content=dated(99, *dates)) == []


@pytest.mark.asyncio
async def test_single_wrong_date_does_not_hide_the_order_of_a_long_feed(world):
    dates = [*range(4, 15), 3, *range(20, 30)]
    await world.add(content=dated(*dates))
    assert await world.poll(content=dated(*dates, 30)) == ["30"]


@pytest.mark.asyncio
async def test_long_feed_sorted_oldest_first_is_read_from_its_end(world):
    await world.add(content=dated(*range(250)))
    assert await world.poll(content=dated(*range(252))) == ["250", "251"]


@pytest.mark.asyncio
@pytest.mark.parametrize("date", ["", "gestern", "Mon, 99 Foo 2024 99:99:99", "2024-13-45", "0001-01-01T00:00:00+23:59",
                                  "2024-01-01", "9" * 5000])
async def test_odd_dates_do_not_break_a_feed(world, date):
    feed = lambda *names: ("<rss><channel>" + "".join(
        f"<item><guid>{n}</guid><link>https://example.test/{n}</link><pubDate>{date}</pubDate></item>" for n in names
    ) + "</channel></rss>").encode()
    assert "✅" in (await world.add(content=feed("b", "a"))).text
    assert await world.poll(content=feed("c", "b", "a")) == ["c"]


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [
    b"<html xmlns='http://www.w3.org/1999/xhtml'><body><p>Hallo</p></body></html>",
    b"<html><body><item><guid>1</guid></item></body></html>",
    b"<urlset><url><loc>https://example.test/</loc></url></urlset>",
    b"<!doctype html><html><body>Hallo<br></body></html>",
    b'{"items": []}', b" ",
])
async def test_pages_that_are_no_feed_are_rejected(world, content):
    interaction = await world.add(content=content)
    assert interaction.text.startswith("⚠️") and "Feed" in interaction.text
    assert world.db.all_feeds() == []


@pytest.mark.asyncio
async def test_error_page_instead_of_the_feed_changes_nothing(world):
    await world.add()
    known = world.db.get_feed_known_ids(world.db.all_feeds()[0]["id"])
    assert await world.poll(content=b"<html><body>Wartung</body></html>") == []
    assert known == world.db.get_feed_known_ids(world.db.all_feeds()[0]["id"]) == []
    assert await world.poll("a") == ["a"]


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


@pytest.mark.asyncio
async def test_old_row_without_any_entry_announces_the_first_one(world):
    """Beim Hinzufügen war die Quelle leer, die alte Version hat dazu nichts gespeichert."""
    world.db.add_feed(GUILD_ID, FEED_URL, None, "rss", None)
    assert await world.poll() == []
    assert await world.poll("a") == ["a"]


@pytest.mark.asyncio
async def test_empty_answer_does_not_erase_what_an_old_row_knows(world):
    world.db.add_feed(GUILD_ID, FEED_URL, None, "rss", "b")
    assert await world.poll() == []
    assert await world.poll("c", "b", "a") == ["c"]


@pytest.mark.asyncio
async def test_old_rows_of_feeds_sorted_oldest_first_announce_nothing_old(world):
    """Die alte Version hielt dort den ältesten Beitrag für den neuesten."""
    world.db.add_feed(GUILD_ID, FEED_URL, None, "rss", "1")
    assert await world.poll(content=dated(*range(1, 9))) == []
    assert await world.poll(content=dated(*range(1, 10))) == ["9"]


@pytest.mark.asyncio
@pytest.mark.parametrize("known,feed,first,then", [
    (range(1, 4), range(1, 4), [], ["4"]),
    (range(1, 4), range(1, 5), ["4"], ["5"]),  # während des Updates erschienen
    # Bisher zählten nur die 100 obersten Beiträge, die neueren hat der Bot nie gesehen.
    (range(100), range(101), [], ["101"]),
    (range(100), range(150), [], ["150"]),
    (range(100), range(250), [], ["250"]),
])
async def test_saved_state_of_feeds_sorted_oldest_first_is_taken_over(world, known, feed, first, then):
    feed_id = world.db.add_feed(GUILD_ID, FEED_URL, None, "rss", None)
    world.db.conn.execute(
        "UPDATE feeds SET known_entry_ids = ?, last_entry_id = ? WHERE id = ?",
        (json.dumps([str(number) for number in known]), str(known[0]), feed_id))
    assert await world.poll(content=dated(*feed)) == first
    assert await world.poll(content=dated(*feed)) == []
    assert await world.poll(content=dated(*feed, feed[-1] + 1)) == then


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


# --- Eigene Rechte im Ziel-Channel ---------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("target", [301, 302])  # nicht schreiben / nicht einmal sehen
async def test_nobody_reaches_a_channel_through_the_bot_that_is_closed_to_them(world, target):
    async def run(command, *args, uid=42):
        interaction = Interaction(world.guild.get_member(uid), world.guild)
        await getattr(AnnouncerCog, command).callback(world.cog, interaction, *args)
        return interaction.text

    assert (await run("announce_channel", world.guild.get_channel(target))).startswith("⛔")
    assert world.db.get_announce_channel(GUILD_ID) == 300
    assert (await run("announce_channel", world.guild.get_channel(target), uid=43)).startswith("✅")
    # Der Channel ist von jemand anderem gesetzt oder wurde erst später gesperrt.
    assert (await run("announce_post", "https://example.test/x")).startswith("⛔")
    world.cog._fetch = AsyncMock(return_value=rss("a"))
    assert (await run("announce_add", FEED_URL)).startswith("⛔")
    assert world.db.all_feeds() == []
    world.send.assert_not_awaited()
    assert (await run("announce_post", "https://example.test/x", uid=43)).startswith("✅")
    assert (await run("announce_add", FEED_URL, uid=43)).startswith("✅")


# --- Erwähnungen und lange Listen ---------------------------------------------

@pytest.mark.asyncio
async def test_feed_posts_never_mention_anyone(world):
    await world.add("a")
    await world.poll("b", "a")
    mentions = world.send.await_args.kwargs["allowed_mentions"]
    assert mentions.to_dict() == discord.AllowedMentions.none().to_dict()


@pytest.mark.asyncio
@pytest.mark.parametrize("user_id,roles", [(42, [5]), (43, [5, 6])])
async def test_manual_post_only_mentions_what_the_member_may_mention(world, user_id, roles):
    interaction = Interaction(world.guild.get_member(user_id), world.guild)
    await AnnouncerCog.announce_post.callback(
        world.cog, interaction, "https://example.test/x", "@everyone <@&5> <@&6>")
    mentions = world.send.await_args.kwargs["allowed_mentions"]
    assert mentions.everyone is False and [r.id for r in mentions.roles] == roles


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
