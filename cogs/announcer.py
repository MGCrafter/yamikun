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
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Optional

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.permissions import guild_permissions_required
from cogs.public_fetch import fetch_public, public_session
from cogs.replies import MESSAGE_LIMIT, mentions_for, send_lines

logger = logging.getLogger("oaken-tower-bot")

POLL_MINUTES: float = 5.0
MAX_POSTS_PER_POLL: int = 5  # gegen Spam, falls viele neue Einträge auf einmal
FEED_WINDOW: int = 100  # nur die neuesten Einträge eines Feeds betrachten
MAX_KNOWN_IDS: int = 300  # gemerkte Einträge je Feed, muss größer als FEED_WINDOW sein
FEED_ROOTS = {"rss", "feed", "rdf"}  # RSS 2.0, Atom und RSS 1.0
HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (OakenTowerBot)"}

_YT_CHANNEL_ID = re.compile(r"UC[\w-]{22}")
_YT_RSS = "https://www.youtube.com/feeds/videos.xml?channel_id={}"


def _local(tag: str) -> str:
    """Lokaler Tag-Name ohne XML-Namespace."""
    return tag.rsplit("}", 1)[-1]


class NotAFeed(ValueError):
    """Unter der Adresse liegt kein RSS- oder Atom-Feed, z.B. eine normale Webseite."""


def parse_feed(content: bytes) -> list[dict]:
    """Parst Atom- (YouTube) und RSS-Feeds zu einer Liste {id, title, link, date}.

    Reihenfolge bleibt wie im Feed (i.d.R. neueste zuerst). ``date`` ist der Text aus dem Feed.
    """
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        raise NotAFeed("Kein gültiges XML") from exc
    if _local(root.tag).lower() not in FEED_ROOTS:
        raise NotAFeed(f"Kein Feed, sondern <{_local(root.tag)[:50]}>")
    entries: list[dict] = []
    for node in root.iter():
        if _local(node.tag) not in ("entry", "item"):
            continue
        title = link = video_id = atom_id = guid = published = updated = None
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
            elif name in ("pubDate", "published", "date"):
                published = text
            elif name == "updated":
                updated = text
            elif name == "link":
                href = child.get("href")
                if href:
                    if link is None or child.get("rel") == "alternate":
                        link = href
                elif text:
                    link = text
        entry_id = video_id or guid or atom_id or link
        if entry_id:
            entries.append({
                "id": entry_id, "title": title or "(ohne Titel)", "link": link, "date": published or updated,
            })
    return entries


def _timestamp(text: Optional[str]) -> Optional[float]:
    """Zeitpunkt aus einem Atom- (ISO) oder RSS-Datum (RFC 822), None wenn unlesbar."""
    for parse in (datetime.fromisoformat, parsedate_to_datetime):
        try:
            date = parse((text or "")[:100])
            return (date if date.tzinfo else date.replace(tzinfo=timezone.utc)).timestamp()
        except (ValueError, TypeError, OverflowError, IndexError):
            continue
    return None


def _is_oldest_first(entries: list[dict]) -> Optional[bool]:
    """Manche Feeds hängen neue Einträge hinten an. None, wenn das Datum dazu nichts sagt.

    Dafür müssen fast alle Schritte aufwärts gehen und der oberste Eintrag darf nicht der neuere
    sein. Sonst ginge in Feeds, die nach letzter Aktivität sortiert sind, der neueste verloren.
    """
    dates = [date for entry in entries[:FEED_WINDOW] if (date := _timestamp(entry["date"])) is not None]
    pairs = list(zip(dates, dates[1:]))
    rising, falling = sum(a < b for a, b in pairs), sum(a > b for a, b in pairs)
    return (rising > 9 * falling and dates[0] < dates[-1]) if rising or falling else None


def read_feed(content: bytes) -> tuple[list[dict], Optional[bool]]:
    """Alle Einträge, neueste zuerst und jede ID nur einmal, und ob der Feed umgekehrt sortiert war.

    None heißt: Es gibt kein brauchbares Datum, die Reihenfolge ist die des Feeds.
    """
    entries = parse_feed(content)
    oldest_first = _is_oldest_first(entries)
    if oldest_first:
        entries.reverse()
    return list({entry["id"]: entry for entry in entries}.values()), oldest_first


def may_write(member: discord.Member, channel: discord.abc.GuildChannel) -> bool:
    """True, wenn das Mitglied den Channel selbst sieht und dort schreiben darf."""
    permissions = channel.permissions_for(member)
    return permissions.view_channel and permissions.send_messages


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
        every, oldest_first = read_feed(await self._fetch(feed["feed_url"]))
        known, last_id = self.db.get_feed_known_ids(feed["id"]), feed["last_entry_id"]
        if not every:
            if known is None and last_id is None:
                # Ältere Versionen haben nicht gespeichert, dass die Quelle von Anfang an leer
                # war. Ohne diesen Vermerk gälte auch ihr erster Beitrag als alt.
                self.db.set_feed_known_ids(feed["id"], [])
            return
        if oldest_first is None and known and len(known) < FEED_WINDOW:
            # Ohne Datum hilft nur der Vergleich mit dem letzten Stand: Steht er unverändert oben und
            # darunter ist etwas dazugekommen, hängt der Feed Neues hinten an. Beim ersten Mal zählt nur
            # ein einzelner Beitrag, mehrere können auch alte aus einem länger eingestellten Feed sein.
            # Danach ist der Stand umgekehrt gemerkt, also neueste zuerst. Bei langen Feeds kennt der
            # Bot nur den Anfang, dort stehen unten immer alte Beiträge.
            top, grown = [entry["id"] for entry in every[:len(known)]], len(every) - len(known)
            if (known == top and grown == 1) or (known == top[::-1] != top and grown <= MAX_POSTS_PER_POLL):
                every.reverse()
        entries = every[:FEED_WINDOW]
        ids = [entry["id"] for entry in entries]
        # Ist nicht erkennbar, was neu ist, merkt sich der Bot nur den Stand (known = ids).
        if known is None:
            # Quellen aus älteren Versionen kennen nur den obersten Eintrag. Beim ältesten
            # Beitrag zuerst war das nicht der neueste.
            known = ids[ids.index(last_id) if last_id in ids and not oldest_first else 0:]
        elif not known and len(ids) > MAX_POSTS_PER_POLL:
            known = ids  # die Quelle war nur durch eine Störung leer, das sind ihre alten Beiträge
        elif oldest_first and len(every) > FEED_WINDOW:
            # Ältere Versionen sahen hier nur die ältesten Beiträge und haben sie in der
            # Reihenfolge des Feeds gemerkt, also den neuesten zuletzt.
            place = {entry["id"]: index for index, entry in enumerate(every)}
            places = [place[entry_id] for entry_id in known if entry_id in place]
            if not places or places[0] >= places[-1]:
                known = ids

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

    async def _refuse(self, interaction: discord.Interaction, channel: discord.abc.GuildChannel) -> None:
        await interaction.response.send_message(
            f"⛔ In {channel.mention} darfst du selbst nicht schreiben, deshalb schreibe ich dort auch nicht für dich.",
            ephemeral=True,
        )

    @announce.command(name="channel", description="Setzt den Announce-Channel.")
    @app_commands.describe(channel="Channel, in den neue Beiträge gepostet werden")
    @guild_permissions_required(manage_channels=True)
    async def announce_channel(
        self, interaction: discord.Interaction, channel: discord.TextChannel
    ) -> None:
        if not may_write(interaction.user, channel):  # type: ignore[arg-type]
            await self._refuse(interaction, channel)
            return
        self.db.set_announce_channel(interaction.guild_id, channel.id)
        await interaction.response.send_message(
            f"✅ Announce-Channel ist jetzt {channel.mention}.", ephemeral=True
        )

    @announce.command(name="add", description="Fügt eine Quelle hinzu (YouTube-Kanal oder RSS-Feed).")
    @app_commands.describe(
        quelle="YouTube-URL/Kanal-ID/@Handle oder beliebige RSS-Feed-URL",
        label="Optionaler Anzeigename (z.B. der Name der Person)",
    )
    @guild_permissions_required(manage_channels=True)
    async def announce_add(
        self, interaction: discord.Interaction, quelle: str, label: Optional[str] = None
    ) -> None:
        # Wer eine Quelle einträgt, bestimmt damit, was der Bot im Announce-Channel schreibt.
        channel = self._announce_channel(interaction.guild_id)
        if channel is not None and not may_write(interaction.user, channel):  # type: ignore[arg-type]
            await self._refuse(interaction, channel)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            feed_url, kind, _ = await self._resolve(quelle)
        except ValueError as exc:
            await interaction.followup.send(f"⚠️ {exc}", ephemeral=True)
            return

        # Aktuellen Stand merken, damit beim ersten Poll keine alten Beiträge kommen.
        try:
            entries, _ = read_feed(await self._fetch(feed_url))
        except NotAFeed:
            await interaction.followup.send(
                "⚠️ Unter dieser Adresse liegt kein RSS- oder Atom-Feed. Eine normale Webseite kann ich nicht "
                "überwachen, viele Seiten haben aber zusätzlich einen Feed.",
                ephemeral=True,
            )
            return
        except Exception:  # noqa: BLE001
            # Details nur ins Log: Sie könnten etwas über das interne Netz verraten.
            logger.warning("Feed %s konnte nicht geladen werden.", feed_url, exc_info=True)
            await interaction.followup.send(
                "⚠️ Die Quelle konnte nicht geladen werden. Prüfe, ob die Adresse stimmt und öffentlich erreichbar ist.",
                ephemeral=True,
            )
            return

        feed_id = self.db.add_feed(interaction.guild_id, feed_url, label, kind, None)
        self.db.set_feed_known_ids(feed_id, [entry["id"] for entry in entries[:FEED_WINDOW]])
        await interaction.followup.send(
            f"✅ Quelle hinzugefügt (#{feed_id}, Typ `{kind}`"
            f"{f', Label „{label}"' if label else ''}).\n`{feed_url}`",
            ephemeral=True,
        )

    @announce.command(name="list", description="Zeigt alle überwachten Quellen.")
    @guild_permissions_required(manage_channels=True)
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
    @guild_permissions_required(manage_channels=True)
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
    @guild_permissions_required(manage_channels=True)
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
        # Der Channel kann von jemand anderem gesetzt oder erst später gesperrt worden sein.
        if not may_write(interaction.user, channel):  # type: ignore[arg-type]
            await self._refuse(interaction, channel)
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
