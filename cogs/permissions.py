"""Gemeinsame Rechteprüfungen für Slash-Commands und WebPanel."""

from __future__ import annotations

import os

import discord

# Rollen mit diesen Rechten darf der Bot nie zur Selbstbedienung anbieten.
_PRIVILEGED = discord.Permissions.elevated() | discord.Permissions(
    mention_everyone=True, manage_nicknames=True, move_members=True, mute_members=True,
    deafen_members=True, view_audit_log=True,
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
}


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
    return None


def is_privileged_role(role: discord.Role) -> bool:
    """True für Rollen mit Moderations- oder Verwaltungsrechten."""
    return bool(role.permissions.value & _PRIVILEGED.value)
