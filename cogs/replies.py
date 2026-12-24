"""Gemeinsame Helfer für Antworten: Discord-Längenlimits und erlaubte Erwähnungen."""

from __future__ import annotations

import re

import discord

MESSAGE_LIMIT = 2000
EMBED_TEXT_LIMIT = 4096
_ROLE_MENTION_RE = re.compile(r"<@&(\d+)>")


def split_lines(lines: list[str], limit: int = MESSAGE_LIMIT, sep: str = "\n") -> list[str]:
    """Verteilt Zeilen auf mehrere Texte, die jeweils in ``limit`` Zeichen passen."""
    parts: list[str] = []
    current = ""
    for line in lines:
        if len(line) > limit:
            line = line[: limit - 1] + "…"
        joined = f"{current}{sep}{line}" if current else line
        if len(joined) > limit:
            parts.append(current)
            joined = line
        current = joined
    return [*parts, current] if current else parts


def fit_lines(lines: list[str], limit: int, sep: str = "\n") -> str:
    """Kürzt am Ende und nennt die Anzahl der weggelassenen Zeilen."""
    text = sep.join(lines)
    kept = len(lines)
    while len(text) > limit:
        kept -= 1
        text = sep.join([*lines[:kept], f"+{len(lines) - kept} weitere"])
    return text


async def send_lines(interaction: discord.Interaction, lines: list[str]) -> None:
    """Antwortet nur für den Aufrufer sichtbar, bei Bedarf mit mehreren Nachrichten."""
    send = interaction.response.send_message
    for text in split_lines(lines):
        await send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        send = interaction.followup.send


def mentions_for(
    member: discord.Member, channel: discord.abc.GuildChannel | discord.Thread, text: str
) -> discord.AllowedMentions:
    """Erlaubt nur Erwähnungen, die ``member`` in diesem Channel selbst auslösen dürfte.

    @everyone und @here pingt über den Bot niemand, auch nicht mit dem Recht dazu.
    """
    unrestricted = channel.permissions_for(member).mention_everyone
    roles = [member.guild.get_role(int(rid)) for rid in dict.fromkeys(_ROLE_MENTION_RE.findall(text))]
    return discord.AllowedMentions(
        everyone=False,
        users=True,
        roles=[role for role in roles if role is not None and (unrestricted or role.mentionable)],
        replied_user=False,
    )
