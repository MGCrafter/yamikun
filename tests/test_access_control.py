"""Rechteprüfungen, die Mitglieder, fremde Server und entzogene Rollen betreffen."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import cogs.webpanel as webpanel
from cogs.booster import BoosterCog
from cogs.gamecards import GameCardsCog
from cogs.lfg import LFGCog
from cogs.moderation import ModerationCog
from cogs.reactionroles import ReactionRolesCog
from cogs.webpanel import SESSION_COOKIE, WebPanelCog
from db import Database
from webpanel.routes import register_routes


class Role:
    def __init__(self, rid, position, *, managed=False, default=False, **permissions):
        self.id, self.position, self.managed, self.name = rid, position, managed, f"role-{rid}"
        self.mention = f"<@&{rid}>"
        self.color = SimpleNamespace(value=0)
        self.permissions = discord.Permissions(**permissions)
        self._default, self.mentionable = default, False
        self.guild = SimpleNamespace(default_role=SimpleNamespace(permissions=discord.Permissions.none()))

    def is_default(self):
        return self._default

    def __lt__(self, other):
        return self.position < other.position

    def __ge__(self, other):
        return self.position >= other.position


class Member:
    bot = False

    def __init__(self, uid, top_role, **permissions):
        self.id, self.top_role, self.roles = uid, top_role, [top_role]
        self.guild_permissions = discord.Permissions(**permissions)
        self.display_name = self.name = f"user-{uid}"
        self.mention = f"<@{uid}>"
        self.add_roles, self.remove_roles = AsyncMock(), AsyncMock()


class Guild:
    unavailable = False
    filesize_limit = 10 * 1024 * 1024

    def __init__(self, gid, members=(), roles=(), channels=(), owner_id=1):
        self.id, self.name, self.owner_id = gid, f"guild-{gid}", owner_id
        self.roles = list(roles)
        self.members = {member.id: member for member in members}
        self.channels = {channel.id: channel for channel in channels}
        self.text_channels = list(channels)
        self.me = Member(999, Role(900, 90), manage_roles=True)
        self.fetch_member = AsyncMock(side_effect=discord.NotFound(SimpleNamespace(status=404, reason=""), "unknown"))

    def get_member(self, uid):
        return self.members.get(uid)

    def get_role(self, rid):
        return next((role for role in self.roles if role.id == rid), None)

    def get_channel(self, cid):
        return self.channels.get(cid)

    get_channel_or_thread = get_channel


def text_channel(cid, name, **permissions):
    """Channel, in dem alle lesen und schreiben dürfen, dazu die genannten Rechte."""
    channel = Mock(spec=discord.TextChannel, id=cid)
    channel.name = name
    channel.permissions_for.return_value = discord.Permissions(view_channel=True, send_messages=True, **permissions)
    return channel


class Bot:
    def __init__(self, db, *guilds, ready=True):
        self.db, self.guilds, self.ready, self.cogs = db, list(guilds), ready, {}

    def is_ready(self):
        return self.ready

    def get_guild(self, gid):
        return next((guild for guild in self.guilds if guild.id == gid), None)

    def get_channel(self, cid):
        return next((guild.channels[cid] for guild in self.guilds if cid in guild.channels), None)

    def get_user(self, _uid):
        return None

    def get_cog(self, name):
        return self.cogs.get(name)


def interaction(member, guild):
    return SimpleNamespace(
        user=member, guild=guild, guild_id=guild.id, channel=SimpleNamespace(id=5),
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )


@pytest.fixture
def db(tmp_path):
    (tmp_path / "data").mkdir()
    database = Database(str(tmp_path / "data" / "bot.db"))
    yield database
    database.close()


@pytest_asyncio.fixture
async def panel(db, tmp_path, monkeypatch):
    monkeypatch.setenv("WEB_OWNER_IDS", "42")
    monkeypatch.setattr(webpanel, "STATIC_DIR", tmp_path / "data" / "static")
    for folder in ("cards/111", "yami"):
        (tmp_path / "data" / "static" / folder).mkdir(parents=True)
    helper, admin = Role(10, 10), Role(20, 20, administrator=True)
    member = Member(42, helper, manage_guild=True, manage_roles=True)
    guild = Guild(111, [member], [helper, admin, Role(5, 5)], [text_channel(7, "log", mention_everyone=True)])
    bot = Bot(db, guild)
    cog = WebPanelCog(bot)
    app = web.Application(middlewares=[cog._access_mw])
    (tmp_path / "assets").mkdir()
    register_routes(app, cog, static_dir=tmp_path / "data" / "static", assets_dir=tmp_path / "assets")
    token = cog._new_session(42, "Admin", {111: "guild-111"})
    async with TestClient(TestServer(app), cookies={SESSION_COOKIE: token}) as client:
        client.csrf = {"X-CSRF-Token": cog._sessions[token]["csrf"]}
        yield SimpleNamespace(cog=cog, bot=bot, guild=guild, member=member, client=client, static=tmp_path / "data" / "static")


async def post(panel, path, data):
    response = await panel.client.post(f"/api/g/111/{path}", json=data, headers=panel.client.csrf)
    return response.status, await response.json()


# --- Dateien und globale Karten -----------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["yami/delete", "cards/delete"])
@pytest.mark.parametrize("card_id", ["../../bot", "../../../bot", "../cards/111/*", "*", "../../bot.db"])
async def test_deleting_an_unknown_card_never_touches_other_files(panel, path, card_id):
    keep = [panel.static / "yami" / "keep.webp", panel.static / "cards" / "111" / "keep.webp"]
    for file in keep:
        file.write_bytes(b"image")
    status, body = await post(panel, path, {"card_id": card_id})
    assert (status, body["error"]) == (400, "not_found")
    assert (panel.static.parent / "bot.db").is_file() and all(file.is_file() for file in keep)


@pytest.mark.asyncio
async def test_deleting_a_card_removes_only_its_own_unshared_image(panel):
    db, base = panel.cog.db, "https://panel.test/static/"
    shared, own = panel.static / "cards" / "111" / "shared.webp", panel.static / "cards" / "111" / "own.webp"
    for file in (shared, own):
        file.write_bytes(b"image")
    db.add_custom_card(111, "first", "First", "common", base + "cards/111/shared.webp?v=1", "game")
    db.add_custom_card(111, "second", "Second", "common", base + "cards/111/shared.webp", "game")
    db.add_custom_card(111, "third", "Third", "common", base + "cards/111/own.webp", "game")
    assert (await post(panel, "cards/delete", {"card_id": "first"}))[0] == 200
    assert shared.is_file()
    assert (await post(panel, "cards/delete", {"card_id": "second"}))[0] == 200
    assert not shared.exists() and own.is_file()
    assert [card[0] for card in db.list_custom_cards(111)] == ["third"]


@pytest.mark.asyncio
@pytest.mark.parametrize("owners", ["", "7"])
async def test_only_listed_owners_edit_global_cards_in_the_panel(panel, owners):
    panel.cog.owner_ids = {int(owner) for owner in owners.split(",") if owner}
    panel.cog.db.add_custom_card(111, "hero", "Hero", "common", None, "game")
    status, body = await post(panel, "cards/delete", {"card_id": "hero"})
    assert (status, body["error"]) == (403, "card_editor_only")
    assert panel.cog.db.list_custom_cards(111)


@pytest.mark.asyncio
@pytest.mark.parametrize("owners,allowed", [("", False), ("7", False), ("42", True)])
async def test_only_listed_owners_change_global_cards_by_command(db, monkeypatch, owners, allowed):
    monkeypatch.setenv("WEB_OWNER_IDS", owners)
    member = Member(42, Role(1, 1), manage_guild=True)
    guild = Guild(222, [member])
    games, yami = object.__new__(GameCardsCog), object.__new__(BoosterCog)
    games.db = yami.db = db
    db.add_custom_card(111, "hero", "Hero", "common", "https://a/1.png", "game")
    db.add_server_card(111, "yami", "Yami", "common", "https://a/1.png")
    rarity = SimpleNamespace(value="mythic")
    call = lambda cog, command, *args: type(cog).__dict__[command].callback(cog, interaction(member, guild), *args)

    await call(games, "addcard", "game", "Neu", rarity, "https://a/2.png")
    await call(games, "givecard", member, "hero", 5)
    await call(yami, "add", "Neu", rarity, "https://a/2.png")
    assert (len(db.list_custom_cards(0)) == 2) is allowed
    assert (len(db.list_server_cards(0)) == 2) is allowed
    assert (db.get_collection(0, 42).get("hero") == 5) is allowed
    await call(games, "removecard", "hero")
    await call(yami, "remove", "yami")
    assert ("hero" not in {card[0] for card in db.list_custom_cards(0)}) is allowed
    assert ("yami" not in {card[0] for card in db.list_server_cards(0)}) is allowed


# --- Live-Rechte im Panel -----------------------------------------------------

@pytest.mark.asyncio
async def test_panel_access_follows_current_discord_permissions(panel):
    get = lambda path: panel.client.get(path)
    assert (await get("/api/g/111/audit")).status == 200
    panel.member.guild_permissions = discord.Permissions()
    assert (await get("/api/g/111/audit")).status == 403
    assert (await post(panel, "tickets/disable", {}))[0] == 403
    assert (await get("/api/u/111/achievements")).status == 200
    me = await (await get("/api/me")).json()
    assert me["guilds"] == [] and [guild["id"] for guild in me["member_guilds"]] == ["111"]
    # Daran erkennt ein offener Tab nach einer neuen Anmeldung, ob es noch dasselbe Konto ist.
    assert me["user_id"] == "42"

    panel.guild.members.clear()
    panel.cog._member_cache.clear()
    assert (await get("/api/u/111/achievements")).status == 403
    panel.member.guild_permissions = discord.Permissions(manage_guild=True)
    panel.guild.members[42] = panel.member
    assert (await get("/api/g/111/audit")).status == 200


@pytest.mark.asyncio
async def test_panel_waits_for_discord_instead_of_showing_an_empty_server(panel):
    panel.bot.guilds, panel.bot.ready = [], False
    response = await panel.client.get("/api/g/111/autoroles")
    assert (response.status, (await response.json())["error"]) == (503, "bot_starting")
    panel.bot.ready = True
    assert (await panel.client.get("/api/g/111/autoroles")).status == 403


@pytest.mark.asyncio
async def test_member_lookup_falls_back_to_discord_and_fails_closed(panel):
    panel.guild.members.clear()
    panel.guild.fetch_member = AsyncMock(return_value=panel.member)
    assert (await panel.client.get("/api/g/111/audit")).status == 200
    assert (await panel.client.get("/api/g/111/audit")).status == 200
    assert panel.guild.fetch_member.await_count == 1
    panel.cog._member_cache.clear()
    panel.guild.fetch_member = AsyncMock(side_effect=discord.HTTPException(SimpleNamespace(status=500, reason=""), "down"))
    assert (await panel.client.get("/api/g/111/audit")).status == 503


# --- Rollen vergeben ----------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("permissions,role_id,expected", [
    ({"manage_guild": True, "manage_roles": True}, 20, 403),
    ({"manage_guild": True}, 5, 403),
    ({"manage_guild": True, "manage_roles": True}, 5, 200),
])
async def test_panel_reaction_roles_respect_the_configuring_member(panel, permissions, role_id, expected):
    panel.member.guild_permissions = discord.Permissions(**permissions)
    panel.bot.cogs["ReactionRolesCog"] = SimpleNamespace(bind=AsyncMock())
    status, body = await post(panel, "reactionroles/add", {
        "channel_id": "7", "message_id": "8", "emoji": "🎮", "role_id": str(role_id)})
    assert status == expected, body
    assert panel.bot.cogs["ReactionRolesCog"].bind.await_count == (expected == 200)


@pytest.mark.asyncio
async def test_panel_auto_roles_reject_new_higher_roles_but_keep_existing_ones(panel):
    db = panel.cog.db
    status, body = await post(panel, "autoroles", {"enabled": True, "role_ids": ["5", "20"]})
    assert (status, body["error"]) == (403, "role_forbidden") and db.get_autoroles(111)["role_ids"] == []
    panel.guild.roles.append(Role(21, 21))
    db.set_autoroles(111, True, [21])
    assert (await post(panel, "autoroles", {"enabled": True, "role_ids": ["5", "21"]}))[0] == 200
    assert set(db.get_autoroles(111)["role_ids"]) == {5, 21}
    panel.guild.owner_id = 42
    db.set_autoroles(111, True, [])
    assert (await post(panel, "autoroles", {"enabled": True, "role_ids": ["21"]}))[0] == 200
    status, body = await post(panel, "autoroles", {"enabled": True, "role_ids": ["20", "21"]})
    assert (status, body["error"]) == (400, "role_privileged")


@pytest.mark.asyncio
@pytest.mark.parametrize("role,allowed", [
    (Role(5, 5), True), (Role(20, 20), False), (Role(6, 6, managed=True), False), (Role(0, 0, default=True), False),
    (Role(95, 95), False),
])
async def test_reactionrole_command_respects_the_calling_member(db, role, allowed):
    member = Member(42, Role(10, 10), manage_roles=True)
    cog = object.__new__(ReactionRolesCog)
    cog.db, cog.bind = db, AsyncMock()
    await ReactionRolesCog.rr_add.callback(cog, interaction(member, Guild(111, [member], [role])), "8", "🎮", role)
    assert cog.bind.await_count == allowed


@pytest.mark.asyncio
@pytest.mark.parametrize("permissions,role,allowed", [
    ({}, Role(5, 5), False),
    ({"manage_roles": True}, Role(5, 5), True),
    ({"manage_roles": True}, Role(20, 20), False),
    ({"manage_roles": True}, Role(5, 5, ban_members=True), False),
])
async def test_lfg_role_needs_permission_and_a_harmless_role(db, permissions, role, allowed):
    member = Member(42, Role(10, 10), **permissions)
    cog = object.__new__(LFGCog)
    cog.db = db
    await LFGCog.setrole.callback(cog, interaction(member, Guild(111, [member], [role])), role)
    assert (db.get_lfg_role(111) == role.id) is allowed


@pytest.mark.asyncio
async def test_lfg_role_never_hands_out_a_privileged_role_that_was_stored_earlier(db):
    member, admin = Member(42, Role(1, 1)), Role(20, 20, administrator=True)
    cog = object.__new__(LFGCog)
    cog.db = db
    db.set_lfg_role(111, admin.id)
    await LFGCog.role.callback(cog, interaction(member, Guild(111, [member], [admin])))
    member.add_roles.assert_not_awaited()


# --- Protokoll nur auf dem eigenen Server ---------------------------------------

@pytest.mark.asyncio
async def test_audit_channel_must_belong_to_the_same_server(panel):
    other = SimpleNamespace(id=777, name="fremd")
    panel.bot.guilds.append(Guild(222, channels=[other]))
    status, body = await post(panel, "audit/channel", {"channel_id": "777"})
    assert (status, body["error"]) == (400, "channel_unknown") and panel.cog.db.get_audit_channel(111) is None
    assert (await post(panel, "audit/channel", {"channel_id": "7"}))[0] == 200
    assert (await post(panel, "audit/channel", {"channel_id": ""}))[0] == 200
    assert panel.cog.db.get_audit_channel(111) is None


@pytest.mark.asyncio
async def test_automod_log_never_reaches_another_server(db):
    foreign = Mock(spec=discord.TextChannel, id=777)
    guild = Guild(111)
    cog = ModerationCog(Bot(db, guild, Guild(222, channels=[foreign])))
    db.set_audit_channel(111, 777)
    author = Member(5, Role(1, 1))
    author.display_avatar = SimpleNamespace(url="https://a/1.png")
    message = SimpleNamespace(guild=guild, author=author, content="geheim", channel=SimpleNamespace(id=1, mention="<#1>"),
                              attachments=[], id=3)
    await cog._send_automod_log(message, "Grund", "Detail")
    message.delete = AsyncMock()
    cog.bot.user = None
    await cog._delete_and_flag(message, ["Grund"])
    foreign.send.assert_not_awaited()
