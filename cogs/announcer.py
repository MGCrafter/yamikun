"""Announcer: postet neue Beiträge überwachter Quellen in einen Announce-Channel.

- YouTube-Kanäle werden automatisch auf ihren offiziellen RSS-Feed abgebildet
  (kein API-Key nötig).
- Beliebige andere RSS-Feeds (z.B. Bridge-Feeds für TikTok/Instagram) lassen sich
  ebenfalls hinzufügen.
- Zusätzlich gibt es /announce post für manuelles Reposten beliebiger Links.
"""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from typing import Optional

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.public_fetch import fetch_public, public_session
from cogs.replies import MESSAGE_LIMIT, mentions_for, send_lines

logger = logging.getLogger("oaken-tower-bot")

POLL_MINUTES: float = 5.0
MAX_POSTS_PER_POLL: int = 5  # gegen Spam, falls viele neue Einträge auf einmal
FEED_WINDOW: int = 100  # nur die neuesten Einträge eines Feeds betrachten
MAX_KNOWN_IDS: int = 300  # gemerkte Einträge je Feed, muss größer als FEED_WINDOW sein
HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (OakenTowerBot)"}

_YT_CHANNEL_ID = re.compile(r"UC[\w-]{22}")
_YT_RSS = "https://www.youtube.com/feeds/videos.xml?channel_id={}"


def _local(tag: str) -> str:
    """Lokaler Tag-Name ohne XML-Namespace."""
    return tag.rsplit("}", 1)[-1]


def parse_feed(content: bytes) -> list[dict]:
    """Parst Atom- (YouTube) und RSS-Feeds zu einer Liste {id, title, link}.

    Reihenfolge bleibt wie im Feed (i.d.R. neueste zuerst).
    """
    root = ET.fromstring(content)
    entries: list[dict] = []
    for node in root.iter():
        if _local(node.tag) not in ("entry", "item"):
            continue
        title = link = video_id = atom_id = guid = None
        for child in node:
            name = _local(child.tag)
            text = (child.text or "").strip() if child.text else ""
            if name == "title" and title is None:
                title = text
            elif name == "videoId":
                video_id = text
            elif name == "id" and atom_id is None:
                atom_id = text
            elif name == "guid" and guid is None:
                guid = text
            elif name == "link":
                href = child.get("href")
                if href:
                    if link is None or child.get("rel") == "alternate":
                        link = href
                elif text:
                    link = text
        entry_id = video_id or guid or atom_id or link
        if entry_id:
            entries.append({"id": entry_id, "title": title or "(ohne Titel)", "link": link})
    return entries


def newest_entries(content: bytes) -> list[dict]:
    """Die neuesten Einträge eines Feeds, jede ID nur einmal."""
    return list({entry["id"]: entry for entry in parse_feed(content)}.values())[:FEED_WINDOW]


class AnnouncerCog(commands.Cog):
    """Überwacht Feeds und kündigt neue Beiträge an."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.db = bot.db  # type: ignore[attr-defined]
        self.session: Optional[aiohttp.ClientSession] = None
        self._blocked_channels: set[int] = set()  # fehlende Rechte nur einmal melden

    async def cog_load(self) -> None:
        self.session = public_session(headers=HTTP_HEADERS)
        self.poll_loop.start()

    async def cog_unload(self) -> None:
        self.poll_loop.cancel()
        if self.session:
            await self.session.close()

    # --- Quellen-Auflösung ----------------------------------------------------

    async def _fetch(self, url: str) -> bytes:
        assert self.session is not None
        return await fetch_public(self.session, url)

    async def _resolve(self, raw: str) -> tuple[str, str, Optional[str]]:
        """Wandelt eine Eingabe in (feed_url, kind, label_hinweis) um.

        Unterstützt: YouTube-Kanal-ID (UC…), YouTube-URLs (Kanal/Handle/@/feeds)
        und beliebige RSS-Feed-URLs.
        """
        raw = raw.strip()

        # Reine YouTube-Kanal-ID
        if _YT_CHANNEL_ID.fullmatch(raw):
            return _YT_RSS.format(raw), "youtube", None

        if "youtube.com" in raw or "youtu.be" in raw:
            if "/feeds/videos.xml" in raw:
                return raw, "youtube", None
            m = re.search(r"/channel/(UC[\w-]{22})", raw)
            if m:
                return _YT_RSS.format(m.group(1)), "youtube", None
            # Handle/@/c/user → Kanal-ID aus der Seite ziehen
            channel_id = await self._scrape_channel_id(raw)
            if channel_id:
                return _YT_RSS.format(channel_id), "youtube", None
            raise ValueError("Konnte die YouTube-Kanal-ID nicht ermitteln.")

        # Bare @handle → YouTube-Handle
        if raw.startswith("@"):
            channel_id = await self._scrape_channel_id(f"https://www.youtube.com/{raw}")
            if channel_id:
                return _YT_RSS.format(channel_id), "youtube", None
            raise ValueError("Konnte die YouTube-Kanal-ID nicht ermitteln.")

        # Sonst: beliebiger RSS-Feed
        if raw.startswith("http://") or raw.startswith("https://"):
            return raw, "rss", None

        raise ValueError("Unbekanntes Format. Gib eine YouTube-URL/Kanal-ID oder eine RSS-Feed-URL an.")

    async def _scrape_channel_id(self, url: str) -> Optional[str]:
        try:
            html = (await self._fetch(url)).decode("utf-8", errors="ignore")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Konnte YouTube-Seite nicht laden (%s): %s", url, exc)
            return None
        m = re.search(r'"channelId":"(UC[\w-]{22})"', html) or re.search(
            r'/channel/(UC[\w-]{22})', html
        )
        return m.group(1) if m else None

    # --- Poll-Loop ------------------------------------------------------------

    @tasks.loop(minutes=POLL_MINUTES)
    async def poll_loop(self) -> None:
        for feed in self.db.all_feeds():
            try:
                await self._check_feed(feed)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Feed %s (%s) fehlgeschlagen: %s", feed["id"], feed["feed_url"], exc)

    @poll_loop.before_loop
    async def _before_poll(self) -> None:
        await self.bot.wait_until_ready()

    async def _check_feed(self, feed) -> None:
        entries = newest_entries(await self._fetch(feed["feed_url"]))
        if not entries:
            return
        ids = [entry["id"] for entry in entries]
        known = self.db.get_feed_known_ids(feed["id"])
        if known is None:
            # Quellen aus älteren Versionen kennen nur den letzten Eintrag. Fehlt er
            # im Feed, ist nicht erkennbar, was neu ist: dann nur merken, nicht posten.
            last_id = feed["last_entry_id"]
            known = ids[ids.index(last_id) if last_id in ids else 0:]

        # Unbekanntes hinter dem letzten bekannten Eintrag ist nur nachgerückt (Video
        # gelöscht oder ältere Kopie des Feeds) und deshalb nicht neu.
        last_known = max((i for i, entry_id in enumerate(ids) if entry_id in known), default=len(ids))
        new_entries = [e for e in entries[:last_known] if e["id"] not in known][:MAX_POSTS_PER_POLL]
        if not self.db.get_announce_channel(feed["guild_id"]):
            new_entries = []

        # Offene Einträge bleiben unbekannt, bis sie gepostet sind. So holt der nächste
        # Poll nur nach, was wirklich fehlt.
        pending = {entry["id"] for entry in new_entries}

        def remember() -> None:
            current = [entry_id for entry_id in ids if entry_id not in pending]
            merged = list(dict.fromkeys([*current, *known]))[:MAX_KNOWN_IDS]
            if merged != self.db.get_feed_known_ids(feed["id"]):
                self.db.set_feed_known_ids(feed["id"], merged)

        remember()
        channel = self._announce_channel(feed["guild_id"])
        if channel is None:
            return
        for entry in reversed(new_entries):
            if not await self._post_entry(channel, feed["label"], entry):
                return
            pending.discard(entry["id"])
            remember()

    def _announce_channel(self, guild_id: int) -> Optional[discord.abc.Messageable]:
        channel_id = self.db.get_announce_channel(guild_id)
        if not channel_id:
            return None
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return None
        channel = guild.get_channel(channel_id)
        return channel if isinstance(channel, discord.abc.Messageable) else None

    async def _post_entry(self, channel: discord.abc.Messageable, label, entry: dict) -> bool:
        """Postet einen Eintrag. False = später erneut versuchen."""
        header = f"📢 **Neuer Beitrag{f' von {label}' if label else ''}**"
        body = entry["link"] or entry["title"]
        try:
            await channel.send(
                f"{header}\n{body}"[:MESSAGE_LIMIT], allowed_mentions=discord.AllowedMentions.none()
            )
        except (discord.Forbidden, discord.NotFound):
            if channel.id not in self._blocked_channels:
                self._blocked_channels.add(channel.id)
                logger.warning(
                    "Kann im Announce-Channel %s nicht posten (Rechte fehlen?). Neue Beiträge warten.", channel.id
                )
            return False
        except discord.HTTPException as exc:
            if exc.status != 400:
                raise
            # Diesen Beitrag nimmt Discord nie an. Er darf die folgenden nicht blockieren.
            logger.warning("Discord lehnt den Beitrag %s ab, er wird übersprungen: %s", entry["id"], exc)
        self._blocked_channels.discard(channel.id)
        return True

    # --- /announce-Befehlsgruppe (nur Mods) -----------------------------------

    announce = app_commands.Group(
        name="announce",
        description="Announce-Channel und überwachte Quellen verwalten (nur Mods).",
        guild_only=True,
        default_permissions=discord.Permissions(manage_channels=True),
    )

    @announce.command(name="channel", description="Setzt den Announce-Channel.")
    @app_commands.describe(channel="Channel, in den neue Beiträge gepostet werden")
    async def announce_channel(
        self, interaction: discord.Interaction, channel: discord.TextChannel
    ) -> None:
        self.db.set_announce_channel(interaction.guild_id, channel.id)
        await interaction.response.send_message(
            f"✅ Announce-Channel ist jetzt {channel.mention}.", ephemeral=True
        )

    @announce.command(name="add", description="Fügt eine Quelle hinzu (YouTube-Kanal oder RSS-Feed).")
    @app_commands.describe(
        quelle="YouTube-URL/Kanal-ID/@Handle oder beliebige RSS-Feed-URL",
        label="Optionaler Anzeigename (z.B. der Name der Person)",
    )
    async def announce_add(
        self, interaction: discord.Interaction, quelle: str, label: Optional[str] = None
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            feed_url, kind, _ = await self._resolve(quelle)
        except ValueError as exc:
            await interaction.followup.send(f"⚠️ {exc}", ephemeral=True)
            return

        # Aktuellen Stand merken, damit beim ersten Poll keine alten Beiträge kommen.
        try:
            entries = newest_entries(await self._fetch(feed_url))
        except Exception:  # noqa: BLE001
            # Details nur ins Log: Sie könnten etwas über das interne Netz verraten.
            logger.warning("Feed %s konnte nicht geladen werden.", feed_url, exc_info=True)
            await interaction.followup.send(
                "⚠️ Die Quelle konnte nicht geladen werden. Prüfe, ob die Adresse stimmt und öffentlich erreichbar ist.",
                ephemeral=True,
            )
            return

        feed_id = self.db.add_feed(interaction.guild_id, feed_url, label, kind, None)
        if entries:
            self.db.set_feed_known_ids(feed_id, [entry["id"] for entry in entries])
        await interaction.followup.send(
            f"✅ Quelle hinzugefügt (#{feed_id}, Typ `{kind}`"
            f"{f', Label „{label}"' if label else ''}).\n`{feed_url}`",
            ephemeral=True,
        )

    @announce.command(name="list", description="Zeigt alle überwachten Quellen.")
    async def announce_list(self, interaction: discord.Interaction) -> None:
        feeds = self.db.list_feeds(interaction.guild_id)
        if not feeds:
            await interaction.response.send_message(
                "Es werden noch keine Quellen überwacht.", ephemeral=True
            )
            return
        lines = []
        for f in feeds:
            label = f' „{f["label"]}"' if f["label"] else ""
            lines.append(f"**#{f['id']}** [`{f['kind']}`]{label}\n`{f['feed_url']}`")
        await send_lines(interaction, lines)

    @announce.command(name="remove", description="Entfernt eine Quelle anhand ihrer ID.")
    @app_commands.describe(id="Die ID aus /announce list")
    async def announce_remove(self, interaction: discord.Interaction, id: int) -> None:
        ok = self.db.remove_feed(interaction.guild_id, id)
        if ok:
            await interaction.response.send_message(f"🗑️ Quelle #{id} entfernt.", ephemeral=True)
        else:
            await interaction.response.send_message(
                f"⚠️ Keine Quelle mit ID #{id} gefunden.", ephemeral=True
            )

    @announce.command(name="post", description="Postet einen Link manuell in den Announce-Channel.")
    @app_commands.describe(link="Der zu postende Link", text="Optionaler Begleittext")
    async def announce_post(
        self, interaction: discord.Interaction, link: str, text: Optional[str] = None
    ) -> None:
        channel = self._announce_channel(interaction.guild_id)
        if channel is None:
            await interaction.response.send_message(
                "⚠️ Es ist noch kein Announce-Channel gesetzt (`/announce channel`).",
                ephemeral=True,
            )
            return
        message = f"📢 {text}\n{link}" if text else f"📢 {link}"
        try:
            await channel.send(
                message, allowed_mentions=mentions_for(interaction.user, channel, message)  # type: ignore[arg-type]
            )
        except discord.Forbidden:
            await interaction.response.send_message(
                "⚠️ Mir fehlt die Berechtigung, in den Announce-Channel zu posten.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message("✅ Gepostet.", ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AnnouncerCog(bot))
