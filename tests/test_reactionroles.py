"""Reaction Roles: Rollen vergeben, Emojis wiedererkennen, Threads finden."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from cogs import reactionroles
from cogs.reactionroles import ReactionRolesCog, emoji_key
from db import Database
from discord_stubs import BOT_ID, GUILD_ID, Interaction, channel, http_error, make_guild, make_thread, member, role

ROLE, REQUIRED, MEMBER, MESSAGE = 5, 6, 42, 8000
EMOJI_ID = 123456789012345678


@pytest.fixture
def world(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "rr.db"))
    guild = make_guild([role(ROLE, 1), role(REQUIRED, 2)], [member(MEMBER, ROLE)], [channel(300), channel(301, 15)])
    message = SimpleNamespace(add_reaction=AsyncMock(), remove_reaction=AsyncMock())
    fetch = AsyncMock(return_value=message)
    monkeypatch.setattr(discord.abc.Messageable, "fetch_message", fetch)
    cog = ReactionRolesCog(SimpleNamespace(db=db, user=SimpleNamespace(id=BOT_ID), get_guild=lambda gid: guild))
    yield SimpleNamespace(cog=cog, db=db, guild=guild, message=message, http=guild._state.http)
    db.close()


def reaction(emoji="🎮", channel_id=300):
    return SimpleNamespace(
        guild_id=GUILD_ID, channel_id=channel_id, message_id=MESSAGE, user_id=MEMBER, member=None,
        emoji=discord.PartialEmoji.from_str(emoji),
    )


# --- Vom Bot entfernte Reaktionen ---------------------------------------------

@pytest.mark.asyncio
async def test_reaction_removed_by_the_bot_does_not_take_the_role_away(world):
    world.db.add_reaction_role(GUILD_ID, 300, MESSAGE, "🎮", ROLE, REQUIRED)
    await world.cog.on_raw_reaction_add(reaction())
    world.message.remove_reaction.assert_awaited_once()
    await world.cog.on_raw_reaction_remove(reaction())
    world.http.remove_role.assert_not_awaited()
    # Nimmt das Mitglied später selbst eine Reaktion weg, verliert es die Rolle wie gewohnt.
    await world.cog.on_raw_reaction_remove(reaction())
    world.http.remove_role.assert_awaited_once()


@pytest.mark.asyncio
async def test_remove_event_that_arrives_before_the_api_answer_is_recognised(world):
    world.db.add_reaction_role(GUILD_ID, 300, MESSAGE, "🎮", ROLE, REQUIRED)

    async def event_first(*args):
        await world.cog.on_raw_reaction_remove(reaction())

    world.message.remove_reaction.side_effect = event_first
    await world.cog.on_raw_reaction_add(reaction())
    world.http.remove_role.assert_not_awaited()
    await world.cog.on_raw_reaction_remove(reaction())
    world.http.remove_role.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_or_old_removal_does_not_hide_a_real_one(world, monkeypatch):
    world.db.add_reaction_role(GUILD_ID, 300, MESSAGE, "🎮", ROLE, REQUIRED)
    world.message.remove_reaction.side_effect = http_error(403, discord.Forbidden)
    await world.cog.on_raw_reaction_add(reaction())
    await world.cog.on_raw_reaction_remove(reaction())
    assert world.http.remove_role.await_count == 1
    world.message.remove_reaction.side_effect = None
    await world.cog.on_raw_reaction_add(reaction())
    now = reactionroles.time.monotonic()
    monkeypatch.setattr(reactionroles.time, "monotonic", lambda: now + 3600)
    await world.cog.on_raw_reaction_remove(reaction())
    assert world.http.remove_role.await_count == 2


# --- Umbenannte Server-Emojis -------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("current", [f"<:neu:{EMOJI_ID}>", f"<a:neu:{EMOJI_ID}>"])
async def test_renamed_emoji_keeps_its_binding(world, current):
    world.db.add_reaction_role(GUILD_ID, 300, MESSAGE, f"alt:{EMOJI_ID}", ROLE)
    await world.cog.on_raw_reaction_add(reaction(current))
    world.http.add_role.assert_awaited_once()
    await world.cog.on_raw_reaction_remove(reaction(current))
    world.http.remove_role.assert_awaited_once()
    await world.cog.on_raw_reaction_add(reaction("<:neu:999999999999999999>"))
    assert world.http.add_role.await_count == 1
    assert world.cog.unbind(GUILD_ID, MESSAGE, current)
    assert world.db.list_reaction_roles(GUILD_ID) == []
    assert not world.cog.unbind(GUILD_ID, MESSAGE, current)


@pytest.mark.asyncio
async def test_binding_a_renamed_emoji_again_replaces_the_old_row(world):
    world.db.add_reaction_role(GUILD_ID, 300, MESSAGE, f"alt:{EMOJI_ID}", ROLE)
    world.db.add_reaction_role(GUILD_ID, 300, MESSAGE, "🎮", ROLE)
    # Das WebPanel übergibt und speichert die Form "name:id".
    assert await world.cog.bind(world.guild, 300, MESSAGE, f"neu:{EMOJI_ID}", REQUIRED) == f"neu:{EMOJI_ID}"
    assert world.db.list_reaction_roles(GUILD_ID) == [
        (300, MESSAGE, f"neu:{EMOJI_ID}", REQUIRED, None), (300, MESSAGE, "🎮", ROLE, None)]


@pytest.mark.asyncio
async def test_existing_double_rows_prefer_the_current_name(world):
    world.db.add_reaction_role(GUILD_ID, 300, MESSAGE, f"neu:{EMOJI_ID}", REQUIRED)
    world.db.add_reaction_role(GUILD_ID, 300, MESSAGE, f"alt:{EMOJI_ID}", ROLE)
    await world.cog.on_raw_reaction_add(reaction(f"<:neu:{EMOJI_ID}>"))
    assert world.http.add_role.await_args.args[2] == REQUIRED
    assert world.cog.unbind(GUILD_ID, MESSAGE, f"neu:{EMOJI_ID}")
    assert world.db.list_reaction_roles(GUILD_ID) == []


def test_emoji_key_format_stays_readable_for_the_panel():
    assert emoji_key(f"<a:party:{EMOJI_ID}>") == f"party:{EMOJI_ID}" and emoji_key("🎮") == "🎮"


# --- Threads ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_threads_and_forum_posts_work(world):
    make_thread(world.guild, 400, 301, private=False)
    await world.cog.bind(world.guild, 400, MESSAGE, "🎮", ROLE, REQUIRED)
    assert world.db.list_reaction_roles(GUILD_ID) == [(400, MESSAGE, "🎮", ROLE, REQUIRED)]
    await world.cog.on_raw_reaction_add(reaction(channel_id=400))
    world.message.remove_reaction.assert_awaited_once()


def thread_payload(guild_id=GUILD_ID):
    return {
        "id": "401", "parent_id": "300", "owner_id": str(BOT_ID), "name": "alt", "type": 11, "member_count": 1,
        "message_count": 1, "rate_limit_per_user": 0, "guild_id": str(guild_id),
        "thread_metadata": {"archived": True, "auto_archive_duration": 1440, "locked": False,
                            "archive_timestamp": "2024-01-01T00:00:00+00:00"},
    }


@pytest.mark.asyncio
async def test_archived_thread_is_fetched(world):
    world.http.get_channel.return_value = thread_payload()
    await world.cog.bind(world.guild, 401, MESSAGE, "🎮", ROLE)
    assert world.db.list_reaction_roles(GUILD_ID)[0][0] == 401


@pytest.mark.asyncio
async def test_channels_without_messages_or_from_other_servers_are_rejected(world):
    with pytest.raises(ValueError):
        await world.cog.bind(world.guild, 301, MESSAGE, "🎮", ROLE)  # Forum selbst, kein Beitrag
    world.http.get_channel.return_value = thread_payload(guild_id=777)
    with pytest.raises(ValueError):
        await world.cog.bind(world.guild, 401, MESSAGE, "🎮", ROLE)
    world.http.get_channel.side_effect = http_error(404, discord.NotFound)
    with pytest.raises(discord.NotFound):
        await world.cog.bind(world.guild, 402, MESSAGE, "🎮", ROLE)
    assert world.db.list_reaction_roles(GUILD_ID) == []
    # Eine Reaktion in einem unbekannten Channel darf keinen Fehler auslösen.
    world.db.add_reaction_role(GUILD_ID, 402, MESSAGE, "🎮", ROLE, REQUIRED)
    await world.cog.on_raw_reaction_add(reaction(channel_id=402))


@pytest.mark.asyncio
@pytest.mark.parametrize("status,code,reason", [
    (400, 50083, "archiviert"), (400, 10014, "gültigen Emoji"), (400, 30010, "20 verschiedene"),
    (400, 50035, "Nachrichten-ID und Emoji"), (503, 0, "Störung"), (429, 0, "Störung"),
    # Der Code zählt, auch wenn der Status nach fehlenden Rechten oder falscher ID klingt.
    (403, 30010, "20 verschiedene"), (403, 50083, "archiviert"), (404, 10014, "gültigen Emoji"),
    (403, 50013, "keine Reaktion hinzufügen"), (404, 10008, "Nachricht nicht gefunden"),
])
async def test_answer_names_the_real_reason(world, status, code, reason):
    error = http_error(status, {403: discord.Forbidden, 404: discord.NotFound}.get(status, discord.HTTPException))
    error.code = code
    world.message.add_reaction.side_effect = error
    guild = make_guild([role(ROLE, 1), role(7, 9)], [member(1), member(BOT_ID, 7)], [channel(300)])
    interaction = Interaction(guild.get_member(1), guild, guild.get_channel(300))
    await ReactionRolesCog.rr_add.callback(world.cog, interaction, str(MESSAGE), "🎮", guild.get_role(ROLE))
    assert reason in interaction.text and ("gültigen Emoji" in interaction.text) is (code == 10014)
    assert world.db.list_reaction_roles(GUILD_ID) == []


def test_channel_option_offers_threads():
    option = next(p for p in ReactionRolesCog.rr_add.parameters if p.name == "channel")
    assert {discord.ChannelType.text, discord.ChannelType.voice, discord.ChannelType.public_thread} <= set(option.channel_types)
    assert discord.ChannelType.category not in option.channel_types and not option.required


# --- Liste --------------------------------------------------------------------

@pytest.mark.asyncio
async def test_list_marks_bindings_that_give_no_role_any_more(world):
    guild = make_guild([role(ROLE, 1), role(7, 2, discord.Permissions(mute_members=True))], [member(MEMBER)], [channel(300)])
    world.db.add_reaction_role(GUILD_ID, 300, MESSAGE, "🎮", ROLE)
    world.db.add_reaction_role(GUILD_ID, 300, MESSAGE, "🔊", 7)
    interaction = Interaction(guild.get_member(MEMBER), guild)
    await ReactionRolesCog.rr_list.callback(world.cog, interaction)
    marked = {line.split()[1]: "nicht vergeben" in line for line in interaction.text.split("\n")}
    assert marked == {"🎮": False, "🔊": True}


@pytest.mark.asyncio
async def test_long_binding_list_is_split(world):
    for number in range(25):
        world.db.add_reaction_role(
            GUILD_ID, 300, 1234567890123456000 + number, f"ein_langer_emoji_name:{EMOJI_ID}",
            1234567890123456789, 1234567890123456780)
    interaction = Interaction(world.guild.get_member(MEMBER), world.guild)
    await ReactionRolesCog.rr_list.callback(world.cog, interaction)
    texts = [text for _kind, text, _kwargs in interaction.sent]
    assert len(texts) > 1 and all(len(text) <= 2000 for text in texts)
    assert "\n".join(texts).count("Nachricht `") == 25
    assert all(kwargs["ephemeral"] for _kind, _text, kwargs in interaction.sent)
