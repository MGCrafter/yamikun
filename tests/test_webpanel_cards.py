"""Karten-Uploads: Ein Fehler darf weder die bestehende noch eine fremde Karte verändern."""
from __future__ import annotations

import asyncio
import threading
import time
from io import BytesIO

import pytest
from aiohttp import FormData
from PIL import Image

import cogs.webpanel as webpanel
import webpanel.images as images
from test_access_control import Guild, db, panel, post  # noqa: F401


def picture(color=(10, 20, 30), size=(16, 16), kind="PNG") -> bytes:
    out = BytesIO()
    Image.new("RGB", size, color).save(out, kind)
    return out.getvalue()


async def upload(panel, path, image=None, *, gid=111, **fields):
    form = FormData()
    for key, value in fields.items():
        form.add_field(key, value)
    form.add_field("image", picture() if image is None else image, filename="card.png")
    response = await panel.client.post(f"/api/g/{gid}/{path}", data=form, headers=panel.client.csrf)
    assert response.content_type == "application/json", await response.text()
    return response.status, await response.json()


def files(panel):
    return sorted(str(path.relative_to(panel.static)) for path in panel.static.rglob("*") if path.is_file())


async def picture_status(panel, url):
    return (await panel.client.get(webpanel._local_static_url(url))).status


KINDS = [
    ("cards", {"game": "Spiel", "name": "Hero", "rarity": "rare"}, "list_custom_cards"),
    ("yami", {"name": "Hero", "rarity": "rare"}, "list_server_cards"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("area,fields,listing", KINDS)
async def test_replacing_an_image_uses_a_new_url_and_removes_the_old_file(panel, area, fields, listing):
    db = panel.cog.db
    status, body = await upload(panel, f"{area}/add", **fields)
    assert status == 200
    before = getattr(db, listing)(0)[0]
    assert before[0] == body["id"] and await picture_status(panel, before[3]) == 200
    assert (await upload(panel, f"{area}/replace", picture((200, 0, 0)), card_id=body["id"]))[0] == 200
    after = getattr(db, listing)(0)[0]
    assert after[:3] == before[:3] and after[3].split("?")[0] != before[3].split("?")[0]
    assert await picture_status(panel, after[3]) == 200 and len(files(panel)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("area,fields,listing", KINDS)
@pytest.mark.parametrize("image,limit,code", [
    (b"\x89PNG\r\n\x1a\nbroken", None, "type"),
    (picture(size=(64, 64))[:-30], None, "type"),
    (picture(size=(64, 64)), 1000, "size"),
])
async def test_an_unusable_image_leaves_the_existing_card_alone(panel, monkeypatch, area, fields, listing, image, limit, code):
    card_id = (await upload(panel, f"{area}/add", **fields))[1]["id"]
    before, stored = getattr(panel.cog.db, listing)(0), files(panel)
    if limit:
        monkeypatch.setattr(images, "MAX_SOURCE_PIXELS", limit)
    for path, data in ((f"{area}/replace", {"card_id": card_id}), (f"{area}/add", {**fields, "name": "Andere"})):
        status, body = await upload(panel, path, image, **data)
        assert (status, body["error"]) == (400, code)
    assert getattr(panel.cog.db, listing)(0) == before and files(panel) == stored
    assert await picture_status(panel, before[0][3]) == 200


@pytest.mark.asyncio
async def test_a_full_disk_is_not_reported_as_a_bad_image(panel, monkeypatch):
    def full(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(images, "_save_static_webp", full)
    form = FormData()
    for key, value in KINDS[0][1].items():
        form.add_field(key, value)
    form.add_field("image", picture(), filename="card.png")
    response = await panel.client.post("/api/g/111/cards/add", data=form, headers=panel.client.csrf)
    assert response.status == 500 and files(panel) == [] and panel.cog.db.list_custom_cards(0) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["rename", "delete"])
async def test_changes_made_while_an_image_is_converted_survive(panel, monkeypatch, change):
    db, original = panel.cog.db, webpanel.save_card_upload
    card_id = (await upload(panel, "cards/add", **KINDS[0][1]))[1]["id"]

    def slow(*args):
        db.rename_custom_card(0, card_id, "Neu") if change == "rename" else db.remove_custom_card(0, card_id)
        return original(*args)

    monkeypatch.setattr(webpanel, "save_card_upload", slow)
    status, body = await upload(panel, "cards/replace", card_id=card_id)
    if change == "rename":
        assert status == 200 and db.list_custom_cards(0)[0][1] == "Neu"
    else:
        assert (status, body["error"]) == (400, "not_found") and db.list_custom_cards(0) == []
        assert len(files(panel)) == 1  # nur das alte Bild, das der Test selbst nicht gelöscht hat


@pytest.mark.asyncio
async def test_images_are_converted_one_at_a_time_outside_the_event_loop(panel, monkeypatch):
    running, most, threads, original = 0, 0, set(), webpanel.save_card_upload

    def slow(*args):
        nonlocal running, most
        running += 1
        most = max(most, running)
        threads.add(threading.current_thread())
        time.sleep(0.1)
        running -= 1
        return original(*args)

    monkeypatch.setattr(webpanel, "save_card_upload", slow)
    uploads = asyncio.gather(*(
        upload(panel, "cards/add", game="Spiel", name=f"Karte {number}", rarity="rare") for number in range(3)))
    await asyncio.sleep(0.05)
    started = time.perf_counter()
    assert (await panel.client.get("/api/health")).status == 200
    assert time.perf_counter() - started < 0.09
    assert [status for status, _body in await uploads] == [200] * 3
    assert most == 1 and threading.main_thread() not in threads


# --- Eindeutige Karten und Dateien ------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("area,fields,listing", KINDS)
async def test_adding_never_replaces_a_renamed_or_similar_card(panel, area, fields, listing):
    db = panel.cog.db
    first = (await upload(panel, f"{area}/add", **fields))[1]["id"]
    status, body = await upload(panel, f"{area}/add", **{**fields, "name": "hero", "rarity": "mythic"})
    assert (status, body["error"]) == (409, "card_exists") and len(files(panel)) == 1
    row = getattr(db, listing)(0)[0]
    db.add_custom_card(0, first, "Hero Alt", row[2], row[3], row[4]) if area == "cards" else db.add_server_card(0, first, "Hero Alt", *row[2:])
    status, body = await upload(panel, f"{area}/add", **{**fields, "rarity": "mythic"})
    assert status == 200 and body["id"] != first
    cards = {card[0]: card for card in getattr(db, listing)(0)}
    assert (cards[first][1:3], cards[body["id"]][1:3]) == (("Hero Alt", "rare"), ("Hero", "mythic"))
    assert cards[first][3] == row[3] and len(files(panel)) == 2


@pytest.mark.asyncio
async def test_a_card_added_during_the_conversion_is_not_duplicated(panel, monkeypatch):
    original = webpanel.save_card_upload

    def slow(*args):
        panel.cog.db.add_custom_card(0, "custom_spiel_hero", "Hero", "epic", None, "Spiel")
        return original(*args)

    monkeypatch.setattr(webpanel, "save_card_upload", slow)
    status, body = await upload(panel, "cards/add", **KINDS[0][1])
    assert (status, body["error"]) == (409, "card_exists")
    assert [card[2] for card in panel.cog.db.list_custom_cards(0)] == ["epic"] and files(panel) == []


@pytest.mark.asyncio
async def test_adding_a_deleted_card_again_gets_a_new_image_url(panel):
    urls = []
    for color in ((1, 1, 1), (200, 0, 0)):
        card_id = (await upload(panel, "cards/add", picture(color), **KINDS[0][1]))[1]["id"]
        urls.append(panel.cog.db.list_custom_cards(0)[0][3].split("?")[0])
        assert (await post(panel, "cards/delete", {"card_id": card_id}))[0] == 200
    assert urls[0] != urls[1] and files(panel) == []


@pytest.mark.asyncio
async def test_cards_can_be_edited_from_another_server_without_touching_other_files(panel):
    db = panel.cog.db
    panel.bot.guilds.append(Guild(222, [panel.member]))
    # Nach der globalen Migration liegt eine andere Karte unter dem alten Namen von Server 222.
    other = panel.static / "cards" / "222" / "custom_spiel_hero.webp"
    other.parent.mkdir()
    other.write_bytes(picture(kind="WEBP"))
    db.add_custom_card(0, "custom_spiel_hero-guild-222", "Hero", "mythic", "https://x/static/cards/222/custom_spiel_hero.webp", "anderes")
    card_id = (await upload(panel, "cards/add", **KINDS[0][1]))[1]["id"]
    content = other.read_bytes()
    assert (await upload(panel, "cards/replace", gid=222, card_id=card_id))[0] == 200
    assert other.read_bytes() == content and len(files(panel)) == 2
    response = await panel.client.post("/api/g/222/cards/delete", json={"card_id": card_id}, headers=panel.client.csrf)
    assert response.status == 200 and files(panel) == ["cards/222/custom_spiel_hero.webp"]


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["https://cdn.test/static/" + "a" * 300 + ".png", "https://cdn.test/static/%00.png"])
async def test_a_card_with_an_unusual_external_image_does_not_block_deleting(panel, url):
    panel.cog.db.add_custom_card(0, "fremd", "Fremd", "rare", url, "Spiel")
    card_id = (await upload(panel, "cards/add", **KINDS[0][1]))[1]["id"]
    for card in (card_id, "fremd"):
        assert (await post(panel, "cards/delete", {"card_id": card}))[0] == 200
    assert files(panel) == [] and panel.cog.db.list_custom_cards(0) == []


@pytest.mark.asyncio
async def test_names_are_limited_so_discord_menus_keep_working(panel):
    long = "a" * 101
    for path, fields in (
        ("cards/add", {"game": "Spiel", "name": long, "rarity": "rare"}),
        ("cards/add", {"game": long, "name": "Hero", "rarity": "rare"}),
        ("yami/add", {"name": long, "rarity": "rare"}),
    ):
        status, body = await upload(panel, path, **fields)
        assert (status, body["error"]) == (400, "too_long"), path
    assert (await post(panel, "games/add", {"game": long}))[1]["error"] == "too_long"
    status, _body = await upload(panel, "cards/add", game="b" * 100, name="a" * 100, rarity="rare")
    assert status == 200 and files(panel)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["game", "yami"])
async def test_a_fused_card_shows_its_image_after_a_domain_change(panel, kind):
    db = panel.cog.db
    for name, rarity in (("low", "common"), ("high", "uncommon")):
        url = f"https://frueher.test/static/yami/{name}.webp"
        if kind == "game":
            db.add_custom_card(111, name, name, rarity, url, "spiel")
        else:
            db.add_server_card(111, name, name, rarity, url)
    for _ in range(5):
        db.add_card(111, 42, "low") if kind == "game" else db.add_server_card_owned(111, 42, "low")
    response = await panel.client.post("/api/u/111/fuse", json={"kind": kind, "game": "spiel", "rarity": "common"}, headers=panel.client.csrf)
    body = await response.json()
    assert response.status == 200, body
    assert body["result"]["url"] == "/static/yami/high.webp"
