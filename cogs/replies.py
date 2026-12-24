"""Gemeinsame Helfer für Antworten: Discord-Längenlimits und erlaubte Erwähnungen."""

from __future__ import annotations

import logging
import re

import discord

logger = logging.getLogger("oaken-tower-bot")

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


async def send_embed(
    channel: discord.abc.Messageable, content: str | None, embed: discord.Embed, image: str | None,
    mentions: discord.AllowedMentions,
) -> None:
    """Sendet ein Embed mit eigenem Text und Bild aus dem WebPanel, notfalls gekürzt und ohne Bild.

    Discord lehnt sonst wegen eines zu langen Textes oder einer unbrauchbaren Bildadresse die
    ganze Nachricht ab. Welche Adressen es nimmt, zeigt sich erst beim Senden.
    """
    if embed.description and len(embed.description) > EMBED_TEXT_LIMIT:
        embed.description = embed.description[: EMBED_TEXT_LIMIT - 1] + "…"
    embed.set_image(url=image or None)
    try:
        await channel.send(content, embed=embed, allowed_mentions=mentions)
    except discord.HTTPException as exc:
        if exc.status != 400 or not image:
            raise
        logger.warning("Discord lehnt das Embed ab, neuer Versuch ohne Bild %s: %s", image[:200], exc)
        await channel.send(content, embed=embed.set_image(url=None), allowed_mentions=mentions)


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
