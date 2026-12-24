"""Tickets: Panel-Emojis, Limits, gleichzeitige Klicks, gelöschte Threads, Transcripts."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from cogs.tickets import MAX_OPEN_PER_USER, TicketCog, normalize_category_emoji
from cogs.webpanel import WebPanelCog
from db import Database
from discord_stubs import BOT_ID, GUILD_ID, Interaction, channel, http_error, make_guild, make_thread, member, role
from webpanel import constants
from webpanel.middleware import cache_compress_middleware

PANEL, LOG, USER, ADMIN = 300, 301, 42, 1
CUSTOM = "<:bug:123456789012345678>"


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


class ClosingThread(discord.Thread):
    """Ticket-Thread mit festem Verlauf."""

    def __init__(self, server, *messages):
        template = make_thread(server.guild, 5000, PANEL)
        for name in discord.Thread.__slots__:
            if hasattr(template, name):
                setattr(self, name, getattr(template, name))
        self.messages, self.edits = messages, []

    async def _history(self):
        for message in self.messages:
            await asyncio.sleep(0)
            yield message

    def history(self, **_kwargs):
        return self._history()

    async def edit(self, **kwargs):
        self.edits.append(kwargs)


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
