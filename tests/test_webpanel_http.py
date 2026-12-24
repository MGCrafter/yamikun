"""Verhalten des Webservers: Rate-Limit hinter Proxys, Browser-Cache und gzip."""
from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

import cogs.webpanel as webpanel
import webpanel.middleware as middleware
from test_access_control import db, panel  # noqa: F401
from webpanel.routes import register_routes


@pytest.fixture(autouse=True)
def clean_rate_limit():
    middleware._rate_state.clear()
    middleware._last_prune = 0.0
    yield
    middleware._rate_state.clear()


# --- Rate-Limit --------------------------------------------------------------------

@pytest.mark.parametrize("proxies,header,expected", [
    (1, None, "192.0.2.1"),
    (1, ["203.0.113.9"], "203.0.113.9"),
    (1, ["1.1.1.1, 203.0.113.9"], "203.0.113.9"),
    (1, ["1.1.1.1", "203.0.113.9"], "203.0.113.9"),
    (2, ["1.1.1.1, 203.0.113.9, 10.0.0.1"], "203.0.113.9"),
    (2, ["203.0.113.9"], "203.0.113.9"),
    (0, ["1.1.1.1"], "192.0.2.1"),
    (1, [" , "], "192.0.2.1"),
])
def test_client_ip_only_trusts_entries_added_by_own_proxies(monkeypatch, proxies, header, expected):
    monkeypatch.setattr(middleware, "TRUSTED_PROXIES", proxies)
    transport = type("Transport", (), {"get_extra_info": lambda self, key, default=None: ("192.0.2.1", 1) if key == "peername" else default})()
    request = make_mocked_request("GET", "/api/me", headers=[("X-Forwarded-For", value) for value in header or []], transport=transport)
    assert middleware.client_ip(request) == expected


@pytest.mark.parametrize("value,expected", [(None, 1), ("", 1), ("0", 0), ("2", 2), ("-3", 0), ("viele", 1)])
def test_number_of_trusted_proxies_comes_from_the_environment(monkeypatch, value, expected):
    monkeypatch.delenv("WEB_TRUSTED_PROXIES", raising=False)
    if value is not None:
        monkeypatch.setenv("WEB_TRUSTED_PROXIES", value)
    assert middleware._trusted_proxies() == expected


async def limited(ip):
    async def handler(_request):
        return web.Response()

    request = make_mocked_request("GET", "/api/me", headers={"X-Forwarded-For": ip})
    try:
        return (await middleware.rate_limit_middleware(request, handler)).status
    except web.HTTPTooManyRequests as error:
        return error.status


@pytest.mark.asyncio
async def test_a_changing_forwarded_header_does_not_reset_the_rate_limit(monkeypatch):
    monkeypatch.setitem(middleware.RATE_LIMITS, "api", (5, 60))
    statuses = [await limited(f"10.0.0.{number}, 203.0.113.9") for number in range(8)]
    assert statuses == [200] * 5 + [429] * 3 and len(middleware._rate_state) == 1
    assert await limited("203.0.113.10") == 200


@pytest.mark.asyncio
async def test_expired_rate_limit_entries_are_removed_at_most_once_per_interval(monkeypatch):
    now = 1_000_000.0
    monkeypatch.setattr(middleware.time, "time", lambda: now)
    await limited("1.0.0.1")
    now += 400
    middleware._rate_state[("1.0.0.2", "auth")] = (now - 200, 1)
    await limited("1.0.0.3")
    assert set(middleware._rate_state) == {("1.0.0.2", "auth"), ("1.0.0.3", "api")}
    middleware._rate_state[("1.0.0.4", "api")] = (0.0, 1)
    await limited("1.0.0.3")
    assert ("1.0.0.4", "api") in middleware._rate_state
    now += 61
    await limited("1.0.0.3")
    assert ("1.0.0.4", "api") not in middleware._rate_state


# --- Ausgelieferte Dateien -------------------------------------------------------------

@pytest_asyncio.fixture
async def site(tmp_path, monkeypatch):
    dist = (tmp_path / "dist").resolve()
    (dist / "appassets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>" + "x" * 500)
    (dist / "theme-init.js").write_text("var theme = 1;" * 50)
    (dist / "appassets" / "app-1a2b.js").write_text("var app = 1;" * 200)
    monkeypatch.setattr(webpanel, "FRONTEND_DIST", dist)
    app = web.Application(middlewares=[middleware.cache_compress_middleware])
    cog = object.__new__(webpanel.WebPanelCog)
    app.router.add_get("/{tail:.*}", cog.h_spa)
    async with TestClient(TestServer(app)) as client:
        yield client


@pytest.mark.asyncio
@pytest.mark.parametrize("path,expected", [
    ("/", "no-cache"), ("/g/1/overview", "no-cache"), ("/theme-init.js", "no-cache"),
    ("/appassets/app-1a2b.js", "public, max-age=31536000, immutable"),
])
async def test_only_hashed_files_are_cached_without_asking_again(site, path, expected):
    response = await site.get(path)
    assert (response.status, response.headers["Cache-Control"]) == (200, expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/%00", "/appassets/%00", "/" + "a" * 5000, "/appassets/" + "a" * 5000])
async def test_impossible_file_names_do_not_crash(site, path):
    response = await site.get(path)
    assert response.status == (404 if path.startswith("/appassets/") else 200)


async def exchange(client, *requests):
    """Schickt Anfragen über eine Verbindung und liefert die rohen Antworten."""
    reader, writer = await asyncio.open_connection(client.host, client.port)
    answers = []
    for request in requests:
        writer.write(request.encode())
        await writer.drain()
        await asyncio.sleep(0.1)
        answers.append(await reader.read(65536))
    writer.close()
    return answers


@pytest.mark.asyncio
async def test_responses_without_a_body_do_not_break_the_connection(site):
    path = "/appassets/app-1a2b.js"
    head = "Host: x\r\nAccept-Encoding: gzip\r\n"
    etag = (await site.get(path)).headers["ETag"]
    answers = await exchange(
        site,
        f"HEAD {path} HTTP/1.1\r\n{head}\r\n",
        f"GET {path} HTTP/1.1\r\n{head}If-None-Match: {etag}\r\n\r\n",
        f"GET {path} HTTP/1.1\r\n{head}Range: bytes=0-9\r\n\r\n",
        f"GET {path} HTTP/1.1\r\n{head}\r\n",
    )
    bodies = [answer.partition(b"\r\n\r\n") for answer in answers]
    assert [headers.split()[1] for headers, _sep, _body in bodies] == [b"200", b"304", b"206", b"200"]
    assert [body for _headers, _sep, body in bodies[:3]] == [b"", b"", b"var app = "]
    assert b"content-encoding: gzip" in bodies[3][0].lower()


@pytest.mark.asyncio
async def test_a_missing_file_is_not_remembered_by_the_browser(panel):
    app = web.Application(middlewares=[middleware.cache_compress_middleware])
    (panel.static / "assets").mkdir()
    register_routes(app, panel.cog, static_dir=panel.static, assets_dir=panel.static / "assets")
    file = panel.static / "yami" / "bild.webp"
    async with TestClient(TestServer(app)) as client:
        for path in ("/static/yami/bild.webp", "/assets/fehlt.png", "/appassets/alt.js", "/api/g/111/audit"):
            response = await client.get(path)
            assert response.status >= 400 and response.headers["Cache-Control"] == "no-store", path
        file.write_bytes(b"x" * 100)
        for headers, status in (({}, 200), ({"Range": "bytes=0-9"}, 206), ({"If-None-Match": "etag"}, 304)):
            if status == 304:
                headers = {"If-None-Match": (await client.get("/static/yami/bild.webp")).headers["ETag"]}
            response = await client.get("/static/yami/bild.webp", headers=headers)
            assert (response.status, response.headers["Cache-Control"]) == (status, "public, max-age=86400")
