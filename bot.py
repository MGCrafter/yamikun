"""Oaken Tower Discord Bot — Entrypoint.

Lädt die Feature-Cogs (Auto-Delete, Leveling, Announcer), synchronisiert die
Slash-Commands und startet den Bot.

Features:
- cogs/oaken.py     — Auto-Delete veralteter Oaken-Tower-Codes (/oaken)
- cogs/leveling.py  — XP/Level aus Nachrichten & Voice, Coins (/rank, /leaderboard, /level)
- cogs/announcer.py — Announce neuer Beiträge überwachter Quellen (/announce)

Siehe docs/archive/oaken-tower-bot-spec.md und README.md für Details.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
from typing import Iterable

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

# Vor allen eigenen Modulen: db.py und andere lesen DATA_DIR schon beim Import.
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from db import Database, DB_FILE  # noqa: E402

# --- Konstanten ---------------------------------------------------------------
TOKEN_ENV: str = "DISCORD_TOKEN"
GUILD_ENV: str = "GUILD_ID"
# Docker schickt 10 s nach SIGTERM ein SIGKILL. Bis dahin muss die Datenbank zu sein.
SHUTDOWN_TIMEOUT: float = 8.0
COGS: tuple[str, ...] = (
    "cogs.oaken",
    "cogs.leveling",
    "cogs.announcer",
    "cogs.gambling",
    "cogs.blackjack",
    "cogs.slots",
    "cogs.roulette",
    "cogs.economy",
    "cogs.shop",
    "cogs.interactions",
    "cogs.social",
    "cogs.achievements",
    "cogs.lfg",
    "cogs.marry",
    "cogs.titles",
    "cogs.gamecards",
    "cogs.booster",
    "cogs.fusion",
    "cogs.profile",
    "cogs.moderation",
    "cogs.voicemaster",
    "cogs.reactionroles",
    "cogs.tickets",
    "cogs.welcome",
    "cogs.boostnotify",
    "cogs.twitch",
    "cogs.twitch_link",
    "cogs.autoroles",
    "cogs.audit",
    "cogs.fun",
    "cogs.help",
    "cogs.webpanel",
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("oaken-tower-bot")


class OakenTowerBot(commands.Bot):
    """Bot mit Auto-Delete, Leveling und Announcer."""

    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True  # Codes erkennen, Nachrichten-XP, Audit-Log
        # Members-Intent wird für Welcome-Nachrichten, das Audit-Log (Join/Leave,
        # Rollen-/Nick-Änderungen) und das Entfernen von Reaction Roles gebraucht.
        # WICHTIG: "Server Members Intent" muss im Developer Portal aktiviert sein,
        # sonst startet der Bot nicht.
        intents.members = True
        # Presence nur optional (Aktivitäts-Tracking für Karten-Rewards) — eigener
        # privilegierter Intent, daher hinter einem Schalter.
        if os.environ.get("PRESENCE_INTENT") == "1":
            intents.presences = True
        super().__init__(
            command_prefix="!", intents=intents,
            # Rollen und @everyone pingt nur, wer es beim Senden ausdrücklich erlaubt.
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False),
        )
        self.db = Database(DB_FILE)
        self._global_commands = False  # erst nach einem globalen Sync dürfen Server-Commands weg

    async def setup_hook(self) -> None:
        # Cogs laden, BEVOR synchronisiert wird (Commands müssen im Baum sein).
        for ext in COGS:
            try:
                await self.load_extension(ext)
                logger.info("Cog geladen: %s", ext)
            except Exception:  # noqa: BLE001
                logger.exception("Cog konnte nicht geladen werden: %s", ext)

        guild_id = os.environ.get(GUILD_ENV)
        if guild_id:
            try:
                guild = discord.Object(id=int(guild_id))
                if guild.id <= 0:
                    raise ValueError(guild_id)
                # Vorher merken: Diese Commands müssen wieder weg, sobald GUILD_ID nicht mehr gesetzt ist.
                self._remember_command_guilds(self._command_guilds() | {guild.id})
                self.tree.copy_global_to(guild=guild)
                synced = await self.tree.sync(guild=guild)
                logger.info(
                    "%d Command(s) auf Guild %s gesynct (sofort sichtbar).",
                    len(synced), guild_id,
                )
                # Etwaige global registrierte Commands entfernen → keine Duplikate.
                self.tree.clear_commands(guild=None)
                await self.tree.sync()
                logger.warning(
                    "GUILD_ID ist gesetzt: Slash-Commands gibt es nur auf Server %s, auf allen anderen "
                    "fehlen sie. Das ist nur für einen einzelnen Test-Server gedacht.", guild_id,
                )
                await self._clear_guild_commands(self._command_guilds() - {guild.id})
                return
            except ValueError:
                logger.warning("GUILD_ID=%r ist keine gültige ID — falle auf global zurück.", guild_id)
            except discord.Forbidden:
                logger.warning(
                    "Guild-Sync für %s nicht erlaubt (Missing Access). Lade den Bot mit "
                    "Scope 'applications.commands' neu ein. Falle vorerst auf globalen Sync zurück.",
                    guild_id,
                )

        synced = await self.tree.sync()
        logger.info("%d Command(s) global gesynct (Verteilung bis ~1h).", len(synced))
        self._global_commands = True
        await self._clear_guild_commands(self._command_guilds())

    def _command_guilds(self) -> set[int]:
        """Server, auf denen der Bot wegen GUILD_ID eigene Commands registriert hat."""
        return set(json.loads(self.db.get_bot_state("command_guilds") or "[]"))

    def _remember_command_guilds(self, guild_ids: Iterable[int]) -> None:
        self.db.set_bot_state("command_guilds", json.dumps(sorted(guild_ids)))

    async def _clear_guild_commands(self, guild_ids: Iterable[int]) -> None:
        """Entfernt Commands eines früheren GUILD_ID. Neben den globalen stünden sie sonst doppelt da."""
        for guild_id in guild_ids:
            guild = discord.Object(id=guild_id)
            self.tree.clear_commands(guild=guild)
            try:
                await self.tree.sync(guild=guild)
                logger.info("Alte Commands auf Guild %s entfernt.", guild_id)
            except (discord.Forbidden, discord.NotFound):
                logger.info("Guild %s ist nicht mehr erreichbar, alte Commands werden vergessen.", guild_id)
            except (discord.HTTPException, aiohttp.ClientError, OSError) as exc:
                logger.warning(
                    "Alte Commands auf Guild %s konnten nicht entfernt werden, nächster Versuch beim "
                    "nächsten Start: %s", guild_id, exc,
                )
                continue
            self._remember_command_guilds(self._command_guilds() - {guild_id})

    async def remove_old_guild_commands(self) -> None:
        """Sucht ein einziges Mal auf allen Servern nach Commands eines früheren GUILD_ID.

        Ältere Versionen haben sich den Server nicht gemerkt. Danach reicht die Liste aus
        ``_command_guilds``, und kein Start braucht mehr eine Anfrage pro Server.
        """
        if not self._global_commands or self.db.get_bot_state("old_commands_checked"):
            return
        self._global_commands = False  # on_ready kann mehrmals kommen
        found, complete = set(), True
        for guild in list(self.guilds):
            try:
                if await self.tree.fetch_commands(guild=guild):
                    found.add(guild.id)
            except (discord.Forbidden, discord.NotFound):
                pass
            except (discord.HTTPException, aiohttp.ClientError, OSError) as exc:
                logger.warning("Commands auf Guild %s konnten nicht geprüft werden: %s", guild.id, exc)
                complete = False
        self._remember_command_guilds(self._command_guilds() | found)
        await self._clear_guild_commands(found)
        if complete:
            self.db.set_bot_state("old_commands_checked", "1")

    async def start(self, token: str, *, reconnect: bool = True) -> None:
        """Wie ``Client.start``, beendet sich bei SIGTERM (``docker stop``) aber sauber.

        discord.py behandelt nur Strg+C. Im Container ist der Bot PID 1, und dort
        ignoriert Linux SIGTERM ohne eigenen Handler: Der Bot liefe bis zum SIGKILL
        weiter. ``signal.signal`` statt ``add_signal_handler``, weil es das unter
        Windows nicht gibt.
        """
        loop, task = asyncio.get_running_loop(), asyncio.current_task()
        assert task is not None
        stopping = False

        def on_sigterm(signum: int, _frame: object) -> None:
            nonlocal stopping
            if stopping:  # Zweites Signal: nicht weiter auf das Aufräumen warten.
                os._exit(128 + signum)
            stopping = True
            loop.call_soon_threadsafe(task.cancel)

        signal.signal(signal.SIGTERM, on_sigterm)
        try:
            await super().start(token, reconnect=reconnect)
        except asyncio.CancelledError:
            if not stopping:
                raise
            task.uncancel()
            logger.info("SIGTERM erhalten, der Bot wird beendet.")

    async def close(self) -> None:
        # Erst die Cogs entladen (Webserver, Twitch, Loops), dann die Datenbank
        # schließen: Beim Entladen wird sie noch gebraucht.
        try:
            await asyncio.wait_for(super().close(), SHUTDOWN_TIMEOUT)
        except asyncio.TimeoutError:
            logger.warning("Herunterfahren dauert zu lange, offene Aufgaben werden abgebrochen.")
        finally:
            self.db.close()


bot = OakenTowerBot()


@bot.event
async def on_ready() -> None:
    logger.info("Eingeloggt als %s (ID: %s).", bot.user, bot.user.id if bot.user else "?")
    await bot.remove_old_guild_commands()


# Discords deutsche Namen der Rechte, die unsere Commands verlangen.
PERMISSION_NAMES: dict[str, str] = {
    "manage_channels": "Kanäle verwalten",
    "manage_guild": "Server verwalten",
    "manage_messages": "Nachrichten verwalten",
    "manage_roles": "Rollen verwalten",
    "moderate_members": "Mitglieder im Timeout",
}


def missing_permissions_text(missing: list[str]) -> str:
    """Nennt die fehlenden Rechte; neutral, sobald eines keinen bekannten Namen hat."""
    if not missing or any(name not in PERMISSION_NAMES for name in missing):
        return "⛔ Dafür fehlt dir eine Berechtigung."
    names = " und ".join(f"**{PERMISSION_NAMES[name]}**" for name in missing)
    return f"⛔ Dafür brauchst du die Berechtigung{'en' if len(missing) > 1 else ''} {names}."


@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction, error: app_commands.AppCommandError
) -> None:
    """Antwortet auf Command-Fehler dezent (ephemeral), statt zu crashen."""
    if isinstance(error, app_commands.MissingPermissions):
        message = missing_permissions_text(error.missing_permissions)
    elif isinstance(error, app_commands.CommandOnCooldown):
        message = f"⏳ Zu schnell! Versuch's in {error.retry_after:.0f} s nochmal."
    else:
        logger.exception("Unerwarteter Fehler in einem Command: %s", error)
        message = "⚠️ Es ist ein Fehler aufgetreten."

    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        # Interaction ist evtl. schon abgelaufen/unbekannt (10062) — dann gibt es
        # nichts mehr zu antworten; kein Folge-Crash provozieren.
        pass


def main() -> None:
    token = os.environ.get(TOKEN_ENV)
    if not token:
        raise SystemExit(
            f"Umgebungsvariable {TOKEN_ENV} ist nicht gesetzt. "
            "Token setzen oder in einer .env-Datei hinterlegen."
        )
    try:
        bot.run(token, log_handler=None)
    except discord.errors.PrivilegedIntentsRequired:
        raise SystemExit(
            "FEHLER: Privilegierte Intents fehlen. Aktiviere im Discord Developer Portal "
            "(Bot → Privileged Gateway Intents) sowohl 'Message Content Intent' ALS AUCH "
            "'Server Members Intent' und starte den Bot neu. (Für Karten-Rewards fürs "
            "Spielen zusätzlich 'Presence Intent' + PRESENCE_INTENT=1.)"
        )


if __name__ == "__main__":
    main()
