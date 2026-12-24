"""Server-Audit-Log — protokolliert Ereignisse in die DB und (optional) live in
einen Channel. Jede Kategorie ist im Webpanel einzeln ein-/ausschaltbar.

Kategorien:
  messages  — Nachrichten gelöscht/bearbeitet
  voice     — Voice betreten/verlassen/gewechselt
  members   — Join/Leave/Ban/Unban
  roles     — Rollen vergeben/entfernt, Nickname-Änderungen, Rollen erstellt/gelöscht
  channels  — Channels erstellt/gelöscht

Benötigt Members- & Message-Content-Intent (in bot.py aktiviert).
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time

import aiohttp
import discord
from discord.ext import commands

from cogs.replies import EMBED_TEXT_LIMIT, fit_lines
from db import Database

logger = logging.getLogger("oaken-tower-bot")

# Kategorie-Key -> (Anzeigename, Embed-Farbe)
CATEGORIES: dict[str, tuple[str, int]] = {
    "messages": ("Nachrichten", 0x5865F2),
    "voice": ("Voice", 0x2ECC71),
    "members": ("Mitglieder", 0x3498DB),
    "roles": ("Rollen & Nicknames", 0xF1C40F),
    "channels": ("Channels", 0x9B59B6),
}

MAX_CONTENT = 900  # Inhalt im Log kürzen
MAX_BULK_LINE = 150  # je Nachricht in der Übersicht einer Massenlöschung
EDIT_CONTEXT = 20  # bei langen Texten so viele Zeichen vor der ersten Änderung zeigen
UNKNOWN_DELETE_WAIT = 3.0  # Sekunden, um einzelne Löschungen zusammenzufassen
OWN_EVENT_WAIT = 60.0  # so lange darf das Ereignis zu einer eigenen Aktion auf sich warten lassen


def _clip(text: str | None) -> str | None:
    if not text:
        return None
    return text if len(text) <= MAX_CONTENT else text[:MAX_CONTENT] + " …"


def _edit_detail(before: str, after: str) -> str:
    """Alter und neuer Text, einzeln gekürzt, damit ein langer alter den neuen nicht verdrängt."""
    limit = (MAX_CONTENT - len("Vorher: \nNachher: ")) // 2
    start = 0
    if max(len(before), len(after)) > limit:
        start = max(0, len(os.path.commonprefix([before, after])) - EDIT_CONTEXT)

    def part(text: str) -> str:
        text = f"… {text[start:]}" if start else text
        return (text if len(text) <= limit else f"{text[:limit - 2]} …") or "—"

    return f"Vorher: {part(before)}\nNachher: {part(after)}"


def logged_text(message: discord.Message, text: str | None = None) -> str | None:
    """Was das Audit-Log vom Text einer Nachricht zeigt (``text`` ersetzt dabei ihren Inhalt).

    Private Threads (Tickets) bleiben privat: Im Audit-Channel lesen auch Leute mit, die den
    Thread nicht sehen dürfen. Kennt der Bot den Channel nicht, gilt vorsichtshalber dasselbe.
    """
    if getattr(message.channel, "type", None) in (None, discord.ChannelType.private_thread):
        return Database.AUDIT_HIDDEN_TEXT
    return message.content if text is None else text


class OwnActions:
    """Nachrichten und Mitglieder, die der Bot gerade selbst löscht oder bannt.

    Discord meldet auch das als Ereignis, aber ohne zu sagen, wer es ausgelöst hat. Das weiß nur
    der Teil des Bots, der es tut. Er schreibt den einen Eintrag, und das Ereignis bleibt still.
    """

    def __init__(self) -> None:
        self._until: dict[object, float] = {}

    def start(self, key: object) -> None:
        """Vor der Aktion aufrufen, denn das Ereignis kann vor der Antwort von Discord kommen."""
        now = time.monotonic()
        self._until = {known: end for known, end in self._until.items() if end > now}
        self._until[key] = math.inf  # 100 alte Nachrichten einzeln zu löschen kann Minuten dauern

    def finish(self, *keys: object) -> None:
        """Aktion ist durch. Ihr Ereignis kann noch unterwegs sein."""
        end = time.monotonic() + OWN_EVENT_WAIT
        self._until.update({key: end for key in keys if key in self._until})

    def cancel(self, *keys: object) -> int:
        """Aktion ist gescheitert. Gibt zurück, zu wie vielen das Ereignis trotzdem schon da war."""
        return sum(self._until.pop(key, None) is None for key in keys)

    def covers(self, key: object) -> bool:
        return self._until.get(key, 0.0) > time.monotonic()

    def take(self, key: object) -> bool:
        """Wie ``covers``, aber nur für ein einziges Ereignis."""
        covered = self.covers(key)
        self._until.pop(key, None)
        return covered


class AuditCog(commands.Cog):
    """Schreibt Audit-Einträge in die DB und postet sie optional in einen Channel."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.db = bot.db  # type: ignore[attr-defined]
        self._unknown_deletes: dict[tuple[int, int], int] = {}
        self.own_actions = OwnActions()

    def _part_of_own_ban(self, guild: discord.Guild, user: discord.abc.User) -> bool:
        """True, wenn der Bot diese Person gebannt hat und der Ban dabei ihre Nachrichten löscht.

        Ohne die Kategorie Mitglieder gibt es zum Ban keinen Eintrag, der das mit abdeckt.
        """
        return self.own_actions.covers(("ban_messages", guild.id, user.id)) and self.db.is_audit_enabled(
            guild.id, "members"
        )

    async def _log(
        self, guild: discord.Guild, category: str, event_type: str, summary: str,
        *, actor: discord.abc.User | None = None, target: discord.abc.User | None = None,
        channel: discord.abc.Snowflake | None = None, detail: str | None = None,
    ) -> None:
        if guild is None or not self.db.is_audit_enabled(guild.id, category):
            return
        self.db.add_audit_log(
            guild.id, category, event_type, summary,
            actor_id=actor.id if actor else None,
            target_id=target.id if target else None,
            channel_id=channel.id if channel else None,
            detail=detail,
        )
        chan_id = self.db.get_audit_channel(guild.id)
        if not chan_id:
            return
        ch = guild.get_channel_or_thread(chan_id)
        if not isinstance(ch, (discord.TextChannel, discord.Thread)):
            return
        label, color = CATEGORIES.get(category, (category, 0x95A5A6))
        embed = discord.Embed(
            description=summary[:EMBED_TEXT_LIMIT], color=color, timestamp=discord.utils.utcnow()
        )
        embed.set_author(name=label)
        if detail:
            embed.add_field(name="Details", value=_clip(detail) or "—", inline=False)
        try:
            await ch.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except (discord.HTTPException, aiohttp.ClientError, OSError):
            # Der Eintrag ist gespeichert. Der Befehl, der ihn auslöst, soll nicht daran scheitern.
            logger.warning("Audit: konnte nicht in Channel %s posten.", chan_id)

    async def log(
        self, guild: discord.Guild, category: str, event_type: str, summary: str,
        *, actor: discord.abc.User | None = None, target: discord.abc.User | None = None,
        channel: discord.abc.GuildChannel | None = None, detail: str | None = None,
    ) -> None:
        """Öffentliche Schnittstelle für Cogs: DB-Eintrag plus Live-Channel-Embed."""
        await self._log(
            guild,
            category,
            event_type,
            summary,
            actor=actor,
            target=target,
            channel=channel,
            detail=detail,
        )

    # --- Nachrichten ----------------------------------------------------------

    @commands.Cog.listener()
    async def on_message_delete(self, message: discord.Message) -> None:
        if message.guild is None:
            return
        # Zuerst abhaken, auch bei Bots: /purge zählt nach einem Abbruch, welche Ereignisse kamen.
        if self.own_actions.take(message.id) or message.author.bot:
            return
        if self._part_of_own_ban(message.guild, message.author):
            return
        await self._log(
            message.guild, "messages", "message_delete",
            f"🗑️ Nachricht von **{message.author}** in {message.channel.mention} gelöscht",
            actor=message.author, channel=message.channel, detail=_clip(logged_text(message)),
        )

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        """Nachrichten, die der Bot nicht im Cache hat. Den Rest meldet on_message_delete."""
        guild = self.bot.get_guild(payload.guild_id) if payload.guild_id else None
        if guild is None or payload.cached_message is not None or self.own_actions.take(payload.message_id):
            return
        # Andere Bots löschen Nachrichten älter als 14 Tage einzeln. Damit daraus ein Eintrag
        # wird, wartet das erste Ereignis ab, bis in dem Channel nichts mehr nachkommt.
        key = (guild.id, payload.channel_id)
        self._unknown_deletes[key] = self._unknown_deletes.get(key, 0) + 1
        if self._unknown_deletes[key] > 1:
            return
        count = 0
        while count != self._unknown_deletes[key]:
            count = self._unknown_deletes[key]
            await asyncio.sleep(UNKNOWN_DELETE_WAIT)
        del self._unknown_deletes[key]
        what = "Nachricht" if count == 1 else f"{count} Nachrichten"
        await self._log(
            guild, "messages", "message_delete", f"🗑️ {what} in <#{payload.channel_id}> gelöscht",
            channel=discord.Object(payload.channel_id),
            detail="Autor und Inhalt unbekannt, weil der Bot die Nachricht nicht mehr gespeichert hatte."
            if count == 1 else
            "Autoren und Inhalte unbekannt, weil der Bot die Nachrichten nicht mehr gespeichert hatte.",
        )

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        guild = self.bot.get_guild(payload.guild_id) if payload.guild_id else None
        if guild is None:
            return
        own = {message_id for message_id in payload.message_ids if self.own_actions.take(message_id)}
        total = len(payload.message_ids) - len(own)
        known = [message for message in payload.cached_messages if message.id not in own]
        if not total or (known and all(self._part_of_own_ban(guild, message.author) for message in known)):
            return
        lines = []
        if len(known) < total:
            lines.append(f"Inhalt unbekannt: {total - len(known)}")
        for message in known:
            text = f"{message.author}: {logged_text(message) or '(kein Text)'}"
            lines.append(text if len(text) <= MAX_BULK_LINE else text[:MAX_BULK_LINE] + "…")
        await self._log(
            guild, "messages", "message_bulk_delete",
            f"🧹 {total} Nachrichten auf einmal in <#{payload.channel_id}> gelöscht",
            channel=discord.Object(payload.channel_id), detail=fit_lines(lines, MAX_CONTENT),
        )

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        if before.guild is None or before.author.bot or before.content == after.content:
            return
        await self._log(
            before.guild, "messages", "message_edit",
            f"✏️ Nachricht von **{before.author}** in {before.channel.mention} bearbeitet",
            actor=before.author, channel=before.channel,
            detail=logged_text(before, _edit_detail(before.content, after.content)),
        )

    # --- Voice ----------------------------------------------------------------

    @commands.Cog.listener()
    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        if member.guild is None:
            return
        if before.channel is None and after.channel is not None:
            await self._log(member.guild, "voice", "voice_join",
                            f"🔊 **{member}** hat Voice **{after.channel.name}** betreten", actor=member)
        elif before.channel is not None and after.channel is None:
            await self._log(member.guild, "voice", "voice_leave",
                            f"🔇 **{member}** hat Voice **{before.channel.name}** verlassen", actor=member)
        elif before.channel and after.channel and before.channel.id != after.channel.id:
            await self._log(
                member.guild, "voice", "voice_move",
                f"↔️ **{member}** wechselte Voice: **{before.channel.name}** → **{after.channel.name}**",
                actor=member,
            )

    # --- Mitglieder -----------------------------------------------------------

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        await self._log(member.guild, "members", "member_join",
                        f"📥 **{member}** ist dem Server beigetreten", target=member)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        if self.own_actions.covers(("ban", member.guild.id, member.id)):
            return
        await self._log(member.guild, "members", "member_leave",
                        f"📤 **{member}** hat den Server verlassen", target=member)

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.abc.User) -> None:
        self.own_actions.take(("ban_event", guild.id, user.id))  # zeigt dem AutoMod, dass der Ban gilt
        if self.own_actions.covers(("ban", guild.id, user.id)):
            return
        await self._log(guild, "members", "member_ban", f"🔨 **{user}** wurde gebannt", target=user)

    @commands.Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user: discord.abc.User) -> None:
        self.own_actions.cancel(("ban", guild.id, user.id), ("ban_messages", guild.id, user.id))
        await self._log(guild, "members", "member_unban", f"♻️ **{user}** wurde entbannt", target=user)

    # --- Rollen & Nicknames ---------------------------------------------------

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        added = [r for r in after.roles if r not in before.roles]
        removed = [r for r in before.roles if r not in after.roles]
        if added:
            names = ", ".join(r.name for r in added)
            await self._log(after.guild, "roles", "role_grant",
                            f"➕ **{after}** erhielt Rolle(n): {names}", target=after)
        if removed:
            names = ", ".join(r.name for r in removed)
            await self._log(after.guild, "roles", "role_remove",
                            f"➖ **{after}** verlor Rolle(n): {names}", target=after)
        if before.nick != after.nick:
            await self._log(
                after.guild, "roles", "nick_change",
                f"🏷️ **{after}** Nickname: {before.nick or '—'} → {after.nick or '—'}", target=after,
            )

    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role) -> None:
        await self._log(role.guild, "roles", "role_create", f"🆕 Rolle erstellt: **{role.name}**")

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        await self._log(role.guild, "roles", "role_delete", f"❌ Rolle gelöscht: **{role.name}**")

    # --- Channels -------------------------------------------------------------

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        await self._log(channel.guild, "channels", "channel_create",
                        f"🆕 Channel erstellt: **{channel.name}**", channel=channel)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        await self._log(channel.guild, "channels", "channel_delete",
                        f"❌ Channel gelöscht: **{channel.name}**")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AuditCog(bot))
