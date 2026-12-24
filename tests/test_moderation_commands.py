"""Honeypot, /say, /purge und die Regeln für Verwarnungen."""
from __future__ import annotations

import asyncio
import re
from datetime import timedelta
from types import SimpleNamespace

import aiohttp
import discord
import pytest

from cogs import audit
from cogs.audit import AuditCog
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


@pytest.mark.asyncio
async def test_purge_accepts_people_who_left_the_server():
    former = discord.Object(GONE)
    assert await ModerationCog.purge._params["user"].transform(Interaction(user=None), former) is former


# --- Ein Ereignis, ein Eintrag ------------------------------------------------

LOGS = 302


class Live:
    """Beide Cogs mit echtem Purge. Der Server meldet jede Löschung wie Discord als Ereignis."""

    def __init__(self, db, monkeypatch):
        self.db = db
        self.guild = make_guild(
            [role(CHIEF_ROLE, 4, MOD_PERMISSIONS), role(MOD_ROLE, 3, MOD_PERMISSIONS)],
            [member(BOT_ID), member(OWNER), member(MOD, MOD_ROLE), member(USER)],
            [channel(TEXT), channel(TARGET), channel(LOGS)],
        )
        make_thread(self.guild, THREAD, TEXT)
        self.audit = AuditCog(SimpleNamespace(db=db, get_guild=lambda _gid: self.guild))
        self.cog = ModerationCog(SimpleNamespace(
            db=db, user=SimpleNamespace(id=BOT_ID), get_cog={"AuditCog": self.audit}.get))
        self.http = self.guild._state.http
        self.posted = []
        self.tasks = []
        db.set_audit_channel(GUILD_ID, LOGS)
        db.set_automod_enabled(GUILD_ID, True)
        monkeypatch.setattr(audit, "UNKNOWN_DELETE_WAIT", 0.01)

        async def send(target, content=None, *, embed=None, **_kwargs):
            self.posted.append(embed)
        monkeypatch.setattr(discord.abc.Messageable, "send", send)

    def message(self, number=0, *, content="Hallo", where=TEXT, author=USER, age_days=0):
        moment = discord.utils.utcnow() - timedelta(days=age_days)
        mid = discord.utils.time_snowflake(moment) + number
        data = {
            "id": str(mid), "type": 0, "content": content, "author": member(author)["user"], "embeds": [],
            "attachments": [], "edited_timestamp": None, "pinned": False, "mention_everyone": False, "tts": False,
            "mentions": [], "mention_roles": [], "timestamp": moment.isoformat(), "channel_id": str(where), "flags": 0,
        }
        message = discord.Message(state=self.guild._state, channel=self.guild.get_channel_or_thread(where), data=data)
        message.author = self.guild.get_member(author)
        return message

    def event(self, coroutine):
        self.tasks.append(asyncio.ensure_future(coroutine))

    def gone(self, message, cached=True):
        """Discord meldet eine einzelne Löschung."""
        self.event(self.audit.on_raw_message_delete(SimpleNamespace(
            message_id=message.id, channel_id=message.channel.id, guild_id=GUILD_ID,
            cached_message=message if cached else None)))
        if cached:
            self.event(self.audit.on_message_delete(message))

    def gone_in_bulk(self, messages, where=TEXT, unknown=0):
        self.event(self.audit.on_raw_bulk_message_delete(SimpleNamespace(
            message_ids={m.id for m in messages} | set(range(unknown)), channel_id=where, guild_id=GUILD_ID,
            cached_messages=list(messages))))

    def history(self, messages, *, cached=True, fail_after=None, error=None):
        """Der Channel enthält diese Nachrichten. Nach ``fail_after`` Löschungen kommt ``error``."""
        async def history(_channel, limit=None, **_kwargs):
            for message in messages[:limit]:
                yield message
        discord.TextChannel.history = history
        deleted = []

        async def single(_channel_id, message_id, **_kwargs):
            if fail_after is not None and len(deleted) >= fail_after:
                raise error
            deleted.append(message_id)
            self.gone(next(m for m in messages if m.id == message_id), cached)
            await asyncio.sleep(0)

        async def bulk(_channel_id, ids, **_kwargs):
            if fail_after is not None and len(deleted) >= fail_after:
                raise error
            deleted.extend(ids)
            self.gone_in_bulk([m for m in messages if m.id in ids])
        self.http.delete_message.side_effect, self.http.delete_messages.side_effect = single, bulk

    async def purge(self, amount, user=None, where=TEXT):
        interaction = Interaction(self.guild.get_member(MOD), self.guild, self.guild.get_channel_or_thread(where))
        await ModerationCog.purge.callback(self.cog, interaction, amount, user)
        return interaction

    async def settled(self):
        """Alle Ereignisse abwarten, dann (Typ, Akteur) der Einträge vom ältesten zum neuesten."""
        while self.tasks:
            await asyncio.gather(*self.tasks[:]), self.tasks.clear()
        return [(e["event_type"], e["actor_id"]) for e in reversed(self.db.list_audit_log(GUILD_ID))]


@pytest.fixture
def live(db, monkeypatch):
    monkeypatch.setattr(discord.TextChannel, "history", None)
    return Live(db, monkeypatch)


@pytest.mark.asyncio
@pytest.mark.parametrize("age_days,cached,amount", [(0, True, 5), (0, True, 1), (20, True, 5), (20, False, 5)])
async def test_purge_is_logged_once_and_names_the_moderator(live, age_days, cached, amount):
    live.history([live.message(number, age_days=age_days) for number in range(8)], cached=cached)
    assert "**%d**" % amount in (await live.purge(amount)).text
    assert await live.settled() == [("purge", MOD)]
    assert [embed.description for embed in live.posted] == [
        f"🧹 **user41** löschte **{amount}** Nachricht(en) in <#300>"]


@pytest.mark.asyncio
async def test_deletions_that_are_not_part_of_the_purge_are_still_logged(live):
    messages = [live.message(number) for number in range(4)]
    live.history(messages)
    await live.purge(2)
    live.gone(messages[3])
    live.gone_in_bulk([messages[2]], unknown=3)
    assert sorted(kind for kind, _actor in await live.settled()) == ["message_bulk_delete", "message_delete", "purge"]
    assert len(live.posted) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("author", [USER, BOT_ID])
@pytest.mark.parametrize("error", [http_error(500), http_error(403, discord.Forbidden), aiohttp.ServerDisconnectedError()])
async def test_interrupted_purge_logs_what_was_really_deleted(live, error, author):
    messages = [live.message(number, age_days=20, author=author) for number in range(6)]
    live.history(messages, fail_after=2, error=error)
    assert (await live.purge(5)).text.startswith("⚠️")
    assert await live.settled() == [("purge", MOD)]
    assert "**2**" in live.posted[0].description
    # Der Rest gilt nicht mehr als Löschung des Bots. Nachrichten von Bots meldet das Log einzeln nie.
    live.gone(messages[4])
    assert [kind for kind, _actor in await live.settled()] == ["purge", "message_delete"][:1 + (author == USER)]


@pytest.mark.asyncio
async def test_failed_purge_is_not_logged(live):
    live.history([live.message(number) for number in range(3)], fail_after=0, error=http_error(403, discord.Forbidden))
    await live.purge(3)
    assert await live.settled() == [] and live.posted == []


async def spam(live, *messages):
    await asyncio.gather(*(live.cog.on_message(message) for message in messages))


@pytest.mark.asyncio
async def test_automod_is_logged_once_and_names_the_bot(live):
    message = live.message(content="@everyone geheim")
    live.history([message])
    await spam(live, message)
    assert await live.settled() == [("automod_delete", BOT_ID)]
    assert len(live.posted) == 1 and "geheim" in str(live.posted[0].to_dict())


@pytest.mark.asyncio
@pytest.mark.parametrize("error,expected", [
    (http_error(403, discord.Forbidden), []), (http_error(500), []),
    (http_error(404, discord.NotFound), [("automod_delete", BOT_ID)]),  # ein anderer Bot war schneller
])
async def test_automod_only_claims_messages_that_are_gone(live, error, expected):
    message = live.message(content="@everyone")
    live.history([message], fail_after=0, error=error)
    await spam(live, message)
    assert await live.settled() == expected
    live.gone(message)
    assert await live.settled() == (expected or [("message_delete", USER)])


@pytest.mark.asyncio
@pytest.mark.parametrize("ban", [True, False])
async def test_switched_off_messages_category_stays_silent(live, ban):
    live.db.set_audit_setting(GUILD_ID, "messages", False)
    messages = [live.message(1, content="@everyone geheim"), live.message(2, content="geheim", where=TARGET)]
    live.history(messages)
    live.db.set_automod_honeypot(GUILD_ID, channel_ids=[TARGET], ban=ban, delete_seconds=0)
    await spam(live, *messages)
    await live.purge(1)
    assert await live.settled() == ([("honeypot_ban", BOT_ID)] if ban else [])
    assert len(live.posted) == ban and "geheim" not in str([embed.to_dict() for embed in live.posted])
    assert "geheim" not in str(live.db.list_audit_log(GUILD_ID))


@pytest.mark.asyncio
async def test_text_from_private_threads_stays_out_of_automod_reports(live):
    messages = [live.message(1, content="@everyone geheim", where=THREAD)]
    live.history(messages)
    await spam(live, *messages)
    assert await live.settled() == [("automod_delete", BOT_ID)]
    assert "geheim" not in str(live.db.list_audit_log(GUILD_ID)) + str(live.posted[0].to_dict())


def honeypot(live, *, error=None, lost_answer=None, seconds=3600):
    """Der Ban löst bei Discord Ban, Austritt und das Löschen älterer Nachrichten aus.

    Bei ``error`` lehnt Discord ihn ab, bei ``lost_answer`` klappt er und nur die Antwort fehlt.
    """
    live.db.set_automod_honeypot(GUILD_ID, channel_ids=[TARGET], ban=True, delete_seconds=seconds)
    user, older = live.guild.get_member(USER), [live.message(number, content="alt") for number in range(50, 53)]

    async def ban(*_args, **_kwargs):
        await asyncio.sleep(0)
        if error:
            raise error
        live.event(live.audit.on_member_ban(live.guild, user))
        live.event(live.audit.on_member_remove(user))
        if seconds:
            live.gone_in_bulk(older)
            live.gone(older[0])
        if lost_answer:
            await asyncio.gather(*live.tasks)
            raise lost_answer
    live.http.ban.side_effect = ban
    messages = [live.message(number, content="Spam", where=TARGET) for number in range(3)]
    live.history(messages)
    return messages


@pytest.mark.asyncio
async def test_honeypot_ban_is_one_entry_even_for_several_messages(live):
    await spam(live, *honeypot(live))
    assert await live.settled() == [("honeypot_ban", BOT_ID)]
    assert len(live.posted) == 1 and live.http.ban.await_count == 1
    assert live.http.delete_message.await_count == 3


@pytest.mark.asyncio
async def test_failed_honeypot_ban_logs_every_message(live):
    await spam(live, *honeypot(live, error=http_error(403, discord.Forbidden)))
    assert await live.settled() == [("honeypot_delete", BOT_ID)] * 3
    assert all("Ban fehlgeschlagen" in embed.description for embed in live.posted)
    # Bannt danach jemand von Hand, ist das ein eigenes Ereignis.
    live.event(live.audit.on_member_ban(live.guild, live.guild.get_member(USER)))
    assert (await live.settled())[-1][0] == "member_ban"


@pytest.mark.asyncio
@pytest.mark.parametrize("lost_answer", [http_error(503, discord.DiscordServerError), aiohttp.ServerDisconnectedError()])
async def test_honeypot_ban_counts_even_if_the_answer_of_discord_is_lost(live, lost_answer):
    await spam(live, *honeypot(live, lost_answer=lost_answer))
    assert await live.settled() == [("honeypot_ban", BOT_ID)]
    assert "user42 gebannt" in live.posted[0].description and live.http.ban.await_count == 1


@pytest.mark.asyncio
async def test_lost_answer_after_an_earlier_ban_is_not_mistaken_for_a_new_one(live):
    """Das Ereignis zum ersten Ban sagt nichts darüber, ob der zweite geklappt hat."""
    await spam(live, honeypot(live)[0])
    await live.settled()
    await live.audit.on_member_unban(live.guild, live.guild.get_member(USER))
    await spam(live, honeypot(live, error=http_error(500))[1])
    assert [kind for kind, _actor in await live.settled()] == ["honeypot_ban", "member_unban", "honeypot_delete"]


@pytest.mark.asyncio
async def test_messages_that_a_moderator_removes_after_the_ban_are_logged(live):
    await spam(live, *honeypot(live, seconds=0))
    live.gone(live.message(70, content="Spam"))
    assert [kind for kind, _actor in await live.settled()] == ["honeypot_ban", "message_delete"]


@pytest.mark.asyncio
async def test_person_who_was_unbanned_again_can_be_caught_again(live):
    messages = honeypot(live)
    await spam(live, messages[0])
    await live.audit.on_member_unban(live.guild, live.guild.get_member(USER))
    await spam(live, messages[1])
    assert [kind for kind, _actor in await live.settled()] == ["honeypot_ban", "member_unban", "honeypot_ban"]


@pytest.mark.asyncio
async def test_honeypot_without_the_members_category_still_logs_the_messages(live):
    live.db.set_audit_setting(GUILD_ID, "members", False)
    await spam(live, *honeypot(live))
    entries = await live.settled()
    assert entries.count(("honeypot_delete", BOT_ID)) == 3 and "gebannt" not in str(live.db.list_audit_log(GUILD_ID))
    # Was der Ban sonst noch löscht, steht hier in keinem anderen Eintrag.
    assert {kind for kind, _actor in entries} == {"honeypot_delete", "message_delete", "message_bulk_delete"}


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
