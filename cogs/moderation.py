"""Moderations-Befehle. Aktuell: /purge zum Aufräumen von Channels."""

from __future__ import annotations

import asyncio
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import re
import time
from weakref import WeakValueDictionary

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from cogs.audit import OwnActions, logged_text
from cogs.permissions import guild_permissions_required
from cogs.replies import EMBED_TEXT_LIMIT, MESSAGE_LIMIT, mentions_for, split_lines

logger = logging.getLogger("oaken-tower-bot")

MAX_PURGE = 100         # Discord-Limit für komfortables Bulk-Delete
SCAN_FACTOR = 10        # bei User-Filter so viel mehr Verlauf durchsuchen
SCAN_CAP = 1000

# Womit eine Anfrage an Discord scheitern kann, auch bei abgebrochener Verbindung.
DISCORD_ERRORS = (discord.HTTPException, aiohttp.ClientError, OSError)

WARNING_REMOVE_FORBIDDEN = (
    "⛔ Du kannst nur Verwarnungen von Mitgliedern entfernen, die in der Rollen-Hierarchie unter dir stehen."
)

AUTO_MOD_DEFAULTS = {
    "new_member_join_minutes": 10,
    "new_member_account_hours": 24,
    "repeat_threshold": 3,
    "repeat_window_seconds": 20,
    "burst_threshold": 5,
    "burst_window_seconds": 10,
}

_MENTION_REPLACEMENTS = (
    (re.compile(r"<@!?\d+>"), "@user"),
    (re.compile(r"<@&\d+>"), "@role"),
    (re.compile(r"<#\d+>"), "#channel"),
)
_SPACE_RE = re.compile(r"\s+")
# Satzzeichen und Formatierung drumherum sind erlaubt, E-Mail-Adressen, längere Wörter
# und `@everyone` als Code nicht.
_MASS_MENTION_RE = re.compile(r"(?<![^\W_])(?<!`)@(everyone|here)(?!_*[^\W_])", re.IGNORECASE)


def normalize_automod_content(content: str) -> str:
    """Normalisiert Nachrichtentext für Anti-Spam-Vergleiche."""
    normalized = content.strip().lower()
    for pattern, replacement in _MENTION_REPLACEMENTS:
        normalized = pattern.sub(replacement, normalized)
    return _SPACE_RE.sub(" ", normalized)


def contains_mass_mention(content: str) -> bool:
    """Erkennt echte @everyone/@here-Massenpings im User-Text."""
    return bool(_MASS_MENTION_RE.search(content))


def automod_should_ignore_member(member: discord.Member, exempt_role_ids: list[int]) -> bool:
    """Admins, Mods und konfigurierte Rollen werden vom AutoMod ignoriert."""
    perms = getattr(member, "guild_permissions", None)
    if perms and (perms.administrator or perms.manage_messages or perms.manage_guild):
        return True
    exempt = {int(role_id) for role_id in exempt_role_ids}
    return any(getattr(role, "id", None) in exempt for role in getattr(member, "roles", []))


def may_manage_warnings(
    guild: discord.Guild, moderator: discord.Member, target: discord.abc.Snowflake
) -> bool:
    """Verwarnen und Verwarnungen löschen darf nur, wer in der Rollen-Hierarchie höher steht."""
    if moderator.id == guild.owner_id:
        return True
    if target.id in (moderator.id, guild.owner_id):
        return False
    # Wer den Server verlassen hat, ist kein Member mehr und hat keine Rolle zum Vergleichen.
    return not isinstance(target, discord.Member) or target.top_role < moderator.top_role


def arms_banning_honeypot(before: dict, after: dict) -> bool:
    """True, wenn durch die Änderung ein Channel hinzukommt, in dem der Bot bannt."""
    def armed(config: dict) -> set[int]:
        return set(config["honeypot_channel_ids"]) if config["enabled"] and config["honeypot_ban"] else set()

    return bool(armed(after) - armed(before))


def clamp_honeypot_delete_seconds(value: int) -> int:
    """Discord erlaubt beim Ban maximal 7 Tage Nachrichtenspanne."""
    return min(604800, max(0, int(value)))


@dataclass(frozen=True)
class AutomodDecision:
    reasons: list[str]

    @property
    def should_delete(self) -> bool:
        return bool(self.reasons)


class AutomodState:
    """Kleiner In-Memory-Zustand für Rolling-Window-Spam-Erkennung."""

    def __init__(
        self,
        *,
        new_member_join_minutes: int = AUTO_MOD_DEFAULTS["new_member_join_minutes"],
        new_member_account_hours: int = AUTO_MOD_DEFAULTS["new_member_account_hours"],
        repeat_threshold: int = AUTO_MOD_DEFAULTS["repeat_threshold"],
        repeat_window_seconds: int = AUTO_MOD_DEFAULTS["repeat_window_seconds"],
        burst_threshold: int = AUTO_MOD_DEFAULTS["burst_threshold"],
        burst_window_seconds: int = AUTO_MOD_DEFAULTS["burst_window_seconds"],
    ) -> None:
        self.new_member_join_minutes = new_member_join_minutes
        self.new_member_account_hours = new_member_account_hours
        self.repeat_threshold = repeat_threshold
        self.repeat_window_seconds = repeat_window_seconds
        self.burst_threshold = burst_threshold
        self.burst_window_seconds = burst_window_seconds
        self._messages: dict[tuple[int, int], deque[tuple[float, str]]] = defaultdict(deque)

    def is_new_member(
        self,
        *,
        joined_at: datetime | None,
        created_at: datetime | None,
        now: datetime | None = None,
    ) -> bool:
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)

        if joined_at is not None:
            joined = joined_at if joined_at.tzinfo else joined_at.replace(tzinfo=timezone.utc)
            if current - joined <= timedelta(minutes=self.new_member_join_minutes):
                return True
        if created_at is not None:
            created = created_at if created_at.tzinfo else created_at.replace(tzinfo=timezone.utc)
            if current - created <= timedelta(hours=self.new_member_account_hours):
                return True
        return False

    def record_message(
        self,
        guild_id: int,
        user_id: int,
        content: str,
        *,
        now: float | None = None,
        is_new_member: bool,
    ) -> AutomodDecision:
        current = time.time() if now is None else now
        key = (int(guild_id), int(user_id))
        normalized = normalize_automod_content(content)
        window = self._messages[key]
        max_window = max(self.repeat_window_seconds, self.burst_window_seconds)
        while window and current - window[0][0] > max_window:
            window.popleft()
        window.append((current, normalized))

        reasons: list[str] = []
        repeat_count = sum(
            1 for ts, text in window
            if text == normalized and current - ts <= self.repeat_window_seconds
        )
        if normalized and repeat_count >= self.repeat_threshold:
            reasons.append("repeat_spam")

        burst_count = sum(1 for ts, _ in window if current - ts <= self.burst_window_seconds)
        if is_new_member and burst_count >= self.burst_threshold:
            reasons.append("new_member_burst")

        return AutomodDecision(reasons)


class ModerationCog(commands.Cog):
    """Moderationswerkzeuge: Verwarnungen, AutoMod, Purge und Say."""

    automod = app_commands.Group(
        name="automod",
        description="Anti-Spam, neue User und Massenpings verwalten.",
        guild_only=True,
        default_permissions=discord.Permissions(manage_messages=True),
    )

    warn = app_commands.Group(
        name="warn",
        description="Verwarnungen eines Mitglieds verwalten.",
        guild_only=True,
        default_permissions=discord.Permissions(moderate_members=True),
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.db = getattr(bot, "db")
        self.automod_state = AutomodState()
        self._fallback_actions = OwnActions()
        self._honeypot_locks: WeakValueDictionary[tuple, asyncio.Lock] = WeakValueDictionary()

    @property
    def _own_actions(self) -> OwnActions:
        return getattr(self.bot.get_cog("AuditCog"), "own_actions", self._fallback_actions)

    async def _log_moderation_action(
        self,
        guild: discord.Guild,
        event_type: str,
        summary: str,
        *,
        actor: discord.Member,
        target: discord.abc.User | None = None,
        channel: discord.abc.Snowflake | None = None,
        detail: str | None = None,
        category: str = "members",
    ) -> None:
        """Schreibt ins Web-Audit und sendet dasselbe Ereignis in den Audit-Channel."""
        audit = self.bot.get_cog("AuditCog")
        if audit is not None and hasattr(audit, "log"):
            await audit.log(  # type: ignore[attr-defined]
                guild,
                category,
                event_type,
                summary,
                actor=actor,
                target=target,
                channel=channel,
                detail=detail,
            )
            return
        if not self.db.is_audit_enabled(guild.id, category):
            return
        self.db.add_audit_log(
            guild.id,
            category,
            event_type,
            summary,
            actor_id=actor.id,
            target_id=target.id if target else None,
            channel_id=channel.id if channel else None,
            detail=detail,
        )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot:
            return
        if not isinstance(message.author, discord.Member):
            return
        if message.is_system():
            return  # z.B. „X ist beigetreten“: Autor ist das neue Mitglied, geschrieben hat es nichts.

        config = self.db.get_automod_config(message.guild.id)
        if not config["enabled"]:
            return
        if automod_should_ignore_member(message.author, list(config["exempt_role_ids"])):
            return

        # Threads haben eigene IDs, gehören aber zu ihrem Channel.
        channel_ids = {message.channel.id, getattr(message.channel, "parent_id", None)}
        if channel_ids & set(config["honeypot_channel_ids"]):
            await self._handle_honeypot_message(message, config)
            return

        reasons: list[str] = []
        if config["delete_mass_mentions"] and (
            message.mention_everyone or contains_mass_mention(message.content)
        ):
            reasons.append("mass_mention")

        is_new = self.automod_state.is_new_member(
            joined_at=message.author.joined_at,
            created_at=message.author.created_at,
        )
        decision = self.automod_state.record_message(
            message.guild.id,
            message.author.id,
            message.content,
            is_new_member=is_new,
        )
        reasons.extend(reason for reason in decision.reasons if reason not in reasons)

        if reasons:
            await self._delete_and_flag(message, reasons)

    async def _delete_message(self, message: discord.Message) -> bool:
        """Löscht eine Nachricht für AutoMod. True, wenn sie weg ist.

        Den Audit-Eintrag muss dann der Aufrufer schreiben, das Ereignis von Discord bleibt still.
        """
        own = self._own_actions
        own.start(message.id)
        try:
            await message.delete()
        except discord.NotFound:
            pass  # Schon weg, z.B. durch einen anderen Bot.
        except DISCORD_ERRORS as exc:
            if not own.cancel(message.id):
                logger.warning(
                    "AutoMod konnte Nachricht %s in Channel %s nicht löschen: %s",
                    message.id, getattr(message.channel, "id", "?"), exc,
                )
                return False
        finally:
            own.finish(message.id)
        return True

    async def _honeypot_ban(self, guild: discord.Guild, member: discord.Member, delete_seconds: int) -> bool:
        event = ("ban_event", guild.id, member.id)
        keys = [event, ("ban", guild.id, member.id)]
        if delete_seconds:
            keys.append(("ban_messages", guild.id, member.id))
        own = self._own_actions
        for key in keys:
            own.start(key)
        try:
            await guild.ban(
                member,
                reason="Honeypot spam protection: wrote in protected channel",
                delete_message_seconds=delete_seconds,
            )
        except DISCORD_ERRORS as exc:
            # Kam das Ereignis schon an, hat der Ban geklappt und nur die Antwort ging verloren.
            if not own.cancel(event):
                own.cancel(*keys)
                logger.warning("Honeypot-Ban fehlgeschlagen (%s): %s", member.id, exc)
                return False
        finally:
            own.finish(*keys)
        return True

    async def _handle_honeypot_message(self, message: discord.Message, config: dict) -> None:
        guild, author = message.guild, message.author
        if guild is None:
            return
        delete_seconds = clamp_honeypot_delete_seconds(config["honeypot_delete_seconds"])
        deleted = "gelöscht" if await self._delete_message(message) else "konnte nicht gelöscht werden"

        # Kommen mehrere Nachrichten zugleich, warten die späteren, ob schon die erste zum Ban führt.
        key = ("ban", guild.id, author.id)
        lock = self._honeypot_locks.setdefault(key, asyncio.Lock())
        async with lock:
            already_banned = self._own_actions.covers(key)
            banned = already_banned or (
                config["honeypot_ban"] and await self._honeypot_ban(guild, author, delete_seconds)
            )

        if banned and self.db.is_audit_enabled(guild.id, "members"):
            if already_banned:
                return  # steht schon im Eintrag zum Ban
            cleaned = (
                f"Nachrichten der letzten {delete_seconds // 3600}h gelöscht"
                if delete_seconds else f"Nachricht {deleted}"
            )
            category, action = "members", "honeypot_ban"
            summary = f"Honeypot: {author} gebannt; {cleaned}."
        else:
            category, action = "messages", "honeypot_delete"
            failed = ", Ban fehlgeschlagen" if config["honeypot_ban"] and not banned else ""
            summary = f"Honeypot: Nachricht von {author} {deleted}{failed}."
        logger.info(summary)
        await self._log_automod(message, category, action, "honeypot", summary)

    async def _log_automod(
        self, message: discord.Message, category: str, event_type: str, reason_text: str, summary: str,
    ) -> None:
        """Schreibt den Eintrag und meldet ihn im Audit-Channel, wenn die Kategorie an ist."""
        guild = message.guild
        if guild is None or not self.db.is_audit_enabled(guild.id, category):
            return
        # Wer Nachrichten nicht protokolliert, will ihren Text auch beim Ban nicht lesen.
        show_text = self.db.is_audit_enabled(guild.id, "messages")
        detail = (logged_text(message) or "")[:900] if show_text else ""
        self.db.add_audit_log(
            guild.id,
            category,
            event_type,
            summary,
            actor_id=self.bot.user.id if self.bot.user else None,
            target_id=message.author.id,
            channel_id=getattr(message.channel, "id", None),
            detail=detail,
        )
        await self._send_automod_log(message, reason_text, detail, None if event_type == "automod_delete" else summary)

    async def _send_automod_log(
        self,
        message: discord.Message,
        reason_text: str,
        detail: str,
        summary: str | None = None,
    ) -> None:
        guild = message.guild
        if guild is None:
            return
        channel_id = self.db.get_audit_channel(guild.id)
        if channel_id is None:
            return
        # Nur Channels dieses Servers: Die gespeicherte ID stammt aus dem WebPanel.
        channel = guild.get_channel_or_thread(channel_id)
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return
        embed = discord.Embed(
            title="🛡️ AutoMod-Flag",
            description=summary or f"Nachricht von {message.author.mention} gelöscht.",
            color=0xF97316,
        )
        channel_mention = getattr(message.channel, "mention", f"#{getattr(message.channel, 'id', '?')}")
        embed.add_field(name="Grund", value=reason_text, inline=False)
        embed.add_field(name="Channel", value=channel_mention, inline=True)
        embed.add_field(name="User-ID", value=str(message.author.id), inline=True)
        if detail:
            embed.add_field(name="Inhalt", value=detail[:1024], inline=False)
        try:
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except DISCORD_ERRORS:
            logger.warning("AutoMod-Audit-Meldung in Channel %s fehlgeschlagen.", channel_id)

    async def _delete_and_flag(self, message: discord.Message, reasons: list[str]) -> None:
        if not await self._delete_message(message):
            return
        reason_text = ", ".join(reasons)
        summary = f"AutoMod: Nachricht von {message.author} gelöscht ({reason_text})."
        logger.info(summary)
        await self._log_automod(message, "messages", "automod_delete", reason_text, summary)

    @app_commands.command(
        name="purge",
        description="Löscht die letzten Nachrichten im Channel (optional nur von einem User).",
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.checks.has_permissions(manage_messages=True)
    @app_commands.describe(
        anzahl="Wie viele Nachrichten löschen (1–100)",
        user="Optional: nur Nachrichten dieses Users löschen",
    )
    async def purge(
        self,
        interaction: discord.Interaction,
        anzahl: app_commands.Range[int, 1, MAX_PURGE],
        user: discord.User | None = None,  # discord.Member würde Ausgetretene ablehnen
    ) -> None:
        channel = interaction.channel
        if not isinstance(channel, (discord.TextChannel, discord.Thread, discord.VoiceChannel)):
            await interaction.response.send_message(
                "⚠️ In diesem Channel-Typ kann ich nicht löschen.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)

        own = self._own_actions
        matched: list[int] = []

        def check(message: discord.Message) -> bool:
            if len(matched) >= anzahl or (user is not None and message.author.id != user.id):
                return False
            matched.append(message.id)
            own.start(message.id)
            return True

        # Ohne Filter genau `anzahl` Nachrichten; mit Filter mehr Verlauf scannen.
        scan = anzahl if user is None else min(anzahl * SCAN_FACTOR, SCAN_CAP)
        error: Exception | None = None
        try:
            deleted = len(await channel.purge(limit=scan, check=check, bulk=True))
        except DISCORD_ERRORS as exc:
            # Ein Teil kann schon gelöscht sein. Auch der gehört ins Audit-Log.
            deleted, error = own.cancel(*matched), exc
        finally:
            own.finish(*matched)

        logger.info(
            "Purge in Channel %s durch %s: %d Nachricht(en) gelöscht.",
            channel.id, interaction.user.id, deleted,
        )
        if deleted:
            author = f" von **{user}**" if user else ""
            await self._log_moderation_action(
                interaction.guild,  # type: ignore[arg-type]
                "purge",
                f"🧹 **{interaction.user}** löschte **{deleted}** Nachricht(en){author} in {channel.mention}",
                actor=interaction.user,  # type: ignore[arg-type]
                target=user,
                channel=channel,
                category="messages",
            )
        if isinstance(error, discord.Forbidden):
            await interaction.followup.send(
                "⚠️ Mir fehlt die Berechtigung **Nachrichten verwalten** in diesem Channel.",
                ephemeral=True,
            )
            return
        if error is not None:
            await interaction.followup.send(
                f"⚠️ Löschen fehlgeschlagen: {error}. "
                "(Nachrichten älter als 14 Tage lassen sich nicht massenweise löschen.)",
                ephemeral=True,
            )
            return
        suffix = f" von {user.mention}" if user else ""
        await interaction.followup.send(
            f"🧹 **{deleted}** Nachricht(en){suffix} gelöscht.", ephemeral=True
        )

    @app_commands.command(name="say", description="Lässt den Bot eine Nachricht schreiben.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.describe(
        text="Was soll der Bot sagen? Tippe \\n für einen Zeilenumbruch (\\n\\n = Leerzeile).",
        channel="Optional: Zielchannel",
    )
    async def say(
        self,
        interaction: discord.Interaction,
        text: app_commands.Range[str, 1, MESSAGE_LIMIT],
        channel: discord.TextChannel | None = None,
    ) -> None:
        target = channel or interaction.channel
        # Entscheidend ist der Zielchannel, nicht der Channel, in dem der Command läuft.
        permissions = target.permissions_for(interaction.user)
        may_write = (
            permissions.send_messages_in_threads
            if isinstance(target, discord.Thread)
            else permissions.send_messages
        )
        if not (may_write and permissions.manage_messages):
            await interaction.response.send_message(
                f"⛔ Du musst in {target.mention} selbst schreiben dürfen und dort "
                "**Nachrichten verwalten** haben.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        # Slash-Eingaben sind einzeilig: literales \n (und \r\n) in echte Umbrüche wandeln.
        text = text.replace("\\r\\n", "\n").replace("\\n", "\n")
        try:
            await target.send(text, allowed_mentions=mentions_for(interaction.user, target, text))
        except discord.Forbidden:
            await interaction.followup.send(
                "⚠️ Mir fehlt die Berechtigung, in diesem Channel zu schreiben.", ephemeral=True
            )
            return
        except discord.HTTPException as exc:
            logger.warning("Say in Channel %s fehlgeschlagen: %s", target.id, exc)
            await interaction.followup.send(
                "⚠️ Discord hat die Nachricht nicht angenommen. Prüfe den Text und versuch es nochmal.",
                ephemeral=True,
            )
            return
        logger.info("Say von %s in Channel %s: %s", interaction.user.id, target.id, text[:120])
        await interaction.followup.send(f"✅ Gesendet in {target.mention}.", ephemeral=True)

    @warn.command(name="add", description="Verwarnt ein Mitglied und speichert den Grund.")
    @guild_permissions_required(moderate_members=True)
    @app_commands.describe(user="Mitglied, das verwarnt werden soll", grund="Grund der Verwarnung")
    async def warn_add(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        grund: app_commands.Range[str, 1, 1000],
    ) -> None:
        if user.bot or user.id == interaction.user.id:
            await interaction.response.send_message(
                "⛔ Bots und dich selbst kannst du nicht verwarnen.", ephemeral=True
            )
            return
        guild = interaction.guild
        moderator = interaction.user
        if guild is None or not isinstance(moderator, discord.Member):
            await interaction.response.send_message(
                "⛔ Dieser Befehl funktioniert nur auf einem Server.", ephemeral=True
            )
            return
        if not may_manage_warnings(guild, moderator, user):
            await interaction.response.send_message(
                "⛔ Dieses Mitglied steht in der Rollen-Hierarchie gleich hoch oder höher als du.",
                ephemeral=True,
            )
            return

        # Audit-Meldung und DM können länger dauern, als Discord auf eine Antwort wartet.
        await interaction.response.defer(ephemeral=True)
        warning = self.db.add_warning(
            guild.id, user.id, moderator.id, str(grund), created_at=time.time()
        )
        count = len(self.db.list_warnings(guild.id, user.id))
        warning_id = int(warning["id"])
        reason = str(warning["reason"])
        await self._log_moderation_action(
            guild,
            "warning_add",
            f"⚠️ **{moderator}** verwarnte **{user}** (Warnung #{warning_id})",
            actor=moderator,
            target=user,
            channel=interaction.channel if isinstance(interaction.channel, discord.abc.GuildChannel) else None,
            detail=f"Grund: {reason}",
        )

        dm_delivered = True
        dm_embed = discord.Embed(
            title="⚠️ Du wurdest verwarnt",
            description=f"Du hast auf **{guild.name}** eine Verwarnung erhalten.",
            color=0xF59E0B,
        )
        dm_embed.add_field(name="Grund", value=reason, inline=False)
        dm_embed.add_field(name="Verwarnung", value=f"#{warning_id} · insgesamt {count}", inline=False)
        dm_embed.set_footer(text="Bitte halte dich künftig an die Serverregeln.")
        try:
            await user.send(embed=dm_embed)
        except (discord.Forbidden, discord.HTTPException):
            dm_delivered = False

        dm_note = (
            "Die Person wurde per DM informiert."
            if dm_delivered
            else "Eine DM konnte nicht zugestellt werden."
        )
        await interaction.followup.send(
            f"✅ {user.mention} wurde verwarnt. **ID #{warning_id}** · "
            f"Verwarnungen: **{count}**\n{dm_note}",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @warn.command(name="list", description="Zeigt die Verwarnungen eines Mitglieds.")
    @guild_permissions_required(moderate_members=True)
    @app_commands.describe(user="Mitglied, dessen Verwarnungen du sehen möchtest")
    async def warn_list(self, interaction: discord.Interaction, user: discord.User) -> None:
        rows = self.db.list_warnings(interaction.guild_id, user.id)
        if not rows:
            await interaction.response.send_message(
                f"✅ {user.mention} hat keine Verwarnungen.", ephemeral=True
            )
            return
        lines = [
            f"**#{row['id']}** · <t:{int(row['created_at'])}:d> · <@{row['moderator_id']}>\n"
            f"{row['reason']}"
            for row in rows[:10]
        ]
        embeds = [
            discord.Embed(description=text, color=0xF59E0B)
            for text in split_lines(lines, EMBED_TEXT_LIMIT, "\n\n")
        ]
        embeds[0].title = f"⚠️ Verwarnungen von {user.display_name}"
        if len(rows) > 10:
            embeds[-1].set_footer(
                text=f"Die 10 neuesten von insgesamt {len(rows)} Verwarnungen werden angezeigt."
            )
        else:
            embeds[-1].set_footer(text=f"Insgesamt {len(rows)} Verwarnung(en).")
        # Alle Embeds einer Nachricht dürfen zusammen nur 6000 Zeichen haben.
        send = interaction.response.send_message
        for embed in embeds:
            await send(
                embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
            )
            send = interaction.followup.send

    @warn.command(name="remove", description="Entfernt eine Verwarnung anhand ihrer ID.")
    @guild_permissions_required(moderate_members=True)
    @app_commands.describe(warn_id="ID aus /warn list")
    async def warn_remove(self, interaction: discord.Interaction, warn_id: int) -> None:
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        moderator = interaction.user
        row = self.db.get_warning(interaction.guild_id, warn_id)
        if row is None:
            await interaction.followup.send(
                "⚠️ Auf diesem Server gibt es keine Verwarnung mit dieser ID.", ephemeral=True
            )
            return
        user_id = int(row["user_id"])
        target = guild.get_member(user_id)
        if not may_manage_warnings(guild, moderator, target or discord.Object(user_id)):
            await interaction.followup.send(WARNING_REMOVE_FORBIDDEN, ephemeral=True)
            return
        self.db.remove_warning(guild.id, warn_id)
        await self._log_moderation_action(
            guild,
            "warning_remove",
            f"♻️ **{moderator}** entfernte Verwarnung #{warn_id} für <@{row['user_id']}>",
            actor=moderator,
            target=target,
            channel=(
                interaction.channel
                if isinstance(interaction.channel, discord.abc.GuildChannel)
                else None
            ),
            detail=f"Vorheriger Grund: {row['reason']}",
        )
        await interaction.followup.send(
            f"✅ Verwarnung **#{warn_id}** wurde entfernt.", ephemeral=True
        )

    @warn.command(name="clear", description="Entfernt alle Verwarnungen eines Mitglieds.")
    @guild_permissions_required(moderate_members=True)
    @app_commands.describe(user="Mitglied, dessen Verwarnungen gelöscht werden sollen")
    async def warn_clear(self, interaction: discord.Interaction, user: discord.User) -> None:
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        moderator = interaction.user
        if not may_manage_warnings(guild, moderator, user):
            await interaction.followup.send(WARNING_REMOVE_FORBIDDEN, ephemeral=True)
            return
        removed = self.db.clear_warnings(interaction.guild_id, user.id)
        if removed:
            await self._log_moderation_action(
                guild,
                "warning_clear",
                f"🧹 **{moderator}** entfernte alle {removed} Verwarnung(en) von **{user}**",
                actor=moderator,
                target=user,
                channel=(
                    interaction.channel
                    if isinstance(interaction.channel, discord.abc.GuildChannel)
                    else None
                ),
            )
        await interaction.followup.send(
            f"✅ **{removed}** Verwarnung(en) von {user.mention} entfernt.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @automod.command(name="status", description="Zeigt die aktuelle AutoMod-Konfiguration.")
    @guild_permissions_required(manage_messages=True)
    async def automod_status(self, interaction: discord.Interaction) -> None:
        config = self.db.get_automod_config(interaction.guild_id)
        roles = config["exempt_role_ids"]
        role_text = ", ".join(f"<@&{rid}>" for rid in roles) if roles else "keine"
        honeypot_channels = config["honeypot_channel_ids"]
        honeypot_text = ", ".join(f"<#{cid}>" for cid in honeypot_channels) if honeypot_channels else "keine"
        status = "an" if config["enabled"] else "aus"
        mentions = "an" if config["delete_mass_mentions"] else "aus"
        await interaction.response.send_message(
            "🛡️ **AutoMod**\n"
            f"Status: **{status}**\n"
            f"@everyone/@here löschen: **{mentions}**\n"
            f"Honeypot-Channels: {honeypot_text}\n"
            f"Honeypot-Ban: **{'an' if config['honeypot_ban'] else 'aus'}**, "
            f"Nachrichten löschen: **{config['honeypot_delete_seconds'] // 3600}h**\n"
            f"Gleiche Nachricht: {config['repeat_threshold']}x in {config['repeat_window_seconds']}s\n"
            f"Neue User: Join < {config['new_member_join_minutes']} min oder Account < "
            f"{config['new_member_account_hours']} h; Burst ab "
            f"{config['burst_threshold']} Nachrichten in {config['burst_window_seconds']}s\n"
            f"Ausgenommene Rollen: {role_text}",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _may_arm_honeypot(self, interaction: discord.Interaction, **changes) -> bool:
        """Wer nicht bannen darf, soll auch den Bot nicht für sich bannen lassen."""
        before = self.db.get_automod_config(interaction.guild_id)
        if interaction.user.guild_permissions.ban_members or not arms_banning_honeypot(before, {**before, **changes}):
            return True
        await interaction.response.send_message(
            "⛔ Damit würde der Bot Mitglieder bannen. Dafür brauchst du selbst **Mitglieder bannen**. "
            "Ohne Ban geht es: `/automod honeypot_config ban:False`.",
            ephemeral=True,
        )
        return False

    @automod.command(name="enabled", description="Schaltet AutoMod an oder aus.")
    @app_commands.describe(aktiv="An = Spam/Massenpings löschen, Aus = nur normale Moderation")
    @guild_permissions_required(manage_messages=True)
    async def automod_enabled(self, interaction: discord.Interaction, aktiv: bool) -> None:
        if not await self._may_arm_honeypot(interaction, enabled=aktiv):
            return
        self.db.set_automod_enabled(interaction.guild_id, aktiv)
        await interaction.response.send_message(
            f"✅ AutoMod ist jetzt **{'an' if aktiv else 'aus'}**.", ephemeral=True
        )

    @automod.command(
        name="massmentions",
        description="Schaltet das Löschen von @everyone/@here für normale User.",
    )
    @app_commands.describe(aktiv="An = @everyone/@here löschen, Aus = nicht anfassen")
    @guild_permissions_required(manage_messages=True)
    async def automod_massmentions(self, interaction: discord.Interaction, aktiv: bool) -> None:
        self.db.set_automod_mass_mentions(interaction.guild_id, aktiv)
        await interaction.response.send_message(
            f"✅ @everyone/@here-Unterdrückung ist jetzt **{'an' if aktiv else 'aus'}**.",
            ephemeral=True,
        )

    @automod.command(name="exempt_add", description="Nimmt eine Rolle vom AutoMod aus.")
    @app_commands.describe(role="Rolle, die AutoMod ignorieren soll")
    @guild_permissions_required(manage_messages=True)
    async def automod_exempt_add(self, interaction: discord.Interaction, role: discord.Role) -> None:
        roles = self.db.add_automod_exempt_role(interaction.guild_id, role.id)
        await interaction.response.send_message(
            f"✅ {role.mention} ist ausgenommen. Insgesamt: **{len(roles)}** Rolle(n).",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @automod.command(name="exempt_remove", description="Entfernt eine Ausnahme-Rolle vom AutoMod.")
    @app_commands.describe(role="Rolle, die nicht mehr ausgenommen sein soll")
    @guild_permissions_required(manage_messages=True)
    async def automod_exempt_remove(self, interaction: discord.Interaction, role: discord.Role) -> None:
        roles = self.db.remove_automod_exempt_role(interaction.guild_id, role.id)
        await interaction.response.send_message(
            f"✅ {role.mention} ist nicht mehr ausgenommen. Übrig: **{len(roles)}** Rolle(n).",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    @automod.command(
        name="honeypot_add",
        description="Fügt einen Honeypot-Channel hinzu: Wer dort schreibt, wird automatisch gebannt.",
    )
    @app_commands.describe(channel="Channel, in dem normale User nicht schreiben sollen")
    @guild_permissions_required(manage_messages=True)
    async def automod_honeypot_add(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
    ) -> None:
        current = self.db.get_automod_config(interaction.guild_id)["honeypot_channel_ids"]
        if not await self._may_arm_honeypot(interaction, honeypot_channel_ids=[*current, channel.id]):
            return
        channels = self.db.add_automod_honeypot_channel(interaction.guild_id, channel.id)
        text = f"✅ {channel.mention} ist jetzt ein Honeypot-Channel. Insgesamt: **{len(channels)}** Channel."
        if not self.db.get_automod_config(interaction.guild_id)["enabled"]:
            text += (
                "\n⚠️ AutoMod ist aus, deshalb passiert dort noch nichts. "
                "Schalte es mit `/automod enabled aktiv:True` ein."
            )
        await interaction.response.send_message(
            text,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @automod.command(name="honeypot_remove", description="Entfernt einen Honeypot-Channel.")
    @app_commands.describe(channel="Channel, der nicht mehr als Honeypot dienen soll")
    @guild_permissions_required(manage_messages=True)
    async def automod_honeypot_remove(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
    ) -> None:
        channels = self.db.remove_automod_honeypot_channel(interaction.guild_id, channel.id)
        await interaction.response.send_message(
            f"✅ {channel.mention} ist kein Honeypot-Channel mehr. Übrig: **{len(channels)}** Channel.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @automod.command(name="honeypot_config", description="Konfiguriert Ban und Nachrichtenlöschung für Honeypots.")
    @app_commands.describe(
        ban="An = User automatisch bannen; Aus = nur Nachricht löschen und loggen",
        delete_days="Nachrichten der letzten X Tage beim Ban löschen (0–7)",
    )
    @guild_permissions_required(manage_messages=True)
    async def automod_honeypot_config(
        self,
        interaction: discord.Interaction,
        ban: bool,
        delete_days: app_commands.Range[int, 0, 7] = 7,
    ) -> None:
        if not await self._may_arm_honeypot(interaction, honeypot_ban=ban):
            return
        config = self.db.get_automod_config(interaction.guild_id)
        delete_seconds = clamp_honeypot_delete_seconds(delete_days * 24 * 60 * 60)
        self.db.set_automod_honeypot(
            interaction.guild_id,
            channel_ids=list(config["honeypot_channel_ids"]),
            ban=ban,
            delete_seconds=delete_seconds,
        )
        await interaction.response.send_message(
            f"✅ Honeypot: Ban **{'an' if ban else 'aus'}**, Nachrichtenlöschung **{delete_days} Tag(e)**.",
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ModerationCog(bot))
