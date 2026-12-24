"""Willkommens- und Boost-Nachrichten kommen auch mit unbrauchbaren Einstellungen an."""
from __future__ import annotations

from types import SimpleNamespace

import discord
import pytest

from cogs.boostnotify import BoostNotifyCog
from cogs.welcome import WelcomeCog
from db import Database
from discord_stubs import BOT_ID, GUILD_ID, channel, http_error, make_guild, member

IMAGE = "https://example.test/bild.png"


@pytest.fixture(params=["welcome", "boost"])
def world(request, tmp_path, monkeypatch):
    """Beide Module mit einem Discord, das kaputte Bildadressen und zu lange Texte ablehnt."""
    db = Database(str(tmp_path / "bot.db"))
    guild = make_guild([], [member(BOT_ID), member(42)], [channel(300)])
    sent, errors = [], []

    async def send(_channel, content=None, *, embed, **_kwargs):
        if errors:
            raise errors.pop(0)
        url = embed.image.url
        if len(embed.description) > 4096 or (url and (" " in url or len(url) > 2048)):
            raise http_error(400)
        sent.append((content, embed.description, url))
    monkeypatch.setattr(discord.abc.Messageable, "send", send)
    bot, joined = SimpleNamespace(db=db), guild.get_member(42)

    async def trigger(message, image):
        if request.param == "welcome":
            db.set_welcome(GUILD_ID, True, 300, message)
            db.set_welcome_image(GUILD_ID, image)
            await WelcomeCog(bot).on_member_join(joined)
        else:
            db.set_boost(GUILD_ID, True, 300, message, True)
            db.set_boost_image(GUILD_ID, image)
            before = SimpleNamespace(premium_since=None)
            joined.premium_since = discord.utils.utcnow()
            await BoostNotifyCog(bot).on_member_update(before, joined)
        return sent
    yield SimpleNamespace(trigger=trigger, errors=errors)
    db.close()


@pytest.mark.asyncio
async def test_normal_message_is_sent_once_with_its_image(world):
    assert await world.trigger("Hallo {user}", IMAGE) == [("<@42>", "Hallo <@42>", IMAGE)]


@pytest.mark.asyncio
async def test_text_that_grows_beyond_the_limit_is_shortened(world):
    [(content, text, image)] = await world.trigger("Hallo {user} " * 400, IMAGE)
    assert content == "<@42>" and image == IMAGE
    assert len(text) == 4096 and text.startswith("Hallo <@42> ") and text.endswith("…")


@pytest.mark.asyncio
@pytest.mark.parametrize("image", ["https://foo bar/x.png", IMAGE + "?" + "x" * 3000])
async def test_unusable_image_does_not_swallow_the_message(world, image):
    assert await world.trigger("Hallo", image) == [("<@42>", "Hallo", None)]


@pytest.mark.asyncio
@pytest.mark.parametrize("status,cls", [(403, discord.Forbidden), (503, discord.DiscordServerError)])
async def test_other_errors_are_not_blamed_on_the_image(world, status, cls):
    """Bei einer Störung könnte die Nachricht doch angekommen sein, sie soll nicht doppelt kommen."""
    world.errors.append(http_error(status, cls))
    assert await world.trigger("Hallo", IMAGE) == []
