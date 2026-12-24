"""Lebenszyklus der persönlichen Voice-Channels: Rechte, Aufräumen, gleichzeitige Klicks."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import aiohttp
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
            db=db, user=SimpleNamespace(id=BOT_ID), get_cog=lambda _name: None, get_guild=lambda _gid: self.guild,
            guilds=[self.guild],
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

    async def check_lobby(self):
        """Ein Durchlauf der Lobby-Prüfung bis zum Ende."""
        await self.cog.lobby_loop.coro(self.cog)
        await asyncio.gather(*self.cog._lobby_tasks.values())

    def temporary(self):
        return sorted(cid for cid in self.guild._channels if cid not in (LOBBY, CATEGORY))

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
    owners = [target.id for target, o in server.guild.get_channel(TEMP).overwrites.items() if o.move_members]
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
    _category, lobby = await server.cog.ensure_voice_setup(
        server.guild, actor=server.guild.me, actor_label="Test", create_lobby=True)
    assert lobby.id == TEMP and db.get_voice_config(GUILD_ID)["lobby_id"] == TEMP
    assert server.guild.get_channel(LOBBY) is not None
    server.http.edit_channel.assert_not_awaited()


# --- Leute, die schon in der Lobby sitzen ---------------------------------------


@pytest.fixture
def clock(monkeypatch):
    """Uhr, die nur der Test weiterdreht."""
    now = SimpleNamespace(value=1_000_000.0)
    fake = SimpleNamespace(time=lambda: now.value, monotonic=lambda: now.value)
    monkeypatch.setattr(voicemaster, "time", fake)
    monkeypatch.setattr("db.time", fake)
    return now


@pytest.mark.asyncio
async def test_person_in_the_lobby_gets_a_channel_after_a_restart(db):
    server = Server(db)
    server.join(OWNER, LOBBY)
    await server.check_lobby()
    assert server.guild.get_member(OWNER).voice.channel.id == TEMP
    assert db.get_temp_voice_channel(TEMP)["owner_id"] == OWNER
    await server.check_lobby()
    assert server.temporary() == [TEMP]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [http_error(400), http_error(503), aiohttp.ServerDisconnectedError()])
async def test_failed_creation_is_repeated_with_growing_pauses(db, clock, error):
    server = Server(db)
    server.http.create_channel.side_effect = error
    await server.enter_lobby()
    for _ in range(2 * 60 * 2):  # zwei Stunden lang alle 30 Sekunden
        clock.value += voicemaster.LOBBY_CHECK_SECONDS
        await server.check_lobby()
    assert 5 <= server.http.create_channel.await_count <= 20
    server.http.create_channel.side_effect = server._create
    clock.value += voicemaster.LOBBY_RETRY_MAX
    await server.check_lobby()
    assert server.guild.get_member(OWNER).voice.channel.id == TEMP and server.temporary() == [TEMP]
    # Danach geht es wieder ohne lange Pause weiter.
    server.http.create_channel.side_effect = error
    await server.enter_lobby(GUEST)
    server.http.create_channel.side_effect = server._create
    clock.value += 2 * voicemaster.LOBBY_CHECK_SECONDS
    await server.check_lobby()
    assert server.guild.get_member(GUEST).voice.channel.id == TEMP + 1


@pytest.mark.asyncio
async def test_lobby_check_never_creates_a_second_channel(db, clock):
    server = Server(db)
    release = asyncio.Event()

    async def slow_create(*args, **kwargs):
        await release.wait()
        return await server._create(*args, **kwargs)

    async def event_arrives_later(*_args, **_kwargs):
        return member(OWNER)
    server.http.create_channel.side_effect = slow_create
    server.http.edit_member.side_effect = event_arrives_later
    entering = asyncio.create_task(server.enter_lobby())
    await asyncio.sleep(0)
    await server.check_lobby()  # Erstellung läuft noch
    release.set()
    await entering
    await server.check_lobby()  # verschoben, aber laut Cache noch in der Lobby
    assert server.http.create_channel.await_count == 1


@pytest.mark.asyncio
async def test_channel_left_over_from_an_interrupted_creation_is_used(db, clock):
    server = Server(db)
    server.join(OWNER, LOBBY)
    server.guild._channels[TEMP] = discord.VoiceChannel(
        state=server.guild._state, guild=server.guild, data=channel(TEMP, 2, parent=CATEGORY))
    server.next_id = TEMP + 1
    db.add_temp_voice_channel(GUILD_ID, TEMP, OWNER, created_at=clock.value - 2 * voicemaster.NEW_CHANNEL_GRACE)
    await server.check_lobby()
    assert server.guild.get_member(OWNER).voice.channel.id == TEMP and server.temporary() == [TEMP]


@pytest.mark.asyncio
async def test_cleanup_does_not_delete_a_channel_someone_is_being_moved_into(db, clock):
    server = Server(db)
    server.join(OWNER, LOBBY)
    server.guild._channels[TEMP] = discord.VoiceChannel(
        state=server.guild._state, guild=server.guild, data=channel(TEMP, 2, parent=CATEGORY))
    db.add_temp_voice_channel(GUILD_ID, TEMP, OWNER, created_at=0.0)

    async def move(*args, **kwargs):
        await server.cog.cleanup_loop.coro(server.cog)
        return await server._move(*args, **kwargs)
    server.http.edit_member.side_effect = move
    await server.check_lobby()
    server.http.delete_channel.assert_not_awaited()
    assert server.guild.get_member(OWNER).voice.channel.id == TEMP


@pytest.mark.asyncio
async def test_own_channel_with_guests_is_not_reused(db, clock):
    server = Server(db)
    await server.enter_lobby()
    server.join(GUEST, TEMP)
    server.join(OWNER, LOBBY)
    clock.value += 2 * voicemaster.NEW_CHANNEL_GRACE
    await server.check_lobby()
    assert server.guild.get_member(OWNER).voice.channel.id == TEMP + 1


@pytest.mark.asyncio
async def test_lobby_check_ignores_bots_and_switched_off_or_unavailable_servers(db):
    server = Server(db)
    server.join(BOT_ID, LOBBY)
    await server.check_lobby()
    server.join(BOT_ID, None)
    server.join(OWNER, LOBBY)
    server.guild.unavailable = True
    await server.check_lobby()
    server.guild.unavailable = False
    db.set_voice_config(GUILD_ID, enabled=False, lobby_id=LOBBY, category_id=CATEGORY)
    await server.check_lobby()
    server.http.create_channel.assert_not_awaited()


@pytest.mark.asyncio
async def test_everyone_waiting_is_served_even_if_one_attempt_fails(db, clock):
    server = Server(db)
    server.join(OWNER, LOBBY)
    server.join(GUEST, LOBBY)

    async def reject_owner(gid, kind, **options):
        if f"user{OWNER}" in options["name"]:
            raise http_error(400)
        return await server._create(gid, kind, **options)
    server.http.create_channel.side_effect = reject_owner
    await server.check_lobby()
    assert server.guild.get_member(GUEST).voice.channel.id == TEMP
    assert server.guild.get_member(OWNER).voice.channel.id == LOBBY


@pytest.mark.asyncio
async def test_rejoining_again_and_again_does_not_flood_discord(db, clock):
    server = Server(db)
    server.http.create_channel.side_effect = http_error(403, discord.Forbidden)
    for _ in range(100):  # 20 Sekunden lang
        await server.enter_lobby()
        server.join(OWNER, None)
        clock.value += 0.2
    assert server.http.create_channel.await_count <= 6
    # Sobald es wieder geht, reicht ein neuer Beitritt.
    server.http.create_channel.side_effect = server._create
    clock.value += voicemaster.JOIN_PAUSE
    await server.enter_lobby()
    assert server.guild.get_member(OWNER).voice.channel.id == TEMP


@pytest.mark.asyncio
async def test_leaving_the_lobby_early_does_not_slow_down_the_next_person(db, clock):
    server = Server(db)

    async def create_and_leave(*args, **kwargs):
        created = await server._create(*args, **kwargs)
        server.join(OWNER, None)
        return created
    server.http.create_channel.side_effect = create_and_leave
    server.http.edit_member.side_effect = http_error(400)  # nicht mehr in einem Voice-Channel
    for _ in range(5):
        await server.enter_lobby()
        clock.value += 1
    assert server.temporary() == []
    server.http.create_channel.side_effect, server.http.edit_member.side_effect = server._create, server._move
    await server.enter_lobby(GUEST)
    assert server.guild.get_member(GUEST).voice.channel.id == server.temporary()[0]


@pytest.mark.asyncio
async def test_early_leaver_in_the_lobby_check_does_not_lengthen_the_pause(db, clock):
    server = Server(db)

    async def leave(*_args, **_kwargs):
        server.join(OWNER, None)
        raise http_error(400)
    server.http.edit_member.side_effect = leave
    for _ in range(3):
        server.join(OWNER, LOBBY)
        await server.check_lobby()
        clock.value += voicemaster.LOBBY_CHECK_SECONDS
    server.http.edit_member.side_effect = server._move
    server.join(GUEST, LOBBY)
    await server.check_lobby()
    assert server.guild.get_member(GUEST).voice.channel.id == server.temporary()[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("rejoin", [False, True])
async def test_hopping_in_and_out_does_not_hide_that_creation_fails(db, clock, rejoin):
    server = Server(db)

    async def leave_and_fail(*_args, **_kwargs):
        server.join(OWNER, None)
        if rejoin:
            await server.enter_lobby()
            server.join(OWNER, None)
        raise http_error(403, discord.Forbidden)
    server.http.create_channel.side_effect = leave_and_fail
    for _ in range(100):  # 20 Sekunden lang
        await server.enter_lobby()
        clock.value += 0.2
    assert server.http.create_channel.await_count <= 6


@pytest.mark.asyncio
async def test_second_try_right_after_one_failure_is_immediate(db, clock):
    server = Server(db)
    server.http.create_channel.side_effect = http_error(503)
    await server.enter_lobby()
    server.http.create_channel.side_effect = server._create
    await server.enter_lobby()
    assert server.guild.get_member(OWNER).voice.channel.id == TEMP


@pytest.mark.asyncio
async def test_muting_in_the_lobby_does_not_trigger_another_attempt(db):
    server = Server(db)
    server.http.create_channel.side_effect = http_error(403, discord.Forbidden)
    await server.enter_lobby()
    for _ in range(5):
        await server.enter_lobby(before=server.guild.get_channel(LOBBY))
    assert server.http.create_channel.await_count == 1


@pytest.mark.asyncio
async def test_channel_that_could_not_be_stored_is_removed_again(db, monkeypatch):
    server = Server(db)
    monkeypatch.setattr(db, "add_temp_voice_channel", lambda *_args: 1 / 0)
    await server.enter_lobby()
    assert server.temporary() == []


# --- Rechte, die ein Admin für eine Person gesetzt hat ---------------------------

MUTED = {"speak": True}
VOICE_ADMIN = BOT_PERMISSIONS | discord.Permissions(speak=True, stream=True)


@pytest.mark.asyncio
async def test_permit_and_reject_keep_a_mute_set_by_an_admin(db):
    server = Server(db, bot_permissions=VOICE_ADMIN, category_overwrites=[(GUEST, 1, {}, MUTED)])
    await server.enter_lobby()
    await server.cog.toggle_lock(server.interaction())
    guest = server.guild.get_member(GUEST)
    for command in ("voice_permit", "voice_reject", "voice_permit"):
        await getattr(VoiceMasterCog, command).callback(server.cog, server.interaction(), guest)
        assert server.guild.get_channel(TEMP).overwrites_for(guest).speak is False
        assert server.can(GUEST, "connect") is (command == "voice_permit")


@pytest.mark.asyncio
async def test_permit_keeps_the_rights_of_owner_and_bot(db):
    server = Server(db)
    await server.enter_lobby()
    for uid in (OWNER, BOT_ID):
        await VoiceMasterCog.voice_permit.callback(server.cog, server.interaction(), server.guild.get_member(uid))
    assert server.can(OWNER, "move_members")
    assert server.guild.get_channel(TEMP).overwrites_for(server.guild.me).manage_channels


@pytest.mark.asyncio
@pytest.mark.parametrize("denied", [{"connect": True}, {"view_channel": True}])
async def test_permit_does_not_lift_a_ban_set_by_an_admin(db, denied):
    server = Server(db, category_overwrites=[(GUEST, 1, {}, denied)])
    await server.enter_lobby()
    interaction = server.interaction()
    await VoiceMasterCog.voice_permit.callback(server.cog, interaction, server.guild.get_member(GUEST))
    assert "Admin" in interaction.text and not server.can(GUEST, "connect")


@pytest.mark.asyncio
async def test_transfer_keeps_mutes_and_restores_the_category_for_the_old_owner(db):
    server = Server(db, bot_permissions=VOICE_ADMIN, category_overwrites=[
        (OWNER, 1, {}, MUTED), (GUEST, 1, {"stream": True}, {**MUTED, "move_members": True})])
    await server.enter_lobby()
    server.join(GUEST, TEMP)
    old, new = server.guild.get_member(OWNER), server.guild.get_member(GUEST)
    await VoiceMasterCog.voice_transfer.callback(server.cog, server.interaction(), new)
    current = server.guild.get_channel(TEMP)
    assert current.overwrites_for(old) == discord.PermissionOverwrite(speak=False)
    # Move Members hat ein Admin dieser Person ausdrücklich verboten.
    assert current.overwrites_for(new) == discord.PermissionOverwrite(
        speak=False, stream=True, move_members=False, view_channel=True, connect=True)
    await VoiceMasterCog.voice_transfer.callback(server.cog, server.interaction(GUEST), old)
    assert server.guild.get_channel(TEMP).overwrites_for(new) == server.guild.get_channel(CATEGORY).overwrites_for(new)


@pytest.mark.asyncio
async def test_new_owner_does_not_get_rights_an_admin_took_from_them(db):
    server = Server(db, category_overwrites=[(OWNER, 1, {}, {"move_members": True})])
    await server.enter_lobby()
    assert server.can(OWNER, "connect") and not server.can(OWNER, "move_members")


@pytest.mark.asyncio
async def test_transfer_removes_the_old_owners_entry_if_the_category_has_none(db):
    server = Server(db)
    await server.enter_lobby()
    server.join(GUEST, TEMP)
    await VoiceMasterCog.voice_transfer.callback(server.cog, server.interaction(), server.guild.get_member(GUEST))
    assert server.guild.get_member(OWNER) not in server.guild.get_channel(TEMP).overwrites


@pytest.mark.asyncio
async def test_claim_does_not_let_a_banned_owner_back_in(db):
    server = Server(db)
    await server.enter_lobby()
    owner, current = server.guild.get_member(OWNER), server.guild.get_channel(TEMP)
    await current.set_permissions(owner, overwrite=discord.PermissionOverwrite(connect=False))  # durch einen Admin
    server.join(OWNER, None)
    server.join(GUEST, TEMP)
    await server.cog.claim_channel(server.interaction(GUEST))
    assert db.get_temp_voice_channel(TEMP)["owner_id"] == GUEST and not server.can(OWNER, "connect")


@pytest.mark.asyncio
async def test_connection_error_during_transfer_keeps_the_owner_and_is_answered(db):
    server = Server(db)
    await server.enter_lobby()
    server.join(GUEST, TEMP)
    server.http.edit_channel_permissions.side_effect = aiohttp.ServerDisconnectedError()
    interaction = server.interaction()
    await VoiceMasterCog.voice_transfer.callback(server.cog, interaction, server.guild.get_member(GUEST))
    assert db.get_temp_voice_channel(TEMP)["owner_id"] == OWNER and interaction.kinds == ["defer", "followup"]


# --- Abschalten ------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [http_error(403, discord.Forbidden), http_error(503), aiohttp.ServerDisconnectedError()])
async def test_disable_works_even_if_the_lobby_cannot_be_deleted(db, error):
    server = Server(db)
    server.http.delete_channel.side_effect = error
    server.guild.owner_id = OWNER
    interaction = server.interaction()
    await VoiceMasterCog.voice_disable.callback(server.cog, interaction, True)
    assert db.get_voice_config(GUILD_ID) == {"enabled": False, "lobby_id": LOBBY, "category_id": CATEGORY}
    assert "deaktiviert" in interaction.text and "nicht löschen" in interaction.text


@pytest.mark.asyncio
@pytest.mark.parametrize("gone", [False, True])
async def test_disable_forgets_the_deleted_lobby(db, gone):
    server = Server(db)
    if gone:
        server.http.delete_channel.side_effect = http_error(404, discord.NotFound)
    server.guild.owner_id = OWNER
    interaction = server.interaction()
    await VoiceMasterCog.voice_disable.callback(server.cog, interaction, True)
    assert db.get_voice_config(GUILD_ID) == {"enabled": False, "lobby_id": None, "category_id": CATEGORY}
    assert "nicht löschen" not in interaction.text
