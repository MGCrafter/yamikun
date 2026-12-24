"""Grenzen für Anfragen und Bilder: Niemand legt mit dem Panel den Bot oder die Festplatte lahm."""
from __future__ import annotations

import asyncio
import gzip
import json
import os
import time
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import discord
import pytest
from aiohttp import FormData

import cogs.webpanel as webpanel
import webpanel.bodies as bodies
import webpanel.images as images
from cogs.webpanel import SESSION_COOKIE
from webpanel import constants
from webpanel.constants import MIN_FREE_BYTES
from test_access_control import Role, db, panel, post  # noqa: F401
from test_webpanel_announce import NEW, OLD, announce, channel, picture, REJECTED  # noqa: F401
from test_webpanel_requests import FORMS, json_routes

MB = 1024 * 1024
MULTIPART = {"Content-Type": "multipart/form-data; boundary=xx"}


def file_part(content: bytes, name="image", filename="bild.png") -> bytes:
    return (
        f'--xx\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n\r\n'.encode() + content + b"\r\n"
    )


async def raw(panel, path, body, headers=None, *, csrf=True):
    headers = {**(panel.client.csrf if csrf else {}), "Content-Type": "application/json", **(headers or {})}
    response = await panel.client.post(path, data=body, headers=headers)
    return response.status, (await response.json())["error"]


async def longest_pause(action):
    """Führt ``action`` aus und misst, wie lange der Event-Loop dabei höchstens stand."""
    longest, running = 0.0, True

    async def watch():
        nonlocal longest
        last = time.perf_counter()
        while running:
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            longest, last = max(longest, now - last), now

    watcher = asyncio.create_task(watch())
    await asyncio.sleep(0.02)
    result = await action
    running = False
    await watcher
    return result, longest


# --- Größe der Anfragen -------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("packed", [False, True])
@pytest.mark.parametrize("csrf", [False, True])
async def test_every_json_route_stops_reading_large_bodies(panel, packed, csrf):
    body = b'{"x":[' + b"[]," * 3 * MB + b"[]]}"
    headers = {"Content-Encoding": "gzip"} if packed else {}
    body = gzip.compress(body, 1) if packed else body

    async def every_route():
        for path in json_routes(panel.client):
            assert await raw(panel, path, body, headers, csrf=csrf) == (400, "too_long"), path

    _result, pause = await longest_pause(every_route())
    assert pause < 1


@pytest.mark.asyncio
@pytest.mark.parametrize("path,content_type", [
    ("welcome", "application/json; charset=punycode"), ("welcome", "application/json; charset=quatsch"),
    ("announce/send", "application/x-www-form-urlencoded; charset=punycode"),
])
async def test_unusual_charsets_are_not_decoded(panel, path, content_type):
    body = b'{"message": "' + b"a" * 200_000 + b"-" + b"b" * 50_000 + b'"}'
    answer, pause = await longest_pause(raw(panel, f"/api/g/111/{path}", body, {"Content-Type": content_type}))
    assert answer == (400, "bad_request") and pause < 1
    assert (await post(panel, "welcome", {"enabled": False, "message": "ä"}))[0] == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("content_type", ["application/json", MULTIPART["Content-Type"]])
async def test_a_broken_packed_body_is_a_bad_request(panel, content_type):
    headers = {"Content-Type": content_type, "Content-Encoding": "gzip"}
    assert await raw(panel, "/api/g/111/welcome/upload", b"kein gzip", headers) == (400, "bad_request")


@pytest.mark.asyncio
async def test_a_large_body_without_a_login_is_not_read_at_all(panel):
    panel.client.session.cookie_jar.clear()
    assert await raw(panel, "/api/u/111/feedback", b"[" * 5 * MB) == (401, "unauthorized")


@pytest.mark.asyncio
async def test_ordinary_large_settings_still_fit(panel):
    message = "\N{PARTY POPPER}" * 2000
    assert (await post(panel, "welcome", {"enabled": False, "message": message}))[0] == 200
    roles = [str(10**18 + number) for number in range(500)]
    assert (await post(panel, "automod", {"exempt_role_ids": roles, "honeypot_channel_ids": roles}))[0] == 200


STRANGE_FORMS = {
    "text before the first field": b"\n" * 5 * MB,
    "other boundary": b"--yy\r\n" + b"\n" * 5 * MB,
    "many fields": b"".join(b'--xx\r\nContent-Disposition: form-data; name="%d"\r\n\r\n\r\n' % n for n in range(50_000)),
    "many header lines": b"".join(
        b'--xx\r\nContent-Disposition: form-data; name="%d"\r\n' % n + b"a:b\r\n" * 100 + b"\r\n\r\n" for n in range(5000)),
    "same field twice": b'--xx\r\nContent-Disposition: form-data; name="a"\r\n\r\n\r\n' * 2 + b"--xx--",
    "broken": b"--xx\r\nquatsch",
    "empty": b"",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", STRANGE_FORMS)
@pytest.mark.parametrize("packed", [False, True])
async def test_strange_forms_are_rejected_without_blocking_the_bot(panel, name, packed):
    body = gzip.compress(STRANGE_FORMS[name], 1) if packed else STRANGE_FORMS[name]
    headers = {**MULTIPART, "Content-Encoding": "gzip"} if packed else MULTIPART
    for route in ("welcome/upload", "announce/send"):
        answer, pause = await longest_pause(raw(panel, f"/api/g/111/{route}", body, headers))
        assert answer == (400, "bad_request") and pause < 1


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ['"A "', "A; boundary=B", '"A"; boundary*=utf-8\'\'B', '""', "a" * 80])
async def test_odd_boundaries_do_not_bring_the_endless_search_back(panel, boundary):
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    for first in (b"--A ", b"--A", b"--B", b"--"):
        answer, pause = await longest_pause(
            raw(panel, "/api/g/111/welcome/upload", first + b"\r\n" + b"\n" * 3 * MB, headers))
        assert answer == (400, "bad_request") and pause < 1


@pytest.mark.asyncio
async def test_only_upload_routes_accept_files(panel):
    body = file_part(OLD) + b"--xx--\r\n"
    for path in json_routes(panel.client):
        assert await raw(panel, path, body, MULTIPART) == (400, "bad_request"), path
    for form in FORMS:
        assert await raw(panel, f"/api/g/111/{form}", b"{}") == (400, "bad_request"), form


@pytest.mark.asyncio
@pytest.mark.parametrize("path,limit,code", [
    ("welcome/upload", 70, "size"), ("yami/add", 70, "size"),
    ("announce/send", 50, "image_size"), ("botprofile/avatar", 10, "avatar_size"),
])
@pytest.mark.parametrize("packed", [False, True])
async def test_files_above_the_limit_are_refused_and_not_kept(panel, path, limit, code, packed, monkeypatch):
    opened, original = [], bodies.SpooledTemporaryFile
    monkeypatch.setattr(bodies, "SpooledTemporaryFile", lambda *args, **kwargs: opened.append(original(*args, **kwargs)) or opened[-1])
    body = file_part(b"\0" * (limit * MB + 1)) + b"--xx--\r\n"
    headers = {**MULTIPART, "Content-Encoding": "gzip"} if packed else MULTIPART
    assert await raw(panel, f"/api/g/111/{path}", gzip.compress(body, 1) if packed else body, headers) == (400, code)
    assert opened and all(file.closed for file in opened) or not packed  # sonst schon an der Länge erkannt


def text_part(content: bytes, name: str) -> bytes:
    return f'--xx\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode() + content + b"\r\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("path,parts,code", [
    ("botprofile/avatar", [file_part(b"\0" * 4 * MB, f"f{n}") for n in range(3)], "avatar_size"),
    ("announce/send", [file_part(b"\0" * 20 * MB, f"f{n}") for n in range(3)], "image_size"),
    ("announce/send", [text_part(b"x" * 200_000, f"f{n}") for n in range(3)], "too_long"),
])
async def test_the_limits_count_for_the_whole_form(panel, path, parts, code):
    """Ohne Längenangabe und mit zurückgehaltenem Ende: Die Antwort muss kommen, bevor alles da ist."""
    never = asyncio.Event()

    async def body():
        for part in parts:
            yield part
        await never.wait()

    assert await asyncio.wait_for(raw(panel, f"/api/g/111/{path}", body(), MULTIPART), 10) == (400, code)


@pytest.mark.asyncio
async def test_long_text_fields_in_a_form_are_refused(panel, channel):
    assert (await announce(panel, content="x" * MB, image=OLD))[1]["error"] == "too_long"


@pytest.mark.asyncio
async def test_the_running_server_never_unpacks_requests(panel, monkeypatch, tmp_path):
    cog = panel.cog
    for name, value in {"enabled": True, "base_url": "http://127.0.0.1", "client_id": "x", "client_secret": "y",
                        "host": "127.0.0.1", "port": 0}.items():
        setattr(cog, name, value)
    monkeypatch.setattr(cog, "_run_card_image_migration", AsyncMock())
    await cog.cog_load()
    try:
        token = next(iter(cog._sessions))
        url = f"http://127.0.0.1:{cog._runner.addresses[0][1]}"
        packed = gzip.compress(b"\n" * 50 * MB, 1)
        async with aiohttp.ClientSession(cookies={SESSION_COOKIE: token}, cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
            async def send(path, content_type):
                async with client.post(url + path, data=packed, headers={
                    **panel.client.csrf, "Content-Type": content_type, "Content-Encoding": "gzip"}) as response:
                    return response.status
            for path, content_type in (("/api/g/111/welcome", "application/json"), ("/api/g/111/welcome/upload", MULTIPART["Content-Type"]),
                                       ("/api/twitch/settings", "application/json")):
                status, pause = await longest_pause(send(path, content_type))
                assert 400 <= status < 500 and pause < 0.5, path
            async with client.get(url + "/static/nope.png") as response:
                assert (response.status, response.headers["Cache-Control"]) == (404, "no-store")
    finally:
        await cog.cog_unload()


@pytest.mark.asyncio
async def test_one_person_cannot_keep_many_uploads_open(panel):
    release = asyncio.Event()

    async def slow_upload():
        async def body():
            yield file_part(OLD)[:-2]
            await release.wait()
            yield b"\r\n--xx--\r\n"
        response = await panel.client.post("/api/g/111/welcome/upload", data=body(), headers={**panel.client.csrf, **MULTIPART})
        return response.status

    running = [asyncio.create_task(slow_upload()) for _ in range(3)]
    await asyncio.sleep(0.2)
    assert await raw(panel, "/api/g/111/welcome/upload", file_part(OLD) + b"--xx--\r\n", MULTIPART) == (429, "upload_busy")
    assert (await post(panel, "welcome", {"enabled": False}))[0] == 200
    release.set()
    assert await asyncio.gather(*running) == [200] * 3
    assert panel.cog._uploads == {}
    assert len(list((panel.static / "welcome").iterdir())) == 1


# --- Rechte, die während der Anfrage verloren gehen --------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["kicked", "demoted", "logout"])
async def test_a_request_held_open_does_not_outlive_the_permissions(panel, change):
    started, release = asyncio.Event(), asyncio.Event()

    async def body():
        yield b'{"enabled": false,'
        started.set()
        await release.wait()
        yield b'"message": "Gekapert"}'

    task = asyncio.create_task(panel.client.post(
        "/api/g/111/welcome", data=body(), headers={**panel.client.csrf, "Content-Type": "application/json"}))
    await started.wait()
    await asyncio.sleep(0.05)
    if change == "kicked":
        panel.guild.members.clear()
    elif change == "demoted":
        panel.member.guild_permissions = discord.Permissions()
    else:
        await panel.client.get("/logout", allow_redirects=False)
    release.set()
    assert (await task).status == (401 if change == "logout" else 403)
    assert panel.cog.db.get_welcome(111)["message"] is None


@pytest.mark.asyncio
async def test_every_server_route_checks_the_permissions_after_the_body(panel, monkeypatch):
    """Auch neue Routen: Der Handler darf ohne Rechte nie starten."""
    for route in panel.client.app.router.routes():
        path = route.resource.canonical if route.resource else ""
        if route.method != "POST" or not path.startswith(("/api/g/", "/api/u/")):
            continue
        checks, real = [], panel.cog._check_access

        async def lost(request):
            checks.append(1)
            if len(checks) == 2:
                raise panel.cog._err(webpanel.web.HTTPForbidden, "forbidden")
            await real(request)

        monkeypatch.setattr(panel.cog, "_check_access", lost)
        form = path.split("/", 4)[-1] in FORMS
        answer = await raw(panel, path.replace("{gid}", "111"), file_part(OLD) + b"--xx--\r\n" if form else b"{}", MULTIPART if form else {})
        assert answer == (403, "forbidden") and len(checks) == 2, path
        monkeypatch.setattr(panel.cog, "_check_access", real)


# --- Bilder in Nachrichten ----------------------------------------------------------------

def stored(panel, folder="announce"):
    path = panel.static / folder
    return sorted(file.name for file in path.iterdir()) if path.is_dir() else []


FAKES = {
    "Nullen": b"\0" * 1000, "Text": b"<script>alert(1)</script>",
    "nur der Anfang eines PNG": OLD[:40], "BMP": picture(kind="BMP"), "TIFF": picture(kind="TIFF"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", FAKES)
async def test_messages_only_accept_real_images(panel, channel, name):
    status, body = await announce(panel, content="Hi", image=FAKES[name])
    assert (status, body["error"]) == (400, "type")
    assert stored(panel) == [] and channel.send.await_count == 0
    message_id = (await announce(panel, content="Hi", image=OLD))[1]["id"]
    before = stored(panel)
    assert (await announce(panel, "edit", id=message_id, content="Hi", image=FAKES[name]))[1]["error"] == "type"
    assert stored(panel) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,extension", [("PNG", ".png"), ("JPEG", ".jpg"), ("GIF", ".gif"), ("WEBP", ".webp")])
async def test_the_stored_file_is_named_after_its_real_format(panel, channel, kind, extension):
    image = picture(kind=kind)
    assert (await announce(panel, content="Hi", image=image))[0] == 200
    name, = stored(panel)
    assert name.startswith("111-") and name.endswith(extension)
    assert (panel.static / "announce" / name).read_bytes() == image


@pytest.mark.asyncio
async def test_a_server_has_limited_space_for_message_images(panel, channel, monkeypatch):
    monkeypatch.setattr(webpanel, "ANNOUNCE_STORAGE_MAX", 2 * len(OLD) + len(NEW) // 2)
    folder = panel.static / "announce"
    folder.mkdir()
    for other in ("1111-aa.png", "222-aa.png"):  # Bilder anderer Server zählen nicht
        (folder / other).write_bytes(b"x" * 10_000)
    ids = [(await announce(panel, content="Hi", image=OLD))[1]["id"] for _ in range(2)]
    assert (await announce(panel, content="Hi", image=NEW))[1]["error"] == "storage_full"
    assert (await announce(panel, "edit", id=ids[0], content="Hi", image=NEW))[1]["error"] == "storage_full"
    assert (await announce(panel, content="Nur Text"))[0] == 200
    assert (await post(panel, "announce/delete", {"id": ids[0], "delete_message": True}))[0] == 200
    assert (await announce(panel, content="Hi", image=NEW))[0] == 200


@pytest.mark.asyncio
async def test_parallel_uploads_cannot_exceed_the_space_together(panel, channel, monkeypatch):
    monkeypatch.setattr(webpanel, "ANNOUNCE_STORAGE_MAX", len(OLD) + 10)
    results = await asyncio.gather(*(announce(panel, content="Hi", image=OLD) for _ in range(3)))
    assert sorted(status for status, _body in results) == [200, 400, 400] and len(stored(panel)) == 1


@pytest.mark.asyncio
async def test_leftovers_of_a_crash_do_not_use_up_the_space_forever(panel, channel, monkeypatch):
    monkeypatch.setattr(webpanel, "ANNOUNCE_STORAGE_MAX", 3 * len(OLD))
    assert (await announce(panel, content="Hi", image=OLD))[0] == 200
    used, = stored(panel)
    folder = panel.static / "announce"
    old, fresh = folder / "111-old.png", folder / "111-fresh.tmp"
    old.write_bytes(OLD), fresh.write_bytes(OLD)
    for path in (old, folder / used):
        os.utime(path, (time.time() - 7200,) * 2)
    assert (await announce(panel, content="Hi", image=OLD))[0] == 200
    assert not old.exists() and fresh.exists() and used in stored(panel)
    assert (await announce(panel, content="Hi", image=OLD))[1]["error"] == "storage_full"


@pytest.mark.asyncio
async def test_attachments_follow_discords_limit_for_the_server(panel, channel):
    image = OLD + b"\0" * (11 * MB)  # gültig, nur mit Ballast
    assert (await announce(panel, content="Hi", image=image))[1]["error"] == "image_size"
    assert (await announce(panel, content="Hi", image=image, as_embed=1))[0] == 200
    panel.guild.filesize_limit = 50 * MB
    assert (await announce(panel, content="Hi", image=image))[0] == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [aiohttp.ClientConnectionError("weg"), asyncio.TimeoutError(), REJECTED])
async def test_a_failed_send_never_leaves_an_image(panel, channel, error):
    channel.send.side_effect = error
    assert (await announce(panel, content="Hi", image=OLD))[1]["error"] == "send_failed"
    assert stored(panel) == []


def slow_gif() -> bytes:
    """Kleines GIF mit einem Kommentar aus Millionen Ein-Byte-Blöcken, das Pillow minutenlang beschäftigt."""
    image = picture(kind="GIF")
    start = image.index(b",")
    return image[:start] + b"!\xfe" + b"\x01a" * 3 * MB + b"\0" + image[start:]


@pytest.mark.asyncio
async def test_prepared_images_of_one_server_do_not_stop_other_uploads(panel, channel, monkeypatch):
    """Es gibt zwei Plätze für die Bildprüfung. Ein Server darf nie beide belegen."""
    monkeypatch.setattr(images, "CHECK_SECONDS", 3)
    slow = [asyncio.create_task(action) for action in (
        announce(panel, content="Hi", image=slow_gif()), upload(panel, "welcome/upload", slow_gif()),
    )]
    await asyncio.sleep(0.5)
    path = panel.static.parent / "other.png"
    path.write_bytes(OLD)
    started = time.perf_counter()
    with path.open("rb") as source:  # Upload eines anderen Servers
        other = await images.store_original(source, panel.static / "welcome", "222-aa", panel.cog._check_slots)
    assert other.name == "222-aa.png" and time.perf_counter() - started < 2 and not any(task.done() for task in slow)
    other.unlink()
    results, pause = await longest_pause(asyncio.gather(*slow))
    assert [(status, body["error"]) for status, body in results] == [(400, "image_size"), (400, "size")]
    assert pause < 1 and stored(panel) == [] and stored(panel, "welcome") == []


# --- Rechte, die verloren gehen, während die Anfrage im Bot wartet ----------------------------------

async def lose(panel, channel, change):
    if change == "kicked":
        panel.guild.members.clear()
    elif change == "demoted":
        panel.member.guild_permissions = discord.Permissions()
    elif change == "logout":
        await panel.client.get("/logout", allow_redirects=False)
    else:
        channel.permissions_for.return_value = discord.Permissions(view_channel=True)
    return 401 if change == "logout" else 403


@pytest.fixture
def published(panel, channel, monkeypatch):
    """Alles, was es schon gibt und was eine abgelehnte Anfrage nicht verändern darf."""
    panel.bot.http = SimpleNamespace(request=AsyncMock())
    db, message = panel.cog.db, channel.fetch_message.return_value
    db.set_welcome(111, True, 8, "Hallo")
    db.set_boost(111, True, 8, "Danke", True)

    def state():
        files = sorted(str(file) for file in panel.static.rglob("*") if file.is_file())
        rows = [db.get_welcome(111), db.get_boost(111), db.get_bot_profile(111), [dict(row) for row in db.list_announcements(111)]]
        calls = channel.send, message.edit, message.delete, panel.bot.http.request
        return files, rows, [call.await_count for call in calls]
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("path,change", [
    (path, change) for path in ("welcome/upload", "boost/upload", "botprofile/avatar", "announce/send", "announce/edit")
    for change in ("kicked", "demoted", "logout", "channel") if (path, change) != ("botprofile/avatar", "channel")
])
async def test_permissions_count_until_the_image_is_published(panel, channel, published, monkeypatch, path, change):
    """Die Bildprüfung kann lange dauern, vor allem hinter anderen Bildern desselben Servers."""
    fields = {"channel_id": "8", "content": "Letzter Gruß"} if path == "announce/send" else {}
    if path == "announce/edit":
        fields = {"id": str((await announce(panel, content="Alt", image=OLD))[1]["id"]), "content": "Letzter Gruß"}
    before, checked, release, store = published(), asyncio.Event(), asyncio.Event(), webpanel.store_original

    async def slow(*args):
        stored_path = await store(*args)
        checked.set()
        await release.wait()
        return stored_path

    monkeypatch.setattr(webpanel, "store_original", slow)
    form = FormData(fields)
    form.add_field("image", NEW, filename="bild.png")
    task = asyncio.create_task(panel.client.post(f"/api/g/111/{path}", data=form, headers=panel.client.csrf))
    await asyncio.wait_for(checked.wait(), 10)
    expected = await lose(panel, channel, change)
    release.set()
    assert (await task).status == expected
    assert published() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["welcome/image", "boost/image", "botprofile/avatar/remove", "announce/edit", "announce/delete"])
@pytest.mark.parametrize("change", ["kicked", "demoted", "logout"])
async def test_permissions_count_after_waiting_for_another_change(panel, channel, published, path, change):
    message_id = (await announce(panel, content="Alt"))[1]["id"]
    lock = panel.cog._announcement_lock(111, message_id) if path.startswith("announce") else \
        panel.cog._image_locks[111, {"welcome/image": "welcome", "boost/image": "boost"}.get(path, "botavatar")]
    before = published()
    async with lock:
        task = asyncio.create_task(
            announce(panel, "edit", id=message_id, content="Letzter Gruß") if path == "announce/edit"
            else post(panel, path, {"url": "https://bilder.test/x.png", "id": message_id, "delete_message": True}))
        await asyncio.sleep(0.1)
        expected = await lose(panel, channel, change)
    assert (await task)[0] == expected
    assert published() == before


@pytest.mark.asyncio
async def test_a_role_is_only_pinged_if_the_right_to_do_so_is_still_there(panel, channel, monkeypatch):
    role = Role(61, 5)
    panel.guild.roles.append(role)
    store = webpanel.store_original

    async def slow(*args):
        channel.permissions_for.return_value = discord.Permissions(view_channel=True, send_messages=True)
        return await store(*args)

    monkeypatch.setattr(webpanel, "store_original", slow)
    may_ping = channel.permissions_for.return_value
    assert (await announce(panel, content="Hi", ping_roles="61", image=OLD))[1]["error"] == "ping_forbidden"
    assert channel.send.await_count == 0 and stored(panel) == []
    channel.permissions_for.return_value = may_ping
    assert (await announce(panel, content="Hi <@&61>", image=OLD))[0] == 200
    assert not channel.send.await_args.kwargs["allowed_mentions"].roles


# --- Platz auf der Festplatte --------------------------------------------------------------------

def disk(free):
    return SimpleNamespace(total=10**12, used=0, free=free)


CARD = {"name": "Karte", "rarity": "common", "game": "Spiel"}


@pytest.mark.asyncio
@pytest.mark.parametrize("path,fields", [
    ("welcome/upload", {}), ("boost/upload", {}), ("botprofile/avatar", {}), ("announce/send", {"channel_id": "8"}),
    ("announce/edit", {"content": "Neu"}), ("cards/add", CARD), ("yami/add", CARD),
])
async def test_uploads_leave_space_for_the_database(panel, channel, monkeypatch, path, fields):
    """Datenbank und Bilder liegen auf derselben Platte. Ist sie voll, speichert der Bot für niemanden mehr."""
    panel.bot.http = SimpleNamespace(request=AsyncMock())
    if path == "announce/edit":
        fields = {**fields, "id": str((await announce(panel, content="Alt"))[1]["id"])}
    files = lambda: [file for file in panel.static.rglob("*") if file.is_file()]

    async def send():
        form = FormData({**fields})
        form.add_field("image", OLD, filename="bild.png")
        response = await panel.client.post(f"/api/g/111/{path}", data=form, headers=panel.client.csrf)
        return response.status, (await response.json()).get("error")

    before = files(), channel.send.await_count
    monkeypatch.setattr(images.shutil, "disk_usage", lambda _path: disk(MIN_FREE_BYTES + len(OLD) - 1))
    assert await send() == (400, "disk_full")
    assert (files(), channel.send.await_count) == before
    monkeypatch.setattr(images.shutil, "disk_usage", lambda _path: disk(MIN_FREE_BYTES + len(OLD)))
    assert await send() == (200, None)
    assert len(files()) == 1


@pytest.mark.asyncio
async def test_many_uploads_at_once_do_not_use_up_the_reserve(panel, monkeypatch):
    """Zwei gleichzeitige Uploads fängt die Reserve ab, beliebig viele nicht."""
    folder = panel.static / "welcome"
    folder.mkdir()
    copy = images.shutil.copyfileobj

    def slow(source, target):
        time.sleep(0.1)
        copy(source, target)
        target.flush()

    monkeypatch.setattr(images.shutil, "copyfileobj", slow)
    monkeypatch.setattr(images.shutil, "disk_usage", lambda _path: disk(
        MIN_FREE_BYTES + len(OLD) - sum(file.stat().st_size for file in folder.iterdir())))
    results = await asyncio.gather(*(
        images.store_original(BytesIO(OLD), folder, f"{server}-aa", panel.cog._check_slots) for server in range(5)
    ), return_exceptions=True)
    assert len(stored(panel, "welcome")) <= 2
    assert {result.code for result in results if isinstance(result, images.ImageRejected)} == {"disk_full"}


@pytest.mark.asyncio
async def test_unfinished_uploads_do_not_use_up_the_reserve(panel, monkeypatch):
    """Wer das Ende eines Uploads zurückhält, belegt den Platz, solange er will."""
    opened, original, release = [], bodies.SpooledTemporaryFile, asyncio.Event()

    def open_file(*args, **kwargs):
        opened.append(original(*args, **kwargs))
        return opened[-1]

    def left():
        """Freier Platz über der Reserve. Bis 2 MB bleibt ein Upload im Speicher."""
        return 9 * MB - sum(os.fstat(file.fileno()).st_size for file in opened if not file.closed and file._rolled)

    async def held(path, size):
        async def body():
            yield file_part(b"\0" * size)[:-2]
            await release.wait()
            yield b"\r\n--xx--\r\n"
        return await raw(panel, path, body(), MULTIPART)

    monkeypatch.setattr(bodies, "SpooledTemporaryFile", open_file)
    monkeypatch.setattr(images.shutil, "disk_usage", lambda _path: disk(MIN_FREE_BYTES + left()))
    first = asyncio.create_task(held("/api/g/111/welcome/upload", 4 * MB))
    try:
        while left() > 5.5 * MB:
            await asyncio.sleep(0.01)
        # Die Antwort muss kommen, bevor der Upload fertig ist.
        assert await asyncio.wait_for(held("/api/g/111/boost/upload", 6 * MB), 5) == (400, "disk_full")
        assert opened[1].closed and not first.done() and left() >= 5 * MB
    finally:
        release.set()
        await asyncio.wait([first])
    assert first.result() == (400, "type")  # der Platz reichte, nur ist es kein Bild


@pytest.mark.asyncio
async def test_uploads_wait_on_the_disk_that_is_checked(panel, monkeypatch):
    """Der Temp-Ordner des Systems kann winzig sein oder auf einer anderen Platte liegen."""
    folders, original = [], bodies.SpooledTemporaryFile
    monkeypatch.setattr(bodies, "SpooledTemporaryFile", lambda *args, **kwargs: folders.append(kwargs.get("dir")) or original(*args, **kwargs))
    monkeypatch.setattr(images.shutil, "disk_usage", lambda path: disk(
        10**12 if path in (constants.DATA_DIR, panel.static / "welcome") else 0))
    assert (await upload(panel, "welcome/upload"))[0] == 200
    assert folders == [constants.DATA_DIR]


# --- Willkommen, Boost und Avatar --------------------------------------------------------------

async def upload(panel, path, content=NEW):
    form = FormData()
    form.add_field("image", content, filename="bild.png")
    response = await panel.client.post(f"/api/g/111/{path}", data=form, headers=panel.client.csrf)
    return response.status, await response.json()


PLACES = {"welcome/upload": ("welcome", "welcome"), "boost/upload": ("boost", "boost"), "botprofile/avatar": ("botavatar", "botprofile")}


@pytest.fixture(params=PLACES)
def place(request, panel):
    """Ein Server, dessen Bild noch unter dem früheren Namen ohne Zufallsteil liegt."""
    folder, page = PLACES[request.param]
    panel.bot.user, panel.guild.me.nick = None, None
    panel.bot.http = SimpleNamespace(request=AsyncMock())
    (panel.static / folder).mkdir(exist_ok=True)
    (panel.static / folder / "111.png").write_bytes(OLD)
    (panel.static / folder / "1111.png").write_bytes(OLD)  # ein anderer Server
    save = {"welcome": panel.cog.db.set_welcome_image, "boost": panel.cog.db.set_boost_image, "botavatar": panel.cog.db.set_bot_avatar}[folder]
    save(111, f"https://frueher.test/static/{folder}/111.png?v=1")

    async def shown():
        data = await (await panel.client.get(f"/api/g/111/{page}")).json()
        response = await panel.client.get(data["avatar" if folder == "botavatar" else "image"])
        return response.status, await response.read()

    return SimpleNamespace(route=request.param, folder=folder, shown=shown, save=save.__name__)


@pytest.mark.asyncio
async def test_replacing_an_image_switches_only_after_the_new_one_is_complete(panel, place):
    assert await place.shown() == (200, OLD)
    assert (await upload(panel, place.route))[0] == 200
    assert await place.shown() == (200, NEW)
    assert len(stored(panel, place.folder)) == 2 and "1111.png" in stored(panel, place.folder)
    assert (await upload(panel, place.route, OLD))[0] == 200
    assert await place.shown() == (200, OLD) and len(stored(panel, place.folder)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["no_image", "disk", "database"])
async def test_a_failed_upload_keeps_the_previous_image(panel, place, monkeypatch, problem):
    content = NEW
    if problem == "no_image":
        content = b"AAAA" * 100
    elif problem == "disk":
        def full(_source, target):
            target.write(NEW[:20])
            raise OSError(28, "No space left on device")
        monkeypatch.setattr(images.shutil, "copyfileobj", full)
    else:
        monkeypatch.setattr(panel.cog.db, place.save, lambda *_args: 1 / 0)
    form = FormData()
    form.add_field("image", content, filename="bild.png")
    response = await panel.client.post(f"/api/g/111/{place.route}", data=form, headers=panel.client.csrf)
    assert response.status == (400 if problem == "no_image" else 500)
    assert await place.shown() == (200, OLD)
    assert stored(panel, place.folder) == ["111.png", "1111.png"]


@pytest.mark.asyncio
async def test_a_refused_avatar_keeps_the_previous_one(panel, monkeypatch):
    panel.bot.http = SimpleNamespace(request=AsyncMock())
    assert (await upload(panel, "botprofile/avatar", picture(kind="GIF")))[0] == 200
    assert panel.bot.http.request.await_args.kwargs["json"]["avatar"].startswith("data:image/gif;base64,R0lGOD")
    before = stored(panel, "botavatar")
    for error in (REJECTED, aiohttp.ClientConnectionError("weg")):
        panel.bot.http.request.side_effect = error
        assert (await upload(panel, "botprofile/avatar"))[1]["error"] == "avatar_unsupported"
        assert (await post(panel, "botprofile/avatar/remove", {}))[1]["error"] == "avatar_unsupported"
        assert stored(panel, "botavatar") == before
    panel.bot.http.request.side_effect = None
    assert (await post(panel, "botprofile/avatar/remove", {}))[0] == 200
    assert stored(panel, "botavatar") == [] and panel.cog.db.get_bot_profile(111)["avatar"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["welcome", "boost"])
async def test_an_external_image_or_none_removes_the_uploaded_file(panel, kind):
    url = (await upload(panel, f"{kind}/upload"))[1]["url"]
    panel.cog.base_url = "https://panel.test"
    assert (await post(panel, f"{kind}/image", {"url": f"https://panel.test{url}"}))[0] == 200
    assert len(stored(panel, kind)) == 1
    assert (await post(panel, f"{kind}/image", {"url": "https://cdn.test/static/x.png"}))[0] == 200
    assert stored(panel, kind) == []
    assert json.loads(await (await panel.client.get(f"/api/g/111/{kind}")).text())["image"] == "https://cdn.test/static/x.png"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["welcome", "boost"])
@pytest.mark.parametrize("url", ["https://cdn.test/static/" + "a" * 300 + ".png", "https://cdn.test/static/%00.png"])
async def test_external_addresses_that_are_no_file_name_do_not_break_the_page(panel, kind, url):
    assert (await post(panel, f"{kind}/image", {"url": url}))[0] == 200
    response = await panel.client.get(f"/api/g/111/{kind}")
    assert response.status == 200 and (await response.json())["image"] == url
    assert (await post(panel, f"{kind}/image", {"url": ""}))[0] == 200
