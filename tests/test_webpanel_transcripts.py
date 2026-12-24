"""Öffentliche Transcript-Seite: Links, gelöschte Anhänge und lange Tickets."""
from __future__ import annotations

import asyncio
import json
import re
import socket
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

import cogs.webpanel as webpanel
import webpanel.middleware as middleware
from cogs.webpanel import WebPanelCog
from test_access_control import db, panel  # noqa: F401
from test_webpanel_limits import longest_pause


def message(content="", attachments=()):
    return {"author_name": "Yuki", "avatar": "https://cdn.test/a.png", "ts": 0, "content": content, "attachments": list(attachments)}


def save(db, messages, token="abc"):
    db.save_ticket_transcript(
        token=token, thread_id=1, guild_id=111, number=1, category_label="Support", opener_id=1, opener_name="Yuki",
        closed_by_id=2, closed_by_name="Mod", closed_at=0, message_count=len(messages), data=json.dumps(messages))


# --- Links ---------------------------------------------------------------------------------

@pytest.mark.parametrize("text,links,rest", [
    ("<https://a.test/x>", ["https://a.test/x"], "&lt;{}&gt;"),
    ("https://a.test/foo__bar__baz und __wichtig__", ["https://a.test/foo__bar__baz"], "{} und <u>wichtig</u>"),
    ("https://a.test/*x*/y *kursiv*", ["https://a.test/*x*/y"], "{} <i>kursiv</i>"),
    ("https://a.test/__x__", ["https://a.test/__x__"], "{}"),
    ("**https://a.test/x**", ["https://a.test/x"], "<b>{}</b>"),
    ("**Siehe https://a.test/x.**", ["https://a.test/x"], "<b>Siehe {}.</b>"),
    ("*https://a.test/x* __https://a.test/y__", ["https://a.test/x", "https://a.test/y"], "<i>{}</i> <u>{}</u>"),
    ("(https://a.test/wiki/A_(b)), https://a.test/z!", ["https://a.test/wiki/A_(b)", "https://a.test/z"], "({}), {}!"),
    ("[Hier](https://a.test/x)", ["https://a.test/x"], "[Hier]({})"),
    ('"https://a.test/x"', ["https://a.test/x"], "&quot;{}&quot;"),
    ("`https://a.test/x`", ["https://a.test/x"], "<code>{}</code>"),
    ("https://a.test/?a=1&b='2", ["https://a.test/?a=1&amp;b=&#x27;2"], "{}"),
    ("https://a.test/1\nhttps://a.test/2", ["https://a.test/1", "https://a.test/2"], "{}<br>{}"),
    ("ohne Link \x000\x00", [], "ohne Link 0"),
])
def test_links_survive_formatting_and_brackets(text, links, rest):
    tag = '<a href="{0}" target="_blank" rel="noreferrer noopener">{0}</a>'
    assert WebPanelCog._md_inline(text) == rest.format(*map(tag.format, links))


@pytest.mark.parametrize("text", ['https://a.test/"onmouseover="x', "https://a.test/<script>", "https://a.test/'><img src=x>"])
def test_links_cannot_smuggle_in_html(text):
    html = WebPanelCog._md_inline(text)
    assert re.fullmatch(r'<a href="[^"<>]*" target="_blank" rel="noreferrer noopener">[^"<>]*</a>[^"<>]*', html)


# --- Anhänge ---------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_deleted_attachments_are_shown_as_text(panel):
    save(panel.cog.db, [message("Bilder", [
        {"url": "", "name": "<b>foto.png", "is_image": True, "expired": True},
        {"url": "", "name": "liste.pdf", "is_image": False, "expired": True},
        {"url": None, "name": None, "is_image": False},
        {"url": "/static/transcripts/abc/neu.png", "name": "neu.png", "is_image": True},
    ])])
    response = await panel.client.get("/t/abc")
    html = await response.text()
    assert response.status == 200 and response.charset == "utf-8"
    for name in ("&lt;b&gt;foto.png", "liste.pdf", "Datei"):
        assert re.search(rf"<span[^>]*>📎 {name} \(nicht mehr gespeichert\)</span>", html)
    assert 'href=""' not in html and 'src=""' not in html and 'src="/static/transcripts/abc/neu.png"' in html


# --- Lange Tickets und viele Aufrufe ------------------------------------------------------------

@pytest.mark.asyncio
async def test_long_transcripts_do_not_stop_the_bot(panel):
    save(panel.cog.db, [message(("**fett** https://a.test/__x__ `code` " * 120)[:4000]) for _ in range(2000)])

    async def three_times():
        return [response.status for response in await asyncio.gather(*(panel.client.get("/t/abc") for _ in range(3)))]

    statuses, pause = await longest_pause(three_times())
    assert statuses == [200] * 3 and pause < 0.4


@pytest.mark.asyncio
async def test_transcripts_have_their_own_rate_limit(panel, monkeypatch):
    app = webpanel.web.Application(middlewares=[middleware.rate_limit_middleware])
    app.router.add_get("/t/{token}", panel.cog.h_transcript)
    monkeypatch.setattr(middleware, "_rate_state", {})
    allowed = middleware.RATE_LIMITS["transcript"][0]
    async with TestClient(TestServer(app)) as client:
        statuses = [(await client.get("/t/unbekannt")).status for _ in range(allowed + 2)]
    assert statuses == [404] * allowed + [429] * 2


@pytest_asyncio.fixture
async def site(panel, monkeypatch):
    """Der echte Webserver mit einem Transcript, das kein Puffer des Systems ganz aufnimmt."""
    cog = panel.cog
    for name, value in {"enabled": True, "base_url": "http://panel.test", "client_id": "x", "client_secret": "y",
                        "host": "127.0.0.1", "port": 0, "_run_card_image_migration": AsyncMock()}.items():
        monkeypatch.setattr(cog, name, value)
    monkeypatch.setattr(middleware, "_rate_state", {})
    save(cog.db, [message('"' * 2000)] * 1000)
    rendered, render = [], cog._render_transcript_html
    monkeypatch.setattr(cog, "_render_transcript_html", lambda *args: rendered.append(1) or render(*args))
    await cog.cog_load()
    port = cog._runner.addresses[0][1]

    async def connect(ip):
        """Ruft das Transcript auf, liest die Antwort aber nicht."""
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        sock.connect(("127.0.0.1", port))
        reader, writer = await asyncio.open_connection(sock=sock, limit=4096)
        writer.write(f"GET /t/abc HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: {ip}\r\nConnection: close\r\n\r\n".encode())
        return reader, writer

    async def visit(ip, session):
        response = await session.get(f"http://127.0.0.1:{port}/t/abc", headers={"X-Forwarded-For": ip})
        return response.status, len(await response.read())

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
        yield SimpleNamespace(rendered=rendered, connect=connect, visit=lambda ip: visit(ip, session))
    await cog.cog_unload()


async def until(condition, seconds=10):
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_unread_pages_do_not_fill_the_memory(site, monkeypatch, caplog):
    monkeypatch.setattr(middleware, "SEND_SECONDS", 60, raising=False)
    slow = [await site.connect("10.0.0.1") for _ in range(6)]
    await until(lambda: len(site.rendered) >= 2)
    await asyncio.sleep(1)
    assert len(site.rendered) == 2  # die übrigen vier Seiten gibt es noch gar nicht
    visits = await asyncio.gather(*(site.visit("10.0.0.2") for _ in range(4)))  # andere Besucher merken nichts
    assert {status for status, _size in visits} == {200} and min(size for _status, size in visits) > 10_000_000
    for _reader, writer in slow:
        writer.close()
    assert (await site.visit("10.0.0.1"))[0] == 200
    await until(lambda: not middleware._open_pages)
    assert not [record for record in caplog.records if record.levelname == "ERROR"]


@pytest.mark.asyncio
async def test_a_page_that_is_never_read_is_dropped_after_a_while(site, monkeypatch, caplog):
    monkeypatch.setattr(middleware, "SEND_SECONDS", 0.5)
    slow = [await site.connect("10.0.0.1") for _ in range(3)]
    await until(lambda: len(site.rendered) == 3 and not middleware._open_pages)
    for reader, writer in slow:
        with pytest.raises((ConnectionError, asyncio.IncompleteReadError)):  # die Verbindung ist getrennt
            await asyncio.wait_for(reader.readexactly(10_000_000), 5)
        writer.close()
    assert not [record for record in caplog.records if record.levelname == "ERROR"]


@pytest.mark.parametrize("text", ["https://" + ")" * 3990, "https://" + "." * 3990, "**" + "https://x" + "**" * 1990, "https://x " * 400])
def test_prepared_links_do_not_take_long(text):
    started = time.perf_counter()
    for _ in range(50):
        WebPanelCog._md_inline(text)
    assert time.perf_counter() - started < 1
