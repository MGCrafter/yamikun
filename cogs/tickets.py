"""Ticket-System — privater Support pro Mitglied über Threads.

Ablauf:
- Ein **Panel** (Embed + Auswahlmenü) wird in einen Channel gepostet. Jede
  Auswahl entspricht einem konfigurierbaren **Thema** (z.B. Support, Bewerbung).
- Wählt jemand ein Thema, öffnet der Bot einen **privaten Thread** unter dem
  Panel-Channel — nur der Ersteller (und das Support-Team mit „Threads
  verwalten") sehen ihn. Die konfigurierte Support-Rolle wird gepingt.
- Im Ticket gibt es Buttons: **Übernehmen** (Claim) und **Schließen**. Beim
  Schließen wird ein **Transcript** (Textdatei) in den Log-Channel gepostet und
  der Thread archiviert/gesperrt.

Konfiguration: per `/ticket …`-Slash-Commands UND über das Webpanel. Beide rufen
dieselben Helfer dieses Cogs auf, damit Panel & Persistenz konsistent bleiben.

Persistente Komponenten (überleben Neustarts): Das Cog registriert in cog_load()
das Panel-Auswahlmenü (custom_id „ticket:open") und die Steuer-Buttons
(„ticket:claim" / „ticket:close") über bot.add_view().
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import time
from collections import Counter, defaultdict
from pathlib import Path

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from cogs.permissions import require_writable
from cogs.replies import EMBED_TEXT_LIMIT, fit_lines, send_lines
from cogs.unicode_emoji import normalize_unicode_emoji
from webpanel import constants

logger = logging.getLogger("oaken-tower-bot")

ACCENT = 0x7C3AED
MAX_OPEN_PER_USER = 3  # so viele offene Tickets darf ein Mitglied gleichzeitig haben
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024  # pro Datei im Transcript
MAX_TRANSCRIPT_BYTES = 50 * 1024 * 1024  # pro Ticket
MAX_GUILD_BYTES = 500 * 1024 * 1024  # pro Server, darüber werden die ältesten Anhänge gelöscht
# Ist der Server voll, weichen zuerst Anhänge von Mitgliedern, deren Tickets mehr als das
# belegen. Sonst könnte ein Einzelner mit immer neuen Tickets die aller anderen verdrängen.
MAX_OPENER_BYTES = 50 * 1024 * 1024
MIN_FREE_BYTES = 200 * 1024 * 1024  # bleibt frei, denn auf derselben Platte liegt die Datenbank
ATTACHMENT_SECONDS = 120.0  # Zeitlimit für alle Downloads eines Tickets
# Nur diese Formate zeigt das Transcript direkt an. Alles andere bekommt die Endung
# .bin, damit hochgeladenes HTML oder SVG nicht auf der Panel-Domain läuft.
IMAGE_EXTENSIONS = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}
# Bricht die Verbindung ab, wirft discord.py keinen eigenen Fehler, sondern den von aiohttp.
DISCORD_ERRORS = (discord.DiscordException, aiohttp.ClientError, OSError)
_CUSTOM_EMOJI_RE = re.compile(r"<?(?:(a)?:)?([A-Za-z0-9_]{2,32}):([0-9]{13,20})>?")


class EmptyHistory(Exception):
    """Discord liefert den Verlauf leer aus, statt das fehlende Recht zu melden."""


def _slug(text: str) -> str:
    """Thread-tauglicher Namensteil: Kleinbuchstaben, nur a-z0-9 und Bindestriche."""
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s or "ticket"


def normalize_category_emoji(raw: str) -> str | None:
    """Gibt ein von Discord nutzbares Emoji zurück (None = keins gewünscht).

    Wirft ValueError, wenn der Text kein Emoji ist, z. B. ``:bug:`` oder ``Bug``.
    """
    text = (raw or "").strip()
    if not text:
        return None
    if custom := _CUSTOM_EMOJI_RE.fullmatch(text):
        animated, name, emoji_id = custom.groups()
        return f"<{animated or ''}:{name}:{emoji_id}>"
    emoji = normalize_unicode_emoji(text)
    if emoji is None:
        raise ValueError(f"Kein gültiges Emoji: {text[:50]}")
    return emoji


def _opt_emoji(raw: str | None) -> discord.PartialEmoji | None:
    """Gespeichertes Emoji für SelectOption; ungültige Altwerte entfallen."""
    try:
        emoji = normalize_category_emoji(raw or "")
    except ValueError:
        return None
    return discord.PartialEmoji.from_str(emoji) if emoji else None


def _transcript_dir() -> Path:
    return constants.STATIC_DIR / "transcripts"


def _folder_names() -> set[str]:
    try:
        return {folder.name for folder in _transcript_dir().iterdir() if folder.is_dir()}
    except FileNotFoundError:  # noch nie ein Anhang gesichert
        return set()


def _folder_size(token: str) -> int:
    return sum(file.stat().st_size for file in (_transcript_dir() / token).iterdir())


def _write_file(path: Path, data: bytes) -> None:
    """Schreibt die Datei ganz oder gar nicht und lässt genug Platz für die Datenbank."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(path.parent).free - len(data) < MIN_FREE_BYTES:
        raise OSError(errno.ENOSPC, "Zu wenig freier Speicherplatz für Ticket-Anhänge")
    try:
        path.write_bytes(data)
    except OSError:
        path.unlink(missing_ok=True)
        raise


def _mark_expired(data: str, token: str) -> str:
    """Nimmt gelöschten Kopien den Link; Name und Text bleiben im Transcript."""
    try:
        messages = json.loads(data)
    except ValueError:
        return data
    for message in messages:
        for entry in message.get("attachments", []):
            if str(entry.get("url", "")).startswith(f"/static/transcripts/{token}/"):
                entry.update(url="", expired=True)
    return json.dumps(messages, ensure_ascii=False)


# --- Persistente UI-Komponenten ----------------------------------------------


class TicketCategorySelect(discord.ui.Select):
    """Auswahlmenü im Panel. Ein fester custom_id, Optionen kommen pro Server."""

    def __init__(self, cog: "TicketCog", categories: list[dict] | None = None) -> None:
        self.cog = cog
        options: list[discord.SelectOption] = []
        for cat in categories or []:
            options.append(
                discord.SelectOption(
                    label=cat["label"][:100],
                    value=str(cat["id"]),
                    description=(cat.get("description") or None) and cat["description"][:100],
                    emoji=_opt_emoji(cat.get("emoji")),
                )
            )
        if not options:
            # Default-Thema, wenn (noch) keine Kategorien angelegt sind.
            options = [discord.SelectOption(label="Support", value="0", emoji="🎫")]
        super().__init__(
            placeholder="Thema wählen, um ein Ticket zu öffnen…",
            min_values=1,
            max_values=1,
            options=options,
            custom_id="ticket:open",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.cog.open_ticket(interaction, self.values[0])


class TicketPanelView(discord.ui.View):
    """Persistente View für das Ticket-Panel."""

    def __init__(self, cog: "TicketCog", categories: list[dict] | None = None) -> None:
        super().__init__(timeout=None)
        self.add_item(TicketCategorySelect(cog, categories))


class TicketControlView(discord.ui.View):
    """Persistente Steuer-Buttons innerhalb eines Tickets."""

    def __init__(self, cog: "TicketCog") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="Übernehmen", style=discord.ButtonStyle.secondary,
        emoji="🙋", custom_id="ticket:claim",
    )
    async def claim(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self.cog.claim_ticket(interaction)

    @discord.ui.button(
        label="Schließen", style=discord.ButtonStyle.danger,
        emoji="🔒", custom_id="ticket:close",
    )
    async def close(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self.cog.close_ticket_flow(interaction)


# --- Cog ----------------------------------------------------------------------


class TicketCog(commands.Cog):
    """Ticket-System: Panel, private Threads, Claim/Close, Transcript-Log."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.db = bot.db  # type: ignore[attr-defined]
        self._opening: set[tuple[int, int]] = set()  # (Server, Mitglied) mit laufender Erstellung
        self._closing: set[int] = set()  # Threads, deren Ticket gerade geschlossen wird
        # Pro Server sichert immer nur ein Ticket seine Anhänge, sonst zählt keines die der anderen mit.
        self._storage_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def cog_load(self) -> None:
        # Persistente Views registrieren, damit Panel & Buttons nach einem
        # Neustart weiterhin reagieren (Dummy-Instanzen genügen — sie matchen
        # eingehende Interaktionen über die festen custom_ids).
        self.bot.add_view(TicketPanelView(self))
        self.bot.add_view(TicketControlView(self))

    # --- Hilfen ---------------------------------------------------------------

    @staticmethod
    def _is_support(member: discord.Member, cfg: dict) -> bool:
        if member.guild_permissions.manage_guild:
            return True
        role_id = cfg.get("support_role_id")
        return bool(role_id) and any(r.id == role_id for r in member.roles)

    def _panel_embed(self, cfg: dict) -> discord.Embed:
        return discord.Embed(title=cfg["title"], description=cfg["text"], color=ACCENT)

    async def _publish_panel(self, guild_id: int, cfg: dict, publish) -> discord.Message:
        """Sendet oder bearbeitet das Panel (``publish`` ist channel.send bzw. message.edit)."""
        embed = self._panel_embed(cfg)
        categories = self.db.list_ticket_categories(guild_id)
        try:
            return await publish(embed=embed, view=TicketPanelView(self, categories))
        except discord.HTTPException as exc:
            if exc.status != 400 or not any(cat["emoji"] for cat in categories):
                raise
            # Zum Beispiel ein Emoji von einem Server, auf dem der Bot nicht ist.
            logger.warning("Ticket-Panel (Guild %s) wird ohne Emojis angezeigt: %s", guild_id, exc)
            plain = [{**cat, "emoji": None} for cat in categories]
            return await publish(embed=embed, view=TicketPanelView(self, plain))

    async def post_panel(
        self, guild: discord.Guild, channel: discord.TextChannel
    ) -> discord.Message:
        """Postet das Panel, aktiviert das System und löscht erst danach das alte Panel."""
        cfg = self.db.get_ticket_config(guild.id)
        msg = await self._publish_panel(guild.id, cfg, channel.send)
        self.db.set_ticket_panel(guild.id, channel.id, msg.id)
        self.db.set_ticket_config(guild.id, enabled=True)
        if cfg["panel_channel_id"] and cfg["panel_message_id"]:
            old_ch = guild.get_channel(cfg["panel_channel_id"])
            if isinstance(old_ch, discord.TextChannel):
                try:
                    old = await old_ch.fetch_message(cfg["panel_message_id"])
                    await old.delete()
                except DISCORD_ERRORS:
                    pass
        return msg

    async def refresh_panel(self, guild: discord.Guild) -> None:
        """Bestehendes Panel an geänderte Kategorien/Texte anpassen (falls vorhanden)."""
        cfg = self.db.get_ticket_config(guild.id)
        if not (cfg["panel_channel_id"] and cfg["panel_message_id"]):
            return
        ch = guild.get_channel(cfg["panel_channel_id"])
        if not isinstance(ch, discord.TextChannel):
            return
        try:
            msg = await ch.fetch_message(cfg["panel_message_id"])
            await self._publish_panel(guild.id, cfg, msg.edit)
        except DISCORD_ERRORS:
            logger.warning("Ticket-Panel (Guild %s) wurde nicht aktualisiert.", guild.id, exc_info=True)

    async def _count_open_tickets(self, guild: discord.Guild, user_id: int) -> int:
        """Zählt offene Tickets und schließt vorher solche, deren Thread gelöscht wurde."""
        if self.db.count_open_tickets(guild.id, user_id) >= MAX_OPEN_PER_USER:
            for ticket in self.db.list_open_tickets(guild.id):
                if ticket["opener_id"] != user_id or guild.get_thread(ticket["thread_id"]):
                    continue
                try:
                    await guild.fetch_channel(ticket["thread_id"])
                except discord.NotFound:
                    self.db.close_ticket(ticket["thread_id"])
                except DISCORD_ERRORS:
                    pass  # nicht prüfbar, also zählt das Ticket weiter
        return self.db.count_open_tickets(guild.id, user_id)

    @commands.Cog.listener()
    async def on_raw_thread_delete(self, payload: discord.RawThreadDeleteEvent) -> None:
        self.db.close_ticket(payload.thread_id)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        # Archivierte Threads meldet discord.py beim Löschen des Channels nicht einzeln.
        self.db.close_channel_tickets(channel.id)

    async def _answer(
        self, interaction: discord.Interaction, text: str, thread: discord.Thread | None = None
    ) -> None:
        """Antwortet nach dem ersten Lebenszeichen, mit ``thread`` für alle im Ticket sichtbar.

        Ist der Klick abgelaufen, geht die Antwort als normale Nachricht in den Thread.
        """
        mentions = discord.AllowedMentions.none()
        try:
            await interaction.followup.send(text, ephemeral=thread is None, allowed_mentions=mentions)
            return
        except DISCORD_ERRORS as exc:
            logger.warning("Ticket: Antwort auf den Klick nicht möglich: %s", exc)
        if thread is not None:
            try:
                await thread.send(text, allowed_mentions=mentions)
            except DISCORD_ERRORS as exc:
                logger.warning("Ticket %s: Hinweis nicht möglich: %s", thread.id, exc)

    # --- Kern-Aktionen (von Buttons UND Slash-Commands genutzt) ---------------

    async def open_ticket(self, interaction: discord.Interaction, value: str) -> None:
        guild = interaction.guild
        if guild is None:
            return
        cfg = self.db.get_ticket_config(guild.id)
        if not cfg["enabled"]:
            await interaction.response.send_message(
                "🎫 Das Ticket-System ist gerade deaktiviert.", ephemeral=True
            )
            return
        parent = interaction.channel
        if not isinstance(parent, discord.TextChannel):
            await interaction.response.send_message(
                "⚠️ Hier lassen sich keine Tickets öffnen.", ephemeral=True
            )
            return
        # Mehrere schnelle Klicks sähen sonst alle noch den alten Ticket-Stand.
        key = (guild.id, interaction.user.id)
        if key in self._opening:
            await interaction.response.send_message("⏳ Dein Ticket wird gerade erstellt.", ephemeral=True)
            return
        self._opening.add(key)
        try:
            await interaction.response.defer(ephemeral=True)
            await self._create_ticket(interaction, guild, parent, cfg, value)
        except Exception:  # noqa: BLE001 - ohne Antwort stünde beim Mitglied ewig „denkt nach…“
            logger.exception("Ticket konnte nicht erstellt werden (Guild %s).", guild.id)
            await self._answer(
                interaction, "⚠️ Das Ticket konnte nicht erstellt werden. Versuch es gleich noch mal."
            )
        finally:
            self._opening.discard(key)

    async def _create_ticket(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        parent: discord.TextChannel,
        cfg: dict,
        value: str,
    ) -> None:
        if await self._count_open_tickets(guild, interaction.user.id) >= MAX_OPEN_PER_USER:
            await interaction.followup.send(
                f"⚠️ Du hast bereits {MAX_OPEN_PER_USER} offene Tickets. "
                "Schließe erst eines, bevor du ein neues öffnest. Fehlt darin der Button, hilft `/ticket close`.",
                ephemeral=True,
            )
            return

        cat_id: int | None = None
        label = "Support"
        if value and value.isdigit() and value != "0":
            cat = self.db.get_ticket_category(guild.id, int(value))
            if cat:
                cat_id, label = cat["id"], cat["label"]

        number = self.db.next_ticket_number(guild.id)
        name = f"ticket-{number:04d}-{_slug(interaction.user.display_name)}"[:100]
        try:
            thread = await parent.create_thread(
                name=name,
                type=discord.ChannelType.private_thread,
                invitable=False,
                reason=f"Ticket #{number} von {interaction.user}",
            )
        except discord.Forbidden:
            await interaction.followup.send(
                "⚠️ Ich darf hier keine privaten Threads erstellen. Bitte gib mir das "
                "Recht **Private Threads erstellen** in diesem Channel.",
                ephemeral=True,
            )
            return

        try:
            self.db.create_ticket(
                thread.id, guild.id, parent.id, interaction.user.id, cat_id, label, number, time.time()
            )
            await self._send_first_message(thread, interaction.user, cfg, number, label)
        except Exception as exc:  # noqa: BLE001 - ein Ticket ohne Nachricht und Buttons nützt niemandem
            await self._discard_ticket(thread)
            if not isinstance(exc, discord.Forbidden):
                raise
            logger.warning("Ticket (Guild %s): keine Schreibrechte in Threads: %s", guild.id, exc)
            await self._answer(
                interaction,
                "⚠️ Ich darf hier nicht in Threads schreiben. Bitte gib mir in diesem Channel die Rechte "
                "**Nachrichten in Threads senden** und **Links einbetten**.",
            )
            return
        await self._answer(interaction, f"✅ Dein Ticket wurde erstellt: {thread.mention}")

    async def _discard_ticket(self, thread: discord.Thread) -> None:
        """Räumt ein halb erstelltes Ticket weg, damit es nicht als offen zählt."""
        self.db.delete_ticket(thread.id)
        try:
            await thread.delete()
        except DISCORD_ERRORS as exc:
            logger.warning("Ticket-Thread %s konnte nicht gelöscht werden: %s", thread.id, exc)
            try:  # Seine eigenen Threads darf der Bot auch ohne „Threads verwalten“ archivieren.
                await thread.edit(archived=True)
            except DISCORD_ERRORS:
                pass

    async def _send_first_message(
        self, thread: discord.Thread, opener: discord.Member, cfg: dict, number: int, label: str
    ) -> None:
        guild = thread.guild
        try:
            await thread.add_user(opener)
        except DISCORD_ERRORS:
            pass  # Die Erwähnung unten holt das Mitglied ebenfalls in den Thread.

        support_role = guild.get_role(cfg["support_role_id"]) if cfg["support_role_id"] else None
        ping = f"{support_role.mention} " if support_role else ""
        embed = discord.Embed(
            title=f"🎫 Ticket #{number:04d} · {label}",
            description=(
                f"Hallo {opener.mention}! Beschreibe dein Anliegen bitte so "
                "genau wie möglich — ein Teammitglied meldet sich gleich bei dir.\n\n"
                "Mit **Schließen** kannst du das Ticket beenden, wenn alles erledigt ist."
            ),
            color=ACCENT,
        )
        embed.set_footer(text=f"Geöffnet von {opener.display_name}")
        await thread.send(
            content=f"{ping}{opener.mention}".strip(),
            embed=embed,
            view=TicketControlView(self),
            allowed_mentions=discord.AllowedMentions(users=True, roles=True, everyone=False),
        )

    async def claim_ticket(self, interaction: discord.Interaction) -> None:
        ticket = self.db.get_ticket(interaction.channel_id)
        if not ticket or ticket["status"] != "open" or interaction.channel_id in self._closing:
            await interaction.response.send_message(
                "⚠️ Das ist kein offenes Ticket.", ephemeral=True
            )
            return
        cfg = self.db.get_ticket_config(interaction.guild_id)
        if not self._is_support(interaction.user, cfg):  # type: ignore[arg-type]
            await interaction.response.send_message(
                "⛔ Nur das Support-Team kann Tickets übernehmen.", ephemeral=True
            )
            return
        if ticket["claimed_by"]:
            await interaction.response.send_message(
                f"ℹ️ Dieses Ticket wurde bereits von <@{ticket['claimed_by']}> übernommen.",
                ephemeral=True,
            )
            return
        self.db.set_ticket_claimed(interaction.channel_id, interaction.user.id)
        await interaction.response.send_message(
            f"🙋 {interaction.user.mention} kümmert sich jetzt um dieses Ticket."
        )

    async def close_ticket_flow(self, interaction: discord.Interaction) -> None:
        thread = interaction.channel
        if not isinstance(thread, discord.Thread):
            await interaction.response.send_message(
                "⚠️ Dieser Befehl funktioniert nur in einem Ticket-Thread.", ephemeral=True
            )
            return
        ticket = self.db.get_ticket(thread.id)
        # Ist der Thread trotz geschlossenem Ticket nicht gesperrt, ging beim ersten Mal etwas schief.
        if not ticket or (ticket["status"] != "open" and thread.locked):
            await interaction.response.send_message(
                "⚠️ Das ist kein offenes Ticket.", ephemeral=True
            )
            return
        cfg = self.db.get_ticket_config(interaction.guild_id)
        is_admin = interaction.user.guild_permissions.manage_guild  # type: ignore[union-attr]
        is_opener = interaction.user.id == ticket["opener_id"]
        is_claimer = bool(ticket["claimed_by"]) and interaction.user.id == ticket["claimed_by"]
        if not (is_admin or is_opener or is_claimer):
            if ticket["claimed_by"]:
                hint = (
                    f"⛔ Dieses Ticket bearbeitet <@{ticket['claimed_by']}>. "
                    "Nur der Bearbeiter oder ein Admin kann es schließen."
                )
            else:
                hint = (
                    "⛔ Übernimm das Ticket zuerst mit **Übernehmen** — danach kannst nur du "
                    "(oder ein Admin) es schließen."
                )
            await interaction.response.send_message(
                hint, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
            )
            return
        if thread.id in self._closing:  # sonst erzeugt ein Doppelklick zwei Transcripts
            await interaction.response.send_message("⏳ Das Ticket wird gerade geschlossen.", ephemeral=True)
            return
        self._closing.add(thread.id)
        try:
            if ticket["status"] != "open" and self._has_transcript(thread.id):
                await self._lock_again(interaction, thread)
                return
            saved = await self._finalize_close(interaction, thread, ticket, cfg)
        finally:
            self._closing.discard(thread.id)
        # Erst jetzt kopieren: Schließen und Transcript hängen nicht an den Downloads.
        if saved is not None:
            try:
                await self._store_attachments(ticket, *saved)
            except Exception:  # noqa: BLE001 - das Ticket selbst ist fertig geschlossen
                logger.exception("Ticket %s: Anhänge konnten nicht gesichert werden.", thread.id)

    def _has_transcript(self, thread_id: int) -> bool:
        """False auch bei einem leeren: Ältere Versionen speicherten es ohne Leserecht so."""
        token = self.db.get_transcript_token(thread_id)
        return token is not None and self.db.get_ticket_transcript(token)["message_count"] > 0

    async def _lock_again(self, interaction: discord.Interaction, thread: discord.Thread) -> None:
        """Holt das Sperren nach. Transcript und Log-Eintrag gibt es schon."""
        try:
            await interaction.response.defer(ephemeral=True)
        except DISCORD_ERRORS as exc:
            logger.warning("Ticket %s: Antwort nicht möglich: %s", thread.id, exc)
        problem = await self._lock_thread(thread, interaction.user)
        await self._answer(
            interaction,
            f"⚠️ Ich kann den Thread immer noch nicht sperren. {problem}" if problem
            else "🔒 Der Thread ist jetzt gesperrt.",
        )

    async def _lock_thread(self, thread: discord.Thread, closed_by: discord.abc.User) -> str | None:
        """Archiviert und sperrt den Thread. Bei einem Fehler kommt der Grund für die Mitglieder zurück."""
        try:
            await thread.edit(
                archived=True, locked=True, reason=f"Ticket geschlossen von {closed_by}"
            )
        except discord.NotFound:
            return None  # schon gelöscht
        except DISCORD_ERRORS as exc:
            logger.warning("Ticket-Thread %s konnte nicht gesperrt werden: %s", thread.id, exc)
            if isinstance(exc, discord.Forbidden):
                return "Mir fehlt das Recht **Threads verwalten**."
            return "Discord hat gerade eine Störung."
        return None

    async def _finalize_close(
        self, interaction: discord.Interaction, thread: discord.Thread, ticket: dict, cfg: dict
    ) -> tuple[str, list[dict], list[tuple[dict, discord.Attachment]]] | None:
        """Sichert das Transcript und sperrt den Thread. None, wenn das Ticket offen bleibt.

        Geschlossen gilt das Ticket erst mit gespeichertem Transcript. Scheitert vorher
        etwas oder startet der Bot neu, lässt es sich einfach noch mal schließen.
        """
        guild, closed_by = thread.guild, interaction.user
        try:
            await interaction.response.send_message(
                f"🔒 Ticket wird von {closed_by.mention} geschlossen — Transcript wird gesichert…"
            )
        except DISCORD_ERRORS:
            logger.warning("Ticket %s: Antwort nicht möglich, wird trotzdem geschlossen.", thread.id)

        # Nachrichten strukturiert sammeln und als Transcript (für die Web-Ansicht)
        # speichern — unabhängig davon, ob ein Log-Channel gesetzt ist.
        try:
            messages, attachments = await self._collect_messages(thread)
            if not messages:  # Mindestens der Hinweis von eben steht in jedem Ticket.
                raise EmptyHistory
            token = await self._save_transcript(ticket, messages, guild, closed_by)
            self.db.close_ticket(thread.id)
        except Exception as exc:  # noqa: BLE001 - ohne Transcript darf das Ticket nie zugehen
            logger.exception("Ticket %s: Transcript konnte nicht gesichert werden.", thread.id)
            hint = (
                "Ich brauche in diesem Channel die Rechte **Kanal anzeigen** und **Nachrichtenverlauf anzeigen**."
                if isinstance(exc, (discord.Forbidden, EmptyHistory)) else "Versuch es gleich noch mal."
            )
            await self._answer(
                interaction,
                f"⚠️ Das Transcript konnte nicht gesichert werden, das Ticket bleibt offen. {hint}",
                thread,
            )
            return None

        problem = await self._lock_thread(thread, closed_by)
        await self._post_log(guild, ticket, cfg, closed_by, token, len(messages), problem)
        if problem:
            await self._answer(
                interaction,
                "⚠️ Das Ticket ist geschlossen und das Transcript gesichert, aber ich kann den Thread "
                f"nicht sperren. {problem} Neue Nachrichten kommen nicht mehr ins Transcript. "
                "Klickt später noch einmal auf **Schließen**, dann sperre ich ihn.",
                thread,
            )
        return token, messages, attachments

    async def _save_transcript(
        self, ticket: dict, messages: list[dict], guild: discord.Guild, closed_by: discord.abc.User
    ) -> str:
        opener = guild.get_member(ticket["opener_id"])
        # Beim zweiten Versuch das Transcript des ersten ersetzen.
        token = self.db.get_transcript_token(ticket["thread_id"]) or secrets.token_urlsafe(16)

        def save() -> None:
            self.db.save_ticket_transcript(
                token=token,
                thread_id=ticket["thread_id"],
                guild_id=guild.id,
                number=ticket["number"],
                category_label=ticket["category_label"],
                opener_id=ticket["opener_id"],
                opener_name=opener.display_name if opener else str(ticket["opener_id"]),
                closed_by_id=closed_by.id,
                closed_by_name=getattr(closed_by, "display_name", str(closed_by)),
                closed_at=time.time(),
                message_count=len(messages),
                data=json.dumps(messages, ensure_ascii=False),
            )

        try:
            save()
        except sqlite3.OperationalError:
            # Platte voll? Dann hilft es, Anhänge über dem Limit zu löschen.
            async with self._storage_locks[guild.id]:
                await self._make_room(guild.id, ticket["opener_id"], 0)
            save()
        return token

    async def _post_log(
        self, guild: discord.Guild, ticket: dict, cfg: dict, closed_by: discord.abc.User,
        token: str, message_count: int, problem: str | None,
    ) -> None:
        """Postet im Log-Channel ein Embed mit Link zum Web-Transcript."""
        log_ch = guild.get_channel(cfg["log_channel_id"]) if cfg.get("log_channel_id") else None
        if not isinstance(log_ch, discord.TextChannel):
            return
        base = os.environ.get("WEB_BASE_URL", "").rstrip("/")
        url = f"{base}/t/{token}" if base else None
        embed = discord.Embed(
            title=f"🎫 Ticket #{ticket['number']:04d} geschlossen · {ticket['category_label']}",
            color=ACCENT,
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="Ersteller", value=f"<@{ticket['opener_id']}>", inline=True)
        if ticket["claimed_by"]:
            embed.add_field(name="Bearbeitet von", value=f"<@{ticket['claimed_by']}>", inline=True)
        embed.add_field(name="Geschlossen von", value=closed_by.mention, inline=True)
        embed.add_field(name="Nachrichten", value=str(message_count), inline=True)
        if problem:
            embed.add_field(
                name="⚠️ Thread nicht gesperrt",
                value=f"<#{ticket['thread_id']}> ist weiter beschreibbar. {problem}", inline=False,
            )
        view = None
        if url:
            embed.add_field(name="Transcript", value=f"[Im Browser ansehen →]({url})", inline=False)
            view = discord.ui.View()
            view.add_item(discord.ui.Button(label="Transcript ansehen", url=url, emoji="🧾"))
        else:
            embed.set_footer(text="WEB_BASE_URL ist nicht gesetzt — kein öffentlicher Link.")
        try:
            await log_ch.send(embed=embed, view=view)
        except DISCORD_ERRORS:
            logger.exception("Ticket-Log konnte nicht gepostet werden.")

    # --- Anhänge sichern ------------------------------------------------------

    async def _store_attachments(
        self, ticket: dict, token: str, messages: list[dict],
        attachments: list[tuple[dict, discord.Attachment]],
    ) -> None:
        """Sichert Anhänge, denn Discord-Links laufen nach etwa einem Tag ab."""
        guild_id = ticket["guild_id"]
        async with self._storage_locks[guild_id]:
            needed = min(
                MAX_TRANSCRIPT_BYTES,
                sum(a.size for _entry, a in attachments if a.size <= MAX_ATTACHMENT_BYTES),
            )
            if not await self._make_room(guild_id, ticket["opener_id"], needed) or not attachments:
                return
            try:
                if await self._copy_attachments(token, attachments, needed):
                    self.db.set_transcript_data(token, json.dumps(messages, ensure_ascii=False))
                    return
            except sqlite3.Error:
                logger.exception("Transcript %s: Links der gesicherten Anhänge nicht gespeichert.", token)
            # Ohne Eintrag im Transcript würden die Dateien nur Platz belegen.
            await asyncio.to_thread(shutil.rmtree, _transcript_dir() / token, ignore_errors=True)

    async def _make_room(self, guild_id: int, opener_id: int, needed: int) -> bool:
        """Löscht die ältesten Anhänge des Servers, bis ``needed`` Bytes ins Limit passen.

        Nur mit der Sperre des Servers aufrufen. False, wenn sich nichts löschen lässt.
        """
        names = await asyncio.to_thread(_folder_names)
        owners = self.db.get_transcript_owners(names)
        for token in names - owners.keys():
            # Zum Beispiel nach einem zurückgespielten Datenbank-Backup: Hierher führt kein Link mehr.
            await asyncio.to_thread(shutil.rmtree, _transcript_dir() / token, ignore_errors=True)
        rows = sorted(
            (row for row in owners.values() if row["guild_id"] == guild_id), key=lambda row: row["closed_at"]
        )
        sizes = await asyncio.to_thread(lambda: {row["token"]: _folder_size(row["token"]) for row in rows})
        used: Counter[int] = Counter({opener_id: needed})
        for row in rows:
            used[row["opener_id"]] += sizes[row["token"]]
        while rows and used.total() > MAX_GUILD_BYTES:
            oldest = next((row for row in rows if used[row["opener_id"]] > MAX_OPENER_BYTES), rows[0])
            if not await self._expire_attachments(oldest["token"]):
                return False
            used[oldest["opener_id"]] -= sizes[oldest["token"]]
            rows.remove(oldest)
        return True

    async def _expire_attachments(self, token: str) -> bool:
        """Löscht die Anhänge eines Transcripts, der Text bleibt."""
        data = self.db.get_ticket_transcript(token)["data"]
        data = await asyncio.to_thread(_mark_expired, data, token)
        marked = True
        try:
            self.db.set_transcript_data(token, data)
        except sqlite3.OperationalError:
            marked = False  # Bei voller Platte klappt das erst, wenn die Dateien weg sind.
        try:
            await asyncio.to_thread(shutil.rmtree, _transcript_dir() / token)
        except OSError:
            logger.exception("Alte Ticket-Anhänge konnten nicht gelöscht werden (%s).", token)
            return False
        if not marked:
            self.db.set_transcript_data(token, data)
        return True

    async def _copy_attachments(
        self, token: str, attachments: list[tuple[dict, discord.Attachment]], free: int
    ) -> bool:
        """Kopiert höchstens ``free`` Bytes und aktualisiert die Transcript-Einträge direkt.

        Zu große oder fehlgeschlagene Dateien behalten den Discord-Link. True, wenn etwas
        kopiert wurde.
        """
        folder = _transcript_dir() / token
        copied = False
        deadline = time.monotonic() + ATTACHMENT_SECONDS
        for entry, attachment in attachments:
            seconds = deadline - time.monotonic()
            if seconds <= 0:
                logger.warning("Ticket-Anhänge: Zeitlimit erreicht, Rest behält den Discord-Link.")
                break
            if attachment.size > min(MAX_ATTACHMENT_BYTES, free):
                continue
            kind = (attachment.content_type or "").split(";")[0].strip().lower()
            extension = IMAGE_EXTENSIONS.get(kind, ".bin")
            name = f"{secrets.token_hex(8)}{extension}"
            try:
                data = await asyncio.wait_for(attachment.read(), seconds)
            except Exception:  # noqa: BLE001 - ein Anhang darf den Rest nicht verhindern
                logger.warning("Ticket-Anhang konnte nicht geladen werden.", exc_info=True)
                continue
            if len(data) > free:
                continue
            try:
                await asyncio.to_thread(_write_file, folder / name, data)
            except OSError as exc:
                logger.warning("Ticket-Anhänge: Speichern nicht möglich, Rest behält den Discord-Link: %s", exc)
                break
            free, copied = free - len(data), True
            entry.update(url=f"/static/transcripts/{token}/{name}", is_image=extension != ".bin")
        return copied

    async def _collect_messages(
        self, thread: discord.Thread
    ) -> tuple[list[dict], list[tuple[dict, discord.Attachment]]]:
        """Liest den Verlauf als serialisierbare Liste, dazu die Anhänge mit ihrem Eintrag."""
        out: list[dict] = []
        attachments: list[tuple[dict, discord.Attachment]] = []
        async for m in thread.history(limit=None, oldest_first=True):
            entries = [
                (
                    {
                        "url": a.url,
                        "name": a.filename,
                        "is_image": bool((a.content_type or "").startswith("image/")),
                    },
                    a,
                )
                for a in m.attachments
            ]
            attachments += entries
            out.append({
                "author_id": str(m.author.id),
                "author_name": m.author.display_name,
                "avatar": str(m.author.display_avatar.url),
                "bot": bool(m.author.bot),
                "ts": m.created_at.timestamp(),
                "content": (m.clean_content or "")[:4000],
                "attachments": [entry for entry, _attachment in entries],
            })
            if len(out) >= 2000:  # Schutz vor extrem langen Tickets
                break
        return out, attachments

    # --- Slash-Commands -------------------------------------------------------

    group = app_commands.Group(
        name="ticket", description="Ticket-System verwalten und nutzen.", guild_only=True
    )
    category = app_commands.Group(
        name="category", description="Ticket-Themen verwalten (Panel-Optionen).", parent=group
    )

    async def _require_manage(self, interaction: discord.Interaction) -> bool:
        if interaction.user.guild_permissions.manage_guild:  # type: ignore[union-attr]
            return True
        await interaction.response.send_message(
            "⛔ Dafür brauchst du die Berechtigung **Server verwalten**.", ephemeral=True
        )
        return False

    @group.command(name="panel", description="Postet (oder erneuert) das Ticket-Panel in einem Channel.")
    @app_commands.describe(channel="Channel fürs Panel (Standard: aktueller Channel)")
    async def ticket_panel(
        self, interaction: discord.Interaction, channel: discord.TextChannel | None = None
    ) -> None:
        if not await self._require_manage(interaction):
            return
        target = channel or interaction.channel
        if not isinstance(target, discord.TextChannel):
            await interaction.response.send_message(
                "⚠️ Bitte einen normalen Text-Channel wählen.", ephemeral=True
            )
            return
        if not await require_writable(interaction, target):
            return
        await interaction.response.defer(ephemeral=True)
        try:
            await self.post_panel(interaction.guild, target)  # type: ignore[arg-type]
        except discord.Forbidden:
            await interaction.followup.send(
                f"⚠️ Ich darf in {target.mention} nicht schreiben.", ephemeral=True
            )
            return
        except discord.HTTPException:
            logger.exception("Ticket-Panel konnte nicht gepostet werden (Guild %s).", interaction.guild_id)
            await interaction.followup.send(
                "⚠️ Discord hat das Panel abgelehnt. Das bisherige Panel bleibt bestehen.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            f"✅ Ticket-Panel in {target.mention} gepostet. Das System ist aktiv.", ephemeral=True
        )

    @group.command(name="disable", description="Deaktiviert das Ticket-System (Panel bleibt entfernt).")
    async def ticket_disable(self, interaction: discord.Interaction) -> None:
        if not await self._require_manage(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        cfg = self.db.get_ticket_config(interaction.guild_id)
        if cfg["panel_channel_id"] and cfg["panel_message_id"]:
            ch = interaction.guild.get_channel(cfg["panel_channel_id"])  # type: ignore[union-attr]
            if isinstance(ch, discord.TextChannel):
                try:
                    msg = await ch.fetch_message(cfg["panel_message_id"])
                    await msg.delete()
                except DISCORD_ERRORS:
                    pass
        self.db.set_ticket_panel(interaction.guild_id, None, None)
        self.db.set_ticket_config(interaction.guild_id, enabled=False)
        await interaction.followup.send(
            "🎫 Ticket-System deaktiviert und Panel entfernt.", ephemeral=True
        )

    @group.command(name="setrole", description="Legt die Support-Rolle fest (wird bei neuen Tickets gepingt).")
    @app_commands.describe(role="Rolle des Support-Teams")
    async def ticket_setrole(self, interaction: discord.Interaction, role: discord.Role) -> None:
        if not await self._require_manage(interaction):
            return
        if not (role.mentionable or interaction.user.guild_permissions.mention_everyone):  # type: ignore[union-attr]
            await interaction.response.send_message(
                f"⛔ Neue Tickets pingen diese Rolle, und {role.mention} darfst du selbst nicht erwähnen. "
                "Nimm eine Rolle, die alle erwähnen dürfen, oder frag jemanden mit dem Recht **Alle Rollen erwähnen**.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        self.db.set_ticket_config(interaction.guild_id, support_role_id=role.id)
        await interaction.response.send_message(
            f"✅ Support-Rolle auf {role.mention} gesetzt.", ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @group.command(name="setlog", description="Channel für Ticket-Transcripts festlegen (leer = aus).")
    @app_commands.describe(channel="Log-Channel (weglassen, um das Logging abzuschalten)")
    async def ticket_setlog(
        self, interaction: discord.Interaction, channel: discord.TextChannel | None = None
    ) -> None:
        if not await self._require_manage(interaction):
            return
        if channel and not await require_writable(interaction, channel):
            return
        self.db.set_ticket_config(
            interaction.guild_id, log_channel_id=channel.id if channel else None
        )
        msg = (
            f"✅ Transcripts werden in {channel.mention} geloggt."
            if channel else "✅ Transcript-Logging deaktiviert."
        )
        await interaction.response.send_message(msg, ephemeral=True)

    @group.command(name="config", description="Zeigt die aktuelle Ticket-Konfiguration.")
    async def ticket_config(self, interaction: discord.Interaction) -> None:
        if not await self._require_manage(interaction):
            return
        cfg = self.db.get_ticket_config(interaction.guild_id)
        cats = self.db.list_ticket_categories(interaction.guild_id)
        role = interaction.guild.get_role(cfg["support_role_id"]) if cfg["support_role_id"] else None  # type: ignore[union-attr]
        log = interaction.guild.get_channel(cfg["log_channel_id"]) if cfg["log_channel_id"] else None  # type: ignore[union-attr]
        panel = interaction.guild.get_channel(cfg["panel_channel_id"]) if cfg["panel_channel_id"] else None  # type: ignore[union-attr]
        lines = [
            f"**Status:** {'🟢 aktiv' if cfg['enabled'] else '🔴 aus'}",
            f"**Panel-Channel:** {panel.mention if isinstance(panel, discord.TextChannel) else '—'}",
            f"**Support-Rolle:** {role.mention if role else '—'}",
            f"**Log-Channel:** {log.mention if isinstance(log, discord.TextChannel) else '—'}",
            "",
            "**Themen:**",
        ]
        if cats:
            lines += [
                f"`{c['id']}` {c['emoji'] or '•'} {c['label']}"
                + (f" — {c['description']}" if c["description"] else "")
                for c in cats
            ]
        else:
            lines.append("— keine (Standard-Thema »Support«)")
        embed = discord.Embed(title="🎫 Ticket-Konfiguration", description=fit_lines(lines, EMBED_TEXT_LIMIT), color=ACCENT)
        await interaction.response.send_message(
            embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    @group.command(name="close", description="Schließt das aktuelle Ticket.")
    async def ticket_close(self, interaction: discord.Interaction) -> None:
        await self.close_ticket_flow(interaction)

    @group.command(name="claim", description="Übernimmt das aktuelle Ticket (Support).")
    async def ticket_claim(self, interaction: discord.Interaction) -> None:
        await self.claim_ticket(interaction)

    @group.command(name="add", description="Fügt jemanden zum aktuellen Ticket hinzu (Support).")
    @app_commands.describe(user="Mitglied, das hinzugefügt werden soll")
    async def ticket_add(self, interaction: discord.Interaction, user: discord.Member) -> None:
        thread = interaction.channel
        if not isinstance(thread, discord.Thread) or not self.db.get_ticket(thread.id):
            await interaction.response.send_message(
                "⚠️ Das funktioniert nur in einem Ticket-Thread.", ephemeral=True
            )
            return
        cfg = self.db.get_ticket_config(interaction.guild_id)
        if not self._is_support(interaction.user, cfg):  # type: ignore[arg-type]
            await interaction.response.send_message(
                "⛔ Nur das Support-Team kann Mitglieder hinzufügen.", ephemeral=True
            )
            return
        try:
            await thread.add_user(user)
        except discord.HTTPException:
            await interaction.response.send_message(
                "⚠️ Konnte das Mitglied nicht hinzufügen.", ephemeral=True
            )
            return
        await interaction.response.send_message(f"➕ {user.mention} wurde zum Ticket hinzugefügt.")

    # --- /ticket category … ---------------------------------------------------

    @category.command(name="add", description="Legt ein Ticket-Thema (Panel-Option) an.")
    @app_commands.describe(
        label="Name des Themas (z.B. Support, Bewerbung, Report)",
        emoji="Optionales Emoji für die Auswahl",
        description="Optionaler Hinweistext unter dem Thema",
    )
    async def category_add(
        self,
        interaction: discord.Interaction,
        label: app_commands.Range[str, 1, 100],
        emoji: str | None = None,
        description: app_commands.Range[str, 1, 100] | None = None,
    ) -> None:
        if not await self._require_manage(interaction):
            return
        cats = self.db.list_ticket_categories(interaction.guild_id)
        if len(cats) >= 25:
            await interaction.response.send_message(
                "⚠️ Mehr als 25 Themen unterstützt das Auswahlmenü nicht.", ephemeral=True
            )
            return
        label = label.strip()
        if not label:
            await interaction.response.send_message("⚠️ Das Thema braucht einen Namen.", ephemeral=True)
            return
        try:
            emoji = normalize_category_emoji(emoji or "")
        except ValueError:
            await interaction.response.send_message(
                "⚠️ Das ist kein gültiges Emoji. Wähle eins aus der Emoji-Auswahl oder lass das Feld leer.",
                ephemeral=True,
            )
            return
        # Das Thema erscheint sofort im Panel.
        cfg = self.db.get_ticket_config(interaction.guild_id)
        panel = interaction.guild.get_channel(cfg["panel_channel_id"] or 0) if cfg["panel_message_id"] else None  # type: ignore[union-attr]
        if panel is not None and not await require_writable(interaction, panel):
            return
        # Vor dem Speichern antworten: Dauert das Aktualisieren des Panels zu lange, sähe es
        # sonst nach einem Fehler aus, und das Thema würde noch mal angelegt.
        await interaction.response.defer(ephemeral=True)
        cid = self.db.add_ticket_category(
            interaction.guild_id, label, emoji, (description or "").strip() or None
        )
        await self.refresh_panel(interaction.guild)  # type: ignore[arg-type]
        await interaction.followup.send(
            f"✅ Thema **{label}** angelegt (ID `{cid}`).", ephemeral=True
        )

    @category.command(name="remove", description="Entfernt ein Ticket-Thema.")
    @app_commands.describe(category_id="ID des Themas (siehe /ticket category list)")
    async def category_remove(self, interaction: discord.Interaction, category_id: int) -> None:
        if not await self._require_manage(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        ok = self.db.remove_ticket_category(interaction.guild_id, category_id)
        if ok:
            await self.refresh_panel(interaction.guild)  # type: ignore[arg-type]
        await interaction.followup.send(
            "🗑️ Thema entfernt." if ok else "⚠️ Kein Thema mit dieser ID gefunden.", ephemeral=True
        )

    @category.command(name="list", description="Zeigt alle Ticket-Themen.")
    async def category_list(self, interaction: discord.Interaction) -> None:
        if not await self._require_manage(interaction):
            return
        cats = self.db.list_ticket_categories(interaction.guild_id)
        if not cats:
            await interaction.response.send_message(
                "Noch keine Themen — es wird das Standard-Thema »Support« angeboten. "
                "Lege welche mit `/ticket category add` an.",
                ephemeral=True,
            )
            return
        lines = [
            f"`{c['id']}` {c['emoji'] or '•'} **{c['label']}**"
            + (f" — {c['description']}" if c["description"] else "")
            for c in cats
        ]
        await send_lines(interaction, lines)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TicketCog(bot))
