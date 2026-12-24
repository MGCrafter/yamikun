"""LFG (Looking for Group): Gruppensuche per Post mit Join/Leave-Buttons.

/lfg start braucht Größe, Beschreibung und Voice-Channel. Optional kann eine Rolle
zum Pingen gewählt werden (sonst wird die per /lfg setrole konfigurierte LFG-Rolle
gepingt). Löst der Host die Gruppe auf, wird der Post automatisch gelöscht.
Offene Posts stehen in der Datenbank: Nach 1 h oder nach einem Bot-Neustart werden
sie als abgelaufen markiert.
"""

from __future__ import annotations

import logging
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.permissions import ROLE_ERRORS, is_privileged_role, role_grant_error

logger = logging.getLogger("oaken-tower-bot")

LFG_TIMEOUT = 3600.0  # Post läuft nach 1 h ab
BAR_MAX_SIZE = 12     # Fortschrittsbalken nur bis zu dieser Gruppengröße zeigen


class LFGView(discord.ui.View):
    """Eine Gruppensuche mit Join/Leave-Buttons."""

    def __init__(
        self,
        host: discord.Member,
        size: int,
        note: str,
        channel: discord.VoiceChannel,
    ) -> None:
        # Der View-Timeout würde bei jedem Klick neu starten, deshalb läuft der Post
        # über LFGCog.expire_posts zu einem festen Zeitpunkt ab.
        super().__init__(timeout=None)
        self.expires_at = time.monotonic() + LFG_TIMEOUT
        self.host = host
        self.size = size
        self.note = note
        self.channel = channel
        self.members: list[discord.Member] = [host]

    def _set_join_disabled(self, disabled: bool) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button) and child.label == "Join":
                child.disabled = disabled

    def _bar(self) -> str:
        if self.size > BAR_MAX_SIZE:
            return ""
        return "🟩" * len(self.members) + "⬜" * (self.size - len(self.members))

    def render(self) -> discord.Embed:
        full = len(self.members) >= self.size
        if full:
            color, status = 0x2ECC71, "✅ Gruppe ist voll — viel Spaß!"
        else:
            color, status = 0x3498DB, f"🔎 Suche {self.size - len(self.members)} weitere…"

        embed = discord.Embed(title="🎮 Looking for Group", color=color)
        embed.set_author(name=f"{self.host.display_name} sucht eine Gruppe", icon_url=self.host.display_avatar.url)
        embed.set_thumbnail(url=self.host.display_avatar.url)
        embed.add_field(name="📝 Worum geht's?", value=self.note, inline=False)
        embed.add_field(name="🔊 Voice-Channel", value=self.channel.mention, inline=True)
        embed.add_field(name="👥 Plätze", value=f"{len(self.members)} / {self.size}", inline=True)

        bar = self._bar()
        members_str = "\n".join(
            f"{'👑' if m.id == self.host.id else '•'} {m.mention}" for m in self.members
        )
        value = (f"{bar}\n{members_str}" if bar else members_str)
        embed.add_field(name="Teilnehmer", value=value, inline=False)
        embed.add_field(name="Status", value=status, inline=False)
        embed.set_footer(text="Join/Leave per Button · Host kann mit Leave auflösen · läuft nach 1 h ab")
        return embed

    @discord.ui.button(label="Join", style=discord.ButtonStyle.success, emoji="✅")
    async def join(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if any(m.id == interaction.user.id for m in self.members):
            await interaction.response.send_message("Du bist schon in der Gruppe.", ephemeral=True)
            return
        if len(self.members) >= self.size:
            await interaction.response.send_message("Die Gruppe ist schon voll.", ephemeral=True)
            return
        self.members.append(interaction.user)
        if len(self.members) >= self.size:
            self._set_join_disabled(True)
        await interaction.response.edit_message(embed=self.render(), view=self)

    @discord.ui.button(label="Leave", style=discord.ButtonStyle.secondary, emoji="🚪")
    async def leave(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        # Host verlässt → Gruppe auflösen und Post löschen.
        if interaction.user.id == self.host.id:
            self.stop()
            await interaction.response.send_message(
                "🗑️ Gruppe aufgelöst — der Post wurde gelöscht.", ephemeral=True
            )
            try:
                await interaction.message.delete()
            except discord.HTTPException:
                pass
            return
        before = len(self.members)
        self.members = [m for m in self.members if m.id != interaction.user.id]
        if len(self.members) == before:
            await interaction.response.send_message("Du bist nicht in der Gruppe.", ephemeral=True)
            return
        self._set_join_disabled(False)
        await interaction.response.edit_message(embed=self.render(), view=self)


def _mark_expired(embed: discord.Embed) -> discord.Embed:
    """Ersetzt das letzte Feld (Status) eines LFG-Embeds."""
    embed.color = 0x95A5A6
    embed.remove_field(-1)
    embed.add_field(name="Status", value="⏱️ Abgelaufen.", inline=False)
    return embed.remove_footer()


class LFGCog(commands.Cog):
    """/lfg start, /lfg role, /lfg setrole."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.db = bot.db  # type: ignore[attr-defined]
        self.views: dict[int, LFGView] = {}

    async def cog_load(self) -> None:
        self.expire_loop.start()

    async def cog_unload(self) -> None:
        self.expire_loop.cancel()

    @tasks.loop(minutes=1)
    async def expire_loop(self) -> None:
        await self.expire_posts()

    @expire_loop.before_loop
    async def before_expire_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def expire_posts(self) -> None:
        """Beendet abgelaufene Posts und solche, deren Buttons niemand mehr bedient."""
        for row in self.db.list_lfg_posts():
            message_id = int(row["message_id"])
            view = self.views.get(message_id)
            if view and not view.is_finished() and time.monotonic() < view.expires_at:
                continue
            try:
                await self._expire_post(int(row["channel_id"]), message_id, view)
            except discord.DiscordServerError:
                continue  # Discord-Störung: im nächsten Durchlauf erneut versuchen.
            except discord.HTTPException as exc:
                logger.info("LFG-Post %s ist nicht mehr erreichbar: %s", message_id, exc)
            self.views.pop(message_id, None)
            self.db.remove_lfg_post(message_id)

    async def _expire_post(self, channel_id: int, message_id: int, view: LFGView | None) -> None:
        # Über den Channel bearbeiten: Das Token der Interaction gilt nur 15 Minuten.
        message = self.bot.get_partial_messageable(channel_id).get_partial_message(message_id)
        if view is not None:
            view.stop()
            embed = view.render()
        else:
            try:
                embeds = (await message.fetch()).embeds
            except discord.Forbidden:  # Ohne „Nachrichtenverlauf anzeigen“ fehlt nur der alte Inhalt.
                embeds = []
            embed = embeds[0] if embeds else discord.Embed(title="🎮 Looking for Group")
        await message.edit(embed=_mark_expired(embed), view=None)

    lfg = app_commands.Group(name="lfg", description="Gruppensuche (Looking for Group).", guild_only=True)

    @lfg.command(name="start", description="Erstelle eine Gruppensuche.")
    @app_commands.describe(
        size="Maximale Gruppengröße (2–25)",
        beschreibung="Worum geht's? (z.B. Modus, Rang, Uhrzeit)",
        channel="Voice-Channel, in dem gespielt wird",
        rolle="Optional: diese Rolle pingen (statt der LFG-Rolle)",
    )
    async def start(
        self,
        interaction: discord.Interaction,
        size: app_commands.Range[int, 2, 25],
        beschreibung: app_commands.Range[str, 1, 1024],
        channel: discord.VoiceChannel,
        rolle: discord.Role | None = None,
    ) -> None:
        # Ping-Ziel: gewählte Rolle, sonst die konfigurierte LFG-Rolle.
        role_id = self.db.get_lfg_role(interaction.guild_id)
        lfg_role = interaction.guild.get_role(role_id) if role_id else None
        if lfg_role is not None and lfg_role.is_default():
            lfg_role = None
        # Der Bot darf alle Rollen pingen, deshalb zählt hier das Recht des Mitglieds.
        if rolle is not None and (rolle.is_default() or not (
            rolle == lfg_role or rolle.mentionable or interaction.permissions.mention_everyone
        )):
            await interaction.response.send_message(
                "⛔ Diese Rolle darfst du hier nicht pingen. Wähle die LFG-Rolle oder eine Rolle, "
                "die alle erwähnen dürfen.",
                ephemeral=True,
            )
            return

        ping_role = rolle or lfg_role
        view = LFGView(interaction.user, size, beschreibung, channel)
        await interaction.response.send_message(
            content=ping_role.mention if ping_role else None,
            embed=view.render(),
            view=view,
            allowed_mentions=discord.AllowedMentions(
                everyone=False, users=False, replied_user=False, roles=[ping_role] if ping_role else False
            ),
        )
        message = await interaction.original_response()
        self.views[message.id] = view
        self.db.add_lfg_post(message.id, message.channel.id)

    @lfg.command(name="role", description="Melde dich für LFG-Pings an oder ab.")
    async def role(self, interaction: discord.Interaction) -> None:
        role_id = self.db.get_lfg_role(interaction.guild_id)
        role = interaction.guild.get_role(role_id) if role_id else None
        if role is None:
            await interaction.response.send_message(
                "⚠️ Es ist keine LFG-Rolle gesetzt. Ein Admin kann sie mit `/lfg setrole` festlegen.",
                ephemeral=True,
            )
            return
        # Auch früher gespeicherte Rollen prüfen: Hier bedient sich jedes Mitglied selbst.
        if is_privileged_role(role):
            await interaction.response.send_message(
                "⚠️ Die eingestellte LFG-Rolle hat Verwaltungsrechte und wird deshalb nicht vergeben. "
                "Ein Admin kann mit `/lfg setrole` eine andere Rolle festlegen.",
                ephemeral=True,
            )
            return
        try:
            if role in interaction.user.roles:
                await interaction.user.remove_roles(role, reason="LFG opt-out")
                await interaction.response.send_message(
                    f"🔕 Du bekommst keine {role.mention}-Pings mehr.", ephemeral=True
                )
            else:
                await interaction.user.add_roles(role, reason="LFG opt-in")
                await interaction.response.send_message(
                    f"🔔 Du bekommst jetzt {role.mention}-Pings.", ephemeral=True
                )
        except discord.Forbidden:
            await interaction.response.send_message(
                "⚠️ Mir fehlt die Berechtigung **Rollen verwalten** (oder die LFG-Rolle steht über meiner). "
                "Bitte einen Admin, das zu korrigieren.",
                ephemeral=True,
            )

    @lfg.command(name="setrole", description="Setzt die Rolle, die bei /lfg start gepingt wird.")
    @app_commands.describe(role="Die LFG-Ping-Rolle")
    async def setrole(self, interaction: discord.Interaction, role: discord.Role) -> None:
        # default_permissions wirkt bei Subcommands nicht, deshalb hier prüfen.
        problem = role_grant_error(interaction.guild, interaction.user, role)
        if problem:
            await interaction.response.send_message(ROLE_ERRORS[problem], ephemeral=True)
            return
        if is_privileged_role(role):
            await interaction.response.send_message(
                "⚠️ Rollen mit Verwaltungs- oder Moderationsrechten können keine LFG-Rolle sein, "
                "weil sich jedes Mitglied die LFG-Rolle selbst geben kann.",
                ephemeral=True,
            )
            return
        self.db.set_lfg_role(interaction.guild_id, role.id)
        await interaction.response.send_message(
            f"✅ LFG-Rolle gesetzt: {role.mention}. Mitglieder können sich mit `/lfg role` an-/abmelden.",
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(LFGCog(bot))
