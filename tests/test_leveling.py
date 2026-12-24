from __future__ import annotations

from types import SimpleNamespace

import pytest

from cogs.leveling import LevelingCog
from game_stubs import Bot, Channel, Guild, Interaction, Member, db, http_error  # noqa: F401


def _cog(db, guild: Guild) -> LevelingCog:
    cog = object.__new__(LevelingCog)  # ohne __init__, sonst startet der Voice-Loop
    cog.bot = Bot(db, guild)
    cog.db = db
    return cog


def _almost_level_one(db, user_id: int) -> None:
    db.get_user(0, user_id)
    db.update_user(0, user_id, xp=98, level=0, coins=0)


@pytest.mark.asyncio
async def test_failed_level_up_message_does_not_stop_voice_xp(db):
    guild = Guild()
    guild.channels[7] = Channel(error=http_error(503))
    db.set_levelup_channel(guild.id, 7)
    members = [Member(1, guild), Member(2, guild)]
    guild.voice_channels = [SimpleNamespace(id=9, members=members)]
    _almost_level_one(db, 1)

    await LevelingCog.voice_xp_loop.coro(_cog(db, guild))

    assert db.get_user(0, 1)["level"] == 1
    assert db.get_user(0, 2)["xp"] == 5


@pytest.mark.asyncio
async def test_unexpected_error_for_one_member_does_not_stop_the_others(db, monkeypatch):
    guild = Guild()
    guild.voice_channels = [SimpleNamespace(id=9, members=[Member(1, guild), Member(2, guild)])]
    cog = _cog(db, guild)
    award = cog._award_xp

    async def flaky(guild_, member, amount):
        if member.id == 1:
            raise OSError("Verbindung weg")
        await award(guild_, member, amount)

    monkeypatch.setattr(cog, "_award_xp", flaky)
    await LevelingCog.voice_xp_loop.coro(cog)

    assert db.get_user(0, 2)["xp"] == 5


@pytest.mark.asyncio
async def test_rendered_level_up_text_is_cut_to_the_discord_limit(db):
    guild = Guild()
    channel = guild.channels[7] = Channel()
    # Im Panel sind 2000 Zeichen erlaubt, erst die Platzhalter sprengen das Limit.
    db.set_levelup_config(guild.id, 7, "{server}" + "x" * 1992, True)

    await _cog(db, guild)._announce_levelup(guild, Member(1, guild), 3, 300, 900)

    assert len(channel.sent[0]["content"]) == 2000


@pytest.mark.asyncio
async def test_too_long_level_up_text_is_rejected_and_not_saved(db):
    guild = Guild()
    cog = _cog(db, guild)
    interaction = Interaction(Member(1, guild), cog.bot)

    await LevelingCog.level_message.callback(cog, interaction, "x" * 2001)

    assert "zu lang" in interaction.last["content"]
    assert db.get_levelup_config(guild.id)["message"] is None


@pytest.mark.asyncio
async def test_long_but_valid_level_up_text_is_saved_with_a_short_preview(db):
    guild = Guild()
    cog = _cog(db, guild)
    interaction = Interaction(Member(1, guild), cog.bot)

    await LevelingCog.level_message.callback(cog, interaction, "x" * 2000)

    assert len(db.get_levelup_config(guild.id)["message"]) == 2000
    assert len(interaction.last["content"]) <= 2000
