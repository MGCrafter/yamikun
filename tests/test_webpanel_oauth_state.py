from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
from aiohttp import web
import pytest

from cogs.webpanel import SESSION_COOKIE, STATE_COOKIE, WebPanelCog
from test_access_control import Guild, db, panel, post  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "cookies"),
    [
        ({"code": "test-code"}, {}),
        ({"code": "test-code", "state": ""}, {STATE_COOKIE: ""}),
        ({"code": "test-code", "state": "test-state"}, {}),
        ({"code": "test-code", "state": "test-state"}, {STATE_COOKIE: ""}),
        ({"code": "test-code", "state": "test-state"}, {STATE_COOKIE: "other-state"}),
        ({"state": "test-state"}, {STATE_COOKIE: "test-state"}),
    ],
)
async def test_callback_rejects_missing_or_invalid_state_before_http(query, cookies):
    cog = object.__new__(WebPanelCog)
    cog.client_id = "test-client"
    cog.client_secret = "test-secret"
    cog.redirect_uri = "https://example.invalid/callback"
    cog._http = MagicMock()
    cog._http.post.side_effect = AssertionError("OAuth exchange must not be called")
    request = SimpleNamespace(query=query, cookies=cookies)

    with pytest.raises(web.HTTPFound) as redirect:
        await cog.h_callback(request)

    assert redirect.value.location == "/?error=state"
    cog._http.post.assert_not_called()


@pytest.mark.asyncio
async def test_callback_matching_state_reaches_existing_token_exchange():
    cog = object.__new__(WebPanelCog)
    cog.client_id = "test-client"
    cog.client_secret = "test-secret"
    cog.redirect_uri = "https://example.invalid/callback"
    cog._http = MagicMock()
    response = MagicMock()
    response.__aenter__ = AsyncMock(return_value=SimpleNamespace(status=400))
    response.__aexit__ = AsyncMock(return_value=False)
    cog._http.post.return_value = response
    request = SimpleNamespace(
        query={"code": "test-code", "state": "test-state"},
        cookies={STATE_COOKIE: "test-state"},
    )

    with pytest.raises(web.HTTPFound) as redirect:
        await cog.h_callback(request)

    assert redirect.value.location == "/?error=token"
    cog._http.post.assert_called_once()


# --- Login gegen ein nachgestelltes Discord ----------------------------------------------

class Discord:
    """Antworten der OAuth-Endpunkte; eine Ausnahme steht für einen Verbindungsfehler."""

    def __init__(self):
        self.token, self.profile = (200, {"access_token": "t"}), (200, {"id": "42", "username": "u"})

    def _answer(self, reply):
        context = MagicMock()
        if isinstance(reply, Exception):
            context.__aenter__ = AsyncMock(side_effect=reply)
        else:
            context.__aenter__ = AsyncMock(return_value=SimpleNamespace(status=reply[0], json=AsyncMock(return_value=reply[1])))
        context.__aexit__ = AsyncMock(return_value=False)
        return context

    def post(self, _url, *, timeout, **_kwargs):
        assert timeout.total <= 30  # sonst wartet der Login bis zu fünf Minuten
        return self._answer(self.token)

    def get(self, _url, *, timeout, **_kwargs):
        assert timeout.total <= 30
        return self._answer(self.profile)


@pytest.fixture
def oauth(panel):
    panel.cog._http = Discord()
    panel.client.session.cookie_jar.clear()
    return panel.cog._http


async def login(panel, query=""):
    start = await panel.client.get("/login" + query, allow_redirects=False)
    state = start.cookies[STATE_COOKIE].value
    done = await panel.client.get(f"/callback?code=x&state={state}", allow_redirects=False)
    assert done.status == 302
    return done.headers["Location"], done.cookies.get(SESSION_COOKIE)


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    aiohttp.ClientConnectionError("weg"), asyncio.TimeoutError(), (200, {}), (200, []), (200, None)])
async def test_login_explains_that_discord_is_unreachable(panel, oauth, reply):
    for step in ("token", "profile"):
        working = getattr(oauth, step)
        setattr(oauth, step, reply)
        assert await login(panel) == ("/?error=discord_down", None)
        setattr(oauth, step, working)
    assert (await login(panel))[0] == "/app"


@pytest.mark.asyncio
async def test_login_while_the_bot_starts_does_not_claim_there_is_no_shared_server(panel, oauth):
    guilds, panel.bot.guilds, panel.bot.ready = panel.bot.guilds, [], False
    assert (await login(panel))[0] == "/?error=bot_starting"
    assert (await login(panel, "?return_to=/twitch"))[0] == "/twitch"
    panel.bot.ready = True
    assert (await login(panel))[0] == "/?error=no_access"
    panel.bot.guilds = guilds
    assert (await login(panel))[0] == "/app"


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["error", "connection", "unavailable"])
async def test_login_only_claims_no_access_if_discord_answered_for_every_server(panel, oauth, problem):
    member = panel.guild.members.pop(42)
    assert (await login(panel))[0] == "/?error=no_access"
    if problem == "unavailable":
        panel.guild.unavailable = True
    else:
        down = discord.HTTPException(SimpleNamespace(status=500, reason=""), "x")
        panel.guild.fetch_member = AsyncMock(side_effect=down if problem == "error" else aiohttp.ClientConnectionError("weg"))
    assert (await login(panel))[0] == "/?error=discord_down"
    panel.bot.guilds.append(Guild(222, [member]))
    assert (await login(panel))[0] == "/app"


@pytest.mark.asyncio
async def test_a_new_login_ends_the_previous_session(panel, oauth):
    async def works(cookie):
        panel.client.session.cookie_jar.clear()
        me = await panel.client.get("/api/me", headers={"Cookie": f"{SESSION_COOKIE}={cookie.value}"})
        return (await me.json())["authenticated"]

    _target, first = await login(panel)
    _target, second = await login(panel)
    assert not await works(first) and await works(second)
    panel.cog._sessions.clear()  # Neustart: Sitzungen kommen wieder aus der Datenbank
    assert not await works(first) and await works(second)


# --- Abmelden ------------------------------------------------------------------------------

PAGE = "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8"


@pytest.mark.asyncio
@pytest.mark.parametrize("headers,ends", [
    ({"Sec-Fetch-Dest": "document", "Accept": PAGE}, True),
    ({"Accept": PAGE}, True),  # Seiten ohne HTTPS und ältere Browser
    ({"Accept": "*/*"}, True),
    ({"Sec-Fetch-Dest": "image", "Accept": "image/avif,image/webp,*/*;q=0.8"}, False),
    ({"Sec-Fetch-Dest": "image", "Accept": PAGE}, False),
    ({"Sec-Fetch-Dest": "empty", "Accept": "*/*"}, False),
    ({"Sec-Fetch-Dest": "iframe", "Accept": PAGE}, False),
    ({"Accept": "image/avif,image/webp,*/*;q=0.8"}, False),
])
async def test_only_opening_the_logout_page_ends_the_session(panel, headers, ends):
    response = await panel.client.get("/logout", headers=headers, allow_redirects=False)
    assert response.status == (302 if ends else 403)
    assert len(panel.cog._sessions) == (not ends)
    assert ("Set-Cookie" in response.headers) is ends


@pytest.mark.asyncio
@pytest.mark.parametrize("url,allowed", [
    ("https://bilder.test/a.png", True), ("https://cdn.test/a.png?x=1&y=ü", True), ("http://my_bucket.s3.test:8080/a.gif", True),
    ("https://panel.test/static/welcome/111-a.png", True), ("https://panel.test/assets/YamiKun.webp", True),
    ("https://panel.test/logout", False), ("https://PANEL.test/logout?x=.png", False), ("https://panel.test./logout", False),
    ("https://x@panel.test:443/logout", False), ("https://panel.test/static/../logout", False),
    ("https://panel.test/static/%2e%2E/logout", False), ("https://panel.test//logout", False), ("https://panel.test", False),
    ("https://panel.test\\logout", False), ("https://p%61nel.test/logout", False), ("https://\uff50anel.test/logout", False),
    ("http://127.0.0.1/logout", False),  # so ruft der Test das Panel auf
    ("https://foo bar/x.png", False), ("https://foo.test/a b.png", False), ("https://foo/x.png", False), ("https://..", False),
    ("https://foo.test:abc/x.png", False), ("https://[::1/x.png", False), ("https://foo.test/\u0001", False),
    ("https://foo.test/" + "a" * 2048, False), ("https://foo.test/" + "a" * 2000, True), ("https:///foo.test/x.png", False),
])
async def test_image_addresses_must_work_for_discord_and_never_open_panel_pages(panel, url, allowed):
    panel.cog.base_url = "https://panel.test"
    for kind in ("welcome", "boost"):
        status, body = await post(panel, f"{kind}/image", {"url": url})
        assert (status, body.get("error")) == ((200, None) if allowed else (400, "bad_url"))
