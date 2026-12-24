"""Öffentliche Transcript-Seite: Links, gelöschte Anhänge und lange Tickets."""
from __future__ import annotations

import asyncio
import json
import re
import time

import pytest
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


@pytest.mark.parametrize("text", ["https://" + ")" * 3990, "https://" + "." * 3990, "**" + "https://x" + "**" * 1990, "https://x " * 400])
def test_prepared_links_do_not_take_long(text):
    started = time.perf_counter()
    for _ in range(50):
        WebPanelCog._md_inline(text)
    assert time.perf_counter() - started < 1
