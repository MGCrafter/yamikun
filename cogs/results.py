"""Zeigt Ergebnisse, die schon gebucht sind, auch dann an, wenn Discord gerade hakt."""

from __future__ import annotations

import asyncio
import logging

import discord

logger = logging.getLogger("oaken-tower-bot")


async def answer_click(
    interaction: discord.Interaction, message: discord.Message | None, **changes
) -> None:
    """Bearbeitet die Nachricht eines Buttons.

    Scheitert die Antwort auf den Klick, wird die Nachricht direkt bearbeitet. Sonst bliebe
    der alte Stand mit toten Buttons stehen, obwohl die Entscheidung schon gefallen ist.
    """
    try:
        await interaction.response.edit_message(**changes)
    except Exception:  # noqa: BLE001 - neben HTTPException auch Verbindungsfehler
        if message is None:
            raise
        logger.warning("Antwort auf einen Klick fehlgeschlagen, bearbeite die Nachricht.", exc_info=True)
        await message.edit(**changes)


async def show_result(interaction: discord.Interaction, embed: discord.Embed) -> None:
    """Zeigt das Ergebnis eines Commands, notfalls als neue Nachricht."""
    ways = [interaction.edit_original_response, interaction.followup.send]
    if not interaction.response.is_done():
        ways.insert(0, interaction.response.send_message)
    for number, send in enumerate(ways, start=1):
        try:
            await send(embed=embed)
            return
        except Exception:  # noqa: BLE001 - neben HTTPException auch Verbindungsfehler
            if number == len(ways):
                raise
            logger.warning("Ergebnis konnte nicht angezeigt werden, neuer Versuch.", exc_info=True)


async def play_animation(
    interaction: discord.Interaction, frames: list[discord.Embed], result: discord.Embed, delay: float
) -> None:
    """Zeigt die Bilder nacheinander und dann das Ergebnis.

    Ein fehlendes Zwischenbild ist egal, das Ergebnis muss ankommen.
    """
    try:
        await interaction.response.send_message(embed=frames[0])
        for frame in frames[1:]:
            await asyncio.sleep(delay)
            await interaction.edit_original_response(embed=frame)
        await asyncio.sleep(delay)
    except Exception:  # noqa: BLE001 - neben HTTPException auch Verbindungsfehler
        logger.warning("Animation abgebrochen, zeige direkt das Ergebnis.", exc_info=True)
    await show_result(interaction, result)
