"""Join-to-Create Voice-System mit kostenlosen Besitzer-Steuerungen.

Mitglieder betreten einen konfigurierten Lobby-Channel. Yami erstellt daraufhin
einen persönlichen Sprachkanal, verschiebt das Mitglied hinein und löscht den
Channel automatisch, sobald er leer ist. Besitzer können Name, Limit,
Sichtbarkeit, Zugang und Eigentümer ohne Premium-Abonnement verwalten.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import time
from typing import Awaitable, Optional

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.permissions import ChannelForbidden, guild_permissions_required, may_manage

logger = logging.getLogger("oaken-tower-bot")

DEFAULT_CATEGORY_NAME = "Yami Voice"
DEFAULT_LOBBY_NAME = "➕ Eigenen Channel erstellen"
RENAME_TIMEOUT = 8.0  # Discord bremst ab der dritten Umbenennung in 10 Minuten minutenlang
NEW_CHANNEL_GRACE = 60.0  # frisch erstellte Channels sind leer, bis das Mitglied verschoben ist
LOBBY_CHECK_SECONDS = 30.0  # so oft wird nach Leuten gesehen, die in der Lobby festsitzen
LOBBY_RETRY_MAX = 600.0  # längste Pause, wenn das Erstellen auf einem Server immer wieder scheitert
MAX_QUICK_JOINS = 3  # nach so vielen Fehlschlägen löst nicht mehr jeder Beitritt einen Versuch aus,
JOIN_PAUSE = 10.0  # sondern nur noch einer in dieser Zeit (Sekunden)
# Bricht die Verbindung ab, wirft discord.py keinen eigenen Fehler, sondern den von aiohttp.
DISCORD_ERRORS = (discord.DiscordException, aiohttp.ClientError, OSError)
# Ohne eigene Freigabe sperrt sich der Bot mit aus, sobald ein Besitzer seinen Channel
# sperrt oder versteckt. Dann könnte er ihn weder verwalten noch löschen.
BOT_ACCESS = {
    "view_channel": True, "connect": True, "send_messages": True, "embed_links": True,
    "manage_channels": True, "move_members": True,
}
# Ohne „Kanäle verwalten“: Das Recht gälte im Channel auch für Commands wie /announce.
# Umbenennen, Sperren usw. laufen über den Bot.
OWNER_ACCESS = {
    "view_channel": True, "connect": True, "move_members": True,
}
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_SPACE_RE = re.compile(r"\s+")


def clean_voice_name(value: str, fallback: str = "Eigener Voice") -> str:
    """Bereinigt User-Eingaben für einen lesbaren Discord-Channelnamen."""
    cleaned = _SPACE_RE.sub(" ", _CONTROL_RE.sub("", value)).strip()
    return (cleaned or fallback)[:100]


def default_voice_name(display_name: str) -> str:
    return clean_voice_name(f"🔊 {display_name}s Lounge")


def is_join_to_create_trigger(config: dict, channel_id: int | None) -> bool:
    """True nur für den aktivierten und exakt konfigurierten Lobby-Channel."""
    return bool(
        config.get("enabled")
        and channel_id is not None
        and channel_id == config.get("lobby_id")
    )


def limit_overwrite(
    guild: discord.Guild, overwrite: discord.PermissionOverwrite
) -> discord.PermissionOverwrite:
    """Entfernt Rechte, die der Bot selbst nicht hat; Discord lehnt sonst alles ab."""
    if guild.me is None:
        return overwrite
    own = guild.me.guild_permissions
    if not own.administrator:
        own &= ~discord.Permissions(manage_roles=True)  # setzen dürfen das nur Administratoren
    allow, deny = overwrite.pair()
    return discord.PermissionOverwrite.from_pair(allow & own, deny & own)


def allowed_access(
    category: discord.CategoryChannel | None, member: discord.Member, access: dict[str, bool]
) -> dict[str, bool | None]:
    """Der Teil von ``access``, den der Bot dieser Person geben kann und darf.

    Was ein Admin ihr in der Kategorie ausdrücklich verboten hat, bleibt verboten.
    """
    given = category.overwrites_for(member) if category else discord.PermissionOverwrite()
    wanted = limit_overwrite(member.guild, discord.PermissionOverwrite(**access))
    return {name: getattr(wanted, name) for name in access if getattr(given, name) is not False}


class RenameVoiceModal(discord.ui.Modal, title="Voice-Channel umbenennen"):
    name = discord.ui.TextInput(
        label="Neuer Channelname",
        placeholder="Gaming Lounge",
        min_length=1,
        max_length=100,
    )

    def __init__(self, cog: "VoiceMasterCog") -> None:
        super().__init__(timeout=180)
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.rename_owned_channel(interaction, str(self.name))


class LimitVoiceModal(discord.ui.Modal, title="User-Limit einstellen"):
    limit = discord.ui.TextInput(
        label="Limit (0 = unbegrenzt)",
        placeholder="0 bis 99",
        min_length=1,
        max_length=2,
    )

    def __init__(self, cog: "VoiceMasterCog") -> None:
        super().__init__(timeout=180)
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = str(self.limit).strip()
        if not raw.isdigit() or not 0 <= int(raw) <= 99:
            await interaction.response.send_message(
                "⚠️ Bitte gib eine Zahl zwischen 0 und 99 ein.", ephemeral=True
            )
            return
        await self.cog.set_owned_limit(interaction, int(raw))


class VoiceControlView(discord.ui.View):
    """Persistentes Steuerpult; der aktuelle Voice-Channel wird beim Klick ermittelt."""

    def __init__(self, cog: "VoiceMasterCog") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="Umbenennen",
        emoji="✏️",
        style=discord.ButtonStyle.secondary,
        custom_id="yami_voice:rename",
    )
    async def rename(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        channel, _row = await self.cog.require_owner(interaction, respond=False)
        if channel is None:
            await interaction.response.send_message(
                "⛔ Du musst Besitzer deines aktuellen Yami-Voice-Channels sein.", ephemeral=True
            )
            return
        await interaction.response.send_modal(RenameVoiceModal(self.cog))

    @discord.ui.button(
        label="User-Limit",
        emoji="👥",
        style=discord.ButtonStyle.secondary,
        custom_id="yami_voice:limit",
    )
    async def limit(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        channel, _row = await self.cog.require_owner(interaction, respond=False)
        if channel is None:
            await interaction.response.send_message(
                "⛔ Du musst Besitzer deines aktuellen Yami-Voice-Channels sein.", ephemeral=True
            )
            return
        await interaction.response.send_modal(LimitVoiceModal(self.cog))

    @discord.ui.button(
        label="Sperren",
        emoji="🔒",
        style=discord.ButtonStyle.primary,
        custom_id="yami_voice:lock",
    )
    async def lock(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.cog.toggle_lock(interaction)

    @discord.ui.button(
        label="Verstecken",
        emoji="👻",
        style=discord.ButtonStyle.primary,
        custom_id="yami_voice:hide",
    )
    async def hide(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.cog.toggle_hidden(interaction)

    @discord.ui.button(
        label="Übernehmen",
        emoji="👑",
        style=discord.ButtonStyle.success,
        custom_id="yami_voice:claim",
    )
    async def claim(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.cog.claim_channel(interaction)


class VoiceMasterCog(commands.Cog):
    """Join-to-Create und Besitzer-Steuerung für temporäre Voice-Channels."""

    voice = app_commands.Group(
        name="voice",
        description="Persönliche Voice-Channels erstellen und verwalten.",
        guild_only=True,
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.db = bot.db  # type: ignore[attr-defined]
        self._creation_locks: set[int] = set()
        self._lobby_tasks: dict[int, asyncio.Task] = {}  # Server, deren Lobby gerade versorgt wird
        self._lobby_retry: dict[int, tuple[float, float]] = {}  # Server -> (nächster Versuch, Pause)
        self._join_failures: dict[int, tuple[int, float]] = {}  # Server -> (Fehlschläge in Folge, zuletzt)
        self._diagnostics_done = False

    async def cog_load(self) -> None:
        self.bot.add_view(VoiceControlView(self))
        self.cleanup_loop.start()
        self.lobby_loop.start()

    async def cog_unload(self) -> None:
        self.cleanup_loop.cancel()
        self.lobby_loop.cancel()

    def _member_voice_channel(self, interaction: discord.Interaction) -> discord.VoiceChannel | None:
        user = interaction.user
        if not isinstance(user, discord.Member) or user.voice is None:
            return None
        channel = user.voice.channel
        return channel if isinstance(channel, discord.VoiceChannel) else None

    async def require_owner(
        self, interaction: discord.Interaction, *, respond: bool = True
    ) -> tuple[discord.VoiceChannel | None, sqlite3.Row | None]:
        channel = self._member_voice_channel(interaction)
        row = self.db.get_temp_voice_channel(channel.id) if channel else None
        if channel is not None and row is not None and int(row["owner_id"]) == interaction.user.id:
            return channel, row
        if respond:
            await interaction.response.send_message(
                "⛔ Du musst Besitzer deines aktuellen Yami-Voice-Channels sein.", ephemeral=True
            )
        return None, row

    async def _audit(
        self,
        guild: discord.Guild,
        event_type: str,
        summary: str,
        *,
        actor: discord.Member | None = None,
        channel: discord.VoiceChannel | None = None,
        detail: str | None = None,
    ) -> None:
        audit = self.bot.get_cog("AuditCog")
        if audit is not None and hasattr(audit, "log"):
            await audit.log(  # type: ignore[attr-defined]
                guild,
                "voice",
                event_type,
                summary,
                actor=actor,
                channel=channel,
                detail=detail,
            )
            return
        self.db.add_audit_log(
            guild.id,
            "voice",
            event_type,
            summary,
            actor_id=actor.id if actor else None,
            channel_id=channel.id if channel else None,
            detail=detail,
        )

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        config = self.db.get_voice_config(member.guild.id)
        if (
            isinstance(after.channel, discord.VoiceChannel)
            and after.channel.id != getattr(before.channel, "id", None)  # nicht bei Stummschalten usw.
            and is_join_to_create_trigger(config, after.channel.id)
        ):
            logger.info(
                "Join-to-Create-Trigger: User %s betrat Lobby %s auf Guild %s.",
                member.id,
                config["lobby_id"],
                member.guild.id,
            )
            await self._create_after_join(member, after.channel, config)

        if (
            isinstance(before.channel, discord.VoiceChannel)
            and before.channel.id != getattr(after.channel, "id", None)
        ):
            await self._delete_if_empty(before.channel)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Prüft die produktive Lobby-Konfiguration und benötigte Bot-Rechte einmalig."""
        if self._diagnostics_done:
            return
        self._diagnostics_done = True
        for guild in self.bot.guilds:
            config = self.db.get_voice_config(guild.id)
            if not config["enabled"]:
                continue
            lobby = guild.get_channel(config["lobby_id"])
            if not isinstance(lobby, discord.VoiceChannel):
                logger.warning(
                    "Yami Voice auf Guild %s ist aktiv, aber Lobby %s ist nicht erreichbar/kein Voice-Channel.",
                    guild.id,
                    config["lobby_id"],
                )
                continue
            me = guild.me
            if me is None:
                logger.warning("Yami Voice: Bot-Mitglied auf Guild %s nicht im Cache.", guild.id)
                continue
            permissions = lobby.permissions_for(me)
            missing = [
                label
                for label, allowed in (
                    ("ViewChannel", permissions.view_channel),
                    ("Connect", permissions.connect),
                    ("ManageChannels", permissions.manage_channels),
                    ("MoveMembers", permissions.move_members),
                    ("ManageRoles", permissions.manage_roles),
                )
                if not allowed
            ]
            if missing:
                logger.warning(
                    "Yami Voice Lobby %s (%s) auf Guild %s: fehlende Rechte: %s.",
                    lobby.name,
                    lobby.id,
                    guild.id,
                    ", ".join(missing),
                )
            else:
                logger.info(
                    "Yami Voice bereit: Lobby %s (%s), Kategorie %s, Guild %s.",
                    lobby.name,
                    lobby.id,
                    getattr(lobby.category, "id", None),
                    guild.id,
                )

    async def _create_after_join(
        self, member: discord.Member, lobby: discord.VoiceChannel, config: dict
    ) -> None:
        guild_id = member.guild.id
        failures, last = self._join_failures.get(guild_id, (0, 0.0))
        if failures >= MAX_QUICK_JOINS and time.monotonic() - last < JOIN_PAUSE:
            return  # Wer dann noch in der Lobby sitzt, ist beim nächsten Versuch von lobby_loop dran.
        created = await self._create_for_member(member, lobby, config)
        if created:
            self._creation_works(guild_id)
        elif created is False:
            now = time.monotonic()
            self._join_failures[guild_id] = (self._join_failures.get(guild_id, (0, 0.0))[0] + 1, now)
            self._lobby_retry.setdefault(guild_id, (now + LOBBY_CHECK_SECONDS, LOBBY_CHECK_SECONDS))

    def _creation_works(self, guild_id: int) -> None:
        self._join_failures.pop(guild_id, None)
        self._lobby_retry.pop(guild_id, None)

    async def _create_for_member(
        self,
        member: discord.Member,
        lobby: discord.abc.Connectable,
        config: dict,
        channel: discord.VoiceChannel | None = None,
    ) -> bool | None:
        """Erstellt einen Channel (oder nimmt ``channel``) und verschiebt das Mitglied hinein.

        False, wenn das gescheitert ist und ein neuer Versuch nötig wird. None, wenn sich
        nicht sagen lässt, ob das Erstellen auf diesem Server klappt: Es läuft noch ein
        Versuch, oder das Mitglied hat die Lobby vor dem Verschieben verlassen.
        """
        if member.id in self._creation_locks:
            return None
        self._creation_locks.add(member.id)
        try:
            if channel is None:
                category = member.guild.get_channel(config["category_id"])
                if not isinstance(category, discord.CategoryChannel):
                    category = getattr(lobby, "category", None)
                channel = await member.guild.create_voice_channel(
                    default_voice_name(member.display_name),
                    category=category,
                    overwrites=self._new_channel_overwrites(member, category),
                    reason=f"Yami Join-to-Create für {member} ({member.id})",
                )
                self.db.add_temp_voice_channel(member.guild.id, channel.id, member.id)
            await member.move_to(channel, reason="Yami Join-to-Create")
        except Exception as exc:  # noqa: BLE001 - auch ein nicht gespeicherter Channel muss wieder weg
            logger.warning("Join-to-Create für %s fehlgeschlagen: %r", member.id, exc)
            if channel is None:
                return False
            left = member not in lobby.members
            await self._delete_temp_channel(channel, "Join-to-Create fehlgeschlagen")
            return None if left else False
        finally:
            # Vor Steuerpult und Audit freigeben: Wer sofort zurück in die Lobby geht,
            # soll wieder einen Channel bekommen.
            self._creation_locks.discard(member.id)
        await self._send_panel(channel, member)
        await self._audit(
            member.guild,
            "temp_voice_create",
            f"✨ Persönlicher Voice-Channel **{channel.name}** für **{member}** erstellt",
            actor=member,
            channel=channel,
        )
        return True

    @tasks.loop(seconds=LOBBY_CHECK_SECONDS)
    async def lobby_loop(self) -> None:
        """Versorgt Leute, die schon in der Lobby sitzen, z. B. nach einem Neustart oder Fehlversuch.

        Die Lobby hat nur einen Platz: Wer darin festsitzt, versperrt sie allen anderen.
        """
        for guild in self.bot.guilds:
            config = self.db.get_voice_config(guild.id)
            if not config["enabled"] or guild.unavailable or guild.id in self._lobby_tasks:
                continue
            lobby = guild.get_channel(config["lobby_id"] or 0)
            if not isinstance(lobby, discord.VoiceChannel) or all(member.bot for member in lobby.members):
                self._lobby_retry.pop(guild.id, None)
                continue
            if time.monotonic() < self._lobby_retry.get(guild.id, (0.0, 0.0))[0]:
                continue
            # Eigene Aufgabe: Bremst Discord einen Server aus, warten die anderen nicht mit.
            task = asyncio.create_task(self._serve_lobby(lobby, config))
            self._lobby_tasks[guild.id] = task
            task.add_done_callback(lambda _task, gid=guild.id: self._lobby_tasks.pop(gid, None))

    async def _serve_lobby(self, lobby: discord.VoiceChannel, config: dict) -> None:
        guild = lobby.guild
        results = set()
        for member in lobby.members:
            if member.bot or member not in lobby.members or member.id in self._creation_locks:
                continue
            own = [row for row in self.db.list_temp_voice_channels(guild.id) if row["owner_id"] == member.id]
            if any(time.time() - row["created_at"] < NEW_CHANNEL_GRACE for row in own):
                continue  # gerade erst verschoben, das steht nur noch nicht im Cache
            # Ein leerer eigener Channel ist von einem abgebrochenen Versuch übrig.
            channels = [guild.get_channel(row["channel_id"]) for row in own]
            unused = next(
                (c for c in channels if isinstance(c, discord.VoiceChannel) and all(m.bot for m in c.members)), None
            )
            results.add(await self._create_for_member(member, lobby, config, unused))
        if False in results:
            pause = min(self._lobby_retry.get(guild.id, (0.0, LOBBY_CHECK_SECONDS / 2))[1] * 2, LOBBY_RETRY_MAX)
            self._lobby_retry[guild.id] = (time.monotonic() + pause, pause)
        elif True in results:
            self._creation_works(guild.id)

    @staticmethod
    def _new_channel_overwrites(
        member: discord.Member, category: discord.CategoryChannel | None
    ) -> dict[discord.Role | discord.Member, discord.PermissionOverwrite]:
        """Rechte der Kategorie plus Zugriff für Bot und Besitzer.

        Discord übernimmt die Kategorie-Rechte nicht mehr, sobald eigene mitgeschickt
        werden. Ohne sie wäre der Channel auch in privaten Kategorien für alle offen.
        """
        overwrites = {
            target: overwrite
            for target, overwrite in (category.overwrites.items() if category else ())
            if isinstance(target, (discord.Role, discord.Member))
        }
        for target, access in (
            (member.guild.me, BOT_ACCESS), (member, allowed_access(category, member, OWNER_ACCESS))
        ):
            if target is not None:
                overwrites.setdefault(target, discord.PermissionOverwrite()).update(**access)
        return {
            target: limit_overwrite(member.guild, overwrite)
            for target, overwrite in overwrites.items()
        }

    async def _send_panel(self, channel: discord.VoiceChannel, owner: discord.Member) -> None:
        embed = discord.Embed(
            title="🎙️ Dein persönlicher Voice-Channel",
            description=(
                f"{owner.mention}, dieser Channel gehört dir. Nutze die Buttons oder `/voice`-Befehle, "
                "um ihn kostenlos zu verwalten.\n\n"
                "**Zugriff:** `/voice permit`, `/voice reject`\n"
                "**Besitz:** `/voice transfer`, `/voice claim`\n"
                "Der Channel wird automatisch gelöscht, sobald er leer ist."
            ),
            color=0x8B5CF6,
        )
        embed.set_footer(text="Yami Voice · keine Premium-Sperren")
        try:
            await channel.send(
                embed=embed,
                view=VoiceControlView(self),
                allowed_mentions=discord.AllowedMentions(users=True),
            )
        except DISCORD_ERRORS:
            logger.warning("Voice-Steuerpult konnte in Channel %s nicht gesendet werden.", channel.id)

    async def _delete_if_empty(self, channel: discord.VoiceChannel) -> None:
        row = self.db.get_temp_voice_channel(channel.id)
        if row is None:
            return
        if any(not member.bot for member in channel.members):
            return
        await self._delete_temp_channel(channel, "Yami Voice: temporärer Channel ist leer")

    async def _delete_temp_channel(self, channel: discord.VoiceChannel, reason: str) -> None:
        """Löscht den Channel; bei Fehlern bleibt der Eintrag für den nächsten Cleanup."""
        try:
            await channel.delete(reason=reason)
        except discord.NotFound:
            pass
        except DISCORD_ERRORS as exc:
            logger.warning("Temporärer Voice-Channel %s konnte nicht gelöscht werden: %s", channel.id, exc)
            return
        self.db.remove_temp_voice_channel(channel.id)

    async def _apply(self, interaction: discord.Interaction, change: Awaitable, success: str) -> None:
        """Antwortet zuerst und ändert dann: Discord kann Änderungen länger als 3 s bremsen."""
        await interaction.response.defer(ephemeral=True)
        try:
            await change
        except asyncio.TimeoutError:
            success = (
                "⏳ Discord erlaubt nur zwei Namensänderungen in 10 Minuten. "
                "Versuch es später noch mal."
            )
        except discord.Forbidden:
            success = (
                "⚠️ Mir fehlen Rechte für diesen Channel. Ich brauche **Kanäle verwalten** "
                "und **Rollen verwalten**."
            )
        except DISCORD_ERRORS:
            logger.exception("Voice-Änderung fehlgeschlagen.")
            success = "⚠️ Discord hat die Änderung abgelehnt. Versuch es gleich noch mal."
        await interaction.followup.send(
            success, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    async def rename_owned_channel(self, interaction: discord.Interaction, name: str) -> None:
        channel, _row = await self.require_owner(interaction)
        if channel is None:
            return
        cleaned = clean_voice_name(name)
        await self._apply(
            interaction,
            asyncio.wait_for(
                channel.edit(name=cleaned, reason=f"Voice-Name durch {interaction.user}"),
                RENAME_TIMEOUT,
            ),
            f"✅ Channel heißt jetzt **{cleaned}**.",
        )

    async def set_owned_limit(self, interaction: discord.Interaction, limit: int) -> None:
        channel, _row = await self.require_owner(interaction)
        if channel is None:
            return
        text = "unbegrenzt" if limit == 0 else str(limit)
        await self._apply(
            interaction,
            channel.edit(user_limit=limit, reason=f"Voice-Limit durch {interaction.user}"),
            f"✅ User-Limit: **{text}**.",
        )

    @staticmethod
    def _is_closed(channel: discord.VoiceChannel, permission: str) -> bool:
        """True, wenn @everyone das Recht fehlt und es auch keine Rolle mehr freigibt."""
        default_role = channel.guild.default_role
        return getattr(channel.overwrites_for(default_role), permission) is False and not any(
            isinstance(target, discord.Role) and getattr(overwrite, permission)
            for target, overwrite in channel.overwrites.items()
        )

    async def _set_channel_access(
        self, channel: discord.VoiceChannel, permission: str, closed: bool, reason: str
    ) -> None:
        """Sperrt ein Recht für alle oder stellt den Stand der Kategorie wieder her."""
        guild = channel.guild
        if guild.me is not None:
            current = channel.overwrites_for(guild.me)
            wanted = channel.overwrites_for(guild.me)
            wanted.update(**BOT_ACCESS)
            wanted = limit_overwrite(guild, wanted)
            if wanted != current:
                await channel.set_permissions(guild.me, overwrite=wanted, reason=reason)

        values: dict
        if closed:
            # Eine Rollen-Freigabe aus der Kategorie würde das Verbot für @everyone aufheben.
            values = {target: None for target, o in channel.overwrites.items() if getattr(o, permission)}
            values[guild.default_role] = False
        else:
            source = channel.category.overwrites if channel.category else {}
            values = {target: getattr(o, permission) for target, o in source.items()}
            values.setdefault(guild.default_role, None)
        for role, value in values.items():
            overwrite = channel.overwrites_for(role)
            if isinstance(role, discord.Role) and getattr(overwrite, permission) is not value:
                overwrite.update(**{permission: value})
                await channel.set_permissions(role, overwrite=overwrite, reason=reason)

    @staticmethod
    async def _change_access(
        channel: discord.VoiceChannel, member: discord.Member, access: dict[str, bool | None], reason: str
    ) -> None:
        """Ändert nur diese Rechte. Alles andere, z. B. eine Sprechsperre, bleibt, wie es ist."""
        overwrite = channel.overwrites_for(member)
        overwrite.update(**access)
        await channel.set_permissions(
            member, overwrite=None if overwrite.is_empty() else overwrite, reason=reason
        )

    async def set_owned_access(
        self, interaction: discord.Interaction, permission: str, closed: bool | None = None
    ) -> None:
        """Sperrt/versteckt den Channel oder gibt ihn frei (None = umschalten)."""
        channel, _row = await self.require_owner(interaction)
        if channel is None:
            return
        if closed is None:
            closed = not self._is_closed(channel, permission)
        text = {
            ("connect", True): "🔒 Channel gesperrt.",
            ("connect", False): "🔓 Channel entsperrt.",
            ("view_channel", True): "👻 Channel versteckt.",
            ("view_channel", False): "👁️ Channel wieder sichtbar.",
        }[permission, closed]
        await self._apply(
            interaction,
            self._set_channel_access(channel, permission, closed, f"Yami Voice durch {interaction.user}"),
            text,
        )

    async def toggle_lock(self, interaction: discord.Interaction) -> None:
        await self.set_owned_access(interaction, "connect")

    async def toggle_hidden(self, interaction: discord.Interaction) -> None:
        await self.set_owned_access(interaction, "view_channel")

    async def claim_channel(self, interaction: discord.Interaction) -> None:
        channel = self._member_voice_channel(interaction)
        row = self.db.get_temp_voice_channel(channel.id) if channel else None
        if channel is None or row is None or interaction.guild is None:
            await interaction.response.send_message(
                "⛔ Du bist in keinem persönlichen Yami-Voice-Channel.", ephemeral=True
            )
            return
        owner_id = int(row["owner_id"])
        if any(member.id == owner_id for member in channel.members):
            await interaction.response.send_message(
                "⛔ Der aktuelle Besitzer ist noch im Channel.", ephemeral=True
            )
            return
        if not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("⛔ Nur Servermitglieder können übernehmen.", ephemeral=True)
            return
        # Sofort eintragen: Klicken zwei gleichzeitig, sieht der zweite den neuen Besitzer.
        self.db.set_temp_voice_owner(channel.id, interaction.user.id)
        await self._apply(
            interaction,
            self._transfer_owner(channel, owner_id, interaction.user),
            "👑 Du hast den Channel übernommen.",
        )

    async def _transfer_owner(
        self,
        channel: discord.VoiceChannel,
        old_owner_id: int,
        new_owner: discord.Member,
    ) -> None:
        """Tauscht die Channel-Rechte; der Besitzer steht dann schon in der Datenbank."""
        old_owner = channel.guild.get_member(old_owner_id)
        reason = "Voice-Besitz übertragen"
        try:
            if old_owner is not None and old_owner in channel.overwrites:
                # Nur die Besitzer-Rechte zurücknehmen, dafür gilt wieder der Stand der Kategorie.
                # Hat ein Admin eines davon inzwischen verboten, bleibt das Verbot.
                current = channel.overwrites_for(old_owner)
                source = channel.category.overwrites_for(old_owner) if channel.category else None
                access = {name: getattr(source, name, None) for name in OWNER_ACCESS if getattr(current, name)}
                await self._change_access(channel, old_owner, access, reason)
            await self._change_access(
                channel, new_owner, allowed_access(channel.category, new_owner, OWNER_ACCESS), reason
            )
        except DISCORD_ERRORS:
            self.db.set_temp_voice_owner(channel.id, old_owner_id)
            raise

    async def ensure_voice_setup(
        self,
        guild: discord.Guild,
        *,
        actor: discord.Member,
        actor_label: str,
        category_id: int | None = None,
        lobby_id: int | None = None,
        lobby_name: str | None = None,
        create_lobby: bool = False,
    ) -> tuple[discord.CategoryChannel, discord.VoiceChannel]:
        """Nutzt eine vorhandene Lobby oder erstellt eine neue und aktiviert Join-to-Create.

        ``create_lobby`` erstellt immer eine neue; die bisherige Lobby bleibt als
        normaler Channel stehen. Wirft ChannelForbidden, wenn ``actor`` einen Channel
        ändern will, den er selbst nicht verwalten darf. Was schon eingerichtet ist, bleibt erlaubt.
        """
        config = self.db.get_voice_config(guild.id)
        if create_lobby:
            lobby_id = None
        selected_lobby = guild.get_channel(lobby_id) if lobby_id else None
        if lobby_id is not None and not isinstance(selected_lobby, discord.VoiceChannel):
            raise ValueError("lobby_id must reference a voice channel")

        lobby = selected_lobby
        if not isinstance(lobby, discord.VoiceChannel) and config["lobby_id"] and not create_lobby:
            lobby = guild.get_channel(config["lobby_id"])

        category = guild.get_channel(category_id) if category_id else None
        if not isinstance(category, discord.CategoryChannel) and isinstance(
            selected_lobby, discord.VoiceChannel
        ):
            category = selected_lobby.category
        if not isinstance(category, discord.CategoryChannel) and config["category_id"]:
            category = guild.get_channel(config["category_id"])
        if not isinstance(category, discord.CategoryChannel) and isinstance(
            lobby, discord.VoiceChannel
        ):
            category = lobby.category
        if not isinstance(category, discord.CategoryChannel):
            category = discord.utils.get(guild.categories, name=DEFAULT_CATEGORY_NAME)

        has_lobby = isinstance(lobby, discord.VoiceChannel)
        new_lobby = has_lobby and lobby.id != config["lobby_id"]
        # Ist die gespeicherte Kategorie oder Lobby verschwunden, sorgt der Bot nur für Ersatz.
        found_category = (
            has_lobby and not new_lobby and category_id is None
            and guild.get_channel(config["category_id"] or 0) is None
        )
        new_category = category is not None and category.id != config["category_id"] and not found_category
        second_lobby = create_lobby and guild.get_channel(config["lobby_id"] or 0) is not None
        changed = []
        if has_lobby and (new_lobby or new_category or lobby_name not in (None, lobby.name)):
            changed.append(lobby)
        moved_in = new_lobby and lobby.category != category
        if category is not None and (new_category or second_lobby or moved_in):
            changed.append(category)
        if not all(may_manage(actor, channel) for channel in changed):
            raise ChannelForbidden

        if category is None:
            category = await guild.create_category(
                DEFAULT_CATEGORY_NAME, reason=f"Voice-System eingerichtet durch {actor_label}"
            )

        if isinstance(lobby, discord.VoiceChannel):
            edit_options = {
                "category": category,
                "user_limit": 1,
                "reason": f"Join-to-Create aktualisiert durch {actor_label}",
            }
            if lobby_name is not None:
                edit_options["name"] = clean_voice_name(lobby_name, DEFAULT_LOBBY_NAME)
            await lobby.edit(**edit_options)
        else:
            lobby = await guild.create_voice_channel(
                clean_voice_name(lobby_name or DEFAULT_LOBBY_NAME, DEFAULT_LOBBY_NAME),
                category=category,
                user_limit=1,
                reason=f"Join-to-Create eingerichtet durch {actor_label}",
            )
        self.db.set_voice_config(
            guild.id,
            enabled=True,
            lobby_id=lobby.id,
            category_id=category.id,
        )
        return category, lobby

    @voice.command(name="setup", description="Erstellt und aktiviert den Join-to-Create-Channel.")
    @app_commands.default_permissions(manage_channels=True)
    @guild_permissions_required(manage_channels=True)
    @app_commands.describe(
        lobby="Optional: vorhandenen Voice-Channel als Join-to-Create-Lobby verwenden",
        kategorie="Optional: Kategorie für Lobby und persönliche Channels",
        lobby_name="Optional: Lobby umbenennen; leer lässt den vorhandenen Namen stehen",
    )
    async def voice_setup(
        self,
        interaction: discord.Interaction,
        lobby: discord.VoiceChannel | None = None,
        kategorie: discord.CategoryChannel | None = None,
        lobby_name: app_commands.Range[str, 1, 100] | None = None,
    ) -> None:
        guild = interaction.guild
        if guild is None:
            return
        await interaction.response.defer(ephemeral=True)
        try:
            _category, configured_lobby = await self.ensure_voice_setup(
                guild,
                actor=interaction.user,  # type: ignore[arg-type]
                actor_label=str(interaction.user),
                category_id=kategorie.id if kategorie else None,
                lobby_id=lobby.id if lobby else None,
                lobby_name=str(lobby_name) if lobby_name is not None else None,
            )
        except ChannelForbidden:
            await interaction.followup.send(
                "⛔ Diese Lobby oder Kategorie darfst du selbst nicht verwalten, deshalb ändere ich dort "
                "auch nichts für dich.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            f"✅ Join-to-Create ist aktiv: {configured_lobby.mention}\n"
            "Wer den Channel betritt, bekommt automatisch einen persönlichen Voice-Channel.",
            ephemeral=True,
        )

    @voice.command(name="disable", description="Deaktiviert Join-to-Create.")
    @app_commands.default_permissions(manage_channels=True)
    @guild_permissions_required(manage_channels=True)
    @app_commands.describe(lobby_loeschen="Den bisherigen Lobby-Channel ebenfalls löschen")
    async def voice_disable(
        self, interaction: discord.Interaction, lobby_loeschen: bool = False
    ) -> None:
        guild = interaction.guild
        if guild is None:
            return
        config = self.db.get_voice_config(guild.id)
        lobby = guild.get_channel(config["lobby_id"]) if config["lobby_id"] else None
        # Zuerst abschalten: Das muss auch klappen, wenn sich die Lobby nicht löschen lässt.
        self.db.set_voice_config(guild.id, **{**config, "enabled": False})
        await interaction.response.defer(ephemeral=True)
        text = "✅ Join-to-Create wurde deaktiviert."
        if lobby_loeschen and isinstance(lobby, discord.VoiceChannel):
            if not may_manage(interaction.user, lobby):  # type: ignore[arg-type]
                await interaction.followup.send(
                    f"{text}\n⛔ Die Lobby {lobby.mention} bleibt stehen, denn löschen darfst du selbst nicht.",
                    ephemeral=True,
                )
                return
            try:
                await lobby.delete(reason=f"Voice-System deaktiviert durch {interaction.user}")
            except discord.NotFound:
                pass
            except DISCORD_ERRORS as exc:
                logger.warning("Voice-Lobby %s konnte nicht gelöscht werden: %s", lobby.id, exc)
                reason = (
                    "Mir fehlt das Recht **Kanäle verwalten**." if isinstance(exc, discord.Forbidden)
                    else "Discord hat das abgelehnt."
                )
                await interaction.followup.send(
                    f"{text}\n⚠️ Die Lobby {lobby.mention} konnte ich aber nicht löschen. {reason} "
                    "Lösche sie bitte von Hand.",
                    ephemeral=True,
                )
                return
            self.db.set_voice_config(guild.id, **{**config, "enabled": False, "lobby_id": None})
        await interaction.followup.send(text, ephemeral=True)

    @voice.command(name="status", description="Zeigt den Status des Voice-Systems.")
    async def voice_status(self, interaction: discord.Interaction) -> None:
        config = self.db.get_voice_config(interaction.guild_id)
        lobby = f"<#{config['lobby_id']}>" if config["lobby_id"] else "nicht eingerichtet"
        active = len(self.db.list_temp_voice_channels(interaction.guild_id))
        await interaction.response.send_message(
            f"🎙️ **Yami Voice**\nStatus: **{'aktiv' if config['enabled'] else 'aus'}**\n"
            f"Lobby: {lobby}\nAktive persönliche Channels: **{active}**",
            ephemeral=True,
        )

    @voice.command(name="panel", description="Zeigt das Steuerpult für deinen Voice-Channel.")
    async def voice_panel(self, interaction: discord.Interaction) -> None:
        channel, _row = await self.require_owner(interaction)
        if channel is None:
            return
        embed = discord.Embed(
            title="🎛️ Voice-Steuerpult",
            description="Verwalte deinen persönlichen Channel über die Buttons.",
            color=0x8B5CF6,
        )
        await interaction.response.send_message(embed=embed, view=VoiceControlView(self), ephemeral=True)

    @voice.command(name="name", description="Benennt deinen persönlichen Voice-Channel um.")
    @app_commands.describe(name="Neuer Channelname")
    async def voice_name(
        self, interaction: discord.Interaction, name: app_commands.Range[str, 1, 100]
    ) -> None:
        await self.rename_owned_channel(interaction, str(name))

    @voice.command(name="limit", description="Setzt das User-Limit (0 = unbegrenzt).")
    async def voice_limit(
        self, interaction: discord.Interaction, anzahl: app_commands.Range[int, 0, 99]
    ) -> None:
        await self.set_owned_limit(interaction, int(anzahl))

    @voice.command(name="lock", description="Sperrt deinen Channel für neue Mitglieder.")
    async def voice_lock(self, interaction: discord.Interaction) -> None:
        await self.set_owned_access(interaction, "connect", True)

    @voice.command(name="unlock", description="Entsperrt deinen Channel.")
    async def voice_unlock(self, interaction: discord.Interaction) -> None:
        await self.set_owned_access(interaction, "connect", False)

    @voice.command(name="hide", description="Versteckt deinen Channel für andere.")
    async def voice_hide(self, interaction: discord.Interaction) -> None:
        await self.set_owned_access(interaction, "view_channel", True)

    @voice.command(name="reveal", description="Macht deinen Channel wieder sichtbar.")
    async def voice_reveal(self, interaction: discord.Interaction) -> None:
        await self.set_owned_access(interaction, "view_channel", False)

    @voice.command(name="permit", description="Erlaubt einem Mitglied Zugriff auf deinen Channel.")
    async def voice_permit(
        self, interaction: discord.Interaction, user: discord.Member
    ) -> None:
        channel, _row = await self.require_owner(interaction)
        if channel is None:
            return
        access = allowed_access(channel.category, user, {"view_channel": True, "connect": True})
        if len(access) < 2:
            await interaction.response.send_message(
                f"⛔ Ein Admin hat {user.mention} aus dieser Kategorie ausgesperrt. "
                "Das kannst du nicht aufheben.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await self._apply(
            interaction,
            self._change_access(channel, user, access, f"Voice-Freigabe durch {interaction.user}"),
            f"✅ {user.mention} darf den Channel betreten.",
        )

    @voice.command(name="reject", description="Entfernt und sperrt ein Mitglied aus deinem Channel.")
    async def voice_reject(
        self, interaction: discord.Interaction, user: discord.Member
    ) -> None:
        channel, _row = await self.require_owner(interaction)
        if channel is None:
            return
        if user.id == interaction.user.id:
            await interaction.response.send_message("⛔ Du kannst dich nicht selbst sperren.", ephemeral=True)
            return
        if self.bot.user is not None and user.id == self.bot.user.id:
            await interaction.response.send_message(
                "⛔ Mich kannst du nicht aussperren. Sonst kann ich deinen Channel nicht mehr verwalten.",
                ephemeral=True,
            )
            return

        async def reject() -> None:
            await self._change_access(
                channel, user, {"view_channel": False, "connect": False},
                f"Voice-Sperre durch {interaction.user}",
            )
            if user.voice and user.voice.channel and user.voice.channel.id == channel.id:
                await user.move_to(None, reason=f"Aus Voice entfernt durch {interaction.user}")

        await self._apply(
            interaction, reject(), f"🚫 {user.mention} wurde aus dem Channel ausgeschlossen."
        )

    @voice.command(name="transfer", description="Überträgt deinen Channel an ein Mitglied darin.")
    async def voice_transfer(
        self, interaction: discord.Interaction, user: discord.Member
    ) -> None:
        channel, row = await self.require_owner(interaction)
        if channel is None or row is None:
            return
        if user.bot or user not in channel.members:
            await interaction.response.send_message(
                "⛔ Die Person muss als Mensch in deinem Voice-Channel sein.", ephemeral=True
            )
            return
        self.db.set_temp_voice_owner(channel.id, user.id)
        await self._apply(
            interaction,
            self._transfer_owner(channel, int(row["owner_id"]), user),
            f"👑 {user.mention} ist jetzt Besitzer des Channels.",
        )

    @voice.command(name="claim", description="Übernimmt einen Channel, dessen Besitzer gegangen ist.")
    async def voice_claim(self, interaction: discord.Interaction) -> None:
        await self.claim_channel(interaction)

    @tasks.loop(minutes=10)
    async def cleanup_loop(self) -> None:
        """Bereinigt verwaiste DB-Zeilen und leer gebliebene Channels nach Neustarts."""
        for row in self.db.list_temp_voice_channels():
            guild = self.bot.get_guild(int(row["guild_id"]))
            # Bei einer Discord-Störung fehlen die Channels nur im Cache.
            if guild is None or guild.unavailable or time.time() - row["created_at"] < NEW_CHANNEL_GRACE:
                continue
            if int(row["owner_id"]) in self._creation_locks:
                continue  # wird gerade in diesen Channel verschoben
            channel = guild.get_channel(int(row["channel_id"]))
            if channel is None:
                self.db.remove_temp_voice_channel(int(row["channel_id"]))
            elif isinstance(channel, discord.VoiceChannel):
                await self._delete_if_empty(channel)

    @lobby_loop.before_loop
    @cleanup_loop.before_loop
    async def before_loops(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(VoiceMasterCog(bot))
