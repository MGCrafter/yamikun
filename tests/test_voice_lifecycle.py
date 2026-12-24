"""Lebenszyklus der persönlichen Voice-Channels: Rechte, Aufräumen, gleichzeitige Klicks."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import discord
import pytest
from discord.abc import _Overwrites

import cogs.voicemaster as voicemaster
from cogs.voicemaster import VoiceMasterCog
from db import Database
from discord_stubs import BOT_ID, GUILD_ID, Interaction, channel, http_error, make_guild, make_state, member, role

LOBBY, CATEGORY, TEMP, OWNER, GUEST, VERIFIED = 701, 700, 702, 42, 43, 44
BOT_PERMISSIONS = discord.Permissions(
    view_channel=True, connect=True, send_messages=True, manage_channels=True, move_members=True, manage_roles=True
)


@pytest.fixture
def db(tmp_path):
    database = Database(str(tmp_path / "bot.db"))
    yield database
    database.close()


class Server:
    """Server mit Bot ohne Administratorrecht; die HTTP-Schicht ändert den Cache wie Discord."""

    def __init__(self, db, *, category_overwrites=(), bot_permissions=BOT_PERMISSIONS):
        self.guild = make_guild(
            [role(9, 5, bot_permissions, name="Yami"), role(8, 1, name="Verifiziert")],
            [member(BOT_ID, 9), member(OWNER, 8), member(GUEST), member(VERIFIED, 8)],
            [channel(CATEGORY, 4, overwrites=category_overwrites),
             channel(LOBBY, 2, parent=CATEGORY, overwrites=category_overwrites)],
        )
        self.http = self.guild._state.http
        self.http.create_channel.side_effect = self._create
        self.http.edit_channel_permissions.side_effect = self._edit_permissions
        self.http.delete_channel_permissions.side_effect = self._delete_permissions
        self.http.delete_channel.side_effect = self._delete
        self.http.edit_member.side_effect = self._move
        self.next_id = TEMP
        self.db = db
        db.set_voice_config(GUILD_ID, enabled=True, lobby_id=LOBBY, category_id=CATEGORY)
        self.cog = VoiceMasterCog(SimpleNamespace(
            db=db, user=SimpleNamespace(id=BOT_ID), get_cog=lambda _name: None, get_guild=lambda _gid: self.guild
        ))

        async def no_panel(*_args):
            await asyncio.sleep(0.01)
        self.cog._send_panel = no_panel

    async def _create(self, _gid, kind, **options):
        await asyncio.sleep(0)
        self.sent_overwrites = options["permission_overwrites"]
        data = channel(self.next_id, kind, parent=options["parent_id"], name=options["name"])
        data["permission_overwrites"] = [
            {**item, "id": str(item["id"]), "allow": str(item["allow"]), "deny": str(item["deny"])}
            for item in options["permission_overwrites"]
        ]
        self.next_id += 1
        return data

    async def _edit_permissions(self, cid, target, allow, deny, kind, *, reason=None):
        self._require_manageable(cid)
        await self._delete_permissions(cid, target)
        # discord.py erwartet @everyone an erster Stelle.
        self.guild.get_channel(cid)._overwrites.insert(
            0 if target == GUILD_ID else 99, _Overwrites({"id": target, "type": kind, "allow": allow, "deny": deny})
        )

    async def _delete_permissions(self, cid, target, *, reason=None):
        await asyncio.sleep(0)
        current = self.guild.get_channel(cid)
        current._overwrites = [item for item in current._overwrites if item.id != int(target)]

    def _require_manageable(self, cid):
        if not self.guild.get_channel(cid).permissions_for(self.guild.me).manage_channels:
            raise http_error(403, discord.Forbidden)

    async def _delete(self, cid, *, reason=None):
        self._require_manageable(cid)
        self.guild._channels.pop(cid, None)

    async def _move(self, _gid, uid, *, reason=None, channel_id=None):
        await asyncio.sleep(0)
        self.join(uid, channel_id)
        return member(uid)

    def join(self, uid, cid):
        self.guild._voice_states.pop(uid, None)
        if cid is not None:
            self.guild._voice_states[uid] = discord.VoiceState(
                data={"session_id": "x", "deaf": False, "mute": False, "self_deaf": False, "self_mute": False,
                      "suppress": False}, channel=self.guild.get_channel(cid))

    async def enter_lobby(self, uid=OWNER, before=None):
        self.join(uid, LOBBY)
        await self.cog.on_voice_state_update(
            self.guild.get_member(uid), SimpleNamespace(channel=before),
            SimpleNamespace(channel=self.guild.get_channel(LOBBY)),
        )

    def interaction(self, uid=OWNER):
        return Interaction(self.guild.get_member(uid), self.guild)

    def can(self, uid, permission, cid=TEMP):
        return getattr(self.guild.get_channel(cid).permissions_for(self.guild.get_member(uid)), permission)

    def age(self):
        self.db.conn.execute("UPDATE temp_voice_channels SET created_at = 0")


@pytest.mark.asyncio
@pytest.mark.parametrize("lock, unlock, permission", [
    ("voice_lock", "voice_unlock", "connect"), ("voice_hide", "voice_reveal", "view_channel"),
])
async def test_bot_keeps_access_to_closed_channel_and_deletes_it_when_empty(db, lock, unlock, permission):
    server = Server(db)
    await server.enter_lobby()
    await getattr(VoiceMasterCog, lock).callback(server.cog, server.interaction())
    assert not server.can(GUEST, permission) and server.can(OWNER, permission)
    assert server.can(BOT_ID, "manage_channels")
    await getattr(VoiceMasterCog, unlock).callback(server.cog, server.interaction())
    assert server.can(GUEST, permission)
    await getattr(VoiceMasterCog, lock).callback(server.cog, server.interaction())
    server.join(OWNER, None)
    await server.cog._delete_if_empty(server.guild.get_channel(TEMP))
    assert server.guild.get_channel(TEMP) is None and db.list_temp_voice_channels() == []


@pytest.mark.asyncio
async def test_lock_restores_bot_access_on_channel_created_before_the_fix(db):
    server = Server(db)
    server.guild._channels[TEMP] = discord.VoiceChannel(
        state=server.guild._state, guild=server.guild, data=channel(TEMP, 2, parent=CATEGORY))
    db.add_temp_voice_channel(GUILD_ID, TEMP, OWNER)
    server.join(OWNER, TEMP)
    await server.cog.toggle_lock(server.interaction())
    assert not server.can(GUEST, "connect") and server.can(BOT_ID, "manage_channels")


@pytest.mark.asyncio
async def test_reject_refuses_the_bot_itself(db):
    server = Server(db)
    await server.enter_lobby()
    interaction = server.interaction()
    await VoiceMasterCog.voice_reject.callback(server.cog, interaction, server.guild.me)
    assert "aussperren" in interaction.text and server.can(BOT_ID, "manage_channels")


@pytest.mark.asyncio
async def test_new_channel_keeps_category_permissions_even_when_locked_and_unlocked(db):
    private = [(GUILD_ID, 0, {}, {"view_channel": True, "connect": True}),
               (8, 0, {"view_channel": True, "connect": True}, {})]
    server = Server(db, category_overwrites=private)
    await server.enter_lobby()
    assert not server.can(GUEST, "view_channel")
    assert server.can(VERIFIED, "connect")
    await server.cog.toggle_lock(server.interaction())
    assert not server.can(VERIFIED, "connect") and server.can(VERIFIED, "view_channel")
    await server.cog.toggle_lock(server.interaction())
    assert server.can(VERIFIED, "connect") and not server.can(GUEST, "connect")


@pytest.mark.asyncio
async def test_creation_only_uses_permissions_the_bot_has(db):
    limited = discord.Permissions(view_channel=True, connect=True, send_messages=True, manage_channels=True, move_members=True)
    server = Server(db, bot_permissions=limited, category_overwrites=[
        (8, 0, {"view_channel": True, "manage_roles": True}, {"mention_everyone": True})])
    await server.enter_lobby()
    allowed = limited | discord.Permissions(server.guild.default_role.permissions.value)
    assert server.sent_overwrites and all(
        not (item["allow"] | item["deny"]) & ~allowed.value for item in server.sent_overwrites)
    assert db.get_temp_voice_channel(TEMP)["owner_id"] == OWNER


@pytest.mark.asyncio
async def test_failed_delete_is_retried_by_cleanup(db):
    server = Server(db)
    await server.enter_lobby()
    server.join(OWNER, None)
    server.http.delete_channel.side_effect = http_error(503, discord.DiscordServerError)
    await server.cog._delete_if_empty(server.guild.get_channel(TEMP))
    assert db.get_temp_voice_channel(TEMP) is not None
    server.http.delete_channel.side_effect = server._delete
    server.age()
    await server.cog.cleanup_loop.coro(server.cog)
    assert server.guild.get_channel(TEMP) is None and db.get_temp_voice_channel(TEMP) is None


@pytest.mark.asyncio
async def test_cleanup_ignores_unavailable_server_and_new_channels(db):
    server = Server(db)
    await server.enter_lobby()
    server.join(OWNER, None)
    await server.cog.cleanup_loop.coro(server.cog)
    assert server.guild.get_channel(TEMP) is not None, "gerade erstellter Channel"
    server.age()
    state = make_state()
    state._add_guild_from_data({"id": str(GUILD_ID), "unavailable": True})
    server.cog.bot.get_guild = state._get_guild
    await server.cog.cleanup_loop.coro(server.cog)
    assert db.get_temp_voice_channel(TEMP) is not None


@pytest.mark.asyncio
async def test_returning_to_the_lobby_while_the_panel_is_sent_creates_a_new_channel(db):
    server = Server(db)
    first = asyncio.create_task(server.enter_lobby())
    while not (server.guild.get_channel(TEMP) and server.guild.get_channel(TEMP).members):
        await asyncio.sleep(0)
    await asyncio.sleep(0.001)
    await server.enter_lobby(before=server.guild.get_channel(TEMP))
    await first
    assert server.guild.get_channel(TEMP) is None
    assert server.guild.get_member(OWNER).voice.channel.id == TEMP + 1


@pytest.mark.asyncio
async def test_only_one_of_two_simultaneous_claims_succeeds(db):
    server = Server(db)
    await server.enter_lobby()
    server.join(OWNER, None)
    server.join(GUEST, TEMP)
    server.join(VERIFIED, TEMP)
    first, second = server.interaction(GUEST), server.interaction(VERIFIED)
    await asyncio.gather(server.cog.claim_channel(first), server.cog.claim_channel(second))
    assert "übernommen" in first.text and "noch im Channel" in second.text
    assert db.get_temp_voice_channel(TEMP)["owner_id"] == GUEST
    owners = [target.id for target, o in server.guild.get_channel(TEMP).overwrites.items() if o.manage_channels]
    assert sorted(owners) == [GUEST, BOT_ID]


@pytest.mark.asyncio
async def test_failed_transfer_keeps_the_previous_owner(db):
    server = Server(db)
    await server.enter_lobby()
    server.join(GUEST, TEMP)
    server.http.edit_channel_permissions.side_effect = http_error(403, discord.Forbidden)
    interaction = server.interaction()
    await VoiceMasterCog.voice_transfer.callback(server.cog, interaction, server.guild.get_member(GUEST))
    assert db.get_temp_voice_channel(TEMP)["owner_id"] == OWNER and "Rechte" in interaction.text


@pytest.mark.asyncio
async def test_rename_answers_first_and_reports_discords_limit(db, monkeypatch):
    server = Server(db)
    await server.enter_lobby()
    interaction = server.interaction()

    async def slow(*_args, **_kwargs):
        assert interaction.kinds == ["defer"]
        await asyncio.sleep(60)
    server.http.edit_channel.side_effect = slow
    monkeypatch.setattr(voicemaster, "RENAME_TIMEOUT", 0.01, raising=False)
    await asyncio.wait_for(server.cog.rename_owned_channel(interaction, "Neu"), 2)
    assert "zwei Namensänderungen" in interaction.text


@pytest.mark.asyncio
async def test_new_lobby_can_be_created_next_to_the_configured_one(db):
    server = Server(db)
    _category, lobby = await server.cog.ensure_voice_setup(server.guild, actor_label="Test", create_lobby=True)
    assert lobby.id == TEMP and db.get_voice_config(GUILD_ID)["lobby_id"] == TEMP
    assert server.guild.get_channel(LOBBY) is not None
    server.http.edit_channel.assert_not_awaited()
