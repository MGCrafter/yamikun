"""Der Bot darf niemandem mehr ermöglichen, als die Person selbst in Discord dürfte."""
from __future__ import annotations

import ipaddress
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import discord
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from discord import app_commands

import cogs.public_fetch as public_fetch
import cogs.webpanel as webpanel
from cogs.announcer import AnnouncerCog
from cogs.autoroles import AutoRolesCog
from cogs.gamecards import GameCardsCog, reward_limits
from cogs.leveling import LevelingCog
from cogs.moderation import ModerationCog
from cogs.oaken import ConfigStore, OakenCog
from cogs.permissions import is_privileged_role, role_grant_error
from cogs.public_fetch import fetch_public, public_session
from cogs.reactionroles import ReactionRolesCog
from cogs.tickets import TicketCog
from cogs.voicemaster import OWNER_ACCESS, VoiceMasterCog
from db import Database
from discord_stubs import BOT_ID, GUILD_ID, Interaction, channel, make_guild, make_thread, member, role
from test_access_control import Bot, Guild, Member, Role, panel, post  # noqa: F401
from test_webpanel_announce import OLD, announce

HELPER, TEAM, ADMIN = 10, 20, 30
MODERATION_RIGHTS = [
    "administrator", "manage_guild", "manage_roles", "manage_channels", "manage_messages", "manage_threads",
    "manage_webhooks", "manage_expressions", "manage_events", "manage_nicknames", "kick_members", "ban_members",
    "moderate_members", "mute_members", "deafen_members", "move_members", "view_audit_log", "mention_everyone",
]


@pytest.fixture
def db(tmp_path):
    (tmp_path / "data").mkdir()
    database = Database(str(tmp_path / "data" / "bot.db"))
    yield database
    database.close()


# --- Voice --------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["setup", "disable"])
async def test_owning_a_temp_channel_does_not_unlock_the_server_wide_voice_commands(command):
    guild = make_guild([role(HELPER, 5, discord.Permissions(manage_channels=True))], [member(1), member(2, HELPER), member(3)],
                       [channel(50, 2, overwrites=[(3, 1, {"manage_channels": True}, {})])], owner_id=1)
    checks = next(c for c in VoiceMasterCog.voice.commands if c.name == command).checks
    interaction = lambda uid: Interaction(
        guild.get_member(uid), guild, guild.get_channel(50),
        permissions=guild.get_channel(50).permissions_for(guild.get_member(uid)))
    assert interaction(3).permissions.manage_channels
    with pytest.raises(app_commands.MissingPermissions):
        [check(interaction(3)) for check in checks]
    assert all(check(interaction(uid)) for uid in (1, 2) for check in checks)


def test_temp_channel_owners_get_no_permission_that_opens_other_commands_or_lifts_a_mute():
    assert not {"manage_channels", "manage_roles", "speak", "stream"} & set(OWNER_ACCESS)


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [
    {"enabled": True, "lobby_name": "Lobby"}, {"enabled": False, "delete_lobby": True}])
async def test_panel_voice_settings_need_manage_channels(panel, data):
    voice = panel.bot.cogs["VoiceMasterCog"] = SimpleNamespace(
        ensure_voice_setup=AsyncMock(return_value=(None, SimpleNamespace(id=5))))
    lobby = Mock(spec=discord.VoiceChannel, id=9)
    lobby.delete = AsyncMock()
    panel.guild.channels[9] = lobby
    panel.cog.db.set_voice_config(111, enabled=True, lobby_id=9, category_id=None)
    status, body = await post(panel, "voice", data)
    assert (status, body["error"]) == (403, "needs_manage_channels")
    lobby.delete.assert_not_awaited()
    voice.ensure_voice_setup.assert_not_awaited()
    panel.member.guild_permissions = discord.Permissions(manage_guild=True, manage_channels=True)
    assert (await post(panel, "voice", data))[0] == 200


# Kategorien und Voice-Channels: "Leitung" sieht nur, wer nicht die Rolle HELPER hat.
VOICE, PRIVATE_VOICE, OTHER, LOBBY, PRIVATE_LOBBY, MOVED_LOBBY = 700, 710, 720, 701, 711, 712


@pytest.fixture(params=["panel", "command"])
def voice(request, panel):
    """Speichert Voice-Einstellungen im Panel oder per Command und meldet, ob das abgelehnt wurde."""
    hidden = [(HELPER, 0, {}, {"view_channel": True})]
    guild = make_guild(
        [role(HELPER, 5, discord.Permissions(manage_guild=True, manage_channels=True))],
        [member(1), member(42, HELPER), member(BOT_ID, HELPER)],
        [channel(VOICE, 4), channel(PRIVATE_VOICE, 4, overwrites=hidden), channel(OTHER, 4),
         channel(LOBBY, 2, parent=VOICE), channel(PRIVATE_LOBBY, 2, parent=VOICE, overwrites=hidden),
         channel(MOVED_LOBBY, 2, parent=PRIVATE_VOICE)])
    http = guild._state.http
    http.edit_channel.return_value = None
    http.create_channel.side_effect = lambda *_args, **_kwargs: channel(800, 2, parent=VOICE)
    db, cog = panel.cog.db, object.__new__(VoiceMasterCog)
    cog.db = db
    panel.bot.guilds.append(guild)
    panel.bot.cogs["VoiceMasterCog"] = cog

    async def in_panel(uid, data):
        token = panel.cog._new_session(uid, "Admin", {})
        response = await panel.client.post(
            f"/api/g/{GUILD_ID}/voice", json=data, cookies={webpanel.SESSION_COOKIE: token},
            headers={"X-CSRF-Token": panel.cog._sessions[token]["csrf"]})
        body = await response.json()
        return "voice_forbidden" in (body.get("error"), body.get("lobby_error"))

    async def as_command(uid, data):
        interaction = Interaction(guild.get_member(uid), guild)
        if data["enabled"]:
            await VoiceMasterCog.voice_setup.callback(
                cog, interaction, guild.get_channel(data.get("lobby_id")), guild.get_channel(data.get("category_id")),
                data.get("lobby_name"))
        else:
            await VoiceMasterCog.voice_disable.callback(cog, interaction, data.get("delete_lobby", False))
        return "darfst du selbst nicht" in interaction.text

    async def save(uid=42, *, enabled=True, **data):
        return await (in_panel if request.param == "panel" else as_command)(uid, {"enabled": enabled, **data})

    return SimpleNamespace(
        kind=request.param, save=save, db=db, http=http, guild=guild,
        changes=lambda: http.edit_channel.await_count + http.create_channel.await_count + http.delete_channel.await_count,
        config=lambda: db.get_voice_config(GUILD_ID),
        store=lambda lobby, category, enabled=True: db.set_voice_config(
            GUILD_ID, enabled=enabled, lobby_id=lobby, category_id=category))


@pytest.mark.asyncio
@pytest.mark.parametrize("stored,change", [
    ((None, None), {"lobby_id": PRIVATE_LOBBY}), ((LOBBY, VOICE), {"lobby_id": PRIVATE_LOBBY, "category_id": VOICE}),
    ((None, None), {"category_id": PRIVATE_VOICE}), ((LOBBY, VOICE), {"lobby_id": LOBBY, "category_id": PRIVATE_VOICE}),
    # Auch die eingerichtete Lobby darf nur verschieben oder umbenennen, wer es selbst könnte.
    ((PRIVATE_LOBBY, VOICE), {"category_id": OTHER}), ((PRIVATE_LOBBY, VOICE), {"lobby_name": "Mein Name"}),
    # Eine andere Lobby in die eingerichtete Kategorie zu holen, ändert etwas in dieser Kategorie.
    ((PRIVATE_LOBBY, PRIVATE_VOICE), {"lobby_id": LOBBY, "category_id": PRIVATE_VOICE}),
    # Jemand hat die Lobby in Discord verschoben: Ihre neue Kategorie zu übernehmen, ist eine Wahl.
    ((MOVED_LOBBY, VOICE), {"lobby_id": MOVED_LOBBY}),
])
async def test_voice_only_takes_channels_the_member_may_manage(voice, stored, change):
    voice.store(*stored)
    assert await voice.save(**change)
    assert voice.changes() == 0 and voice.config() == {"enabled": True, "lobby_id": stored[0], "category_id": stored[1]}
    assert not await voice.save(1, **change)
    assert voice.changes() == 1 and voice.config()["enabled"]


@pytest.mark.asyncio
async def test_unchanged_voice_settings_can_be_saved_by_everyone_with_the_permission(voice):
    voice.store(PRIVATE_LOBBY, PRIVATE_VOICE, enabled=False)
    unchanged = {"lobby_id": PRIVATE_LOBBY, "category_id": PRIVATE_VOICE}
    assert not await voice.save(**unchanged)
    assert voice.config() == {"enabled": True, **unchanged}
    if voice.kind == "command":
        assert not await voice.save()
        assert voice.config() == {"enabled": True, **unchanged}
    voice.guild._channels.pop(PRIVATE_LOBBY)  # von Hand gelöscht, der Bot ersetzt sie nur
    assert not await voice.save(category_id=PRIVATE_VOICE, create_lobby=True)
    assert voice.config() == {"enabled": True, "lobby_id": 800, "category_id": PRIVATE_VOICE}
    assert not await voice.save(lobby_id=LOBBY, category_id=VOICE)
    assert voice.config() == {"enabled": True, "lobby_id": LOBBY, "category_id": VOICE}
    voice.store(PRIVATE_LOBBY, 799)  # gelöschte Kategorie
    voice.guild._add_channel(discord.VoiceChannel(state=voice.guild._state, guild=voice.guild, data=channel(
        PRIVATE_LOBBY, 2, parent=PRIVATE_VOICE, overwrites=[(HELPER, 0, {}, {"view_channel": True})])))
    assert not await voice.save(lobby_id=PRIVATE_LOBBY)
    assert voice.config() == {"enabled": True, **unchanged}


@pytest.mark.asyncio
async def test_a_lobby_someone_moved_can_still_be_saved(voice):
    voice.store(MOVED_LOBBY, VOICE)
    assert not await voice.save(lobby_id=MOVED_LOBBY, category_id=VOICE)  # der Bot holt sie zurück
    assert voice.config() == {"enabled": True, "lobby_id": MOVED_LOBBY, "category_id": VOICE}
    voice.store(LOBBY, PRIVATE_VOICE)
    assert not await voice.save(lobby_id=MOVED_LOBBY, category_id=PRIVATE_VOICE)  # liegt schon dort
    assert voice.config() == {"enabled": True, "lobby_id": MOVED_LOBBY, "category_id": PRIVATE_VOICE}


@pytest.mark.asyncio
async def test_only_who_may_delete_the_lobby_can_have_it_deleted(voice):
    voice.store(PRIVATE_LOBBY, VOICE)
    assert await voice.save(enabled=False, delete_lobby=True)
    voice.http.delete_channel.assert_not_awaited()
    assert voice.config() == {"enabled": False, "lobby_id": PRIVATE_LOBBY, "category_id": VOICE}  # aus ist es trotzdem
    voice.store(PRIVATE_LOBBY, VOICE)
    assert not await voice.save(enabled=False) and not voice.config()["enabled"]
    for uid, lobby in ((1, PRIVATE_LOBBY), (42, LOBBY)):
        voice.store(lobby, VOICE)
        assert not await voice.save(uid, enabled=False, delete_lobby=True)
        assert voice.http.delete_channel.await_args.args[0] == lobby and voice.config()["lobby_id"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("voice", ["panel"], indirect=True)
async def test_a_new_lobby_needs_access_to_its_category(voice):
    voice.store(LOBBY, PRIVATE_VOICE)
    new = {"create_lobby": True, "lobby_name": "Neu"}
    assert await voice.save(**new) and voice.changes() == 0
    assert not await voice.save(1, **new) and voice.config()["lobby_id"] == 800
    assert not await voice.save(**new, category_id=VOICE)


# --- Commands für den ganzen Server ---------------------------------------------

@pytest.mark.parametrize("group,permission", [
    (ModerationCog.automod, "manage_messages"), (ModerationCog.warn, "moderate_members"),
    (AnnouncerCog.announce, "manage_channels"), (ReactionRolesCog.group, "manage_roles"),
])
def test_a_permission_in_one_channel_does_not_unlock_server_wide_commands(group, permission):
    guild = make_guild([role(HELPER, 5, discord.Permissions(**{permission: True}))], [member(1), member(2, HELPER), member(3)],
                       [channel(50, overwrites=[(3, 1, {permission: True}, {})])], owner_id=1)
    interaction = lambda uid: Interaction(
        guild.get_member(uid), guild, guild.get_channel(50),
        permissions=guild.get_channel(50).permissions_for(guild.get_member(uid)) | discord.Permissions(**{permission: uid == 3}))
    for command in group.walk_commands():
        with pytest.raises(app_commands.MissingPermissions):
            [check(interaction(3)) for check in command.checks]
        assert all(check(interaction(uid)) for uid in (1, 2) for check in command.checks), command.name


# --- Commands, die festlegen, wo und was der Bot schreibt ---------------------------

OWNER, MANAGER, CHANNEL_ONLY, OPEN, READ_ONLY_CHANNEL = 1, 2, 3, 50, 60
POSTING_COMMANDS = {
    "level setchannel": (LevelingCog.level_setchannel, lambda target: {"channel": target}),
    "level message": (LevelingCog.level_message, lambda target: {"text": "Mein Text"}),
    "level ping": (LevelingCog.level_ping, lambda target: {"aktiv": True}),
    "gamereward setchannel": (GameCardsCog.setchannel, lambda target: {"channel": target}),
    "ticket panel": (TicketCog.ticket_panel, lambda target: {"channel": target}),
    "ticket panel hier": (TicketCog.ticket_panel, lambda target: {}),
    "ticket setlog": (TicketCog.ticket_setlog, lambda target: {"channel": target}),
    "ticket category add": (TicketCog.category_add, lambda target: {"label": "Mein Thema"}),
    "oaken on": (OakenCog.oaken_on, lambda target: {}),
    "oaken newgame": (OakenCog.oaken_newgame, lambda target: {}),
}


@pytest.fixture
def commands(db, tmp_path, monkeypatch):
    """Server mit einem offenen Channel und einem, in dem nur Admins schreiben dürfen."""
    managing = discord.Permissions(manage_channels=True, manage_guild=True)
    guild = make_guild(
        [role(HELPER, 5, managing), role(TEAM, 3), role(ADMIN, 9, discord.Permissions(administrator=True))],
        [member(OWNER), member(MANAGER, HELPER), member(CHANNEL_ONLY), member(4, ADMIN), member(BOT_ID, ADMIN)],
        [channel(OPEN, overwrites=[(CHANNEL_ONLY, 1, {"manage_channels": True}, {})]),
         channel(READ_ONLY_CHANNEL, overwrites=[(GUILD_ID, 0, {}, {"send_messages": True})])], owner_id=OWNER)
    guild._state.http.get_message.side_effect = discord.NotFound(SimpleNamespace(status=404, reason=""), "weg")
    sent = AsyncMock(return_value=SimpleNamespace(id=900))
    monkeypatch.setattr(discord.TextChannel, "send", sent)
    oaken = ConfigStore(str(tmp_path / "config.json"))

    def cog_for(command):
        cog = object.__new__({"level": LevelingCog, "gamereward": GameCardsCog, "oaken": OakenCog}.get(
            command.root_parent.name, TicketCog))
        cog.bot, cog.db = SimpleNamespace(db=db), db
        if isinstance(cog, OakenCog):
            cog.config = oaken
        return cog

    async def run(uid, command, where=OPEN, **options):
        place = guild.get_channel_or_thread(where)
        interaction = Interaction(guild.get_member(uid), guild, place)
        try:
            [check(interaction) for check in command.checks]
        except app_commands.MissingPermissions:
            return "⛔"
        await command.callback(cog_for(command), interaction, **options)
        return interaction.text

    def state():
        return [*db.conn.iterdump(), str(oaken.data), sent.await_count]

    return SimpleNamespace(guild=guild, run=run, state=state, sent=sent, db=db)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", POSTING_COMMANDS)
async def test_commands_only_make_the_bot_write_where_the_member_may_write(commands, name):
    command, options = POSTING_COMMANDS[name]
    if name != "level setchannel":
        commands.db.set_levelup_config(GUILD_ID, READ_ONLY_CHANNEL, None, False)
    commands.db.set_ticket_panel(GUILD_ID, READ_ONLY_CHANNEL, 777)
    before = commands.state()
    options = options(commands.guild.get_channel(READ_ONLY_CHANNEL))
    assert (await commands.run(MANAGER, command, READ_ONLY_CHANNEL, **options)).startswith("⛔")
    assert commands.state() == before
    for uid in (OWNER, 4):  # Besitzer und Admins merken keinen Unterschied
        assert not (await commands.run(uid, command, READ_ONLY_CHANNEL, **options)).startswith("⛔")
    assert commands.state() != before


@pytest.mark.asyncio
@pytest.mark.parametrize("name", POSTING_COMMANDS)
async def test_commands_need_the_permission_on_the_whole_server(commands, name):
    command, options = POSTING_COMMANDS[name]
    options = options(commands.guild.get_channel(OPEN))
    commands.db.set_levelup_ping(GUILD_ID, False)
    before = commands.state()
    assert (await commands.run(CHANNEL_ONLY, command, **options)).startswith("⛔")
    assert commands.state() == before
    assert not (await commands.run(MANAGER, command, **options)).startswith("⛔")
    assert commands.state() != before


@pytest.mark.asyncio
@pytest.mark.parametrize("command,options", [
    (LevelingCog.level_message, {"text": ""}), (LevelingCog.level_ping, {"aktiv": False}),
    (GameCardsCog.setchannel, {}), (TicketCog.ticket_setlog, {}), (TicketCog.category_remove, {"category_id": 1}),
    (TicketCog.ticket_disable, {}), (OakenCog.oaken_off, {}), (OakenCog.oaken_endgame, {}),
])
async def test_switching_off_works_without_write_access(commands, command, options):
    db = commands.db
    db.set_levelup_config(GUILD_ID, READ_ONLY_CHANNEL, "Text", True)
    db.set_card_channel(GUILD_ID, READ_ONLY_CHANNEL)
    db.set_ticket_config(GUILD_ID, enabled=True, log_channel_id=READ_ONLY_CHANNEL)
    db.set_ticket_panel(GUILD_ID, READ_ONLY_CHANNEL, 777)
    db.add_ticket_category(GUILD_ID, "Alt", None, None)
    await commands.run(OWNER, OakenCog.oaken_newgame, READ_ONLY_CHANNEL)
    before = commands.state()
    assert not (await commands.run(MANAGER, command, READ_ONLY_CHANNEL, **options)).startswith("⛔")
    assert commands.state() != before


@pytest.mark.asyncio
async def test_threads_have_their_own_write_permission(commands):
    thread = make_thread(commands.guild, 70, OPEN, private=False)
    assert (await commands.run(MANAGER, OakenCog.oaken_newgame, thread.id)).startswith("⛔")
    commands.guild.default_role._permissions |= discord.Permissions(send_messages_in_threads=True).value
    assert not (await commands.run(MANAGER, OakenCog.oaken_newgame, thread.id)).startswith("⛔")


@pytest.mark.asyncio
async def test_the_support_role_must_be_one_the_member_may_ping(commands):
    team = commands.guild.get_role(TEAM)
    stored = lambda: commands.db.get_ticket_config(GUILD_ID)["support_role_id"]
    assert (await commands.run(MANAGER, TicketCog.ticket_setrole, role=team)).startswith("⛔") and stored() is None
    team.mentionable = True
    assert not (await commands.run(MANAGER, TicketCog.ticket_setrole, role=team)).startswith("⛔") and stored() == TEAM
    team.mentionable = False
    commands.db.set_ticket_config(GUILD_ID, support_role_id=None)
    for uid in (OWNER, 4):
        await commands.run(uid, TicketCog.ticket_setrole, role=team)
        assert stored() == TEAM
        commands.db.set_ticket_config(GUILD_ID, support_role_id=None)


# --- Honeypot -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_only_members_who_may_ban_can_arm_a_banning_honeypot(db):
    guild = make_guild([role(HELPER, 5, discord.Permissions(manage_messages=True)),
                        role(TEAM, 6, discord.Permissions(ban_members=True))], [member(2, HELPER), member(3, TEAM)], [channel(7)])
    cog = object.__new__(ModerationCog)
    cog.db = db
    run = lambda uid, name, *args: getattr(ModerationCog, name).callback(cog, Interaction(guild.get_member(uid), guild), *args)
    config = lambda: db.get_automod_config(GUILD_ID)

    await run(2, "automod_honeypot_add", guild.get_channel(7))  # AutoMod ist aus, das bereitet nur vor
    await run(2, "automod_enabled", True)
    assert not config()["enabled"]
    await run(2, "automod_honeypot_remove", guild.get_channel(7))
    await run(2, "automod_enabled", True)
    assert config()["enabled"]
    await run(2, "automod_honeypot_add", guild.get_channel(7))
    assert config()["honeypot_channel_ids"] == []
    await run(2, "automod_honeypot_config", False)
    await run(2, "automod_honeypot_add", guild.get_channel(7))
    assert config()["honeypot_channel_ids"] == [7]
    await run(2, "automod_honeypot_config", True)
    assert not config()["honeypot_ban"]
    await run(3, "automod_honeypot_config", True)
    assert config()["honeypot_ban"]


@pytest.mark.asyncio
async def test_panel_honeypot_needs_the_ban_permission(panel):
    armed = {"enabled": True, "honeypot_channel_ids": ["7"], "honeypot_ban": True}
    status, body = await post(panel, "automod", armed)
    assert (status, body["error"]) == (403, "needs_ban_members")
    assert panel.cog.db.get_automod_config(111)["honeypot_channel_ids"] == []
    assert (await post(panel, "automod", {**armed, "honeypot_ban": False}))[0] == 200
    panel.member.guild_permissions = discord.Permissions(manage_guild=True, ban_members=True)
    assert (await post(panel, "automod", armed))[0] == 200
    panel.member.guild_permissions = discord.Permissions(manage_guild=True)
    assert (await post(panel, "automod", {**armed, "delete_mass_mentions": False}))[0] == 200


@pytest.mark.asyncio
async def test_join_messages_in_a_honeypot_channel_ban_nobody(db):
    guild = make_guild([], [member(5)], [channel(7)])
    cog = object.__new__(ModerationCog)
    cog.db, cog._handle_honeypot_message = db, AsyncMock()
    db.set_automod_enabled(GUILD_ID, True)
    db.add_automod_honeypot_channel(GUILD_ID, 7)
    message = lambda kind: discord.Message(state=guild._state, channel=guild.get_channel(7), data={
        "id": "1", "type": kind.value, "content": "", "author": {**member(5)["user"]}, "member": member(5), "embeds": [],
        "attachments": [], "edited_timestamp": None, "pinned": False, "mention_everyone": False, "tts": False,
        "mentions": [], "mention_roles": [], "timestamp": "2026-01-01T00:00:00+00:00", "channel_id": "7", "flags": 0})
    await cog.on_message(message(discord.MessageType.new_member))
    cog._handle_honeypot_message.assert_not_awaited()
    await cog.on_message(message(discord.MessageType.default))
    cog._handle_honeypot_message.assert_awaited_once()


# --- Rollen mit Verwaltungsrechten ----------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("right", [None, *MODERATION_RIGHTS])
async def test_stored_bindings_never_hand_out_roles_with_moderation_rights(db, right):
    joined, target = Member(42, Role(1, 1)), Role(TEAM, 5, **({right: True} if right else {"embed_links": True}))
    joined.guild = Guild(111, [joined], [target])
    db.set_autoroles(111, True, [TEAM])
    db.add_reaction_role(111, 7, 8, "🎮", TEAM, None)
    auto, reaction = object.__new__(AutoRolesCog), ReactionRolesCog(Bot(db, joined.guild))
    auto.db = db
    reaction.bot.user = SimpleNamespace(id=BOT_ID)
    await auto.on_member_join(joined)
    assert joined.add_roles.await_count == (right is None)
    joined.add_roles.reset_mock()
    await reaction.on_raw_reaction_add(SimpleNamespace(
        guild_id=111, message_id=8, channel_id=7, user_id=42, emoji=discord.PartialEmoji(name="🎮"), member=joined))
    assert joined.add_roles.await_count == (right is None)


@pytest.mark.parametrize("right", MODERATION_RIGHTS)
def test_roles_with_moderation_rights_cannot_be_bound(right):
    guild = make_guild([role(TEAM, 1, discord.Permissions(**{right: True})), role(ADMIN, 2)],
                       [member(1), member(BOT_ID, ADMIN)])
    assert role_grant_error(guild, guild.get_member(1), guild.get_role(TEAM)) == "role_privileged"


def test_rights_that_everyone_on_the_server_has_do_not_block_a_role():
    """Discord erlaubt @everyone anfangs das Erwähnen aller und kopiert das in neue Rollen."""
    everyone = discord.Permissions(view_channel=True, mention_everyone=True)
    guild = make_guild([role(HELPER, 1, everyone), role(TEAM, 2, everyone | discord.Permissions(mute_members=True))],
                       everyone=everyone)
    assert not is_privileged_role(guild.get_role(HELPER))
    assert is_privileged_role(guild.get_role(TEAM))


@pytest.mark.asyncio
async def test_switching_auto_roles_on_checks_every_role(panel):
    panel.guild.roles.append(Role(15, 15))
    panel.cog.db.set_autoroles(111, False, [15])
    status, body = await post(panel, "autoroles", {"enabled": True, "role_ids": ["15"]})
    assert (status, body["error"]) == (403, "role_forbidden")
    panel.cog.db.set_autoroles(111, True, [15])
    assert (await post(panel, "autoroles", {"enabled": True, "role_ids": ["15", "5"]}))[0] == 200


# --- Nachrichten aus dem Panel ----------------------------------------------------

@pytest.fixture
def target(panel):
    sent = SimpleNamespace(id=900, edit=AsyncMock(), delete=AsyncMock())
    target = Mock(spec=discord.TextChannel, id=8)
    target.send, target.fetch_message = AsyncMock(return_value=sent), AsyncMock(return_value=sent)
    target.permissions_for.return_value = discord.Permissions(view_channel=True, send_messages=True)
    panel.guild.channels[8] = target
    return target


@pytest.mark.asyncio
@pytest.mark.parametrize("permissions", [{}, {"view_channel": True}, {"send_messages": True}])
async def test_panel_only_writes_where_the_member_may_write(panel, target, permissions):
    message_id = (await announce(panel, content="Hallo"))[1]["id"]
    target.permissions_for.return_value = discord.Permissions(**permissions)
    assert (await announce(panel, content="Hallo"))[1]["error"] == "channel_forbidden"
    assert (await announce(panel, "edit", id=message_id, content="Neu"))[1]["error"] == "channel_forbidden"
    assert target.send.await_count == 1


@pytest.mark.asyncio
async def test_panel_only_pings_roles_the_member_may_mention(panel, target):
    plain, open_role = Role(61, 5), Role(62, 5)
    plain.mentionable, open_role.mentionable = False, True
    panel.guild.roles += [plain, open_role]
    assert (await announce(panel, content="Hi", ping_roles="61"))[1]["error"] == "ping_forbidden"
    assert (await announce(panel, content="Hi <@&61> <@&62>", ping_roles="62"))[0] == 200
    assert [r.id for r in target.send.await_args.kwargs["allowed_mentions"].roles] == [62]
    target.permissions_for.return_value = discord.Permissions(view_channel=True, send_messages=True, mention_everyone=True)
    status, body = await announce(panel, content="Hi", ping_roles="61")
    assert status == 200
    target.permissions_for.return_value = discord.Permissions(view_channel=True, send_messages=True)
    assert (await announce(panel, "edit", id=body["id"], content="Neu", ping_roles="61"))[0] == 200


# --- Einstellungen, nach denen der Bot von selbst schreibt oder pingt ----------------

READ_ONLY = discord.Permissions(view_channel=True)
SETTINGS = {
    "welcome": {"enabled": True, "channel_id": "8", "message": "Hallo"},
    "boost": {"enabled": True, "channel_id": "8", "message": "Danke", "mention": True},
    "twitch": {"enabled": True, "login": "streamer", "channel_id": "8", "message": "Live", "mention_role_id": ""},
    "levelup": {"channel_id": "8", "message": "Level {level}", "ping": True},
    "tickets/config": {"log_channel_id": "8", "support_role_id": "", "title": "Hilfe", "text": "Text"},
    "channel": {"channel_id": "8"},
    "audit/channel": {"channel_id": "8"},
}


def settings(panel):
    row = panel.cog.db.conn.execute("SELECT * FROM guild_settings WHERE guild_id = 111").fetchone()
    return dict(row) if row else {}


@pytest.fixture
def configurable(panel, target):
    target.name = "ziel"
    panel.guild.text_channels.append(target)
    panel.guild.emojis = []
    return target


@pytest.mark.asyncio
@pytest.mark.parametrize("path", SETTINGS)
async def test_settings_only_point_the_bot_to_channels_the_member_may_write_in(panel, configurable, path):
    data = SETTINGS[path]
    configurable.permissions_for.return_value = READ_ONLY
    before = settings(panel)
    assert (await post(panel, path, data))[1].get("error") == "channel_forbidden"
    assert settings(panel) == before
    configurable.permissions_for.return_value = discord.Permissions(view_channel=True, send_messages=True)
    assert (await post(panel, path, data))[0] == 200
    # Wer dort nicht schreiben darf, kann trotzdem alles speichern, was andere eingerichtet haben.
    configurable.permissions_for.return_value = READ_ONLY
    saved = settings(panel)
    assert (await post(panel, path, data))[0] == 200 and settings(panel) == saved


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["welcome", "boost", "twitch"])
async def test_switching_off_needs_no_permission_but_switching_on_and_new_text_do(panel, configurable, path):
    data = SETTINGS[path]
    assert (await post(panel, path, data))[0] == 200
    configurable.permissions_for.return_value = READ_ONLY
    assert (await post(panel, path, {**data, "message": "Mein Text"}))[1]["error"] == "channel_forbidden"
    assert (await post(panel, path, {**data, "enabled": False, "message": "Mein Text"}))[0] == 200
    assert (await post(panel, path, {**data, "message": "Mein Text"}))[1]["error"] == "channel_forbidden"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["welcome", "boost", "twitch", "levelup"])
async def test_saving_an_untouched_default_text_is_no_change(panel, configurable, path):
    assert (await post(panel, path, {**SETTINGS[path], "message": ""}))[0] == 200
    configurable.permissions_for.return_value = READ_ONLY
    page = await (await panel.client.get(f"/api/g/111/{path}")).json()
    assert (await post(panel, path, {**SETTINGS[path], "message": page["message"]}))[0] == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["welcome", "boost"])
async def test_images_of_automatic_messages_follow_the_same_rule(panel, configurable, path):
    assert (await post(panel, path, SETTINGS[path]))[0] == 200
    url = {"url": "https://bilder.test/a.png"}
    assert (await post(panel, f"{path}/image", url))[0] == 200
    configurable.permissions_for.return_value = READ_ONLY
    assert (await post(panel, f"{path}/image", {"url": "https://bilder.test/b.png"}))[1]["error"] == "channel_forbidden"
    upload = aiohttp.FormData()
    upload.add_field("image", OLD, filename="a.png")
    response = await panel.client.post(f"/api/g/111/{path}/upload", data=upload, headers=panel.client.csrf)
    assert (await response.json())["error"] == "channel_forbidden"
    assert (await post(panel, f"{path}/image", url))[0] == 200
    assert (await post(panel, f"{path}/image", {"url": ""}))[0] == 200


@pytest.mark.asyncio
async def test_a_deleted_or_foreign_channel_blocks_only_new_settings(panel, configurable):
    panel.bot.guilds.append(Guild(222, channels=[SimpleNamespace(id=777, name="fremd")]))
    for path in ("welcome", "boost", "levelup", "channel"):
        assert (await post(panel, path, {**SETTINGS[path], "channel_id": "777"}))[1]["error"] == "channel_unknown"
        assert (await post(panel, path, SETTINGS[path]))[0] == 200
    del panel.guild.channels[8]
    for path in ("welcome", "boost", "levelup"):
        assert (await post(panel, path, {**SETTINGS[path], "message": "Neu"}))[0] == 200


@pytest.mark.asyncio
async def test_twitch_live_only_pings_roles_the_member_may_mention(panel, configurable):
    role = Role(61, 5)
    panel.guild.roles.append(role)
    data = {**SETTINGS["twitch"], "mention_role_id": "61"}
    assert (await post(panel, "twitch", data))[1]["error"] == "ping_forbidden"
    configurable.permissions_for.return_value = discord.Permissions(view_channel=True, send_messages=True, mention_everyone=True)
    assert (await post(panel, "twitch", data))[0] == 200
    configurable.permissions_for.return_value = discord.Permissions(view_channel=True, send_messages=True)
    assert (await post(panel, "twitch", data))[0] == 200
    # Ein anderer Streamer löst den Ping zu einer Zeit aus, die der Admin selbst bestimmt.
    assert (await post(panel, "twitch", {**data, "login": "ich"}))[1]["error"] == "ping_forbidden"
    assert (await post(panel, "twitch", {**data, "login": "ich", "mention_role_id": ""}))[0] == 200
    role.mentionable = True
    assert (await post(panel, "twitch", data))[0] == 200


@pytest.mark.asyncio
async def test_ticket_settings_check_exactly_what_changes(panel, configurable):
    db, support = panel.cog.db, Role(61, 5)
    panel.guild.roles.append(support)
    panel.bot.cogs["TicketCog"] = cog = SimpleNamespace(refresh_panel=AsyncMock(), post_panel=AsyncMock())
    config = {**SETTINGS["tickets/config"], "log_channel_id": "", "support_role_id": "61"}
    assert (await post(panel, "tickets/config", config))[1]["error"] == "ping_forbidden"  # wird bei jedem Ticket gepingt
    support.mentionable = True
    assert (await post(panel, "tickets/config", config))[0] == 200
    support.mentionable = False
    assert (await post(panel, "tickets/config", {**config, "text": "Anders"}))[0] == 200

    configurable.permissions_for.return_value = READ_ONLY
    assert (await post(panel, "tickets/panel", {"channel_id": "8"}))[1]["error"] == "channel_forbidden"
    cog.post_panel.assert_not_awaited()
    db.set_ticket_panel(111, 8, 900)
    cog.refresh_panel.reset_mock()
    assert (await post(panel, "tickets/config", {**config, "text": "Mein Text"}))[1]["error"] == "channel_forbidden"
    assert (await post(panel, "tickets/category/add", {"label": "Mein Thema"}))[1]["error"] == "channel_forbidden"
    cog.refresh_panel.assert_not_awaited()
    assert (await post(panel, "tickets/config", {**config, "text": "Anders", "support_role_id": ""}))[0] == 200
    assert (await post(panel, "tickets/disable", {}))[0] == 200
    assert db.get_ticket_config(111)["panel_message_id"] is None


@pytest.mark.asyncio
async def test_reaction_roles_need_a_channel_the_member_can_see(panel, configurable):
    panel.bot.cogs["ReactionRolesCog"] = cog = SimpleNamespace(bind=AsyncMock())
    data = {"channel_id": "8", "message_id": "9", "emoji": "🎮", "role_id": "5"}
    configurable.permissions_for.return_value = discord.Permissions(send_messages=True)
    assert (await post(panel, "reactionroles/add", data))[1]["error"] == "channel_hidden"
    cog.bind.assert_not_awaited()
    configurable.permissions_for.return_value = READ_ONLY
    assert (await post(panel, "reactionroles/add", data))[0] == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("delete_message", [True, False])
async def test_announcements_are_only_deleted_where_the_member_may_write(panel, target, delete_message):
    message_id = (await announce(panel, content="Hallo", image=OLD))[1]["id"]
    sent = target.fetch_message.return_value
    data = {"id": message_id, "delete_message": delete_message}
    target.permissions_for.return_value = discord.Permissions(send_messages=True)
    assert (await post(panel, "announce/delete", data))[1]["error"] == "channel_forbidden"
    sent.delete.assert_not_awaited()
    assert len(list((panel.static / "announce").iterdir())) == 1
    del panel.guild.channels[8]  # Channel gelöscht: Der Eintrag muss trotzdem weg können
    assert (await post(panel, "announce/delete", data))[0] == 200
    assert panel.cog.db.list_announcements(111) == [] and not list((panel.static / "announce").iterdir())


def test_the_bot_never_mentions_roles_or_everyone_by_default():
    import bot
    assert bot.bot.allowed_mentions.everyone is False and bot.bot.allowed_mentions.roles is False


# --- Booster-Einstellungen ----------------------------------------------------------

def test_only_servers_of_a_global_owner_may_give_boosters_faster(monkeypatch):
    monkeypatch.setenv("WEB_OWNER_IDS", "42")
    assert reward_limits(SimpleNamespace(owner_id=42), 1, 100) == (1, 100)
    assert reward_limits(SimpleNamespace(owner_id=7), 1, 100) == (30, 12)
    assert reward_limits(SimpleNamespace(owner_id=7), 60, 5) == (60, 5)


@pytest.mark.asyncio
async def test_stored_extreme_reward_settings_have_no_effect_on_other_servers(db, monkeypatch):
    monkeypatch.setenv("WEB_OWNER_IDS", "42")
    player = Member(5, Role(1, 1))
    player.display_avatar, player.send = SimpleNamespace(url="https://a/1.png"), AsyncMock()
    guild = Guild(222, [player], owner_id=7)
    guild.emojis = []
    cog = object.__new__(GameCardsCog)
    cog.db, cog.bot = db, Bot(db, guild)
    db.add_custom_card(0, "hero", "Hero", "common", None, "spiel")
    db.add_reward_game(222, "spiel", 1, 100)
    for _ in range(6):  # eine Stunde in normalen Abrechnungsrunden
        await cog._credit(guild, player, 10 * 60, "spiel")
    assert db.get_pack_count(222, 5, "game:spiel") == 2


# --- Feed-Abruf -----------------------------------------------------------------------

@pytest_asyncio.fixture
async def site(monkeypatch):
    async def redirect(request):
        raise web.HTTPFound(request.query["to"])

    async def feed(_request):
        return web.json_response({"ok": True})

    async def big(_request):
        return web.Response(body=b"x" * 5000)

    async def loop(_request):
        raise web.HTTPFound("/loop")

    app = web.Application()
    app.router.add_get("/feed", feed)
    app.router.add_get("/big", big)
    app.router.add_get("/redirect", redirect)
    app.router.add_get("/loop", loop)
    monkeypatch.setattr(public_fetch, "MAX_BYTES", 1000)
    async with TestServer(app) as server, public_session() as session:
        yield session, server


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    "http://127.0.0.1:{port}/feed", "http://localhost:{port}/feed", "http://2130706433:{port}/feed", "http://[::1]:{port}/feed",
    "http://[::ffff:127.0.0.1]:{port}/feed", "http://[64:ff9b::7f00:1]:{port}/feed", "http://169.254.169.254/", "http://10.0.0.1/", "file:///etc/passwd", "http:///feed",
])
async def test_feeds_never_reach_internal_addresses(site, url):
    session, server = site
    with pytest.raises((ValueError, aiohttp.ClientError)):
        await fetch_public(session, url.format(port=server.port))


@pytest.mark.parametrize("ip,public", [
    ("64:ff9b::7f00:1", False), ("64:ff9b::a9fe:a9fe", False), ("64:ff9b:1::a00:1", False),  # NAT64
    ("2002:7f00:1::", False), ("::7f00:1", False), ("::ffff:0:7f00:1", False), ("::ffff:10.0.0.1", False),
    ("fec0::1", False), ("fd00:ec2::254", False), ("fe80::1", False), ("ff0e::1", False), ("::1", False), ("::", False),
    ("10.0.0.1", False), ("100.64.0.1", False), ("169.254.169.254", False), ("224.0.0.1", False),
    ("8.8.8.8", True), ("::ffff:8.8.8.8", True), ("2a00:1450:4001:81b::200e", True), ("2606:4700::1111", True),
])
def test_only_public_addresses_count_as_public(ip, public):
    assert public_fetch.is_public(ip) is public


@pytest.mark.asyncio
async def test_feeds_follow_redirects_only_to_public_addresses_and_are_limited_in_size(site, monkeypatch):
    session, server = site
    base = f"http://127.0.0.1:{server.port}"
    # Den Testserver als öffentlich gelten lassen, alles andere bleibt gesperrt.
    monkeypatch.setattr(public_fetch, "is_public", lambda ip: ipaddress.ip_address(ip) == ipaddress.ip_address("127.0.0.1"))
    assert await fetch_public(session, base + "/feed") == b'{"ok": true}'
    assert await fetch_public(session, f"{base}/redirect?to=/feed") == b'{"ok": true}'
    with pytest.raises(ValueError):
        await fetch_public(session, base + "/big")
    with pytest.raises(ValueError):
        await fetch_public(session, f"{base}/redirect?to=http://10.0.0.1/")
    with pytest.raises(ValueError):
        await fetch_public(session, base + "/loop")
