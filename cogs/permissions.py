"""Gemeinsame Rechteprüfungen für Slash-Commands und WebPanel."""

from __future__ import annotations

import os

import discord
from discord import app_commands

# Rechte über andere Mitglieder oder den Server. Rollen damit vergibt der Bot nie automatisch.
_PRIVILEGED = discord.Permissions.elevated() | discord.Permissions(
    1 << 51,  # Nachrichten anpinnen, den Namen kennen erst neuere Versionen von discord.py
    mention_everyone=True, manage_nicknames=True, move_members=True, mute_members=True,
    deafen_members=True, view_audit_log=True, manage_events=True,
)

ROLE_ERRORS = {
    "role_unassignable": (
        "⚠️ Diese Rolle kann ich nicht vergeben. Sie steht über meiner höchsten Rolle, "
        "wird von einer Integration verwaltet oder ist @everyone."
    ),
    "role_forbidden": (
        "⛔ Du kannst nur Rollen auswählen, die unter deiner höchsten Rolle stehen, "
        "und brauchst dafür **Rollen verwalten**."
    ),
    "role_privileged": (
        "⚠️ Rollen mit Verwaltungs- oder Moderationsrechten vergibt der Bot nicht automatisch. "
        "Gib sie den Mitgliedern von Hand."
    ),
}


class ChannelForbidden(Exception):
    """Der Aufrufer dürfte diesen Channel selbst nicht so ändern."""


def guild_permissions_required(**permissions: bool):
    """Wie ``checks.has_permissions``, zählt aber nur die Rechte auf dem ganzen Server.

    ``has_permissions`` prüft den aktuellen Channel. Dort kann jemand durch eine
    Channel-Freigabe Rechte haben, die auf dem Server nicht gelten.
    """
    def predicate(interaction: discord.Interaction) -> bool:
        own = interaction.user.guild_permissions
        missing = [name for name, wanted in permissions.items() if getattr(own, name) != wanted]
        if missing:
            raise app_commands.MissingPermissions(missing)
        return True

    return app_commands.check(predicate)


def global_owner_ids() -> set[int]:
    """User-IDs aus WEB_OWNER_IDS. Nur sie dürfen serverübergreifende Daten ändern."""
    raw = os.environ.get("WEB_OWNER_IDS", "").replace(" ", "")
    return {int(value) for value in raw.split(",") if value.isdigit()}


async def require_global_owner(interaction: discord.Interaction, action: str) -> bool:
    """Lehnt den Command ab, wenn der Aufrufer kein globaler Owner ist."""
    if interaction.user.id in global_owner_ids():
        return True
    await interaction.response.send_message(f"⛔ Nur globale Owner dürfen {action}.", ephemeral=True)
    return False


def may_write(member: discord.Member, channel: discord.abc.GuildChannel | discord.Thread) -> bool:
    """True, wenn das Mitglied den Channel oder Thread selbst sieht und dort schreiben darf."""
    permissions = channel.permissions_for(member)
    may_send = (
        permissions.send_messages_in_threads if isinstance(channel, discord.Thread)
        else permissions.send_messages
    )
    return permissions.view_channel and may_send


def may_manage(member: discord.Member, channel: discord.abc.GuildChannel) -> bool:
    """True, wenn das Mitglied den Channel selbst sieht und ihn ändern und löschen darf."""
    permissions = channel.permissions_for(member)
    return permissions.view_channel and permissions.manage_channels


async def require_writable(
    interaction: discord.Interaction, channel: discord.abc.GuildChannel | discord.Thread
) -> bool:
    """Lehnt den Command ab, wenn der Aufrufer im Ziel selbst nicht schreiben darf.

    Gilt für alle Commands, die festlegen, wo oder was der Bot schreibt. Abschalten geht ohne.
    """
    if may_write(interaction.user, channel):  # type: ignore[arg-type]
        return True
    await interaction.response.send_message(
        f"⛔ In {channel.mention} darfst du selbst nicht schreiben, deshalb schreibe ich dort auch nicht für dich.",
        ephemeral=True,
    )
    return False


def role_grant_error(guild: discord.Guild, actor: discord.Member, role: discord.Role) -> str | None:
    """Prüft, ob ``actor`` diese Rolle über den Bot vergeben darf (None = erlaubt).

    Entscheidend sind Bot *und* Aufrufer. Sonst könnte jemand mit einer niedrigen
    Rolle den Bot benutzen, um sich selbst höhere Rechte zu geben.
    """
    me = guild.me
    if role.is_default() or role.managed or me is None or role >= me.top_role:
        return "role_unassignable"
    if actor.id != guild.owner_id and (
        not actor.guild_permissions.manage_roles or role >= actor.top_role
    ):
        return "role_forbidden"
    return "role_privileged" if is_privileged_role(role) else None


def is_privileged_role(role: discord.Role) -> bool:
    """True für Rollen, mit denen man den Server verwalten oder moderieren kann.

    Rechte, die auf dem Server ohnehin alle haben, zählen nicht. Bei Discord darf @everyone
    anfangs alle erwähnen, und neue Rollen übernehmen das. Vergeben wird damit nichts Neues.
    """
    everyone = role.guild.default_role.permissions.value
    return bool(role.permissions.value & _PRIVILEGED.value & ~everyone)
