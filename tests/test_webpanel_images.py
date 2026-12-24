from __future__ import annotations

import asyncio
from io import BytesIO

import pytest
from PIL import Image, ImageSequence

import webpanel.images as images
from cogs.webpanel import WebPanelCog
from webpanel.images import MAX_CARD_DIMENSION, optimize_existing_card_image, save_card_upload


def _animated_gif_bytes() -> bytes:
    first = Image.new("RGBA", (8, 8), (255, 0, 0, 255))
    second = Image.new("RGBA", (8, 8), (0, 0, 255, 255))
    out = BytesIO()
    first.save(out, format="GIF", save_all=True, append_images=[second], duration=[80, 120], loop=0)
    return out.getvalue()


def test_gif_card_upload_is_converted_to_animated_webp(tmp_path):
    dest = save_card_upload(_animated_gif_bytes(), ".gif", tmp_path, "sparkle-card")

    assert dest.name == "sparkle-card.webp"
    assert not (tmp_path / "sparkle-card.gif").exists()
    with Image.open(dest) as image:
        assert image.format == "WEBP"
        assert getattr(image, "is_animated", False)
        assert getattr(image, "n_frames", 1) == 2


def test_static_card_upload_is_resized_and_converted_to_webp(tmp_path):
    image = Image.new("RGB", (MAX_CARD_DIMENSION * 2, MAX_CARD_DIMENSION), (0, 255, 0))
    out = BytesIO()
    image.save(out, format="PNG")

    dest = save_card_upload(out.getvalue(), ".png", tmp_path, "green-card")

    assert dest.name == "green-card.webp"
    assert dest.read_bytes()[:4] == b"RIFF"
    with Image.open(dest) as optimized:
        assert optimized.format == "WEBP"
        assert max(optimized.size) == MAX_CARD_DIMENSION


def test_existing_png_card_is_migrated_to_webp(tmp_path):
    old = tmp_path / "legacy-card.png"
    image = Image.new("RGBA", (64, 64), (20, 40, 60, 180))
    image.save(old, format="PNG")

    dest = optimize_existing_card_image(old)

    assert dest == tmp_path / "legacy-card.webp"
    assert dest.exists()
    assert not old.exists()
    with Image.open(dest) as optimized:
        assert optimized.format == "WEBP"


@pytest.mark.asyncio
async def test_webpanel_migrates_existing_local_card_and_updates_database_url(tmp_path, monkeypatch):
    static_dir = tmp_path / "static"
    yami_dir = static_dir / "yami"
    yami_dir.mkdir(parents=True)
    old = yami_dir / "srv_legacy.png"
    Image.new("RGB", (80, 80), (90, 20, 120)).save(old, format="PNG")

    from db import Database
    db = Database(":memory:")
    db.add_server_card(0, "srv_legacy", "Legacy", "rare", "https://old.example/static/yami/srv_legacy.png")

    monkeypatch.setattr("cogs.webpanel.STATIC_DIR", static_dir)
    cog = object.__new__(WebPanelCog)
    cog.db = db
    cog.base_url = "https://new.example"

    assert await cog._optimize_existing_card_images() == 1
    assert not old.exists()
    assert (yami_dir / "srv_legacy.webp").exists()
    card = db.list_server_cards(0)[0]
    db.close()
    assert card[:3] == ("srv_legacy", "Legacy", "rare")
    assert card[3].startswith("https://new.example/static/yami/srv_legacy.webp?v=")


@pytest.mark.asyncio
async def test_webpanel_start_does_not_wait_for_slow_card_migration(tmp_path, monkeypatch):
    migration_started = asyncio.Event()
    release_migration = asyncio.Event()

    class FakeRunner:
        def __init__(self, _app, **options):
            # Offene Overlay-Anfragen dürfen das Beenden nicht aufhalten, und gepackte Anfragen
            # bleiben gepackt: Aus wenigen Kilobyte könnten sonst Gigabytes werden.
            assert options == {"shutdown_timeout": 2.0, "auto_decompress": False}

        async def setup(self):
            pass

        async def cleanup(self):
            pass

    class FakeSite:
        def __init__(self, *_args):
            pass

        async def start(self):
            pass

    async def slow_migration():
        migration_started.set()
        await release_migration.wait()

    monkeypatch.setattr("cogs.webpanel.STATIC_DIR", tmp_path / "static")
    monkeypatch.setattr("cogs.webpanel.register_routes", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("cogs.webpanel.web.AppRunner", FakeRunner)
    monkeypatch.setattr("cogs.webpanel.web.TCPSite", FakeSite)

    cog = object.__new__(WebPanelCog)
    cog.enabled = True
    from db import Database
    cog.db = Database(":memory:")
    cog.base_url = "https://example.test"
    cog.client_id = "client"
    cog.client_secret = "secret"
    cog.host = "127.0.0.1"
    cog.port = 8080
    cog._runner = None
    cog._http = None
    cog._card_migration_task = None
    cog._run_card_image_migration = slow_migration

    await asyncio.wait_for(cog.cog_load(), timeout=0.5)
    await asyncio.wait_for(migration_started.wait(), timeout=0.5)
    task = cog._card_migration_task
    assert task is not None
    assert not task.done()

    release_migration.set()
    await asyncio.wait_for(task, timeout=0.5)
    await cog.cog_unload()
    cog.db.close()


# --- Grenzen und defekte Dateien ----------------------------------------------------

def _moving(frames: int, size=(32, 32), kind="GIF", **options) -> bytes:
    pictures = [Image.new("RGB", size, (number * 7 % 256, 0, 0)) for number in range(frames)]
    out = BytesIO()
    pictures[0].save(out, format=kind, save_all=True, append_images=pictures[1:], **options)
    return out.getvalue()


@pytest.mark.parametrize("kind", ["GIF", "WEBP", "PNG"])
def test_long_animations_convert_only_kept_frames_and_keep_their_length(tmp_path, monkeypatch, kind):
    converted = []
    original = images._thumbnail
    monkeypatch.setattr(images, "MAX_ANIMATION_FRAMES", 10)
    monkeypatch.setattr(images, "_thumbnail", lambda *args: converted.append(1) or original(*args))
    durations = [40 + number % 3 * 20 for number in range(35)]
    dest = save_card_upload(_moving(35, kind=kind, duration=durations), "", tmp_path, "long")
    assert len(converted) == 9  # jedes vierte von 35 Bildern
    with Image.open(dest) as result:
        total = 0
        for frame in ImageSequence.Iterator(result):
            frame.load()
            total += frame.info["duration"]
    assert total == sum(durations)


@pytest.mark.parametrize("limit,value", [
    ("MAX_SOURCE_FRAMES", 5), ("MAX_SOURCE_PIXELS", 100), ("MAX_SOURCE_VOLUME", 32 * 32 * 5),
])
def test_oversized_images_are_rejected_before_any_frame_is_decoded(tmp_path, monkeypatch, limit, value):
    monkeypatch.setattr(images, limit, value)
    monkeypatch.setattr(images, "_thumbnail", lambda *_args: pytest.fail("Bild wurde bereits umgewandelt"))
    with pytest.raises(images.ImageRejected) as error:
        save_card_upload(_moving(6), "", tmp_path, "big")
    assert error.value.code == "size" and list(tmp_path.iterdir()) == []


def test_decompression_bombs_and_other_formats_are_rejected(tmp_path):
    bomb, tiff = BytesIO(), BytesIO()
    Image.new("1", (20_000, 20_000)).save(bomb, "PNG")
    Image.new("RGB", (8, 8)).save(tiff, "TIFF")
    for raw, code in ((bomb.getvalue(), "size"), (tiff.getvalue(), "type"), (b"", "type")):
        with pytest.raises(images.ImageRejected) as error:
            save_card_upload(raw, "", tmp_path, "bad")
        assert error.value.code == code
    assert list(tmp_path.iterdir()) == []


def test_phone_photos_with_a_second_embedded_image_stay_still(tmp_path):
    # MPO: Smartphones hängen an JPEGs ein zweites Bild an. Das ist keine Animation.
    dest = save_card_upload(_moving(2, kind="MPO"), "", tmp_path, "photo")
    with Image.open(dest) as result:
        assert getattr(result, "n_frames", 1) == 1


# --- Migration alter Bilder -----------------------------------------------------------

@pytest.fixture
def migration(tmp_path, monkeypatch):
    from db import Database
    (tmp_path / "static" / "yami").mkdir(parents=True)
    monkeypatch.setattr("cogs.webpanel.STATIC_DIR", tmp_path / "static")
    cog = object.__new__(WebPanelCog)
    cog.db, cog.base_url = Database(":memory:"), "https://new.example"
    yield cog, tmp_path / "static" / "yami"
    cog.db.close()


def _old_card(cog, folder, card_id, file=None):
    path = folder / f"{file or card_id}.png"
    Image.new("RGB", (40, 40), (90, 20, 120)).save(path, format="PNG")
    cog.db.add_server_card(0, card_id, card_id, "rare", f"https://old.example/static/yami/{path.name}")


@pytest.mark.asyncio
async def test_migration_updates_every_card_that_shares_an_image(migration):
    cog, folder = migration
    _old_card(cog, folder, "hero")
    _old_card(cog, folder, "hero-guild-222", file="hero")
    assert await cog._optimize_existing_card_images() == 1
    urls = {card[3] for card in cog.db.list_server_cards(0)}
    assert len(urls) == 1 and "/static/yami/hero.webp" in urls.pop()
    assert (folder / "hero.webp").is_file()


@pytest.mark.asyncio
async def test_migration_keeps_changes_made_meanwhile(migration, monkeypatch):
    cog, folder = migration
    for card_id in ("renamed", "deleted", "replaced"):
        _old_card(cog, folder, card_id)
    original = images.optimize_existing_card_image

    def meanwhile(path):
        if path.stem == "renamed":
            cog.db.add_server_card(0, "renamed", "Neuer Name", "epic", "https://old.example/static/yami/renamed.png")
        elif path.stem == "deleted":
            cog.db.remove_server_card(0, "deleted")
        else:
            cog.db.add_server_card(0, "replaced", "replaced", "rare", "https://cdn.example/neu.png")
        return original(path)

    monkeypatch.setattr("cogs.webpanel.optimize_existing_card_image", meanwhile)
    await cog._optimize_existing_card_images()
    cards = {card[0]: card for card in cog.db.list_server_cards(0)}
    assert set(cards) == {"renamed", "replaced"}
    assert cards["renamed"][1:3] == ("Neuer Name", "epic") and "renamed.webp" in cards["renamed"][3]
    assert cards["replaced"][3] == "https://cdn.example/neu.png"
    assert [path.name for path in folder.iterdir()] == ["renamed.webp"]


@pytest.mark.asyncio
async def test_one_unusable_image_does_not_stop_the_migration(migration):
    cog, folder = migration
    for card_id in ("a-bomb", "b-broken", "c-good"):
        _old_card(cog, folder, card_id)
    Image.new("1", (20_000, 20_000)).save(folder / "a-bomb.png", "PNG")
    (folder / "b-broken.png").write_bytes(b"kein Bild")
    assert await cog._optimize_existing_card_images() == 1
    urls = {card[0]: card[3] for card in cog.db.list_server_cards(0)}
    assert urls["a-bomb"].endswith("a-bomb.png") and urls["b-broken"].endswith("b-broken.png")
    assert "c-good.webp" in urls["c-good"] and (folder / "a-bomb.png").is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["https://cdn.example/static/" + "a" * 300 + ".png", "https://cdn.example/static/%00.png"])
async def test_an_external_address_that_is_no_file_name_does_not_stop_the_migration(migration, url):
    cog, folder = migration
    cog.db.add_server_card(0, "a-external", "a-external", "rare", url)
    _old_card(cog, folder, "c-good")
    assert await cog._optimize_existing_card_images() == 1
    urls = {card[0]: card[3] for card in cog.db.list_server_cards(0)}
    assert urls["a-external"] == url and "c-good.webp" in urls["c-good"]
