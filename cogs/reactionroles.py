"""Reaction Roles — Mitglieder vergeben sich Rollen per Reaktion.

- Bindungen (Nachricht + Emoji → Rolle) liegen in der DB (Tabelle reaction_roles).
- Verwaltbar per Slash-Command (/reactionrole add|remove|list) UND über das
  Webpanel (ruft bind()/unbind() dieses Cogs auf).
- Beim Reagieren/Entreagieren vergibt bzw. entfernt der Bot die Rolle.

Emoji-Speicherung: Unicode-Emoji direkt ("🎮"); Server-Emojis als "name:id".
Der Name dient nur der Anzeige, verglichen wird die ID (Emojis sind umbenennbar).
"""

from __future__ import annotations

import logging
import time

import discord
from discord import app_commands
from discord.ext import commands

from cogs.permissions import ROLE_ERRORS, guild_permissions_required, is_privileged_role, role_grant_error
from cogs.replies import send_lines

logger = logging.getLogger("oaken-tower-bot")

# So lange darf das Ereignis zu einer vom Bot entfernten Reaktion auf sich warten lassen.
OWN_REMOVAL_SECONDS = 60
# Discord-Fehlercodes beim Reagieren und was sie bedeuten.
BIND_ERRORS = {10014: "invalid_emoji", 30010: "too_many_reactions", 50083: "thread_archived"}
BIND_ERROR_TEXTS = {
    "message_not_found": "Nachricht nicht gefunden — stimmt die ID und der Channel?",
    "forbidden_reaction": "Ich darf in dem Channel keine Reaktion hinzufügen.",
    "invalid_emoji": "Das sieht nicht nach einem gültigen Emoji aus (oder ich kann dieses Server-Emoji nicht nutzen).",
    "too_many_reactions": (
        "An der Nachricht hängen schon 20 verschiedene Emojis, mehr erlaubt Discord nicht. "
        "Nimm eine andere Nachricht oder entferne dort ein Emoji."
    ),
    "thread_archived": "Der Thread ist archiviert. Öffne ihn wieder und versuche es dann nochmal.",
    "discord_busy": "Discord hat gerade eine Störung. Versuche es gleich nochmal.",
    "reaction_rejected": "Discord hat die Reaktion abgelehnt. Prüfe Nachrichten-ID und Emoji.",
}


def bind_error(exc: discord.HTTPException) -> str:
    """Schlüssel aus BIND_ERROR_TEXTS für den Grund, aus dem Discord die Reaktion nicht annimmt."""
    # Der Code zuerst, er sagt genauer als der Status, woran es liegt.
    if exc.code in BIND_ERRORS:
        return BIND_ERRORS[exc.code]
    if isinstance(exc, discord.NotFound):
        return "message_not_found"
    if isinstance(exc, discord.Forbidden):
        return "forbidden_reaction"
    if exc.status == 429 or exc.status >= 500:
        return "discord_busy"
    return "reaction_rejected"


def emoji_key(emoji: discord.PartialEmoji | discord.Emoji | str) -> str:
    """Einheitlicher DB-Schlüssel für ein Emoji (Unicode-Char oder 'name:id')."""
    if isinstance(emoji, str):
        emoji = discord.PartialEmoji.from_str(emoji)
    if getattr(emoji, "id", None):
        return f"{emoji.name}:{emoji.id}"
    return emoji.name or ""


async def message_channel(
    guild: discord.Guild, channel_id: int
) -> discord.abc.GuildChannel | discord.Thread:
    """Channel oder Thread mit Nachrichten, sonst ValueError.

    Archivierte Threads fehlen im Cache und werden bei Discord abgefragt.
    """
    channel = guild.get_channel_or_thread(channel_id)
    if channel is None:
        try:
            channel = await guild.fetch_channel(channel_id)
        except discord.InvalidData as exc:  # z.B. Channel eines anderen Servers
            raise ValueError("channel") from exc
    if not isinstance(channel, discord.abc.Messageable):
        raise ValueError("channel")
    return channel


class ReactionRolesCog(commands.Cog):
    """Selbstvergabe von Rollen per Reaktion."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.db = bot.db  # type: ignore[attr-defined]
        # (Nachricht, Mitglied, Emoji) -> Ablaufzeit, siehe _remove_member_reaction.
        self._own_removals: dict[tuple[int, int, int | str | None], float] = {}

    # --- Gemeinsame Logik (auch vom Webpanel genutzt) -------------------------

    async def bind(
        self,
        guild: discord.Guild,
        channel_id: int,
        message_id: int,
        emoji: str,
        role_id: int,
        required_role_id: int | None = None,
    ) -> str:
        """Bindung anlegen: Reaktion an die Nachricht hängen + in DB speichern.

        ``required_role_id`` (optional): nur Mitglieder mit dieser Rolle bekommen
        die Reaction Role; ohne sie wird die Reaktion wieder entfernt.

        Gibt den gespeicherten Emoji-Key zurück. Wirft bei Problemen Exceptions
        (z.B. NotFound/Forbidden), die der Aufrufer behandeln muss.
        """
        pe = discord.PartialEmoji.from_str(emoji)
        key = emoji_key(pe)
        channel = await message_channel(guild, channel_id)
        message = await channel.fetch_message(message_id)
        await message.add_reaction(pe)
        self.db.add_reaction_role(guild.id, channel_id, message_id, key, role_id, required_role_id)
        for stored in self._stored_keys(guild.id, message_id, pe):
            if stored != key:  # dieselbe Bindung unter dem früheren Emoji-Namen
                self.db.remove_reaction_role(guild.id, message_id, stored)
        return key

    def unbind(self, guild_id: int, message_id: int, emoji: str) -> bool:
        keys = self._stored_keys(guild_id, message_id, emoji)
        removed = [self.db.remove_reaction_role(guild_id, message_id, key) for key in keys]
        return any(removed)

    def _stored_keys(
        self, guild_id: int, message_id: int, emoji: discord.PartialEmoji | str
    ) -> list[str]:
        """DB-Schlüssel zu diesem Emoji, bester Treffer zuerst."""
        if isinstance(emoji, str):
            emoji = discord.PartialEmoji.from_str(emoji)
        key = emoji_key(emoji)
        if not emoji.id:
            return [key]
        # Ältere Datenbanken können nach einer Umbenennung zwei Zeilen enthalten.
        return sorted(self.db.reaction_role_keys(guild_id, message_id, emoji.id), key=lambda stored: stored != key)

    def _find_binding(
        self, payload: discord.RawReactionActionEvent
    ) -> tuple[int, int | None] | None:
        keys = self._stored_keys(payload.guild_id, payload.message_id, payload.emoji)  # type: ignore[arg-type]
        return self.db.get_reaction_role(payload.guild_id, payload.message_id, keys[0]) if keys else None

    # --- Listener -------------------------------------------------------------

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        if payload.guild_id is None or (self.bot.user and payload.user_id == self.bot.user.id):
            return
        binding = self._find_binding(payload)
        if not binding:
            return
        role_id, required_role_id = binding
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        role = guild.get_role(role_id)
        member = payload.member or guild.get_member(payload.user_id)
        if role is None or member is None or member.bot:
            return
        if is_privileged_role(role):
            # Bindungen aus älteren Versionen wurden ohne Prüfung der Rechte angelegt.
            logger.warning(
                "Reaction Role: Rolle %s in %s hat Verwaltungs- oder Moderationsrechte und wird nicht vergeben.",
                role.id, guild.id,
            )
            return
        # Optionale Voraussetzungs-Rolle: fehlt sie, vergeben wir nichts und
        # nehmen die Reaktion des Mitglieds wieder weg (klares Feedback).
        if required_role_id is not None and not member.get_role(required_role_id):
            await self._remove_member_reaction(payload, guild, member)
            return
        try:
            await member.add_roles(role, reason="Reaction Role")
        except discord.Forbidden:
            logger.warning("Reaction Role: keine Berechtigung, %s in %s zu vergeben.", role.id, guild.id)
        except discord.HTTPException:
            logger.exception("Reaction Role: Vergeben fehlgeschlagen.")

    async def _remove_member_reaction(
        self,
        payload: discord.RawReactionActionEvent,
        guild: discord.Guild,
        member: discord.Member,
    ) -> None:
        """Entfernt die Reaktion eines Mitglieds (z.B. wenn die Voraussetzung fehlt)."""
        # Discord meldet auch diese Entfernung und nennt nicht, wer sie ausgelöst hat.
        # Ohne Merker verlöre das Mitglied eine Rolle, die es von Hand bekommen hat.
        now = time.monotonic()
        self._own_removals = {key: end for key, end in self._own_removals.items() if end > now}
        removal = (payload.message_id, member.id, payload.emoji.id or payload.emoji.name)
        expires = 0.0
        try:
            channel = await message_channel(guild, payload.channel_id)
            message = await channel.fetch_message(payload.message_id)
            self._own_removals[removal] = float("inf")  # das Ereignis kann vor der Antwort kommen
            await message.remove_reaction(payload.emoji, member)
            expires = time.monotonic() + OWN_REMOVAL_SECONDS
        except discord.Forbidden:
            logger.warning(
                "Reaction Role: keine Berechtigung, Reaktion in %s zu entfernen.", guild.id
            )
        except (ValueError, discord.HTTPException):
            logger.debug("Reaction Role: Reaktion entfernen fehlgeschlagen.", exc_info=True)
        finally:
            if self._own_removals.pop(removal, None) and expires:
                self._own_removals[removal] = expires

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        if payload.guild_id is None:
            return
        removal = (payload.message_id, payload.user_id, payload.emoji.id or payload.emoji.name)
        if self._own_removals.pop(removal, 0) > time.monotonic():
            return
        binding = self._find_binding(payload)
        if not binding:
            return
        role_id, _ = binding
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        role = guild.get_role(role_id)
        member = guild.get_member(payload.user_id)
        if member is None:
            try:
                member = await guild.fetch_member(payload.user_id)
            except discord.HTTPException:
                return
        if role is None or member.bot:
            return
        try:
            await member.remove_roles(role, reason="Reaction Role entfernt")
        except discord.Forbidden:
            logger.warning("Reaction Role: keine Berechtigung, %s in %s zu entfernen.", role.id, guild.id)
        except discord.HTTPException:
            logger.exception("Reaction Role: Entfernen fehlgeschlagen.")

    # --- Slash-Commands -------------------------------------------------------

    group = app_commands.Group(
        name="reactionrole",
        description="Reaction Roles verwalten (Nachricht + Emoji → Rolle).",
        guild_only=True,
        default_permissions=discord.Permissions(manage_roles=True),
    )

    @group.command(name="add", description="Bindet ein Emoji an einer Nachricht an eine Rolle.")
    @app_commands.describe(
        message_id="ID der Nachricht (Entwicklermodus → Rechtsklick → ID kopieren)",
        emoji="Emoji (Standard-Emoji oder Server-Emoji)",
        role="Rolle, die vergeben werden soll",
        channel="Channel der Nachricht (Standard: aktueller)",
        required_role="Optional: nur Mitglieder mit dieser Rolle bekommen die Reaction Role",
    )
    @guild_permissions_required(manage_roles=True)
    async def rr_add(
        self,
        interaction: discord.Interaction,
        message_id: str,
        emoji: str,
        role: discord.Role,
        # Threads ungelöst übernehmen: discord.py kennt archivierte nicht und bräche ab.
        channel: discord.TextChannel | discord.VoiceChannel | app_commands.AppCommandThread | None = None,
        required_role: discord.Role | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        target = channel or interaction.channel
        if not message_id.isdigit():
            await interaction.followup.send("⚠️ Ungültige Nachrichten-ID.", ephemeral=True)
            return
        problem = role_grant_error(interaction.guild, interaction.user, role)  # type: ignore[arg-type]
        if problem:
            await interaction.followup.send(ROLE_ERRORS[problem], ephemeral=True)
            return
        try:
            await self.bind(
                interaction.guild,  # type: ignore[arg-type]
                target.id,  # type: ignore[union-attr]
                int(message_id),
                emoji,
                role.id,
                required_role.id if required_role else None,
            )
        except (discord.HTTPException, ValueError) as exc:
            problem = bind_error(exc) if isinstance(exc, discord.HTTPException) else "message_not_found"
            await interaction.followup.send(f"⚠️ {BIND_ERROR_TEXTS[problem]}", ephemeral=True)
            return
        extra = f" (nur für {required_role.mention})" if required_role else ""
        await interaction.followup.send(
            f"✅ {emoji} an Nachricht `{message_id}` → {role.mention} gebunden{extra}.", ephemeral=True
        )

    @group.command(name="remove", description="Entfernt eine Reaction-Role-Bindung.")
    @app_commands.describe(message_id="ID der Nachricht", emoji="Das gebundene Emoji")
    @guild_permissions_required(manage_roles=True)
    async def rr_remove(self, interaction: discord.Interaction, message_id: str, emoji: str) -> None:
        if not message_id.isdigit():
            await interaction.response.send_message("⚠️ Ungültige Nachrichten-ID.", ephemeral=True)
            return
        ok = self.unbind(interaction.guild_id, int(message_id), emoji)  # type: ignore[arg-type]
        msg = "🗑️ Bindung entfernt." if ok else "⚠️ Keine passende Bindung gefunden."
        await interaction.response.send_message(msg, ephemeral=True)

    @group.command(name="list", description="Zeigt alle Reaction-Role-Bindungen dieses Servers.")
    @guild_permissions_required(manage_roles=True)
    async def rr_list(self, interaction: discord.Interaction) -> None:
        rows = self.db.list_reaction_roles(interaction.guild_id)
        if not rows:
            await interaction.response.send_message(
                "Noch keine Reaction Roles. Lege welche mit `/reactionrole add` an.", ephemeral=True
            )
            return
        lines = []
        for channel_id, message_id, emoji, role_id, required_role_id in rows:
            disp = emoji if ":" not in emoji else f"<:{emoji}>"
            req = f" · nur <@&{required_role_id}>" if required_role_id else ""
            role = interaction.guild.get_role(role_id)  # type: ignore[union-attr]
            blocked = " · ⚠️ wird wegen ihrer Moderationsrechte nicht vergeben" if role and is_privileged_role(role) else ""
            lines.append(f"• {disp} → <@&{role_id}>  (Nachricht `{message_id}`{req}){blocked}")
        await send_lines(interaction, lines)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ReactionRolesCog(bot))
