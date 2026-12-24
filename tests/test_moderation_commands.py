"""Honeypot, /say, /purge und die Regeln für Verwarnungen."""
from __future__ import annotations

import re
from types import SimpleNamespace

import discord
import pytest

from cogs.moderation import ModerationCog
from db import Database
from discord_stubs import (
    BOT_ID, GUILD_ID, Interaction, channel, http_error, make_guild, make_thread, member, role,
)

OWNER, CHIEF, MOD, USER, GONE = 1, 40, 41, 42, 77
CHIEF_ROLE, MOD_ROLE, OPEN_ROLE, CLOSED_ROLE = 13, 12, 11, 10
TEXT, TARGET, THREAD = 300, 301, 400
MOD_PERMISSIONS = discord.Permissions(manage_messages=True, moderate_members=True)


class Server:
    def __init__(self, db, *, target_overwrites=()):
        self.guild = make_guild(
            [role(CHIEF_ROLE, 4, MOD_PERMISSIONS), role(MOD_ROLE, 3, MOD_PERMISSIONS),
             role(OPEN_ROLE, 2, mentionable=True), role(CLOSED_ROLE, 1)],
            [member(BOT_ID), member(OWNER), member(CHIEF, CHIEF_ROLE), member(MOD, MOD_ROLE), member(USER)],
            [channel(TEXT), channel(TARGET, overwrites=target_overwrites)],
        )
        self.thread = make_thread(self.guild, THREAD, TEXT, private=False)
        self.http = self.guild._state.http
        self.sent: list[tuple[int, str, dict]] = []
        self.db = db
        self.cog = ModerationCog(SimpleNamespace(
            db=db, user=SimpleNamespace(id=BOT_ID), get_cog=lambda _name: None
        ))

    def interaction(self, uid=MOD, where=TEXT):
        return Interaction(self.guild.get_member(uid), self.guild, self.guild.get_channel_or_thread(where))

    async def run(self, command, *args, uid=MOD, where=TEXT):
        interaction = self.interaction(uid, where)
        await getattr(ModerationCog, command).callback(self.cog, interaction, *args)
        return interaction

    async def write(self, where, content="hi", *, mention_everyone=False, error=None):
        """Lässt USER schreiben und meldet, ob die Nachricht gelöscht wurde."""
        deleted = []

        async def delete():
            if error:
                raise error
            deleted.append(content)
        await self.cog.on_message(SimpleNamespace(
            is_system=lambda: False,
            id=1, guild=self.guild, author=self.guild.get_member(USER), content=content,
            channel=self.guild.get_channel_or_thread(where), mention_everyone=mention_everyone, delete=delete,
        ))
        return bool(deleted)

    async def say(self, monkeypatch, *args, error=None, **where):
        async def send(channel, text, *, allowed_mentions):
            if error:
                raise error
            self.sent.append((channel.id, text, allowed_mentions.to_dict()))
        for target in (discord.TextChannel, discord.Thread):
            monkeypatch.setattr(target, "send", send)
        return await self.run("say", *args, **where)

    def warn(self, uid, reason="Spam"):
        return self.db.add_warning(GUILD_ID, uid, CHIEF, reason)["id"]

    def summaries(self):
        return [entry["summary"] for entry in self.db.list_audit_log(GUILD_ID)]


@pytest.fixture
def db(tmp_path):
    database = Database(str(tmp_path / "bot.db"))
    yield database
    database.close()


# --- AutoMod und Honeypot -----------------------------------------------------

@pytest.mark.asyncio
async def test_automod_also_trusts_the_ping_flag_of_discord(db):
    server = Server(db)
    db.set_automod_enabled(GUILD_ID, True)
    assert await server.write(TEXT, "Hallo@everyone", mention_everyone=True)
    assert not await server.write(TEXT, "Hallo zusammen")
    db.set_automod_mass_mentions(GUILD_ID, False)
    assert not await server.write(TEXT, "Achtung @everyone", mention_everyone=True)


@pytest.mark.asyncio
async def test_honeypot_add_says_when_automod_is_off(db):
    server = Server(db)
    text = (await server.run("automod_honeypot_add", server.guild.get_channel(TEXT))).text
    assert "AutoMod ist aus" in text and "/automod enabled" in text
    db.set_automod_enabled(GUILD_ID, True)
    text = (await server.run("automod_honeypot_add", server.guild.get_channel(TEXT))).text
    assert "AutoMod ist aus" not in text and "<#300>" in text


@pytest.mark.asyncio
async def test_honeypot_covers_threads_of_the_channel(db):
    server = Server(db)
    db.set_automod_enabled(GUILD_ID, True)
    db.add_automod_honeypot_channel(GUILD_ID, TEXT)
    assert await server.write(THREAD)
    assert server.http.ban.await_args.args[0] == USER
    assert not await server.write(TARGET)


@pytest.mark.asyncio
@pytest.mark.parametrize("ban, seconds, delete_error, ban_error, expected", [
    (False, 0, None, None, "Nachricht von user42 gelöscht."),
    (False, 0, http_error(404, discord.NotFound), None, "Nachricht von user42 gelöscht."),
    (False, 0, http_error(403, discord.Forbidden), None, "Nachricht von user42 konnte nicht gelöscht werden."),
    (True, 7200, http_error(500), None, "user42 gebannt; Nachrichten der letzten 2h gelöscht."),
    (True, 0, None, None, "user42 gebannt; Nachricht gelöscht."),
    (True, 0, http_error(500), None, "user42 gebannt; Nachricht konnte nicht gelöscht werden."),
    (True, 7200, None, http_error(403, discord.Forbidden), "Nachricht von user42 gelöscht, Ban fehlgeschlagen."),
    (True, 7200, http_error(500), http_error(500),
     "Nachricht von user42 konnte nicht gelöscht werden, Ban fehlgeschlagen."),
])
async def test_honeypot_log_names_the_real_result(db, ban, seconds, delete_error, ban_error, expected):
    server = Server(db)
    db.set_automod_enabled(GUILD_ID, True)
    db.set_automod_honeypot(GUILD_ID, channel_ids=[TEXT], ban=ban, delete_seconds=seconds)
    server.http.ban.side_effect = ban_error
    await server.write(TEXT, error=delete_error)
    assert server.summaries() == [f"Honeypot: {expected}"]


# --- /say ---------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("denied", [{"send_messages": True}, {"manage_messages": True}, {"view_channel": True}])
async def test_say_checks_the_target_channel(db, monkeypatch, denied):
    server = Server(db, target_overwrites=[(MOD, 1, {}, denied)])
    target = server.guild.get_channel(TARGET)
    interaction = await server.say(monkeypatch, "Hallo", target)
    assert server.sent == [] and interaction.text.startswith("⛔") and "<#301>" in interaction.text
    await server.say(monkeypatch, "Hallo\\nWelt", None)
    # Das Recht muss nur im Zielchannel vorliegen, nicht dort, wo der Command läuft.
    await server.say(monkeypatch, "Hallo", server.guild.get_channel(TEXT), where=TARGET)
    assert [(where, text) for where, text, _mentions in server.sent] == [(TEXT, "Hallo\nWelt"), (TEXT, "Hallo")]


@pytest.mark.asyncio
async def test_say_needs_the_thread_permission_inside_a_thread(db, monkeypatch):
    server = Server(db)
    assert (await server.say(monkeypatch, "Hallo", None, where=THREAD)).text.startswith("⛔")
    server.guild.default_role._permissions |= discord.Permissions(send_messages_in_threads=True).value
    assert (await server.say(monkeypatch, "Hallo", None, where=THREAD)).text.startswith("✅")
    assert [where for where, _text, _mentions in server.sent] == [THREAD]


@pytest.mark.asyncio
async def test_say_only_mentions_what_the_member_may_mention(db, monkeypatch):
    server = Server(db)
    text = f"@everyone <@&{OPEN_ROLE}> <@&{CLOSED_ROLE}>"
    await server.say(monkeypatch, text, None)
    await server.say(monkeypatch, text, None, uid=OWNER)
    assert [mentions for _where, _text, mentions in server.sent] == [
        {"parse": ["users"], "roles": [OPEN_ROLE]}, {"parse": ["users"], "roles": [OPEN_ROLE, CLOSED_ROLE]},
    ]


@pytest.mark.asyncio
async def test_say_reports_errors_and_limits_the_length(db, monkeypatch):
    server = Server(db)
    text = next(param for param in ModerationCog.say.parameters if param.name == "text")
    assert (text.min_value, text.max_value) == (1, 2000)
    for error in (http_error(400), http_error(403, discord.Forbidden)):
        assert (await server.say(monkeypatch, "\\n", None, error=error)).text.startswith("⚠️")


# --- /purge -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_purge_writes_an_audit_entry(db, monkeypatch):
    server = Server(db)
    messages = [object()] * 3

    async def purge(self, **_kwargs):
        return messages
    monkeypatch.setattr(discord.TextChannel, "purge", purge)

    await server.run("purge", 5, server.guild.get_member(USER))
    messages = []
    await server.run("purge", 5)
    [entry] = db.list_audit_log(GUILD_ID)
    assert (entry["category"], entry["event_type"]) == ("messages", "purge")
    assert (entry["actor_id"], entry["target_id"], entry["channel_id"]) == (MOD, USER, TEXT)
    assert entry["summary"] == "🧹 **user41** löschte **3** Nachricht(en) von **user42** in <#300>"


# --- Verwarnungen -------------------------------------------------------------

@pytest.mark.asyncio
async def test_warning_commands_answer_discord_before_slow_work(db, monkeypatch):
    server = Server(db)
    user = server.guild.get_member(USER)
    seen = []

    async def log(*_args, **_kwargs):
        seen.append(list(interaction.kinds))

    async def send(self, **_kwargs):
        seen.append(list(interaction.kinds))
    monkeypatch.setattr(server.cog, "_log_moderation_action", log)
    monkeypatch.setattr(discord.Member, "send", send)

    for command, args in (("warn_add", (user, "Spam")), ("warn_remove", (1,)), ("warn_clear", (user,))):
        if command == "warn_clear":
            server.warn(USER)
        interaction = server.interaction()
        await getattr(ModerationCog, command).callback(server.cog, interaction, *args)
        assert interaction.kinds == ["defer", "followup"] and interaction.text.startswith("✅")
        assert all(kwargs["ephemeral"] for _kind, _text, kwargs in interaction.sent)
    assert seen == [["defer"]] * 4


@pytest.mark.asyncio
async def test_warn_list_shows_long_warnings_completely(db):
    server = Server(db)
    ids = [server.warn(USER, f"{number}" * 1000) for number in range(1, 10)]
    interaction = await server.run("warn_list", server.guild.get_member(USER))
    embeds = [kwargs["embed"] for _kind, _text, kwargs in interaction.sent]
    assert interaction.kinds == ["send"] + ["followup"] * (len(embeds) - 1)
    assert all(len(embed) <= 6000 and len(embed.description) <= 4096 for embed in embeds)
    text = "\n\n".join(embed.description for embed in embeds)
    assert re.findall(r"\*\*#(\d+)\*\*", text) == [str(warning) for warning in reversed(ids)]
    assert all(str(number) * 1000 in text for number in range(1, 10))
    assert "9 Verwarnung" in embeds[-1].footer.text


@pytest.mark.asyncio
@pytest.mark.parametrize("uid, target, allowed", [
    (MOD, USER, True), (MOD, GONE, True), (MOD, MOD, False), (MOD, CHIEF, False), (MOD, OWNER, False),
    (CHIEF, MOD, True), (CHIEF, CHIEF, False), (OWNER, CHIEF, True), (OWNER, OWNER, True),
])
async def test_removing_warnings_follows_the_role_hierarchy(db, uid, target, allowed):
    server = Server(db)
    warning = server.warn(target)
    # Wer den Server verlassen hat, kommt von Discord als User ohne Rollen.
    user = server.guild.get_member(target) or SimpleNamespace(id=target, mention=f"<@{target}>")
    for command, argument in (("warn_remove", warning), ("warn_clear", user)):
        if not db.list_warnings(GUILD_ID, target):
            server.warn(target)
        interaction = await server.run(command, argument, uid=uid)
        assert interaction.text.startswith("✅" if allowed else "⛔")
        assert bool(db.list_warnings(GUILD_ID, target)) is not allowed
    assert len(server.summaries()) == (2 if allowed else 0)


@pytest.mark.asyncio
async def test_unknown_warning_id_is_reported(db):
    server = Server(db)
    assert "keine Verwarnung" in (await server.run("warn_remove", 99)).text


@pytest.mark.asyncio
async def test_warnings_of_former_members_can_be_selected():
    former = discord.Object(GONE)
    for command in (ModerationCog.warn_list, ModerationCog.warn_clear):
        # discord.Member als Typ würde Ausgetretene schon vor dem Command ablehnen.
        assert await command._params["user"].transform(Interaction(user=None), former) is former
