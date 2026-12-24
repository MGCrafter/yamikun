"""Lange Listen auf Discords Längenlimits aufteilen und zum Blättern anzeigen."""

from __future__ import annotations

import discord

DESCRIPTION_LIMIT = 4096
FIELD_LIMIT = 1024


def split_text(parts: list[str], limit: int, sep: str = "\n") -> list[str]:
    """Verbindet die Teile zu möglichst wenigen Texten mit höchstens ``limit`` Zeichen."""
    texts: list[str] = []
    for part in parts:
        part = part[:limit]
        if texts and len(texts[-1]) + len(sep) + len(part) <= limit:
            texts[-1] += sep + part
        else:
            texts.append(part)
    return texts


class PageView(discord.ui.View):
    """◀/▶ durch die Beschreibungen eines Embeds; nur für den Aufrufer."""

    def __init__(self, viewer_id: int, embed: discord.Embed, pages: list[str]) -> None:
        super().__init__(timeout=180)
        self.viewer_id = viewer_id
        self.base = embed
        self.footer = embed.footer.text
        self.pages = pages
        self.index = 0
        self.message: discord.Message | None = None
        self._show(0)

    def _show(self, index: int) -> discord.Embed:
        self.index = index
        self.prev_button.disabled = index == 0
        self.next_button.disabled = index == len(self.pages) - 1
        self.base.description = self.pages[index]
        page = f"Seite {index + 1}/{len(self.pages)}"
        self.base.set_footer(text=f"{self.footer} · {page}" if self.footer else page)
        return self.base

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.viewer_id:
            return True
        await interaction.response.send_message("Das sind nicht deine Buttons 🙂", ephemeral=True)
        return False

    async def on_timeout(self) -> None:
        if self.message is None:
            return
        try:
            await self.message.edit(view=None)
        except discord.HTTPException:
            pass

    @discord.ui.button(emoji="◀", style=discord.ButtonStyle.secondary)
    async def prev_button(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await interaction.response.edit_message(embed=self._show(max(0, self.index - 1)), view=self)

    @discord.ui.button(emoji="▶", style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        last = len(self.pages) - 1
        await interaction.response.edit_message(embed=self._show(min(last, self.index + 1)), view=self)


async def send_pages(
    interaction: discord.Interaction, embed: discord.Embed, lines: list[str], *, ephemeral: bool = False
) -> None:
    """Sendet das Embed mit den Zeilen als Beschreibung, bei Bedarf auf mehreren Seiten."""
    pages = split_text(lines, DESCRIPTION_LIMIT)
    if len(pages) <= 1:
        embed.description = pages[0] if pages else None
        await interaction.response.send_message(embed=embed, ephemeral=ephemeral)
        return
    view = PageView(interaction.user.id, embed, pages)
    await interaction.response.send_message(embed=embed, view=view, ephemeral=ephemeral)
    view.message = await interaction.original_response()
