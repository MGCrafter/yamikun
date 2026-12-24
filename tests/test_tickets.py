"""Tickets: Panel-Emojis, Limits, gleichzeitige Klicks, gelöschte Threads, Transcripts."""
from __future__ import annotations

import asyncio
import errno
import json
import sqlite3
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import discord
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import cogs.tickets as tickets
from cogs.tickets import MAX_OPEN_PER_USER, TicketCog, normalize_category_emoji
from cogs.webpanel import WebPanelCog
from db import Database
from discord_stubs import BOT_ID, GUILD_ID, Interaction, channel, http_error, make_guild, make_thread, member, role
from webpanel import constants
from webpanel.middleware import cache_compress_middleware

PANEL, LOG, USER, ADMIN = 300, 301, 42, 1
CUSTOM = "<:bug:123456789012345678>"
DISCORD_FAILURES = [http_error(403, discord.Forbidden), http_error(503, discord.DiscordServerError),
                    aiohttp.ServerDisconnectedError()]


@pytest.fixture
def db(tmp_path):
    database = Database(str(tmp_path / "bot.db"))
    yield database
    database.close()


@pytest.fixture
def server(db, tmp_path, monkeypatch):
    monkeypatch.setattr(constants, "STATIC_DIR", tmp_path / "static")
    guild = make_guild([role(9, 5)], [member(BOT_ID, 9), member(USER), member(ADMIN)], [channel(PANEL), channel(LOG)])
    http = guild._state.http
    created = iter(range(5000, 5100))

    async def start_thread(*_args, **_kwargs):
        await asyncio.sleep(0.001)
        thread = make_thread(guild, next(created), PANEL)
        return {"id": str(thread.id), "parent_id": str(PANEL), "owner_id": str(BOT_ID), "name": "ticket", "type": 12,
                "member_count": 1, "message_count": 1, "rate_limit_per_user": 0, "guild_id": str(GUILD_ID),
                "thread_metadata": {"archived": False, "auto_archive_duration": 1440, "locked": False,
                                    "archive_timestamp": "2024-01-01T00:00:00+00:00"}}
    http.start_thread_without_message.side_effect = start_thread
    http.get_channel.side_effect = http_error(404, discord.NotFound)
    db.set_ticket_config(GUILD_ID, enabled=True, log_channel_id=LOG)
    log = AsyncMock()
    monkeypatch.setattr(discord.Thread, "send", AsyncMock())
    monkeypatch.setattr(discord.TextChannel, "send", log)
    cog = TicketCog(SimpleNamespace(db=db))
    return SimpleNamespace(guild=guild, cog=cog, http=http, db=db, log=log, panel=guild.get_channel(PANEL))


def click(server, uid=USER, where=None):
    return Interaction(server.guild.get_member(uid), server.guild, where or server.panel)


def add_open(server, *thread_ids, parent=PANEL):
    for number, tid in enumerate(thread_ids, 1):
        server.db.create_ticket(tid, GUILD_ID, parent, USER, None, "Support", number, 0.0)


# --- Emojis und Panel ----------------------------------------------------------


def test_category_emoji_is_normalized_or_rejected():
    assert normalize_category_emoji("  ") is None
    assert normalize_category_emoji(" 🎫 ") == "🎫"
    assert normalize_category_emoji(CUSTOM) == CUSTOM
    assert normalize_category_emoji("<a:party:123456789012345678>") == "<a:party:123456789012345678>"
    assert normalize_category_emoji("bug:123456789012345678") == CUSTOM
    for invalid in (":bug:", "Bug", "🎫🎟️", "<:bug:>", "123456789012345678"):
        with pytest.raises(ValueError):
            normalize_category_emoji(invalid)


class FakePanel(discord.TextChannel):
    """Lehnt wie Discord Menüs mit ungültigen Emojis ab und protokolliert die Reihenfolge."""

    def __init__(self, server, *, accepts=()):
        super().__init__(state=server.guild._state, guild=server.guild, data=channel(PANEL))
        server.guild._channels[PANEL] = self
        self.accepts, self.log = accepts, []

    async def _publish(self, kind, view):
        emojis = [str(option.emoji) if option.emoji else None for option in view.children[0].options]
        if any(emoji and emoji not in self.accepts for emoji in emojis):
            raise http_error(400)
        self.log.append((kind, emojis))
        return SimpleNamespace(id=888)

    async def send(self, *, embed, view):
        return await self._publish("send", view)

    async def fetch_message(self, _mid):
        async def delete():
            self.log.append(("delete", None))
        return SimpleNamespace(delete=delete, edit=lambda *, embed, view: self._publish("edit", view))


@pytest.mark.asyncio
async def test_invalid_emoji_is_rejected_and_changes_nothing(server):
    interaction = click(server, ADMIN)
    await TicketCog.category_add.callback(server.cog, interaction, "Fehler", ":bug:", None)
    assert "kein gültiges Emoji" in interaction.text and server.db.list_ticket_categories(GUILD_ID) == []
    await TicketCog.category_add.callback(server.cog, click(server, ADMIN), " Fehler ", "🐛", None)
    assert [(c["label"], c["emoji"]) for c in server.db.list_ticket_categories(GUILD_ID)] == [("Fehler", "🐛")]


@pytest.mark.asyncio
async def test_old_invalid_and_foreign_emojis_do_not_break_the_panel(server):
    panel = FakePanel(server, accepts=("🎫",))
    server.db.add_ticket_category(GUILD_ID, "Alt", ":bug:", None)
    server.db.add_ticket_category(GUILD_ID, "Gut", "🎫", None)
    server.db.set_ticket_panel(GUILD_ID, PANEL, 777)
    await server.cog.post_panel(server.guild, panel)
    assert panel.log == [("send", [None, "🎫"]), ("delete", None)]
    server.db.add_ticket_category(GUILD_ID, "Fremd", CUSTOM, None)
    await server.cog.refresh_panel(server.guild)
    assert panel.log[-1] == ("edit", [None, None, None])


@pytest.mark.asyncio
async def test_failed_panel_keeps_the_old_one(server):
    panel = FakePanel(server)
    panel._publish = AsyncMock(side_effect=http_error(400))
    server.db.set_ticket_panel(GUILD_ID, PANEL, 777)
    interaction = click(server, ADMIN, panel)
    await TicketCog.ticket_panel.callback(server.cog, interaction, None)
    assert panel.log == [] and "abgelehnt" in interaction.text
    assert server.db.get_ticket_config(GUILD_ID)["panel_message_id"] == 777


@pytest.mark.asyncio
async def test_panel_changes_are_answered_before_discord_is_asked(server):
    """Ein Klick verfällt nach 3 Sekunden. Danach sähe eine gespeicherte Änderung wie ein Fehler aus."""
    panel = FakePanel(server)
    server.db.set_ticket_panel(GUILD_ID, PANEL, 777)
    fetch, answered = panel.fetch_message, []

    async def slow_fetch(mid):
        answered.append(interaction.response.is_done())
        return await fetch(mid)
    panel.fetch_message = slow_fetch
    for command, args, expected in (
        (TicketCog.category_add, ("Fragen", None, None), "angelegt"),
        (TicketCog.category_remove, (1,), "entfernt"),
        (TicketCog.ticket_disable, (), "deaktiviert"),
    ):
        interaction = click(server, ADMIN, panel)
        await command.callback(server.cog, interaction, *args)
        assert interaction.kinds == ["defer", "followup"] and expected in interaction.text
        assert all(kwargs["ephemeral"] for _kind, _text, kwargs in interaction.sent)
    assert answered == [True] * 3
    assert server.db.list_ticket_categories(GUILD_ID) == [] and not server.db.get_ticket_config(GUILD_ID)["enabled"]


# --- Öffnen und Schließen ------------------------------------------------------


@pytest.mark.asyncio
async def test_quick_clicks_open_only_one_ticket(server):
    clicks = [click(server) for _ in range(5)]
    await asyncio.gather(*(server.cog.open_ticket(interaction, "0") for interaction in clicks))
    assert server.db.count_open_tickets(GUILD_ID, USER) == 1
    assert sum("gerade erstellt" in interaction.text for interaction in clicks) == 4
    await server.cog.open_ticket(click(server), "0")
    assert server.db.count_open_tickets(GUILD_ID, USER) == 2


@pytest.mark.asyncio
async def test_deleted_threads_and_channels_close_their_tickets(server):
    add_open(server, 2000, 2001)
    add_open(server, 2002, parent=333)
    await server.cog.on_raw_thread_delete(SimpleNamespace(thread_id=2000, guild_id=GUILD_ID))
    await server.cog.on_guild_channel_delete(SimpleNamespace(id=333))
    assert [t["thread_id"] for t in server.db.list_open_tickets(GUILD_ID)] == [2001]


@pytest.mark.asyncio
async def test_limit_ignores_threads_deleted_while_the_bot_was_offline(server):
    add_open(server, *range(2000, 2000 + MAX_OPEN_PER_USER))
    interaction = click(server)
    await server.cog.open_ticket(interaction, "0")
    assert "wurde erstellt" in interaction.text and server.db.count_open_tickets(GUILD_ID, USER) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [http_error(403, discord.Forbidden), http_error(503)])
async def test_limit_still_counts_threads_that_exist_or_cannot_be_checked(server, error):
    make_thread(server.guild, 2000, PANEL)
    add_open(server, *range(2000, 2000 + MAX_OPEN_PER_USER))
    server.http.get_channel.side_effect = error
    interaction = click(server)
    await server.cog.open_ticket(interaction, "0")
    assert "bereits 3 offene Tickets" in interaction.text


@pytest.mark.asyncio
@pytest.mark.parametrize("error", DISCORD_FAILURES)
async def test_failed_first_message_leaves_no_ticket_and_can_be_repeated(server, monkeypatch, error):
    monkeypatch.setattr(discord.Thread, "send", AsyncMock(side_effect=error))
    for _ in range(MAX_OPEN_PER_USER + 1):
        interaction = click(server)
        await server.cog.open_ticket(interaction, "0")
        assert interaction.kinds == ["defer", "followup"] and "⚠️" in interaction.text
        assert ("Nachrichten in Threads senden" in interaction.text) is isinstance(error, discord.Forbidden)
    assert server.db.count_open_tickets(GUILD_ID, USER) == 0 and server.db.list_tickets(GUILD_ID) == []
    assert server.http.delete_channel.await_count == MAX_OPEN_PER_USER + 1
    monkeypatch.setattr(discord.Thread, "send", AsyncMock())
    interaction = click(server)
    await server.cog.open_ticket(interaction, "0")
    assert "wurde erstellt" in interaction.text and server.db.count_open_tickets(GUILD_ID, USER) == 1


@pytest.mark.asyncio
async def test_failed_ticket_is_forgotten_even_if_the_thread_cannot_be_deleted(server, monkeypatch):
    monkeypatch.setattr(discord.Thread, "send", AsyncMock(side_effect=http_error(403, discord.Forbidden)))
    server.http.delete_channel.side_effect = server.http.edit_channel.side_effect = aiohttp.ServerDisconnectedError()
    interaction = click(server)
    await server.cog.open_ticket(interaction, "0")
    assert "⚠️" in interaction.text and server.db.count_open_tickets(GUILD_ID, USER) == 0
    assert server.http.edit_channel.await_args.kwargs["archived"] is True


@pytest.mark.asyncio
async def test_connection_errors_around_a_new_ticket_are_answered(server):
    create = server.http.start_thread_without_message.side_effect
    server.http.start_thread_without_message.side_effect = aiohttp.ServerDisconnectedError()
    interaction = click(server)
    await server.cog.open_ticket(interaction, "0")
    assert "nicht erstellt" in interaction.text and server.db.count_open_tickets(GUILD_ID, USER) == 0
    # Die Erwähnung in der ersten Nachricht holt das Mitglied auch ohne add_user in den Thread.
    server.http.start_thread_without_message.side_effect = create
    server.http.add_user_to_thread.side_effect = aiohttp.ServerDisconnectedError()
    interaction = click(server)
    await server.cog.open_ticket(interaction, "0")
    assert "wurde erstellt" in interaction.text and server.db.count_open_tickets(GUILD_ID, USER) == 1


class ClosingThread(discord.Thread):
    """Ticket-Thread mit festem Verlauf. Fehler in ``read_errors`` und ``edit_errors`` treten je einmal auf."""

    def __init__(self, server, *messages, tid=5000):
        template = make_thread(server.guild, tid, PANEL)
        for name in discord.Thread.__slots__:
            if hasattr(template, name):
                setattr(self, name, getattr(template, name))
        self.messages, self.edits = messages, []
        self.read_errors, self.edit_errors = [], []

    async def _history(self):
        for message in self.messages:
            await asyncio.sleep(0)
            yield message
            if self.read_errors:  # mitten im Verlauf
                raise self.read_errors.pop(0)

    def history(self, **_kwargs):
        return self._history()

    async def edit(self, **kwargs):
        if self.edit_errors:
            raise self.edit_errors.pop(0)
        self.edits.append(kwargs)
        self.archived, self.locked = kwargs["archived"], kwargs["locked"]


def message(server, *attachments, content="Hallo"):
    return SimpleNamespace(author=server.guild.get_member(USER), clean_content=content, attachments=list(attachments),
                           created_at=discord.utils.utcnow())


def attachment(name, kind, data=b"daten", *, size=None, error=None):
    return SimpleNamespace(filename=name, content_type=kind, size=len(data) if size is None else size,
                           url=f"https://cdn.discordapp.com/{name}?ex=1", read=AsyncMock(return_value=data, side_effect=error))


def transcripts(server):
    rows = server.db.list_ticket_transcripts(GUILD_ID)
    return [json.loads(server.db.get_ticket_transcript(row["token"])["data"]) for row in rows]


@pytest.mark.asyncio
async def test_double_click_on_close_creates_one_transcript(server):
    thread = ClosingThread(server, message(server))
    add_open(server, 5000)
    await asyncio.gather(*(server.cog.close_ticket_flow(click(server, where=thread)) for _ in range(2)))
    assert len(transcripts(server)) == 1 and server.log.await_count == 1


@pytest.mark.asyncio
async def test_expired_click_still_closes_the_ticket(server):
    thread = ClosingThread(server, message(server))
    add_open(server, 5000)
    interaction = click(server, where=thread)
    interaction.response.send_message = AsyncMock(side_effect=http_error(404, discord.NotFound))
    await server.cog.close_ticket_flow(interaction)
    assert len(transcripts(server)) == 1 and thread.edits[0]["archived"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", DISCORD_FAILURES)
async def test_unreadable_history_keeps_the_ticket_open_for_another_try(server, error):
    thread = ClosingThread(server, message(server), message(server, content="Zweite"))
    thread.read_errors = [error]
    add_open(server, 5000)
    first = click(server, where=thread)
    await server.cog.close_ticket_flow(first)
    assert "bleibt offen" in first.text
    assert transcripts(server) == [] and thread.edits == [] and server.log.await_count == 0
    assert server.db.get_ticket(5000)["status"] == "open"
    await server.cog.close_ticket_flow(click(server, where=thread))
    assert [entry["content"] for entry in transcripts(server)[0]] == ["Hallo", "Zweite"]
    assert server.db.get_ticket(5000)["status"] == "closed" and server.log.await_count == 1


@pytest.mark.asyncio
async def test_empty_history_keeps_the_ticket_open_and_names_the_missing_right(server):
    # Ohne „Nachrichtenverlauf anzeigen“ antwortet Discord mit einer leeren Liste statt mit einem Fehler.
    thread = ClosingThread(server)
    add_open(server, 5000)
    first = click(server, where=thread)
    await server.cog.close_ticket_flow(first)
    assert "bleibt offen" in first.text and "Nachrichtenverlauf anzeigen" in first.text
    assert transcripts(server) == [] and thread.edits == [] and server.log.await_count == 0
    assert server.db.get_ticket(5000)["status"] == "open"
    thread.messages = (message(server),)
    await server.cog.close_ticket_flow(click(server, where=thread))
    assert [entry["content"] for entry in transcripts(server)[0]] == ["Hallo"]
    assert server.db.get_ticket(5000)["status"] == "closed" and thread.locked


@pytest.mark.asyncio
async def test_empty_transcript_of_an_old_version_is_replaced(server):
    thread = ClosingThread(server, message(server))
    add_open(server, 5000)
    server.db.close_ticket(5000)
    store(server, "leer", 0)
    server.db.conn.execute("UPDATE ticket_transcripts SET thread_id = 5000, message_count = 0, data = '[]'")
    await server.cog.close_ticket_flow(click(server, where=thread))
    assert [len(entries) for entries in transcripts(server)] == [1] and thread.locked
    assert server.db.get_ticket_transcript("leer")["message_count"] == 1


@pytest.mark.asyncio
async def test_answer_goes_to_the_thread_if_the_click_has_expired(server):
    thread = ClosingThread(server, message(server))
    thread.read_errors = [http_error(503)]
    add_open(server, 5000)
    interaction = click(server, where=thread)
    interaction.response.send_message = AsyncMock(side_effect=aiohttp.ServerDisconnectedError())
    interaction.followup.send = AsyncMock(side_effect=http_error(404, discord.NotFound))
    await server.cog.close_ticket_flow(interaction)
    assert "bleibt offen" in discord.Thread.send.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", DISCORD_FAILURES)
async def test_unlocked_thread_is_reported_and_locked_by_the_next_click(server, error):
    thread = ClosingThread(server, message(server))
    thread.edit_errors = [error]
    add_open(server, 5000)
    first = click(server, where=thread)
    await server.cog.close_ticket_flow(first)
    assert "nicht sperren" in first.text and ("Threads verwalten" in first.text) is isinstance(error, discord.Forbidden)
    assert any("Thread" in field.name for field in server.log.await_args.kwargs["embed"].fields)
    assert server.db.count_open_tickets(GUILD_ID, USER) == 0 and len(transcripts(server)) == 1

    second = click(server, where=thread)
    await server.cog.close_ticket_flow(second)
    assert thread.locked and "gesperrt" in second.text
    assert len(transcripts(server)) == 1 and server.log.await_count == 1
    third = click(server, where=thread)
    await server.cog.close_ticket_flow(third)
    assert "kein offenes Ticket" in third.text and len(thread.edits) == 1


@pytest.mark.asyncio
async def test_ticket_closed_without_transcript_by_an_old_version_can_be_closed_again(server):
    thread = ClosingThread(server, message(server))
    add_open(server, 5000)
    server.db.close_ticket(5000)
    await server.cog.close_ticket_flow(click(server, where=thread))
    assert len(transcripts(server)) == 1 and thread.locked and server.log.await_count == 1


@pytest.mark.asyncio
async def test_nobody_can_claim_a_ticket_that_is_being_closed(server):
    thread = ClosingThread(server, message(server))
    add_open(server, 5000)
    claim = click(server, ADMIN, thread)
    await asyncio.gather(server.cog.close_ticket_flow(click(server, where=thread)), server.cog.claim_ticket(claim))
    assert "kein offenes Ticket" in claim.text and server.db.get_ticket(5000)["claimed_by"] is None


@pytest.mark.asyncio
async def test_unsaved_transcript_keeps_the_ticket_open(server, monkeypatch):
    thread = ClosingThread(server, message(server))
    add_open(server, 5000)
    save = server.db.save_ticket_transcript
    monkeypatch.setattr(server.db, "save_ticket_transcript",
                        lambda **_kwargs: (_ for _ in ()).throw(sqlite3.OperationalError("database or disk is full")))
    interaction = click(server, where=thread)
    await server.cog.close_ticket_flow(interaction)
    assert "bleibt offen" in interaction.text and server.db.get_ticket(5000)["status"] == "open" and not thread.edits
    monkeypatch.setattr(server.db, "save_ticket_transcript", save)
    await server.cog.close_ticket_flow(click(server, where=thread))
    assert len(transcripts(server)) == 1


@pytest.mark.asyncio
async def test_unreachable_log_channel_does_not_stop_closing(server):
    thread = ClosingThread(server, message(server, attachment("foto.png", "image/png")))
    add_open(server, 5000)
    server.log.side_effect = aiohttp.ServerDisconnectedError()
    await server.cog.close_ticket_flow(click(server, where=thread))
    assert thread.locked and transcripts(server)[0][0]["attachments"][0]["url"].startswith("/static/")


# --- Anhänge im Transcript -----------------------------------------------------


@pytest.mark.asyncio
async def test_attachments_are_copied_and_never_block_closing(server, tmp_path):
    image = attachment("foto.png", "image/png", b"\x89PNG")
    page = attachment("seite.html", "text/html; charset=utf-8", b"<script>alert(1)</script>")
    vector = attachment("logo.svg", "image/svg+xml", b"<svg onload='alert(1)'/>")
    large = attachment("film.mp4", "video/mp4", size=11 * 1024 * 1024)
    broken = attachment("weg.png", "image/png", error=http_error(404, discord.NotFound))
    thread = ClosingThread(server, message(server, image, page, vector), message(server, large, broken))
    add_open(server, 5000)
    await server.cog.close_ticket_flow(click(server, where=thread))

    first, second = [entry["attachments"] for entry in transcripts(server)[0]]
    folder = tmp_path / "static" / "transcripts" / server.db.list_ticket_transcripts(GUILD_ID)[0]["token"]
    names = [entry["url"].removeprefix(f"/static/transcripts/{folder.name}/") for entry in first]
    assert [(folder / name).read_bytes() for name in names] == [
        b"\x89PNG", b"<script>alert(1)</script>", b"<svg onload='alert(1)'/>"]
    assert [name.rsplit(".")[-1] for name in names] == ["png", "bin", "bin"]
    assert [entry["is_image"] for entry in first] == [True, False, False]
    assert [entry["name"] for entry in first] == ["foto.png", "seite.html", "logo.svg"]
    assert [entry["url"] for entry in second] == [large.url, broken.url]
    large.read.assert_not_awaited()
    assert thread.edits[0]["archived"]


@pytest.mark.asyncio
async def test_transcript_exists_and_thread_is_closed_before_downloads_finish(server):
    async def read():
        assert transcripts(server)[0][0]["attachments"][0]["url"].startswith("https://cdn.discordapp.com/")
        assert thread.edits
        raise asyncio.CancelledError  # z. B. ein Bot-Neustart mitten im Download

    slow = attachment("foto.png", "image/png")
    slow.read = read
    thread = ClosingThread(server, message(server, slow))
    add_open(server, 5000)
    with pytest.raises(asyncio.CancelledError):
        await server.cog.close_ticket_flow(click(server, where=thread))
    assert len(transcripts(server)) == 1


@pytest.mark.asyncio
async def test_total_size_per_ticket_is_limited(server, monkeypatch):
    monkeypatch.setattr("cogs.tickets.MAX_TRANSCRIPT_BYTES", 12, raising=False)
    files = [attachment(f"{number}.png", "image/png", b"x" * 5) for number in range(3)]
    thread = ClosingThread(server, message(server, *files))
    add_open(server, 5000)
    await server.cog.close_ticket_flow(click(server, where=thread))
    urls = [entry["url"] for entry in transcripts(server)[0][0]["attachments"]]
    assert [url.startswith("/static/") for url in urls] == [True, True, False]


@pytest.mark.asyncio
async def test_copied_html_is_only_offered_as_download(server, tmp_path):
    page = attachment('x" onclick="alert(1).html', "text/html", b"<script>alert(1)</script>")
    thread = ClosingThread(server, message(server, page))
    add_open(server, 5000)
    await server.cog.close_ticket_flow(click(server, where=thread))
    row = server.db.get_ticket_transcript(server.db.list_ticket_transcripts(GUILD_ID)[0]["token"])
    html = object.__new__(WebPanelCog)._render_transcript_html(row, "Testserver")
    assert 'download="x&quot; onclick=&quot;alert(1).html"' in html

    app = web.Application(middlewares=[cache_compress_middleware])
    app.router.add_static("/static/", path=str(tmp_path / "static"))
    async with TestClient(TestServer(app)) as client:
        response = await client.get(json.loads(row["data"])[0]["attachments"][0]["url"])
        assert response.status == 200 and response.content_type == "application/octet-stream"
        assert response.headers["X-Content-Type-Options"] == "nosniff"


# --- Platz für Anhänge ---------------------------------------------------------


def store(server, token, size, *, opener=USER, closed_at=0.0, guild_id=GUILD_ID):
    """Früheres Transcript mit einem kopierten und einem nie kopierten Anhang."""
    folder = constants.STATIC_DIR / "transcripts" / token
    folder.mkdir(parents=True)
    (folder / "a.png").write_bytes(b"x" * size)
    entries = [{"url": f"/static/transcripts/{token}/a.png", "name": "a.png", "is_image": True},
               {"url": "https://cdn.discordapp.com/b.mp4", "name": "b.mp4", "is_image": False}]
    server.db.save_ticket_transcript(
        token=token, thread_id=None, guild_id=guild_id, number=1, category_label="Support", opener_id=opener,
        opener_name="x", closed_by_id=1, closed_by_name="y", closed_at=closed_at, message_count=1,
        data=json.dumps([{"content": f"Text {token}", "attachments": entries}]))


def stored(server, token):
    message = json.loads(server.db.get_ticket_transcript(token)["data"])[0]
    return message["content"], message["attachments"]


def folders():
    return {folder.name for folder in (constants.STATIC_DIR / "transcripts").glob("*")}


def used_bytes():
    return sum(file.stat().st_size for file in (constants.STATIC_DIR / "transcripts").rglob("*") if file.is_file())


@pytest.fixture
def small_limits(monkeypatch):
    monkeypatch.setattr(tickets, "MAX_GUILD_BYTES", 100, raising=False)
    monkeypatch.setattr(tickets, "MAX_OPENER_BYTES", 40, raising=False)
    monkeypatch.setattr(tickets, "MAX_TRANSCRIPT_BYTES", 40)


async def close_with(server, size, *, opener=USER, tid=5000, number=1):
    thread = ClosingThread(server, message(server, attachment("neu.png", "image/png", b"n" * size)), tid=tid)
    server.db.create_ticket(tid, GUILD_ID, PANEL, opener, None, "Support", number, 0.0)
    await server.cog.close_ticket_flow(click(server, ADMIN, thread))
    return server.db.get_transcript_token(tid)


@pytest.mark.asyncio
async def test_oldest_attachments_make_room_and_the_text_stays(server, small_limits):
    for number, token in enumerate(("alt", "mittel", "jung")):
        store(server, token, 30, opener=50 + number, closed_at=number)
    store(server, "fremd", 90, guild_id=777)
    new = await close_with(server, 20)
    assert folders() == {"mittel", "jung", "fremd", new}
    text, (copied, never_copied) = stored(server, "alt")
    assert text == "Text alt"
    assert copied == {"url": "", "name": "a.png", "is_image": True, "expired": True}
    assert never_copied["url"].startswith("https://") and "expired" not in never_copied
    assert "expired" not in stored(server, "mittel")[1][0] and "expired" not in stored(server, "fremd")[1][0]


@pytest.mark.asyncio
async def test_limit_also_applies_when_a_ticket_without_attachments_is_closed(server, small_limits):
    store(server, "alt", 80, opener=50, closed_at=1)
    store(server, "jung", 80, opener=51, closed_at=2)
    add_open(server, 5000)
    await server.cog.close_ticket_flow(click(server, where=ClosingThread(server, message(server))))
    assert folders() == {"jung"}


@pytest.mark.asyncio
async def test_one_member_cannot_push_out_the_attachments_of_others(server, small_limits):
    for number in range(2):
        store(server, f"andere{number}", 20, opener=50 + number, closed_at=number)
    for number in range(6):
        await close_with(server, 40, tid=5000 + number, number=number)
        assert used_bytes() <= 100
    assert {"andere0", "andere1"} <= folders()


@pytest.mark.asyncio
async def test_folders_without_transcript_are_removed(server):
    store(server, "da", 5)
    orphan = constants.STATIC_DIR / "transcripts" / "verwaist"
    orphan.mkdir()
    (orphan / "a.png").write_bytes(b"x")
    new = await close_with(server, 5)
    assert folders() == {"da", new}


@pytest.mark.asyncio
async def test_tickets_closed_at_the_same_time_share_the_limit(server, small_limits, monkeypatch):
    peak = []
    write = Path.write_bytes

    def slow_write(path, data):
        written = write(path, data)
        peak.append(used_bytes())
        return written
    monkeypatch.setattr(Path, "write_bytes", slow_write)
    tokens = await asyncio.gather(*(close_with(server, 40, opener=60 + n, tid=5000 + n, number=n) for n in range(6)))
    assert len(peak) == 6 and max(peak) <= 100
    for token in tokens:
        entry = stored(server, token)[1][0]
        assert (entry["url"] == "") is (token not in folders()) is entry.get("expired", False)
        assert not entry["url"] or (constants.STATIC_DIR.parent / entry["url"].lstrip("/")).is_file()


@pytest.mark.asyncio
async def test_full_disk_leaves_no_half_files_and_keeps_the_links(server, monkeypatch):
    def full(path, data):
        with path.open("wb") as file:
            file.write(data[:1])
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(Path, "write_bytes", full)
    files = [attachment(f"{number}.png", "image/png") for number in range(3)]
    thread = ClosingThread(server, message(server, *files))
    add_open(server, 5000)
    await server.cog.close_ticket_flow(click(server, where=thread))
    assert thread.locked and folders() == set()
    assert [entry["url"] for entry in transcripts(server)[0][0]["attachments"]] == [file.url for file in files]
    files[1].read.assert_not_awaited()


@pytest.mark.asyncio
async def test_attachments_leave_space_for_the_database(server, monkeypatch):
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(tickets.shutil, "disk_usage", lambda _path: usage(10**12, 0, tickets.MIN_FREE_BYTES + 3))
    token = await close_with(server, 5)
    assert stored(server, token)[1][0]["url"].startswith("https://") and folders() == set()


@pytest.mark.asyncio
async def test_space_is_freed_even_if_the_database_cannot_grow(server, small_limits, monkeypatch):
    store(server, "alt", 80, opener=50, closed_at=1)
    store(server, "jung", 80, opener=51, closed_at=2)
    for method in ("save_ticket_transcript", "set_transcript_data"):
        original = getattr(server.db, method)

        def needs_space(*args, original=original, **kwargs):
            if "alt" in folders():
                raise sqlite3.OperationalError("database or disk is full")
            return original(*args, **kwargs)
        monkeypatch.setattr(server.db, method, needs_space)
    new = await close_with(server, 5)
    assert new and "alt" not in folders() and stored(server, "alt")[1][0]["expired"] is True
    assert server.db.get_ticket(5000)["status"] == "closed"


# --- Listen --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_topic_lists_stay_within_discords_limits(server):
    for number in range(25):
        server.db.add_ticket_category(GUILD_ID, f"Thema {number:02d} ".ljust(100, "x"), "🎫", "d" * 100)
    listing = click(server, ADMIN)
    await TicketCog.category_list.callback(server.cog, listing)
    assert all(len(text) <= 2000 for _kind, text, _kwargs in listing.sent)
    assert sum(text.count("Thema ") for _kind, text, _kwargs in listing.sent) == 25
    config = click(server, ADMIN)
    await TicketCog.ticket_config.callback(server.cog, config)
    description = config.sent[0][2]["embed"].description
    shown = description.count("Thema ")
    assert len(description) <= 4096 and description.endswith(f"+{25 - shown} weitere")
