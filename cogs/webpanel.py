"""Web-Admin-Panel für den Bot — JSON-API + Auslieferung der React-SPA.

- Läuft als aiohttp-Server IM Bot-Prozess (gleiche SQLite-Verbindung, kein
  zweiter Schreiber, Zugriff auf den Bot-Cache für Rechte-Prüfungen).
- Login via Discord-OAuth2 (Scope `identify`). Zugriff nur, wenn der eingeloggte
  User auf dem jeweiligen Server die Berechtigung "Server verwalten"
  (manage_guild) hat.
- Die Oberfläche ist eine React-App (Vite-Build unter frontend/dist). Dieser
  Server liefert nur noch JSON unter /api/... aus und reicht alle übrigen Pfade
  an die SPA (index.html) durch — Client-seitiges Routing.
- Karten-Bilder werden hochgeladen, lokal unter static/cards/<guild>/ gespeichert
  und unter WEB_BASE_URL/static/... ausgeliefert (damit Discord sie laden kann).

Aktiviert über die Umgebungsvariable WEB_ENABLED=1. Benötigt zusätzlich:
  WEB_BASE_URL, OAUTH_CLIENT_ID, OAUTH_CLIENT_SECRET
Optional: WEB_HOST (Standard 0.0.0.0), WEB_PORT (Standard 8080).

ID-Hinweis: Discord-IDs (Guild/User/Channel) werden in JSON IMMER als String
ausgeliefert — sie überschreiten Number.MAX_SAFE_INTEGER in JavaScript.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import html
import json
import logging
import os
import re
import secrets
import time
import urllib.parse
from collections import Counter, defaultdict
from pathlib import Path
from weakref import WeakValueDictionary

import aiohttp
import discord
from aiohttp import web
from discord.ext import commands

from cogs.gamecards import RARITIES, RARITY_ORDER, _slug, reward_limits
from cogs.booster import _slug as _yami_slug, game_booster_shard_cost, resolve_booster_emoji
from cogs.welcome import DEFAULT_WELCOME
from cogs.boostnotify import DEFAULT_BOOST
from cogs.twitch import DEFAULT_TWITCH_MESSAGE, TWITCH_PLACEHOLDERS, normalize_login
from cogs.leveling import LEVELUP_PLACEHOLDERS
from cogs.achievements import friend_achievement_payload, user_achievement_payload
from cogs.audit import CATEGORIES as AUDIT_CATEGORIES
from cogs.fusion import fuse_game, fuse_yami, fusable_counts, FUSABLE
from cogs.moderation import arms_banning_honeypot
from cogs.permissions import ChannelForbidden, global_owner_ids, may_manage, may_write, role_grant_error
from cogs.reactionroles import bind_error, message_channel

from webpanel.bodies import FORM, BodyRejected, accepts_file, close_files, read_body
from webpanel.constants import (
    ALLOWED_EXT,
    ANNOUNCE_IMAGE_MAX,
    ANNOUNCE_STORAGE_MAX,
    API_BASE,
    ASSETS_DIR,
    AVATAR_MAX,
    COIN_AMOUNT_MAX,
    EMBED_DESC_MAX,
    EMBED_TITLE_MAX,
    EMOJI_MAX,
    FRONTEND_DIST,
    GAME_REQUEST_COOLDOWN,
    IMAGE_MIME as _IMAGE_MIME,
    MAX_PARALLEL_UPLOADS,
    MAX_UPLOAD,
    MSG_MAX,
    NAME_MAX,
    NICK_MAX,
    PLACEHOLDER_HTML,
    SCOPE,
    SESSION_COOKIE,
    SESSION_TTL,
    STATE_COOKIE,
    STATIC_DIR,
    TRANSCRIPT_PAGE as _TRANSCRIPT_PAGE,
    UPLOAD_ERRORS,
)
from webpanel.helpers import (
    card_payload as _card,
    color_for_rarity as _color,
    discord_avatar as _discord_avatar,
    is_http_url as _is_http_url,
    is_panel_page as _is_panel_page,
    local_static_url as _local_static_url,
    rarities_meta as _rarities_meta,
    rarity_label as _rarity_label,
)
from webpanel.images import (
    ImageRejected,
    card_image_needs_optimization,
    make_room,
    optimize_existing_card_image,
    run_image_job,
    save_card_upload,
    store_original,
)
from webpanel.middleware import (
    cache_compress_middleware as _cache_compress_mw,
    cache_get as _cache_get,
    cache_set as _cache_set,
    open_pages_middleware as _open_pages_mw,
    rate_limit_middleware as _rate_limit_mw,
)
from webpanel.routes import register_routes

logger = logging.getLogger("oaken-tower-bot")

# Steam-artige Spielkarten-Ökonomie im Profilalbum. Das letzte Exemplar einer
# Karte kann nicht zerlegt werden; nur echte Duplikate erzeugen Arkansplitter.
CARD_SHARD_REWARDS: dict[str, int] = {
    "common": 20,
    "uncommon": 40,
    "rare": 80,
    "epic": 160,
    "legendary": 320,
    "mythic": 800,
}
GAME_BOOSTER_SHARD_COST = 400

LEADERBOARD_LIMIT = 50
COIN_USER_LIMIT = 100  # so viele Personen stehen auf einmal in der Auswahl, der Rest geht über die Suche

# Was discord.py wirft, wenn Discord ablehnt oder gerade nicht erreichbar ist.
_DISCORD_ERRORS = (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError)
_OAUTH_TIMEOUT = aiohttp.ClientTimeout(total=15)


_LINK = re.compile(r"https?://[^\s<>`\"]+")


def _split_link(link: str, before: str) -> tuple[str, str]:
    """Trennt Satzzeichen und schließende Formatierung vom Ende eines Links ab.

    ``before`` ist der Text davor: In „**Siehe https://…**“ sind die Sternchen dort noch offen,
    also gehören sie nicht zum Link.
    """
    url = link
    for _round in range(10):  # begrenzt, damit präparierte Texte nicht endlos rechnen
        trimmed = url.rstrip(".,:;!?'")
        for opening, closing in ("()", "[]"):
            if trimmed.endswith(closing) and trimmed.count(closing) > trimmed.count(opening):
                trimmed = trimmed[:-1]
        for mark in ("**", "*", "__", "~~", "||"):
            if trimmed.endswith(mark) and before.count(mark) % 2:
                trimmed = trimmed[:-len(mark)]
                break
        if trimmed == url:
            break
        url = trimmed
    return url, link[len(url):]


def _game_pack_type(game: str) -> str:
    return "game:" + game.strip().lower()


class WebPanelCog(commands.Cog):
    """Startet/stoppt den Admin-Webserver mit dem Bot."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.db = bot.db  # type: ignore[attr-defined]
        self.enabled = os.environ.get("WEB_ENABLED") == "1"
        self.base_url = os.environ.get("WEB_BASE_URL", "").rstrip("/")
        self.client_id = os.environ.get("OAUTH_CLIENT_ID", "")
        self.client_secret = os.environ.get("OAUTH_CLIENT_SECRET", "")
        self.host = os.environ.get("WEB_HOST", "0.0.0.0")
        self.port = int(os.environ.get("WEB_PORT", "8080"))
        # Discord-User-IDs, die serverübergreifende Daten (Karten, Coins) ändern dürfen.
        # Leer = niemand. Format: "123,456".
        self.owner_ids = global_owner_ids()
        self.redirect_uri = f"{self.base_url}/callback"
        self.secure_cookies = self.base_url.startswith("https://")

        self._runner: web.AppRunner | None = None
        self._http: aiohttp.ClientSession | None = None
        self._card_migration_task: asyncio.Task | None = None
        # token -> {"user_id", "username", "guilds": {gid: name}, "csrf", "exp"}
        self._sessions: dict[str, dict] = {}
        # (guild_id, user_id) -> (gültig bis, Member | None) für nicht gecachte Mitglieder.
        self._member_cache: dict[tuple[int, int], tuple[float, discord.Member | None]] = {}
        # user_id -> Zeitpunkt der letzten Spiel-Anfrage (Cooldown, siehe GAME_REQUEST_COOLDOWN).
        self._game_requests: dict[int, float] = {}
        # user_id -> Zeitpunkt der letzten Bug-/Feature-Anfrage aus dem Webpanel.
        self._feedback_requests: dict[int, float] = {}
        # user_id -> Zahl der Uploads, die gerade ankommen oder verarbeitet werden.
        self._uploads: Counter[int] = Counter()
        # (guild_id, Ordner) -> Sperre, damit Speichergrenze und Austausch auch bei
        # gleichzeitigen Uploads stimmen.
        self._image_locks: defaultdict[tuple[int, str], asyncio.Lock] = defaultdict(asyncio.Lock)
        # (guild_id, Nachricht) -> Sperre fürs Bearbeiten und Löschen. Einträge verschwinden von
        # selbst, sobald niemand mehr daran arbeitet.
        self._announce_locks: WeakValueDictionary[tuple[int, int | None], asyncio.Lock] = WeakValueDictionary()
        # Bildprüfung: höchstens eine je Server und zwei insgesamt. So belegt sie kein Server
        # für alle anderen, und nie liegen viele große Bilder gleichzeitig im Speicher.
        self._check_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._check_slots = asyncio.Semaphore(2)
        self._transcript_lock = asyncio.Lock()
        self._twitch_panel = None

    def _local_card_image_path(self, url: str | None) -> Path | None:
        """Löst eine gespeicherte /static/-URL sicher auf den persistenten Pfad auf.

        Auch fremde Adressen können mit /static/ beginnen. Manche davon sind gar kein möglicher
        Dateiname, auch die liefern None.
        """
        if not url:
            return None
        try:
            path = urllib.parse.unquote(urllib.parse.urlsplit(url).path)
            if not path.startswith("/static/"):
                return None
            root = STATIC_DIR.resolve()
            candidate = (root / path.removeprefix("/static/")).resolve()
        except ValueError:  # Nullzeichen oder kaputte Adresse
            return None
        if candidate == root or root not in candidate.parents:
            return None
        return candidate

    def _shown_image(self, url: str | None) -> str | None:
        """Eigene Bilder ohne Domain, damit das Panel sie auch nach einem Domainwechsel zeigt."""
        path = self._local_card_image_path(url)
        return _local_static_url(url) if path is not None and os.path.isfile(path) else url

    def _remove_card_image(self, url: str | None) -> None:
        """Löscht das gespeicherte Bild, sofern keine andere Karte es verwendet.

        Der Pfad kommt aus der Datenbank, nie aus der Anfrage.
        """
        path = self._local_card_image_path(url)
        if path is None or not os.path.isfile(path):
            return
        cards = [*self.db.list_custom_cards(0), *self.db.list_server_cards(0)]
        if all(self._local_card_image_path(card[3]) != path for card in cards):
            path.unlink(missing_ok=True)

    def _image_field(self, data) -> web.FileField:
        """Bildfeld eines Uploads oder ein Fehler, falls es fehlt."""
        field = data.get("image")
        if not isinstance(field, web.FileField):
            raise self._err(web.HTTPBadRequest, "noimg")
        if Path(field.filename or "").suffix.lower() not in ALLOWED_EXT:
            raise self._err(web.HTTPBadRequest, "type")
        return field

    async def _save_card_image(self, field: web.FileField, folder: str, card_id: str) -> str:
        """Speichert ein neues Kartenbild und liefert seine URL.

        Jedes Bild bekommt einen eigenen Dateinamen. So bleibt das alte Bild erhalten, bis
        die Datenbank umgestellt ist, und Browser und Discord zeigen kein altes aus dem Cache.
        """
        stem = f"{card_id[:150]}-{secrets.token_hex(4)}"
        try:
            dest = await run_image_job(
                lambda: save_card_upload(field.file.read(), "", STATIC_DIR / folder, stem)
            )
        except ImageRejected as exc:
            raise self._err(web.HTTPBadRequest, exc.code)
        return f"{self.base_url}/static/{folder}/{dest.name}"

    async def _optimize_existing_card_images(self) -> int:
        """Migriert alte lokale PNG/JPEG/GIF-Karten einmalig zu kleinen WebPs."""
        optimized: dict[Path, str] = {}
        changed = 0

        async def optimized_url(url: str | None) -> str | None:
            nonlocal changed
            path = self._local_card_image_path(url)
            # Zuerst nachsehen: Nach der Umwandlung gibt es die alte Datei nicht mehr,
            # weitere Karten mit demselben Bild brauchen trotzdem die neue URL.
            if path in optimized:
                return optimized[path]
            if path is None or not os.path.isfile(path):
                return url
            try:
                needs_optimization = await run_image_job(card_image_needs_optimization, path)
                if not needs_optimization:
                    return url
                dest = await run_image_job(optimize_existing_card_image, path)
            except Exception as exc:  # noqa: BLE001 - ein defektes Bild darf die übrigen nicht aufhalten
                logger.warning("Kartenbild konnte nicht optimiert werden (%s): %s", path, exc)
                return url
            relative = dest.relative_to(STATIC_DIR.resolve()).as_posix()
            new_url = f"{self.base_url}/static/{relative}?v={int(time.time())}"
            optimized[path] = new_url
            changed += 1
            return new_url

        # Nur das Bild tauschen: Karten können währenddessen umbenannt oder gelöscht werden.
        for card_id, _name, _rarity, url, _game in self.db.list_custom_cards(0):
            new_url = await optimized_url(url)
            if new_url != url:
                self.db.set_custom_card_image(card_id, url, new_url)
        for card_id, _name, _rarity, url in self.db.list_server_cards(0):
            new_url = await optimized_url(url)
            if new_url != url:
                self.db.set_server_card_image(card_id, url, new_url)
        for new_url in optimized.values():
            self._remove_card_image(new_url)  # greift nur, wenn keine Karte es mehr nutzt
        return changed

    # --- Lifecycle ------------------------------------------------------------

    async def cog_load(self) -> None:
        if not self.enabled:
            logger.info("Webpanel deaktiviert (WEB_ENABLED != 1).")
            return
        missing = [
            n for n, v in (
                ("WEB_BASE_URL", self.base_url),
                ("OAUTH_CLIENT_ID", self.client_id),
                ("OAUTH_CLIENT_SECRET", self.client_secret),
            ) if not v
        ]
        if missing:
            logger.warning("Webpanel nicht gestartet — fehlende Variablen: %s", ", ".join(missing))
            return

        STATIC_DIR.mkdir(parents=True, exist_ok=True)
        (STATIC_DIR / "cards").mkdir(exist_ok=True)
        (STATIC_DIR / "yami").mkdir(exist_ok=True)
        (STATIC_DIR / "welcome").mkdir(exist_ok=True)
        self._http = aiohttp.ClientSession()

        app = web.Application(
            # Ohne eigene Angabe gilt aiohttps Grenze von 1 MB. Größeres liest nur read_body().
            # Reihenfolge: Rate-Limit zuerst (lehnt früh ab), dann Cache/gzip.
            middlewares=[_rate_limit_mw, _open_pages_mw, _cache_compress_mw, self._access_mw],
        )
        from webpanel.twitch_chat import TwitchChatPanel
        self._twitch_panel = TwitchChatPanel(self)
        self._twitch_panel.register(app)
        register_routes(app, self, static_dir=STATIC_DIR, assets_dir=ASSETS_DIR)

        # OBS-Overlays halten Anfragen bis zu 15 Sekunden offen. So lange darf das Beenden
        # nicht warten, sonst bricht `docker stop` ab, bevor Discord sauber getrennt ist.
        # Browser packen Anfragen nie. Ausgepackt könnten aus wenigen Kilobyte Gigabytes werden.
        self._runner = web.AppRunner(app, shutdown_timeout=2.0, auto_decompress=False)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port)
        await site.start()
        await self._twitch_panel.service.start()
        logger.info("Webpanel läuft auf %s:%s (öffentlich: %s)", self.host, self.port, self.base_url)
        # Die Migration kann bei vielen/ großen Altbildern Minuten dauern. Sie darf
        # deshalb weder den Discord-Login noch CapRovers Health-Check blockieren.
        self._card_migration_task = asyncio.create_task(
            self._run_card_image_migration(), name="card-image-migration"
        )

    async def _run_card_image_migration(self) -> None:
        try:
            changed = await self._optimize_existing_card_images()
            if changed:
                logger.info("%s vorhandene Kartenbilder für schnelles Discord-Laden optimiert.", changed)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - Hintergrundtask darf den Bot nie beenden
            logger.exception("Hintergrund-Migration der Kartenbilder fehlgeschlagen.")

    async def cog_unload(self) -> None:
        if self._twitch_panel is not None:
            await self._twitch_panel.service.close()
        if self._card_migration_task is not None:
            self._card_migration_task.cancel()
        if self._runner is not None:
            await self._runner.cleanup()
        if self._http is not None:
            await self._http.close()

    # --- Auth-Helper ----------------------------------------------------------

    def _new_session(
        self, user_id: int, username: str, guilds: dict[int, str],
        member_guilds: dict[int, str] | None = None, avatar: str | None = None,
    ) -> str:
        token = secrets.token_urlsafe(32)
        self._sessions[token] = {
            "user_id": user_id,
            "username": username,
            "avatar": avatar,  # Discord-Profilbild-URL des eingeloggten Users
            "guilds": guilds,  # Admin-Guilds (manage_guild) — steuern das Admin-Panel
            "member_guilds": member_guilds or dict(guilds),  # alle geteilten Server (User-Dashboard)
            "csrf": secrets.token_urlsafe(24),
            "exp": time.time() + SESSION_TTL,
        }
        self.db.save_web_session(token, self._sessions[token])
        self.db.cleanup_web_sessions()
        return token

    def _session(self, request: web.Request) -> dict | None:
        token = request.cookies.get(SESSION_COOKIE)
        if not token:
            return None
        sess = self._sessions.get(token)
        if sess is None:
            sess = self.db.get_web_session(token)
            if sess is None:
                return None
            self._sessions[token] = sess
        if sess["exp"] < time.time():
            self._sessions.pop(token, None)
            self.db.delete_web_session(token)
            return None
        return sess

    @staticmethod
    def _err(exc_cls, code: str):
        """Baut eine HTTP-Exception mit JSON-Body {"error": code}."""
        return exc_cls(text=json.dumps({"error": code}), content_type="application/json")

    @staticmethod
    def _web_card(
        cid: str,
        name: str,
        rarity: str,
        url: str | None,
        *,
        game: str | None = None,
        count: int | None = None,
    ) -> dict:
        """Karten-Payload fürs WebPanel mit domainstabilen lokalen Bild-URLs."""
        return _card(cid, name, rarity, _local_static_url(url), game=game, count=count)

    # --- Live-Rechte ----------------------------------------------------------

    @web.middleware
    async def _access_mw(self, request: web.Request, handler):
        """Prüft Serverrechte bei jedem API-Zugriff neu, nicht nur beim Login.

        Der Handler startet erst, wenn die Anfrage vollständig da ist. Sonst könnte jemand sie
        offen halten und noch speichern, nachdem ihm die Rechte entzogen wurden.
        """
        if "gid" not in request.match_info:
            return await handler(request)
        await self._check_access(request)
        if request.method != "POST":
            return await handler(request)
        with self._upload_slot(request):
            request = await self._receive(request)
            try:
                await self._check_access(request)
                return await handler(request)
            finally:
                close_files(request)

    async def _check_access(self, request: web.Request) -> None:
        """Wirft, wenn der eingeloggte User den Server aus der URL gerade nicht nutzen darf."""
        await self._refresh_access(self._require_api(request), self._guild_id(request))
        if request.path.startswith("/api/u/"):
            self._require_member_guild_api(request)
        else:
            self._require_guild_api(request)

    @contextlib.contextmanager
    def _upload_slot(self, request: web.Request):
        """Begrenzt gleichzeitige Uploads je Person, denn jeder belegt viel Speicherplatz."""
        if request.content_type != "multipart/form-data":
            yield
            return
        uid = self._require_api(request)["user_id"]
        if self._uploads[uid] >= MAX_PARALLEL_UPLOADS:
            raise self._err(web.HTTPTooManyRequests, "upload_busy")
        self._uploads[uid] += 1
        try:
            yield
        finally:
            self._uploads[uid] -= 1
            if not self._uploads[uid]:
                del self._uploads[uid]

    async def _receive(self, request: web.Request) -> web.Request:
        handler = request.match_info.handler
        try:
            return await read_body(request, getattr(handler, "max_file_bytes", 0))
        except BodyRejected as exc:
            code = {
                "file_size": getattr(handler, "file_size_code", "size"), "text_size": "too_long",
                "disk_full": "disk_full",
            }.get(exc.code, "bad_request")
            raise self._err(web.HTTPBadRequest, code) from exc

    async def _refresh_access(self, sess: dict, gid: int) -> None:
        guild = self.bot.get_guild(gid)
        if guild is None and self.bot.is_ready():
            sess["guilds"].pop(gid, None)
            sess.get("member_guilds", {}).pop(gid, None)
            return
        if guild is None or guild.unavailable:
            # Ohne Serverdaten wären alle Listen leer und ein Speichern würde sie löschen.
            raise self._err(web.HTTPServiceUnavailable, "bot_starting")
        self._store_access(sess, guild, await self._live_member(guild, sess["user_id"]))

    @staticmethod
    def _store_access(sess: dict, guild: discord.Guild, member: discord.Member | None) -> None:
        is_admin = member is not None and (
            guild.owner_id == member.id or member.guild_permissions.manage_guild
        )
        for key, allowed in (("guilds", is_admin), ("member_guilds", member is not None)):
            if allowed:
                sess.setdefault(key, {})[guild.id] = guild.name
            else:
                sess.setdefault(key, {}).pop(guild.id, None)

    async def _live_member(self, guild: discord.Guild, user_id: int) -> discord.Member | None:
        """Mitglied aus dem Bot-Cache, sonst höchstens einmal pro Minute von Discord."""
        member = guild.get_member(user_id)
        if member is not None:
            return member
        now = time.monotonic()
        expires, member = self._member_cache.get((guild.id, user_id), (0.0, None))
        if expires > now:
            return member
        try:
            member = await guild.fetch_member(user_id)
        except discord.NotFound:
            member = None
        except discord.HTTPException:
            raise self._err(web.HTTPServiceUnavailable, "bot_starting")
        for key in [key for key, (until, _m) in self._member_cache.items() if until <= now]:
            del self._member_cache[key]
        self._member_cache[(guild.id, user_id)] = (now + 60, member)
        return member

    async def _acting_member(self, sess: dict, guild: discord.Guild) -> discord.Member:
        member = await self._live_member(guild, sess["user_id"])
        if member is None:
            raise self._err(web.HTTPForbidden, "forbidden")
        return member

    async def _require_permission(self, sess: dict, guild: discord.Guild, name: str) -> None:
        """Wirft, wenn dem eingeloggten Admin dieses Recht auf dem Server fehlt."""
        if not getattr((await self._acting_member(sess, guild)).guild_permissions, name):
            raise self._err(web.HTTPForbidden, f"needs_{name}")

    async def _writer_permissions(
        self, sess: dict, guild: discord.Guild, channel: discord.abc.GuildChannel
    ) -> discord.Permissions:
        """Rechte des Admins im Zielchannel; wirft, wenn er dort selbst nicht schreiben darf."""
        member = await self._acting_member(sess, guild)
        if not may_write(member, channel):
            raise self._err(web.HTTPForbidden, "channel_forbidden")
        return channel.permissions_for(member)

    async def _check_posting(self, sess: dict, gid: int, before: dict, after: dict) -> discord.Permissions | None:
        """Prüft Einstellungen, mit denen der Bot später von selbst in einen Channel schreibt.

        ``before`` und ``after`` enthalten mindestens ``enabled`` und ``channel_id``. Geprüft wird
        nur, wenn sich dadurch ändert, wohin oder was der Bot schreibt. Abschalten geht immer,
        und was andere eingerichtet haben, bleibt beim Speichern erlaubt.
        Liefert die Rechte im Channel oder None, wenn nichts zu prüfen war.
        """
        channel_id = after["channel_id"]
        moved = channel_id != before["channel_id"]
        if not channel_id or after == before or not (after["enabled"] or moved):
            return None
        guild = self.bot.get_guild(gid)
        channel = guild.get_channel(channel_id) if guild else None
        if channel is None:
            if moved:
                raise self._err(web.HTTPBadRequest, "channel_unknown")
            return None  # Channel gelöscht, der Bot schreibt dort ohnehin nichts mehr.
        return await self._writer_permissions(sess, guild, channel)

    def _require_mentionable(self, role: discord.Role, permissions: discord.Permissions) -> None:
        """Wirft, wenn jemand mit diesen Rechten die Rolle nicht selbst erwähnen dürfte."""
        if not (role.mentionable or permissions.mention_everyone):
            raise self._err(web.HTTPForbidden, "ping_forbidden")

    async def _require_role_grant(self, sess: dict, guild: discord.Guild, role: discord.Role) -> None:
        """Wirft, wenn der eingeloggte Admin diese Rolle nicht selbst vergeben dürfte."""
        problem = role_grant_error(guild, await self._acting_member(sess, guild), role)
        if problem:
            raise self._err(web.HTTPForbidden if problem == "role_forbidden" else web.HTTPBadRequest, problem)

    def _guild_id(self, request: web.Request) -> int:
        """Server-ID aus der URL. Schreibweisen wie „+111“ zählen nicht als ID."""
        gid = self._parse_id(request.match_info.get("gid"))
        if gid is None:
            raise self._err(web.HTTPBadRequest, "bad_guild")
        return gid

    def _require_api(self, request: web.Request) -> dict:
        sess = self._session(request)
        if sess is None:
            raise self._err(web.HTTPUnauthorized, "unauthorized")
        return sess

    def _require_guild_api(self, request: web.Request) -> tuple[dict, int]:
        sess = self._require_api(request)
        gid = self._guild_id(request)
        if gid not in sess["guilds"]:
            raise self._err(web.HTTPForbidden, "forbidden")
        return sess, gid

    def _require_member_guild_api(self, request: web.Request) -> tuple[dict, int]:
        """Wie _require_guild_api, aber nur Mitgliedschaft nötig (User-Dashboard)."""
        sess = self._require_api(request)
        gid = self._guild_id(request)
        if gid not in sess.get("member_guilds", {}):
            raise self._err(web.HTTPForbidden, "forbidden")
        return sess, gid

    def _check_csrf(self, sess: dict, request: web.Request, data=None) -> None:
        """CSRF-Token aus Header X-CSRF-Token oder Formfeld `csrf`."""
        token = request.headers.get("X-CSRF-Token")
        if not token and data is not None:
            token = data.get("csrf")
        if token != sess["csrf"]:
            raise self._err(web.HTTPForbidden, "bad_csrf")

    # --- Eingabe-Validierung (serverseitig, ergänzt die Frontend-Prüfung) -----
    async def _json(self, request: web.Request) -> dict:
        """JSON-Body als Dict. Alles andere ist ein Fehler der Anfrage, kein Serverfehler."""
        try:
            data = await request.json()
            # Halbe Emojis (einzelne Surrogates) sind gültiges JSON, SQLite lehnt sie aber ab.
            json.dumps(data, ensure_ascii=False).encode()
        except (ValueError, LookupError, RecursionError):
            data = None
        if not isinstance(data, dict):
            raise self._err(web.HTTPBadRequest, "bad_request")
        return data

    def _form(self, request: web.Request) -> dict:
        """Felder eines Formulars, schon gelesen und begrenzt von _access_mw."""
        form = request.get(FORM)
        if form is None:
            raise self._err(web.HTTPBadRequest, "bad_request")
        return form

    @staticmethod
    def _field(data: dict, key: str) -> str:
        """Liefert ein String-Feld aus dem JSON-Body, getrimmt. null zählt als leer."""
        value = data.get(key)
        return "" if value is None else str(value).strip()

    @staticmethod
    def _parse_id(value) -> int | None:
        """Discord-/Datenbank-ID oder None, wenn der Wert keine sein kann."""
        raw = str(value)
        if not (raw.isascii() and raw.isdigit() and len(raw) <= 19):
            return None
        number = int(raw)
        return number if 0 < number < 2**63 else None

    def _id_field(self, data: dict, key: str) -> int | None:
        """ID-Feld: leer oder "0" = nicht gesetzt, alles andere Ungültige = bad_id."""
        raw = self._field(data, key)
        if raw in ("", "0"):
            return None
        value = self._parse_id(raw)
        if value is None:
            raise self._err(web.HTTPBadRequest, "bad_id")
        return value

    def _id_list(self, data: dict, key: str) -> list[int]:
        """ID-Liste; einzelne ungültige Einträge werden ignoriert."""
        # `or []` fängt auch explizit gesendetes null ab.
        raw = data.get(key) or []
        if not isinstance(raw, list):
            raise self._err(web.HTTPBadRequest, "bad_request")
        return [value for value in map(self._parse_id, raw) if value is not None]

    def _require_fields(self, data: dict, *keys: str) -> None:
        """Wirft 'fields', wenn eines der genannten Pflichtfelder leer ist."""
        for k in keys:
            if not self._field(data, k):
                raise self._err(web.HTTPBadRequest, "fields")

    def _require_len(self, text: str, max_len: int) -> None:
        """Wirft 'too_long', wenn der Text das Discord-Limit überschreitet."""
        if len(text) > max_len:
            raise self._err(web.HTTPBadRequest, "too_long")

    @staticmethod
    def _is_http_url(url: str) -> bool:
        """True nur für echte http(s)-URLs (blockt javascript:/data:/file:)."""
        return _is_http_url(url)

    def _image_url(self, request: web.Request, data: dict) -> str | None:
        """Bildadresse aus dem Feld ``url``, None = Bild entfernen."""
        url = self._field(data, "url") or None
        hosts = {urllib.parse.urlsplit(self.base_url).hostname or "", request.url.host or ""}
        if url is not None and (not self._is_http_url(url) or _is_panel_page(url, hosts)):
            raise self._err(web.HTTPBadRequest, "bad_url")
        return url

    def _can_edit_cards(self, sess: dict) -> bool:
        """Karten gelten auf allen Servern, deshalb dürfen sie nur globale Owner ändern."""
        return sess["user_id"] in self.owner_ids

    def _require_card_editor(self, sess: dict) -> None:
        if not self._can_edit_cards(sess):
            raise self._err(web.HTTPForbidden, "card_editor_only")

    def _require_global_owner(self, sess: dict) -> None:
        """Globale Guthaben und Inventare dürfen nur explizite Owner ändern."""
        if sess["user_id"] not in self.owner_ids:
            raise self._err(web.HTTPForbidden, "global_owner_only")

    async def _user_guilds(self, user_id: int) -> tuple[dict[int, str], dict[int, str], bool]:
        """In einem Durchlauf: (Admin-Guilds mit manage_guild, alle geteilten Guilds, vollständig).

        Unvollständig ist die Antwort, wenn Discord zu einem Server gerade nichts sagt.
        """
        admin: dict[int, str] = {}
        member: dict[int, str] = {}
        complete = True
        for guild in self.bot.guilds:
            if guild.unavailable:
                complete = False
                continue
            try:
                m = guild.get_member(user_id) or await guild.fetch_member(user_id)
            except discord.NotFound:
                continue
            except _DISCORD_ERRORS:
                complete = False
                continue
            member[guild.id] = guild.name
            if m.guild_permissions.manage_guild or guild.owner_id == user_id:
                admin[guild.id] = guild.name
        return admin, member, complete

    def _uname(self, uid: int) -> str:
        user = self.bot.get_user(uid)
        return user.display_name if user else f"User {uid}"

    def _avatar(self, uid: int) -> str | None:
        """Profilbild-URL eines (gecachten) Users — sonst None (Frontend zeigt Initiale)."""
        user = self.bot.get_user(uid)
        try:
            return str(user.display_avatar.url) if user else None
        except AttributeError:
            return None

    # --- OAuth2 ---------------------------------------------------------------

    async def h_login(self, request: web.Request) -> web.StreamResponse:
        state = secrets.token_urlsafe(16)
        params = {
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": SCOPE,
            "state": state,
            "prompt": "consent",
        }
        url = f"{API_BASE}/oauth2/authorize?" + urllib.parse.urlencode(params)
        resp = web.HTTPFound(url)
        resp.set_cookie(
            STATE_COOKIE, state, max_age=600, httponly=True,
            secure=self.secure_cookies, samesite="Lax",
        )
        # Only a fixed local destination is allowed, bound to this OAuth state.
        if request.query.get("return_to") == "/twitch":
            resp.set_cookie("yami_discord_twitch_return", state, max_age=600,
                            httponly=True, secure=self.secure_cookies, samesite="Lax")
        else:
            resp.del_cookie("yami_discord_twitch_return")
        return resp

    async def h_callback(self, request: web.Request) -> web.StreamResponse:
        code = request.query.get("code")
        state = request.query.get("state")
        return_to_twitch = bool(state) and state == request.cookies.get("yami_discord_twitch_return")
        if not code or not state or state != request.cookies.get(STATE_COOKIE):
            raise web.HTTPFound("/?error=state")
        assert self._http is not None
        data = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
        }
        try:
            async with self._http.post(
                f"{API_BASE}/oauth2/token", data=data, timeout=_OAUTH_TIMEOUT,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            ) as r:
                if r.status != 200:
                    raise web.HTTPFound("/?error=token")
                token = (await r.json())["access_token"]
            async with self._http.get(
                f"{API_BASE}/users/@me", timeout=_OAUTH_TIMEOUT,
                headers={"Authorization": f"Bearer {token}"},
            ) as r:
                if r.status != 200:
                    raise web.HTTPFound("/?error=profile")
                user = await r.json()
            user_id, username = int(user["id"]), user.get("global_name") or user["username"]
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError) as exc:
            logger.warning("Login: Discord nicht erreichbar oder unerwartete Antwort: %r", exc)
            raise web.HTTPFound("/?error=discord_down")

        admin_guilds, member_guilds, complete = await self._user_guilds(user_id)
        if not member_guilds and not return_to_twitch:
            # Zurück zur Landing-Page mit Hinweis. „Kein gemeinsamer Server“ stimmt nur, wenn der
            # Bot alle Server kennt und Discord zu jedem eine Antwort gegeben hat.
            if not self.bot.is_ready():
                raise web.HTTPFound("/?error=bot_starting")
            raise web.HTTPFound("/?error=no_access" if complete else "/?error=discord_down")
        self._end_session(request)  # sonst bliebe die alte bis zu 8 Stunden gültig
        sess_token = self._new_session(
            user_id, username, admin_guilds, member_guilds,
            avatar=_discord_avatar(user_id, user.get("avatar")),
        )
        resp = web.HTTPFound("/twitch" if return_to_twitch else "/app")
        resp.del_cookie("yami_discord_twitch_return")
        resp.del_cookie(STATE_COOKIE)
        resp.set_cookie(
            SESSION_COOKIE, sess_token, max_age=SESSION_TTL, httponly=True,
            secure=self.secure_cookies, samesite="Lax",
        )
        return resp

    def _end_session(self, request: web.Request) -> None:
        token = request.cookies.get(SESSION_COOKIE)
        if token:
            self._sessions.pop(token, None)
            self.db.delete_web_session(token)

    async def h_logout(self, request: web.Request) -> web.StreamResponse:
        # Nur echte Seitenaufrufe zählen. Als Bild eingebunden würde die Adresse sonst jeden
        # abmelden, der die Seite öffnet. Ältere Browser und Seiten ohne HTTPS schicken
        # Sec-Fetch-Dest nicht, verraten Bilder aber über Accept.
        accept = request.headers.get("Accept", "")
        fallback = "image" if "image/" in accept and "text/html" not in accept else "document"
        if request.headers.get("Sec-Fetch-Dest", fallback) != "document":
            raise self._err(web.HTTPForbidden, "forbidden")
        self._end_session(request)
        resp = web.HTTPFound("/")
        resp.del_cookie(SESSION_COOKIE)
        return resp

    # --- API: Session / Meta --------------------------------------------------

    async def api_health(self, request: web.Request) -> web.Response:
        """Öffentlicher Health-Check für CapRover/Reverse-Proxy."""
        return web.json_response({
            "status": "ok",
            "guild_count": len(getattr(self.bot, "guilds", [])),
        })

    async def api_me(self, request: web.Request) -> web.Response:
        """Wer bin ich? Liefert immer 200 — nicht eingeloggt = authenticated:false."""
        sess = self._session(request)
        if sess is None:
            return web.json_response({"authenticated": False, "rarities": _rarities_meta()})
        for guild in self.bot.guilds:
            member = guild.get_member(sess["user_id"])
            if member is not None:
                self._store_access(sess, guild, member)
        return web.json_response({
            "authenticated": True,
            "user_id": str(sess["user_id"]),
            "username": sess["username"],
            "avatar": sess.get("avatar"),
            "can_edit_cards": self._can_edit_cards(sess),
            "can_manage_global_assets": sess["user_id"] in self.owner_ids,
            "csrf": sess["csrf"],
            "guilds": [{"id": str(g), "name": n} for g, n in sess["guilds"].items()],
            "member_guilds": [
                {"id": str(g), "name": n} for g, n in sess.get("member_guilds", {}).items()
            ],
            "rarities": _rarities_meta(),
        })

    # --- API: Übersicht -------------------------------------------------------

    async def api_overview(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        cache_key = f"overview:{gid}"
        cached = _cache_get(cache_key)
        if cached is not None:
            return web.json_response(cached)
        cards = self.db.list_custom_cards(gid)
        games = self.db.list_reward_games(gid)
        guild = self.bot.get_guild(gid)
        chan_id = self.db.get_card_channel(gid)

        rc = {r: 0 for r in RARITIES}
        for _cid, _name, rarity, _url, _game in cards:
            if rarity in rc:
                rc[rarity] += 1
        owners = self.db.list_card_collectors(gid)
        collectors = len(owners)
        total_owned = sum(c for _uid, c in owners)
        chan_label = "DMs"
        if chan_id and guild:
            ch = guild.get_channel(chan_id)
            chan_label = f"#{ch.name}" if ch else "—"

        distribution = [
            {"key": r, "label": RARITIES[r]["label"], "color": _color(r), "count": rc[r]}
            for r in RARITY_ORDER if rc.get(r, 0) > 0
        ]
        payload = {
            "guild": {"id": str(gid), "name": guild.name if guild else ""},
            "stats": {
                "card_types": len(cards),
                "games": len(games),
                "collectors": collectors,
                "total_owned": total_owned,
                "channel_label": chan_label,
            },
            "rarity_distribution": distribution,
        }
        _cache_set(cache_key, payload)
        return web.json_response(payload)

    # --- API: Sammelkarten ----------------------------------------------------

    async def api_cards(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        cards = self.db.list_custom_cards(gid)  # (cid, name, rarity, url, game)
        games = self.db.list_reward_games(gid)
        return web.json_response({
            "can_edit": self._can_edit_cards(sess),
            "games": list(games),
            "cards": [self._web_card(cid, name, rarity, url, game=game or "")
                      for cid, name, rarity, url, game in cards],
        })

    @accepts_file(MAX_UPLOAD)
    async def api_cards_add(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = self._form(request)
        self._check_csrf(sess, request, data)
        self._require_card_editor(sess)
        game = self._field(data, "game")
        name = self._field(data, "name")
        rarity = str(data.get("rarity", "common"))
        if not game or not name or rarity not in RARITIES:
            raise self._err(web.HTTPBadRequest, "fields")
        self._require_len(game, NAME_MAX)
        self._require_len(name, NAME_MAX)
        field = self._image_field(data)
        base_id = _slug(game, name)
        if base_id is None:
            raise self._err(web.HTTPBadRequest, "name")
        if self.db.new_custom_card_id(base_id, name, game) is None:
            raise self._err(web.HTTPConflict, "card_exists")
        url = await self._save_card_image(field, f"cards/{gid}", base_id)
        # Erst jetzt festlegen: Während der Umwandlung kann eine gleiche Karte entstanden sein.
        card_id = self.db.new_custom_card_id(base_id, name, game)
        if card_id is None:
            self._remove_card_image(url)
            raise self._err(web.HTTPConflict, "card_exists")
        self.db.add_custom_card(gid, card_id, name, rarity, url, game)
        return web.json_response({"ok": True, "id": card_id})

    async def api_cards_delete(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        self._require_card_editor(sess)
        card_id = self._field(data, "card_id")
        card = next((c for c in self.db.list_custom_cards(gid) if c[0] == card_id), None)
        if card is None:
            raise self._err(web.HTTPBadRequest, "not_found")
        self.db.remove_custom_card(gid, card_id)
        self._remove_card_image(card[3])
        return web.json_response({"ok": True})

    async def api_cards_rename(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        self._require_card_editor(sess)
        card_id = self._field(data, "card_id")
        name = self._field(data, "newname")[:100]
        self._require_fields(data, "card_id")
        if not name:
            raise self._err(web.HTTPBadRequest, "fields")
        self.db.rename_custom_card(gid, card_id, name)
        return web.json_response({"ok": True})

    @accepts_file(MAX_UPLOAD)
    async def api_cards_replace(self, request: web.Request) -> web.Response:
        """Bild einer bestehenden Karte austauschen (Name/Seltenheit/Spiel bleiben)."""
        sess, gid = self._require_guild_api(request)
        data = self._form(request)
        self._check_csrf(sess, request, data)
        self._require_card_editor(sess)
        card_id = self._field(data, "card_id")
        find = lambda: next((c for c in self.db.list_custom_cards(gid) if c[0] == card_id), None)
        if find() is None:
            raise self._err(web.HTTPBadRequest, "not_found")
        url = await self._save_card_image(self._image_field(data), f"cards/{gid}", card_id)
        # Neu lesen: Die Karte kann während der Umwandlung geändert oder gelöscht worden sein.
        card = find()
        if card is None or not self.db.set_custom_card_image(card_id, card[3], url):
            self._remove_card_image(url)
            raise self._err(web.HTTPBadRequest, "not_found")
        self._remove_card_image(card[3])
        return web.json_response({"ok": True, "url": url})

    # --- API: Spiele & Channel ------------------------------------------------

    async def api_games(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        games = self.db.list_reward_games_full(gid)  # (g, iv, cap, emoji)
        guild = self.bot.get_guild(gid)
        if guild is not None:
            games = [(g, *reward_limits(guild, iv, cap), emoji) for g, iv, cap, emoji in games]
        chan_id = self.db.get_card_channel(gid)

        aliases_by_game: dict[str, list[str]] = {}
        for alias, game in self.db.list_reward_game_aliases(gid):
            aliases_by_game.setdefault(game, []).append(alias)

        game_list = [{
            "name": g,
            "interval": iv,
            "cap": cap,
            "emoji": emoji or "",
            "emoji_display": str(resolve_booster_emoji(guild, self.db, g)),
            "aliases": aliases_by_game.get(g, []),
        } for g, iv, cap, emoji in games]

        channels = []
        if guild is not None:
            channels = [{"id": str(ch.id), "name": ch.name} for ch in guild.text_channels]

        return web.json_response({
            "guild": {"id": str(gid), "name": guild.name if guild else ""},
            "games": game_list,
            "channels": channels,
            "channel_id": str(chan_id) if chan_id else None,
        })

    async def api_games_add(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        game = self._field(data, "game")
        # Leerer Spielname ist ein echter Fehler, kein stilles "ok".
        self._require_fields(data, "game")
        self._require_len(game, NAME_MAX)
        # Das Emoji steht im Titel der Booster, zu lang käme die Nachricht nie an.
        emoji = self._field(data, "emoji").strip(":").strip()
        self._require_len(emoji, EMOJI_MAX)

        def _intval(key: str, default: int, lo: int, hi: int) -> int:
            try:
                return max(lo, min(hi, int(self._field(data, key))))
            except ValueError:
                return default

        interval = _intval("interval", 30, 1, 1440)
        cap = _intval("cap", 12, 1, 100)
        guild = self.bot.get_guild(gid)
        if guild is not None:
            interval, cap = reward_limits(guild, interval, cap)
        self.db.add_reward_game(gid, game, interval, cap)
        # Booster-Emote separat setzen (add_reward_game lässt es unangetastet).
        self.db.set_reward_game_emoji(gid, game, emoji or None)
        return web.json_response({"ok": True})

    async def api_games_remove(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        game = self._field(data, "game")
        if game:
            self.db.remove_reward_game(gid, game)
        return web.json_response({"ok": True})

    async def api_games_alias(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        game = self._field(data, "game")
        alias = self._field(data, "alias")[:100]
        if not game or not alias:
            raise self._err(web.HTTPBadRequest, "fields")
        if not self.db.is_reward_game(gid, game):
            raise self._err(web.HTTPBadRequest, "unknown_game")
        if game.lower() == alias.lower():
            raise self._err(web.HTTPBadRequest, "same_alias")
        self.db.add_reward_game_alias(gid, game, alias)
        return web.json_response({"ok": True})

    async def api_games_alias_remove(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        alias = self._field(data, "alias")
        if alias:
            self.db.remove_reward_game_alias(gid, alias)
        return web.json_response({"ok": True})

    async def api_games_request(self, request: web.Request) -> web.Response:
        """Nicht-Owner können ein Spiel anfragen; die WebOwner bekommen je eine DM."""
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        # Owner können Spiele direkt anlegen — für sie ist die Anfrage sinnlos.
        if self._can_edit_cards(sess):
            raise self._err(web.HTTPBadRequest, "already_editor")
        if not self.owner_ids:
            raise self._err(web.HTTPBadRequest, "no_owners")
        game = self._field(data, "game")[:80]
        note = self._field(data, "note")[:300]
        if not game:
            raise self._err(web.HTTPBadRequest, "fields")
        # Cooldown pro User (token-sparsam: bremst DM-Spam an die Owner aus).
        uid = sess["user_id"]
        now = time.time()
        if now - self._game_requests.get(uid, 0.0) < GAME_REQUEST_COOLDOWN:
            raise self._err(web.HTTPTooManyRequests, "cooldown")
        self._game_requests[uid] = now

        delivered = await self._notify_owners_game_request(gid, sess, game, note)
        if not delivered:
            # Kein Owner erreichbar -> Cooldown zurücksetzen, ehrlicher Fehler.
            self._game_requests.pop(uid, None)
            raise self._err(web.HTTPBadGateway, "no_delivery")
        return web.json_response({"ok": True})

    async def _notify_owners_game_request(
        self, gid: int, sess: dict, game: str, note: str
    ) -> int:
        """Schickt jedem WebOwner eine DM mit der Spiel-Anfrage. Gibt die Zahl
        erfolgreich zugestellter DMs zurück. Nutzt den Bot-Cache (get_user) und
        fällt nur bei Bedarf auf fetch_user zurück — minimale API-Last."""
        guild = self.bot.get_guild(gid)
        embed = discord.Embed(
            title="🎴 Neue Spiel-Anfrage",
            description=f"**{game}**",
            color=0x5865F2,
        )
        embed.add_field(name="Server", value=guild.name if guild else str(gid), inline=True)
        embed.add_field(
            name="Von", value=f'{sess["username"]} (`{sess["user_id"]}`)', inline=True
        )
        if note:
            embed.add_field(name="Notiz", value=note, inline=False)
        embed.set_footer(text="Über das Web-Panel angefragt")

        delivered = 0
        for oid in self.owner_ids:
            user = self.bot.get_user(oid)
            if user is None:
                try:
                    user = await self.bot.fetch_user(oid)
                except (discord.NotFound, discord.HTTPException):
                    continue
            try:
                await user.send(embed=embed)
                delivered += 1
            except discord.HTTPException:
                # Owner hat DMs gesperrt o.ä. — überspringen, andere bekommen sie trotzdem.
                continue
        return delivered

    async def api_user_feedback(self, request: web.Request) -> web.Response:
        """User können Bugs melden oder Feature-Wünsche an die WebOwner schicken."""
        sess, gid = self._require_member_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        if not self.owner_ids:
            raise self._err(web.HTTPBadRequest, "no_owners")

        kind = self._field(data, "kind").lower()
        title = self._field(data, "title")[:100]
        details = self._field(data, "details")[:1000]
        if kind not in {"bug", "feature"}:
            raise self._err(web.HTTPBadRequest, "bad_kind")
        if not title or not details:
            raise self._err(web.HTTPBadRequest, "fields")

        uid = sess["user_id"]
        now = time.time()
        if now - self._feedback_requests.get(uid, 0.0) < GAME_REQUEST_COOLDOWN:
            raise self._err(web.HTTPTooManyRequests, "cooldown")
        self._feedback_requests[uid] = now

        delivered = await self._notify_owners_feedback(gid, sess, kind, title, details)
        if not delivered:
            self._feedback_requests.pop(uid, None)
            raise self._err(web.HTTPBadGateway, "no_delivery")
        return web.json_response({"ok": True})

    async def _notify_owners_feedback(
        self, gid: int, sess: dict, kind: str, title: str, details: str
    ) -> int:
        guild = self.bot.get_guild(gid)
        is_bug = kind == "bug"
        kind_label = "Bugreport" if is_bug else "Feature-Wunsch"
        embed = discord.Embed(
            title=f"{'🐞' if is_bug else '✨'} Neuer {kind_label}",
            description="Eine neue Meldung ist über das Webpanel eingegangen.",
            color=0xA855F7 if is_bug else 0xC084FC,
        )
        embed.add_field(name="Server", value=guild.name if guild else str(gid), inline=True)
        embed.add_field(name="Art", value=kind_label, inline=True)
        embed.add_field(
            name="Von", value=f'{sess["username"]} (`{sess["user_id"]}`)', inline=False
        )
        embed.add_field(name="Titel", value=title, inline=False)
        embed.add_field(name="Nachricht", value=details, inline=False)
        embed.set_footer(text="Yamikun Webpanel • Support & Wünsche")

        delivered = 0
        for oid in self.owner_ids:
            user = self.bot.get_user(oid)
            if user is None:
                try:
                    user = await self.bot.fetch_user(oid)
                except (discord.NotFound, discord.HTTPException):
                    continue
            try:
                await user.send(embed=embed)
                delivered += 1
            except discord.HTTPException:
                continue
        return delivered

    async def api_set_channel(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        channel_id = self._id_field(data, "channel_id")
        await self._check_posting(
            sess, gid, {"enabled": True, "channel_id": self.db.get_card_channel(gid)},
            {"enabled": True, "channel_id": channel_id},
        )
        self.db.set_card_channel(gid, channel_id)
        return web.json_response({"ok": True})

    # --- API: Yami-Karten -----------------------------------------------------

    async def api_yami(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        cards = self.db.list_server_cards(gid)  # (cid, name, rarity, url)
        return web.json_response({
            "can_edit": self._can_edit_cards(sess),
            "cards": [self._web_card(cid, name, rarity, url) for cid, name, rarity, url in cards],
        })

    @accepts_file(MAX_UPLOAD)
    async def api_yami_add(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = self._form(request)
        self._check_csrf(sess, request, data)
        self._require_card_editor(sess)
        name = self._field(data, "name")
        rarity = str(data.get("rarity", "common"))
        if not name or rarity not in RARITIES:
            raise self._err(web.HTTPBadRequest, "fields")
        self._require_len(name, NAME_MAX)
        field = self._image_field(data)
        base_id = _yami_slug(name)
        if base_id is None:
            raise self._err(web.HTTPBadRequest, "name")
        if self.db.new_server_card_id(base_id, name) is None:
            raise self._err(web.HTTPConflict, "card_exists")
        url = await self._save_card_image(field, "yami", base_id)
        card_id = self.db.new_server_card_id(base_id, name)
        if card_id is None:
            self._remove_card_image(url)
            raise self._err(web.HTTPConflict, "card_exists")
        self.db.add_server_card(gid, card_id, name, rarity, url)
        return web.json_response({"ok": True, "id": card_id})

    async def api_yami_delete(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        self._require_card_editor(sess)
        card_id = self._field(data, "card_id")
        card = next((c for c in self.db.list_server_cards(gid) if c[0] == card_id), None)
        if card is None:
            raise self._err(web.HTTPBadRequest, "not_found")
        self.db.remove_server_card(gid, card_id)
        self._remove_card_image(card[3])
        return web.json_response({"ok": True})

    @accepts_file(MAX_UPLOAD)
    async def api_yami_replace(self, request: web.Request) -> web.Response:
        """Bild einer bestehenden Yami-Karte austauschen (Name/Seltenheit bleiben)."""
        sess, gid = self._require_guild_api(request)
        data = self._form(request)
        self._check_csrf(sess, request, data)
        self._require_card_editor(sess)
        card_id = self._field(data, "card_id")
        find = lambda: next((c for c in self.db.list_server_cards(gid) if c[0] == card_id), None)
        if find() is None:
            raise self._err(web.HTTPBadRequest, "not_found")
        url = await self._save_card_image(self._image_field(data), "yami", card_id)
        card = find()
        if card is None or not self.db.set_server_card_image(card_id, card[3], url):
            self._remove_card_image(url)
            raise self._err(web.HTTPBadRequest, "not_found")
        self._remove_card_image(card[3])
        return web.json_response({"ok": True, "url": url})

    # --- API: Economy ---------------------------------------------------------

    async def api_economy(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        # Coins/XP/Level sind global. scope=guild → nur Mitglieder dieses Servers,
        # scope=all → serverübergreifend alle.
        scope = request.query.get("scope", "guild")
        guild = None if scope == "all" else self.bot.get_guild(gid)
        search = request.query.get("search", "").strip()
        if search:
            self._require_global_owner(sess)
        # Die Liste aller Personen bekommt nur, wer Coins auch ändern darf.
        users, users_more = self._coin_users(guild, search) if sess["user_id"] in self.owner_ids else ([], False)
        if search:
            return web.json_response({"users": users, "users_more": users_more})
        if guild is None:
            board = self.db.leaderboard(gid, LEADERBOARD_LIMIT + 1)  # rows: user_id, xp, level, coins
        else:
            # Nur Mitglieder dieses Servers – direkt in SQL gefiltert statt
            # 1000 Zeilen zu laden und in Python zu durchsuchen.
            board = self.db.leaderboard_members([m.id for m in guild.members], LEADERBOARD_LIMIT + 1)
        leaderboard = []
        for i, r in enumerate(board[:LEADERBOARD_LIMIT]):
            uid = int(r["user_id"])
            leaderboard.append({
                "rank": i + 1,
                "user_id": str(uid),
                "name": self._uname(uid),
                "avatar": self._avatar(uid),
                "level": int(r["level"]),
                "xp": int(r["xp"]),
                "coins": int(r["coins"]),
            })
        return web.json_response({
            "users": users, "users_more": users_more,
            "leaderboard": leaderboard, "more": len(board) > LEADERBOARD_LIMIT, "scope": scope,
        })

    def _coin_users(self, guild: discord.Guild | None, search: str) -> tuple[list[dict], bool]:
        """Personen, deren Coins sich ändern lassen, alphabetisch, und ob es mehr als die gelieferten gibt.

        Auch Mitglieder, die noch nie Coins hatten. Ohne ``guild`` zählen alle Server, dazu
        Leute mit Guthaben, die auf keinem mehr sind.
        """
        people = {m.id: m for g in ([guild] if guild else self.bot.guilds) for m in g.members}
        if guild is None:
            for row in self.db.leaderboard(0, -1):
                people.setdefault(int(row["user_id"]), None)
        term = search.strip("<@!>").casefold()
        found = []
        for uid, person in people.items():
            if getattr(person, "bot", False):
                continue
            label = getattr(person, "display_name", None) or self._uname(uid)
            username = getattr(person, "name", None) or label
            if username.casefold() != label.casefold():
                label = f"{label} (@{username})"  # unterscheidet gleiche Anzeigenamen
            names = f"{label} {getattr(person, 'global_name', None) or ''}".casefold()
            if term in names or str(uid).startswith(term):
                found.append((not names.startswith(term), names, uid, label))
        found.sort()
        return [{"id": str(uid), "name": label} for *_, uid, label in found[:COIN_USER_LIMIT]], len(found) > COIN_USER_LIMIT

    async def api_economy_coins(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        self._require_global_owner(sess)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        uid = self._id_field(data, "user_id")
        try:
            amount = int(self._field(data, "amount"))
        except ValueError:
            raise self._err(web.HTTPBadRequest, "fields")
        if uid is None:
            raise self._err(web.HTTPBadRequest, "fields")
        # Plausible Grenze gegen Tippfehler/versehentliche Riesenbeträge.
        if abs(amount) > COIN_AMOUNT_MAX:
            raise self._err(web.HTTPBadRequest, "amount_range")
        if amount:
            self.db.add_coins(gid, uid, amount)
        return web.json_response({"ok": True})

    # --- API: Inventare -------------------------------------------------------

    async def api_inventory(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        collectors: dict[int, list[int]] = {}
        for u, c in self.db.list_card_collectors(gid):
            collectors.setdefault(u, [0, 0])[0] = c
        for u, c in self.db.list_server_collectors(gid):
            collectors.setdefault(u, [0, 0])[1] = c
        ordered = sorted(collectors.items(), key=lambda kv: kv[1][0] + kv[1][1], reverse=True)
        return web.json_response({
            "collectors": [
                {"user_id": str(uid), "name": self._uname(uid), "avatar": self._avatar(uid),
                 "game_count": g, "yami_count": y}
                for uid, (g, y) in ordered
            ]
        })

    async def api_inventory_user(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        uid = self._parse_id(request.match_info.get("uid"))
        if uid is None:
            raise self._err(web.HTTPBadRequest, "bad_user")

        game_cat = {cid: (n, r, u) for cid, n, r, u, _g in self.db.list_custom_cards(gid)}
        yami_cat = {cid: (n, r, u) for cid, n, r, u in self.db.list_server_cards(gid)}
        game_coll = self.db.get_collection(gid, uid)
        yami_coll = self.db.get_server_collection(gid, uid)

        def _rar_index(rarity: str) -> int:
            return RARITY_ORDER.index(rarity) if rarity in RARITY_ORDER else 99

        def build(coll: dict[str, int], cat: dict) -> list[dict]:
            out = []
            for cid, count in coll.items():
                name, rarity, url = cat.get(cid, (cid, "common", None))
                out.append(self._web_card(cid, name, rarity, url, count=count))
            # Nach Seltenheit sortieren (seltenste zuerst), dann nach Name.
            out.sort(key=lambda c: (_rar_index(c["rarity"]), c["name"].lower()))
            return out

        return web.json_response({
            "user_id": str(uid),
            "name": self._uname(uid),
            "avatar": self._avatar(uid),
            "game_cards": build(game_coll, game_cat),
            "yami_cards": build(yami_coll, yami_cat),
        })

    async def api_inventory_remove(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        self._require_global_owner(sess)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        uid = self._id_field(data, "user_id")
        card_id = self._field(data, "card_id")
        kind = str(data.get("kind", "game")).strip()
        if uid and card_id:
            if kind == "yami":
                self.db.remove_server_card_owned(gid, uid, card_id)
            else:
                self.db.remove_card(gid, uid, card_id)
        return web.json_response({"ok": True})

    # --- Reaction Roles -------------------------------------------------------

    @staticmethod
    def _emoji_display(emoji: str) -> dict:
        """Stored-Key -> Anzeige (Unicode-Char oder Custom mit CDN-Bild)."""
        name, sep, eid = emoji.rpartition(":")
        if sep and eid.isdigit():
            # .gif liefert das Discord-CDN auch für statische Emojis korrekt aus
            # (Standbild), animierte werden dadurch animiert dargestellt.
            return {"raw": emoji, "label": name,
                    "image": f"https://cdn.discordapp.com/emojis/{eid}.gif"}
        return {"raw": emoji, "label": emoji, "image": None}

    def _assignable_roles(self, guild) -> list[dict]:
        """Vergebbare Rollen (ohne @everyone/Bot-Rollen), höchste zuerst."""
        if guild is None:
            return []
        top = guild.me.top_role if guild.me else None
        out = []
        for r in sorted(guild.roles, key=lambda r: r.position, reverse=True):
            if r.is_default() or r.managed:
                continue
            out.append({
                "id": str(r.id),
                "name": r.name,
                "color": f"#{r.color.value:06X}" if r.color.value else None,
                "assignable": top is not None and r < top,
            })
        return out

    def _requirement_roles(self, guild, *, managed: bool = False) -> list[dict]:
        """Rollen, die als Voraussetzung wählbar sind: normale Rollen + die
        Server-Booster-Rolle (managed), Bot-Integrationsrollen nur mit ``managed``.

        Der Bot vergibt diese Rolle nicht, sondern liest nur die Mitgliedschaft —
        daher ist die Hierarchie egal und auch die Booster-Rolle ist erlaubt.
        """
        if guild is None:
            return []
        booster = guild.premium_subscriber_role
        out = []
        for r in sorted(guild.roles, key=lambda r: r.position, reverse=True):
            if r.is_default() or (r.managed and not managed and r != booster):
                continue
            out.append({
                "id": str(r.id),
                "name": r.name,
                "color": f"#{r.color.value:06X}" if r.color.value else None,
            })
        return out

    async def api_reactionroles(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        guild = self.bot.get_guild(gid)
        bindings = []
        for channel_id, message_id, emoji, role_id, required_role_id in self.db.list_reaction_roles(gid):
            role = guild.get_role(role_id) if guild else None
            channel = guild.get_channel_or_thread(channel_id) if guild else None
            req_role = guild.get_role(required_role_id) if guild and required_role_id else None
            bindings.append({
                "channel_id": str(channel_id),
                "channel_name": channel.name if channel else None,
                "message_id": str(message_id),
                "message_link": f"https://discord.com/channels/{gid}/{channel_id}/{message_id}",
                "emoji": self._emoji_display(emoji),
                "role_id": str(role_id),
                "role_name": role.name if role else None,
                "role_color": f"#{role.color.value:06X}" if role and role.color.value else None,
                "required_role_id": str(required_role_id) if required_role_id else None,
                "required_role_name": req_role.name if req_role else None,
            })
        emojis = (
            [{"key": f"{e.name}:{e.id}", "name": e.name, "image": str(e.url)} for e in guild.emojis]
            if guild else []
        )
        channels = [{"id": str(c.id), "name": c.name} for c in guild.text_channels] if guild else []
        return web.json_response({
            "bindings": bindings,
            "roles": self._assignable_roles(guild),
            "requirement_roles": self._requirement_roles(guild),
            "channels": channels,
            "emojis": emojis,
        })

    async def api_reactionroles_add(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        guild = self.bot.get_guild(gid)
        if guild is None:
            raise self._err(web.HTTPBadRequest, "no_guild")
        channel_id = self._id_field(data, "channel_id")
        message_id = self._id_field(data, "message_id")
        emoji = self._field(data, "emoji")
        role_id = self._id_field(data, "role_id")
        # Optionale Voraussetzungs-Rolle. Leer/0 → keine Voraussetzung.
        req_id = self._id_field(data, "required_role_id")
        if not (channel_id and message_id and role_id and emoji):
            raise self._err(web.HTTPBadRequest, "fields")
        # Hierarchie serverseitig prüfen (wie der Slash-Command), damit keine
        # Bindung entsteht, die der Bot zur Laufzeit gar nicht vergeben kann.
        role = guild.get_role(role_id)
        if role is None:
            raise self._err(web.HTTPBadRequest, "role_unassignable")
        await self._require_role_grant(sess, guild, role)
        # Die Voraussetzungs-Rolle muss existieren. Hierarchie egal, der Bot liest sie nur.
        if req_id and guild.get_role(req_id) is None:
            raise self._err(web.HTTPBadRequest, "required_role_unknown")
        cog = self.bot.get_cog("ReactionRolesCog")
        if cog is None:
            raise self._err(web.HTTPBadRequest, "cog_missing")
        try:
            channel = await message_channel(guild, channel_id)
            member = await self._acting_member(sess, guild)
            if not channel.permissions_for(member).view_channel:
                raise self._err(web.HTTPForbidden, "channel_hidden")
            await cog.bind(guild, channel_id, message_id, emoji, role_id, req_id)
        except ValueError:
            raise self._err(web.HTTPBadRequest, "message_not_found")
        except discord.HTTPException as exc:
            problem = bind_error(exc)
            status = web.HTTPForbidden if problem == "forbidden_reaction" else web.HTTPBadRequest
            raise self._err(status, problem)
        return web.json_response({"ok": True})

    async def api_reactionroles_delete(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        message_id = self._id_field(data, "message_id")
        emoji = self._field(data, "emoji")
        if message_id and emoji:
            self.db.remove_reaction_role(gid, message_id, emoji)
        return web.json_response({"ok": True})

    # --- Willkommensnachrichten -----------------------------------------------

    async def api_welcome(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        guild = self.bot.get_guild(gid)
        cfg = self.db.get_welcome(gid)
        channels = [{"id": str(c.id), "name": c.name} for c in guild.text_channels] if guild else []
        return web.json_response({
            "enabled": cfg["enabled"],
            "channel_id": str(cfg["channel_id"]) if cfg["channel_id"] else None,
            "message": cfg["message"] or DEFAULT_WELCOME,
            "image": self._shown_image(cfg.get("image")),
            "default_message": DEFAULT_WELCOME,
            "channels": channels,
            "placeholders": ["{user}", "{user_name}", "{server}", "{count}"],
        })

    async def api_welcome_save(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        enabled = bool(data.get("enabled"))
        channel_id = self._id_field(data, "channel_id")
        # Aktiviert ohne Channel ergibt keinen Sinn → ablehnen statt still speichern.
        if enabled and channel_id is None:
            raise self._err(web.HTTPBadRequest, "welcome_channel")
        message = self._field(data, "message")
        self._require_len(message, MSG_MAX)
        before = self.db.get_welcome(gid)
        before["message"] = before["message"] or DEFAULT_WELCOME  # so zeigt es auch das Panel
        await self._check_posting(sess, gid, before, {
            **before, "enabled": enabled, "channel_id": channel_id, "message": message or DEFAULT_WELCOME,
        })
        self.db.set_welcome(gid, enabled, channel_id, message or None)
        return web.json_response({"ok": True})

    async def _store_original(
        self, field: web.FileField, folder: str, gid: int, size_code: str = "size",
    ) -> Path:
        """Speichert ein Bild unverändert unter einem neuen Namen, der mit der Server-ID beginnt."""
        stem = f"{gid}-{secrets.token_hex(6)}"
        try:
            async with self._check_locks[gid]:
                return await store_original(field.file, STATIC_DIR / folder, stem, self._check_slots)
        except ImageRejected as exc:
            raise self._err(web.HTTPBadRequest, size_code if exc.code == "size" else exc.code)

    async def _replace_server_image(self, gid: int, folder: str, field: web.FileField, check, publish) -> str:
        """Tauscht das eine Bild eines Servers aus und liefert die neue URL.

        ``check()`` prüft die Rechte, nachdem das Bild gespeichert ist. Bis dahin kann eine halbe
        Minute vergangen sein. ``publish(url, datei)`` stellt auf das neue Bild um. Erst danach
        verschwindet das alte, so bleibt es bei jedem Fehler erhalten.
        """
        async with self._image_locks[gid, folder]:
            path = await self._store_original(field, folder, gid)
            url = f"{self.base_url}/static/{folder}/{path.name}"
            try:
                await check()
                await publish(url, path)
            except BaseException:
                path.unlink(missing_ok=True)
                raise
            self._drop_server_images(gid, folder, url)
        return url

    @staticmethod
    def _drop_server_images(gid: int, folder: str, keep_url: str | None) -> None:
        """Löscht die Bilder eines Servers in diesem Ordner bis auf das aktuelle."""
        keep = Path(urllib.parse.urlsplit(keep_url or "").path).name
        for old in (STATIC_DIR / folder).glob(f"{gid}[.-]*"):
            if old.name != keep:
                with contextlib.suppress(OSError):
                    old.unlink()

    async def _check_message_image(self, request: web.Request, get_config, image: object) -> None:
        """Ein neues Bild ist Teil der Nachricht, also muss der Admin dort schreiben dürfen.

        Prüft auch den Zugriff auf den Server neu, denn vor dem Speichern wird oft gewartet.
        """
        await self._check_access(request)
        sess, gid = self._require_guild_api(request)
        config = get_config(gid)
        await self._check_posting(sess, gid, config, {**config, "image": image})

    @accepts_file(MAX_UPLOAD)
    async def api_welcome_upload(self, request: web.Request) -> web.Response:
        """Welcome-Banner als Datei hochladen → unter static/welcome/<gid>-<zufall>.<ext>."""
        sess, gid = self._require_guild_api(request)
        data = self._form(request)
        self._check_csrf(sess, request, data)
        field = self._image_field(data)

        async def check() -> None:
            await self._check_message_image(request, self.db.get_welcome, field)

        async def publish(url: str, _path: Path) -> None:
            self.db.set_welcome_image(gid, url)

        await check()
        url = await self._replace_server_image(gid, "welcome", field, check, publish)
        return web.json_response({"ok": True, "url": url})

    async def api_welcome_image(self, request: web.Request) -> web.Response:
        """Welcome-Bild per URL setzen oder (bei leerer URL) entfernen."""
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        url = self._image_url(request, data)
        async with self._image_locks[gid, "welcome"]:
            if url is None:
                await self._check_access(request)
            else:
                await self._check_message_image(request, self.db.get_welcome, url)
            self.db.set_welcome_image(gid, url)
            self._drop_server_images(gid, "welcome", url)
        return web.json_response({"ok": True, "url": url})

    # --- Boost-Nachrichten ----------------------------------------------------

    async def api_boost(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        guild = self.bot.get_guild(gid)
        cfg = self.db.get_boost(gid)
        channels = [{"id": str(c.id), "name": c.name} for c in guild.text_channels] if guild else []
        return web.json_response({
            "enabled": cfg["enabled"],
            "channel_id": str(cfg["channel_id"]) if cfg["channel_id"] else None,
            "message": cfg["message"] or DEFAULT_BOOST,
            "mention": cfg["mention"],
            "image": self._shown_image(cfg.get("image")),
            "default_message": DEFAULT_BOOST,
            "channels": channels,
            "placeholders": ["{user}", "{username}", "{displayName}", "{server}", "{boostCount}"],
        })

    async def api_boost_save(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        enabled = bool(data.get("enabled"))
        channel_id = self._id_field(data, "channel_id")
        # Aktiviert ohne Channel ergibt keinen Sinn → ablehnen statt still speichern.
        if enabled and channel_id is None:
            raise self._err(web.HTTPBadRequest, "boost_channel")
        message = str(data.get("message") or "").strip()
        self._require_len(message, MSG_MAX)
        mention = bool(data.get("mention", True))
        before = self.db.get_boost(gid)
        before["message"] = before["message"] or DEFAULT_BOOST  # so zeigt es auch das Panel
        await self._check_posting(sess, gid, before, {
            **before, "enabled": enabled, "channel_id": channel_id,
            "message": message or DEFAULT_BOOST, "mention": mention,
        })
        self.db.set_boost(gid, enabled, channel_id, message or None, mention)
        return web.json_response({"ok": True})

    @accepts_file(MAX_UPLOAD)
    async def api_boost_upload(self, request: web.Request) -> web.Response:
        """Boost-Banner als Datei hochladen → unter static/boost/<gid>-<zufall>.<ext>."""
        sess, gid = self._require_guild_api(request)
        data = self._form(request)
        self._check_csrf(sess, request, data)
        field = self._image_field(data)

        async def check() -> None:
            await self._check_message_image(request, self.db.get_boost, field)

        async def publish(url: str, _path: Path) -> None:
            self.db.set_boost_image(gid, url)

        await check()
        url = await self._replace_server_image(gid, "boost", field, check, publish)
        return web.json_response({"ok": True, "url": url})

    async def api_boost_image(self, request: web.Request) -> web.Response:
        """Boost-Bild per URL setzen oder (bei leerer URL) entfernen."""
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        url = self._image_url(request, data)
        async with self._image_locks[gid, "boost"]:
            if url is None:
                await self._check_access(request)
            else:
                await self._check_message_image(request, self.db.get_boost, url)
            self.db.set_boost_image(gid, url)
            self._drop_server_images(gid, "boost", url)
        return web.json_response({"ok": True, "url": url})

    # --- Twitch Live ----------------------------------------------------------

    async def api_twitch(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        guild = self.bot.get_guild(gid)
        cfg = self.db.get_twitch_config(gid)
        channels = [{"id": str(c.id), "name": c.name} for c in guild.text_channels] if guild else []
        return web.json_response({
            "enabled": cfg["enabled"],
            "login": cfg["login"] or "",
            "channel_id": str(cfg["channel_id"]) if cfg["channel_id"] else None,
            "message": cfg["message"] or DEFAULT_TWITCH_MESSAGE,
            "mention_role_id": str(cfg["mention_role_id"]) if cfg["mention_role_id"] else None,
            "channels": channels,
            "roles": self._assignable_roles(guild),
            "placeholders": list(TWITCH_PLACEHOLDERS),
            "credentials_configured": bool(os.environ.get("TWITCH_CLIENT_ID") and os.environ.get("TWITCH_CLIENT_SECRET")),
        })

    async def api_twitch_save(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        enabled = bool(data.get("enabled"))
        login = normalize_login(self._field(data, "login"))
        channel_id = self._id_field(data, "channel_id")
        message = self._field(data, "message")
        self._require_len(message, MSG_MAX)
        mention_role_id = self._id_field(data, "mention_role_id")
        guild = self.bot.get_guild(gid)
        # Gelöschte Channels und Rollen gelten als nicht gewählt. Würden sie abgelehnt,
        # ließe sich Twitch Live danach nicht einmal mehr ausschalten.
        if guild is not None:
            if channel_id is not None and guild.get_channel(channel_id) not in guild.text_channels:
                channel_id = None
            if mention_role_id is not None and guild.get_role(mention_role_id) is None:
                mention_role_id = None
        if enabled and (not login or channel_id is None):
            raise self._err(web.HTTPBadRequest, "twitch_config")
        before = self.db.get_twitch_config(gid)
        before.update(login=before["login"] or "", message=before["message"] or DEFAULT_TWITCH_MESSAGE)
        permissions = await self._check_posting(sess, gid, before, {
            **before, "enabled": enabled, "login": login or "", "channel_id": channel_id,
            "message": message or DEFAULT_TWITCH_MESSAGE, "mention_role_id": mention_role_id,
        })
        if permissions is not None and mention_role_id is not None:
            self._require_mentionable(guild.get_role(mention_role_id), permissions)
        self.db.set_twitch_config(gid, enabled, login, channel_id, message or None, mention_role_id)
        return web.json_response({"ok": True})

    # --- Auto-Rollen ----------------------------------------------------------

    async def api_autoroles(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        guild = self.bot.get_guild(gid)
        cfg = self.db.get_autoroles(gid)
        can_manage = bool(
            guild and guild.me and guild.me.guild_permissions.manage_roles
        )
        return web.json_response({
            "enabled": cfg["enabled"],
            "role_ids": [str(r) for r in cfg["role_ids"]],
            "roles": self._assignable_roles(guild),
            "can_manage_roles": can_manage,
        })

    async def api_autoroles_save(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        enabled = bool(data.get("enabled"))
        role_ids = self._id_list(data, "role_ids")
        # Nur Rollen speichern, die wirklich zu dieser Guild gehören (verhindert
        # das Einschleusen fremder IDs); bei nicht gecachter Guild keine Filterung.
        guild = self.bot.get_guild(gid)
        if guild is not None:
            roles = {r.id: r for r in guild.roles}
            role_ids = [rid for rid in role_ids if rid in roles]
            # Bereits vergebene Rollen bleiben erlaubt, neue muss der Admin selbst vergeben
            # dürfen. Beim Einschalten zählen alle als neu.
            current = self.db.get_autoroles(gid)
            trusted = set(current["role_ids"]) if current["enabled"] or not enabled else set()
            for rid in set(role_ids) - trusted:
                await self._require_role_grant(sess, guild, roles[rid])
        self.db.set_autoroles(gid, enabled, role_ids)
        return web.json_response({"ok": True})

    # --- Level-Up-Nachricht ---------------------------------------------------

    async def api_levelup(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        guild = self.bot.get_guild(gid)
        cfg = self.db.get_levelup_config(gid)
        channels = [{"id": str(c.id), "name": c.name} for c in guild.text_channels] if guild else []
        return web.json_response({
            "channel_id": str(cfg["channel_id"]) if cfg["channel_id"] else None,
            "message": cfg["message"] or "",
            "ping": cfg["ping"],
            "channels": channels,
            "placeholders": LEVELUP_PLACEHOLDERS,
        })

    async def api_levelup_save(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        message = self._field(data, "message")
        self._require_len(message, MSG_MAX)
        channel_id = self._id_field(data, "channel_id")
        ping = bool(data.get("ping", True))
        before = self.db.get_levelup_config(gid)
        before.update(enabled=True, message=(before["message"] or "").strip())
        await self._check_posting(
            sess, gid, before, {**before, "channel_id": channel_id, "message": message, "ping": ping},
        )
        self.db.set_levelup_config(gid, channel_id, message or None, ping)
        return web.json_response({"ok": True})

    # --- Bot-Serverprofil (Nickname + Avatar) ---------------------------------

    async def api_botprofile(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        guild = self.bot.get_guild(gid)
        stored = self.db.get_bot_profile(gid)
        me = guild.me if guild else None
        return web.json_response({
            "nick": (me.nick if me else stored["nick"]) or "",
            "avatar": _local_static_url(stored["avatar"]),
            "bot_name": self.bot.user.name if self.bot.user else "",
            "global_avatar": str(self.bot.user.display_avatar.url) if self.bot.user else None,
            "can_change_nick": bool(me and me.guild_permissions.change_nickname),
        })

    async def api_botprofile_nick(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        guild = self.bot.get_guild(gid)
        if guild is None or guild.me is None:
            raise self._err(web.HTTPBadRequest, "no_guild")
        nick = self._field(data, "nick") or None
        if nick is not None:
            self._require_len(nick, NICK_MAX)
        try:
            await guild.me.edit(nick=nick, reason="Bot-Serverprofil über Webpanel geändert")
        except discord.Forbidden:
            raise self._err(web.HTTPForbidden, "forbidden_nick")
        except discord.HTTPException:
            raise self._err(web.HTTPBadRequest, "nick_failed")
        self.db.set_bot_nick(gid, nick)
        return web.json_response({"ok": True, "nick": nick or ""})

    async def _apply_guild_avatar(self, gid: int, data_uri: str | None) -> None:
        """Setzt (oder entfernt) den server-spezifischen Bot-Avatar via Roh-API.
        discord.py 2.x bietet dafür keinen High-Level-Call → direkter PATCH."""
        route = discord.http.Route("PATCH", "/guilds/{guild_id}/members/@me", guild_id=gid)
        await self.bot.http.request(route, json={"avatar": data_uri})

    @accepts_file(AVATAR_MAX, "avatar_size")
    async def api_botprofile_avatar(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = self._form(request)
        self._check_csrf(sess, request, data)
        field = self._image_field(data)

        async def publish(url: str, path: Path) -> None:
            encoded = await asyncio.to_thread(lambda: base64.b64encode(path.read_bytes()).decode())
            try:
                await self._apply_guild_avatar(gid, f"data:{_IMAGE_MIME[path.suffix]};base64,{encoded}")
            except _DISCORD_ERRORS as exc:
                logger.warning("Server-Avatar setzen fehlgeschlagen (Guild %s): %s", gid, exc)
                raise self._err(web.HTTPBadRequest, "avatar_unsupported")
            self.db.set_bot_avatar(gid, url)

        # Die lokale Kopie dient nur der Anzeige im Panel.
        url = await self._replace_server_image(
            gid, "botavatar", field, lambda: self._check_access(request), publish
        )
        return web.json_response({"ok": True, "url": url})

    async def api_botprofile_avatar_remove(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        async with self._image_locks[gid, "botavatar"]:
            await self._check_access(request)
            try:
                await self._apply_guild_avatar(gid, None)
            except _DISCORD_ERRORS as exc:
                logger.warning("Server-Avatar entfernen fehlgeschlagen (Guild %s): %s", gid, exc)
                raise self._err(web.HTTPBadRequest, "avatar_unsupported")
            self.db.set_bot_avatar(gid, None)
            self._drop_server_images(gid, "botavatar", None)
        return web.json_response({"ok": True})

    # --- Nachricht senden -----------------------------------------------------

    # --- Hilfen für Nachrichten (Bild statisch hosten, Embed bauen) -----------

    @staticmethod
    def _announce_color_int(hexv: str) -> int:
        h = (hexv or "").strip().lstrip("#")
        if len(h) == 6:
            try:
                return int(h, 16)
            except ValueError:
                pass
        return 0x7C3AED

    @staticmethod
    def _norm_hex(hexv: str) -> str | None:
        h = (hexv or "").strip().lstrip("#")
        if len(h) == 6:
            try:
                int(h, 16)
                return f"#{h.upper()}"
            except ValueError:
                pass
        return None

    async def _save_announce_image(
        self, guild: discord.Guild, field: web.FileField, as_embed: bool,
    ) -> str:
        """Speichert das Bild einer Nachricht, solange der Server dafür noch Platz hat."""
        size = field.file.seek(0, os.SEEK_END)
        field.file.seek(0)
        # Als Anhang gilt Discords Grenze. Ins Embed kommt nur die Adresse, die Discord selbst lädt.
        if not as_embed and size > guild.filesize_limit:
            raise self._err(web.HTTPBadRequest, "image_size")
        async with self._image_locks[guild.id, "announce"]:
            in_use = {
                path.name for row in self.db.list_announcements(guild.id)
                if (path := self._announce_image_path(row["image_url"])) is not None
            }
            if not await asyncio.to_thread(
                make_room, STATIC_DIR / "announce", f"{guild.id}-", size, ANNOUNCE_STORAGE_MAX, in_use
            ):
                raise self._err(web.HTTPBadRequest, "storage_full")
            path = await self._store_original(field, "announce", guild.id, "image_size")
        return f"{self.base_url}/static/announce/{path.name}"

    def _announce_image_path(self, url: str | None) -> Path | None:
        if not url or "/static/announce/" not in url:
            return None
        name = url.split("/static/announce/", 1)[1].split("?", 1)[0]
        return STATIC_DIR / "announce" / name

    def _delete_announce_image(self, url: str | None) -> None:
        path = self._announce_image_path(url)
        if path is not None:
            path.unlink(missing_ok=True)

    def _announce_image_file(self, url: str | None):
        p = self._announce_image_path(url)
        if p is None or not p.exists():
            return None
        return discord.File(str(p), filename=p.name)

    def _announce_upload(self, data) -> web.FileField | None:
        """Hochgeladenes Bild (Feld 'image') oder None. Gespeichert wird es erst nach allen Prüfungen."""
        return self._image_field(data) if isinstance(data.get("image"), web.FileField) else None

    def _announce_fields(self, data, guild: discord.Guild, has_image: bool, may_ping):
        """Liest und prüft Text und Pings einer Nachricht.

        Liefert (title, content, as_embed, body, role_ids, mentions). ``body`` ist der Text
        außerhalb des Embeds, also genau das, was für Discords Nachrichtenlimit zählt.
        """
        # Formulare schicken Zeilenumbrüche als CRLF; ohne Umwandlung zählten sie doppelt.
        content = self._field(data, "content").replace("\r\n", "\n")
        content = content.replace("\\r\\n", "\n").replace("\\n", "\n").strip()
        title = self._field(data, "title")
        # Embed nur, wenn es auch Inhalt hätte — sonst normale (Ping-)Nachricht.
        as_embed = self._flag(data, "as_embed") and bool(title or content or has_image)
        # In Embeds pingt Discord nie, dort zählen nur die ausgewählten Rollen.
        role_ids, ping_prefix, mentions = self._parse_ping(data, guild, "" if as_embed else content, may_ping)
        body = "\n".join(part for part in (ping_prefix, "" if as_embed else content) if part)
        if not (body or as_embed or has_image):
            raise self._err(web.HTTPBadRequest, "empty")
        # Discord-Längenlimits erzwingen (sonst wirft Discord → generischer Fehler).
        self._require_len(title, EMBED_TITLE_MAX)
        self._require_len(content, EMBED_DESC_MAX)
        self._require_len(body, MSG_MAX)
        return title, content, as_embed, body, role_ids, mentions

    def _announce_error(self, exc: Exception) -> web.HTTPException:
        if isinstance(exc, discord.Forbidden):
            return self._err(web.HTTPForbidden, "forbidden_channel")
        return self._err(web.HTTPBadRequest, "send_failed")

    def _flag(self, data, key: str) -> bool:
        """Ja/Nein-Feld aus einem Formular."""
        return self._field(data, key).lower() in ("1", "true", "on", "yes")

    def _parse_ping(self, data, guild: discord.Guild, content: str, may_ping):
        """Rollen, die gepingt werden: ausgewählte und im Text als <@&ID> genannte.

        Nur Rollen dieses Servers zählen, @everyone nie. ``may_ping(role)`` sagt, ob der
        Absender die Rolle selbst erwähnen dürfte.
        """
        def existing(ids) -> list[int]:
            roles = (guild.get_role(rid) for rid in dict.fromkeys(map(self._parse_id, ids)) if rid)
            return [role.id for role in roles if role is not None and not role.is_default()]

        role_ids = existing(part.strip() for part in self._field(data, "ping_roles").split(","))
        ping_prefix = " ".join(f"<@&{rid}>" for rid in role_ids)
        if not all(may_ping(guild.get_role(rid)) for rid in role_ids):
            raise self._err(web.HTTPForbidden, "ping_forbidden")
        in_text = [rid for rid in existing(re.findall(r"<@&(\d+)>", content)) if may_ping(guild.get_role(rid))]
        allowed = dict.fromkeys(role_ids + in_text)
        mentions = discord.AllowedMentions(
            everyone=False, users=True, roles=[discord.Object(id=rid) for rid in allowed] or False,
        )
        return role_ids, ping_prefix, mentions

    def _build_announce_embed(self, title, content, color_hex, image_url):
        embed = discord.Embed(
            title=title or None, description=content or None,
            color=self._announce_color_int(color_hex or ""),
        )
        if image_url:
            embed.set_image(url=image_url)
        return embed

    async def api_announce(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        guild = self.bot.get_guild(gid)
        channels = [{"id": str(c.id), "name": c.name} for c in guild.text_channels] if guild else []
        roles = [
            {"id": r["id"], "name": r["name"], "color": r["color"]}
            for r in self._assignable_roles(guild)
        ]
        emojis = []
        if guild:
            for e in guild.emojis:
                emojis.append({
                    "name": e.name,
                    "code": f"<a:{e.name}:{e.id}>" if e.animated else f"<:{e.name}:{e.id}>",
                    "url": str(e.url),
                })
        messages = []
        for r in self.db.list_announcements(gid):
            ch = guild.get_channel(r["channel_id"]) if guild else None
            messages.append({
                "id": r["id"],
                "channel_id": str(r["channel_id"]),
                "channel_name": ch.name if ch else None,
                "as_embed": bool(r["as_embed"]),
                "title": r["title"] or "",
                "content": r["content"] or "",
                "color": r["color"] or "#7C3AED",
                "image": _local_static_url(r["image_url"]),
                "ping_roles": [x for x in (r["ping_roles"] or "").split(",") if x],
                "created_at": r["created_at"],
                "link": f"https://discord.com/channels/{gid}/{r['channel_id']}/{r['message_id']}",
            })
        return web.json_response({
            "channels": channels, "roles": roles, "emojis": emojis, "messages": messages,
        })

    @accepts_file(ANNOUNCE_IMAGE_MAX, "image_size")
    async def api_announce_send(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        # Multipart, damit optional ein Bild mitgeschickt werden kann.
        data = self._form(request)
        self._check_csrf(sess, request, data)
        guild = self.bot.get_guild(gid)
        if guild is None:
            raise self._err(web.HTTPBadRequest, "no_guild")
        channel = guild.get_channel(self._id_field(data, "channel_id") or 0)
        if not isinstance(channel, discord.abc.Messageable):
            raise self._err(web.HTTPBadRequest, "bad_channel")
        upload = self._announce_upload(data)

        async def checked_fields():
            permissions = await self._writer_permissions(sess, guild, channel)
            return self._announce_fields(
                data, guild, upload is not None, lambda role: role.mentionable or permissions.mention_everyone
            )

        title, content, as_embed, body, role_ids, mentions = await checked_fields()
        color_hex = self._norm_hex(self._field(data, "color"))
        image_url = await self._save_announce_image(guild, upload, as_embed) if upload else None
        try:
            if upload:  # Bis das Bild geprüft ist, können die Rechte längst weg sein.
                await self._check_access(request)
                title, content, as_embed, body, role_ids, mentions = await checked_fields()
            if as_embed:
                embed = self._build_announce_embed(title, content, color_hex, image_url)
                msg = await channel.send(content=body or None, embed=embed, allowed_mentions=mentions)
            else:
                file = self._announce_image_file(image_url)
                if file is not None:
                    msg = await channel.send(content=body or None, file=file, allowed_mentions=mentions)
                else:
                    msg = await channel.send(content=body, allowed_mentions=mentions)
        except Exception as exc:
            self._delete_announce_image(image_url)
            if isinstance(exc, _DISCORD_ERRORS):
                raise self._announce_error(exc)
            raise
        ann_id = self.db.add_announcement(
            gid, channel.id, msg.id, as_embed, title or None, content or None, color_hex,
            image_url, ",".join(str(r) for r in role_ids), int(time.time()),
        )
        return web.json_response({"ok": True, "id": ann_id})

    @accepts_file(ANNOUNCE_IMAGE_MAX, "image_size")
    async def api_announce_edit(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = self._form(request)
        self._check_csrf(sess, request, data)
        ann_id = self._id_field(data, "id")
        async with self._announcement_lock(gid, ann_id):
            await self._check_access(request)  # das Warten auf eine andere Änderung kann dauern
            return await self._edit_announcement(request, sess, gid, ann_id, data)

    def _announcement_lock(self, gid: int, ann_id: int | None) -> asyncio.Lock:
        """Änderungen an einer Nachricht laufen nacheinander, sonst löscht eine das Bild der anderen."""
        return self._announce_locks.setdefault((gid, ann_id), asyncio.Lock())

    async def _edit_announcement(
        self, request: web.Request, sess: dict, gid: int, ann_id: int | None, data: dict,
    ) -> web.Response:
        guild = self.bot.get_guild(gid)
        if guild is None:
            raise self._err(web.HTTPBadRequest, "no_guild")
        row = self.db.get_announcement(gid, ann_id) if ann_id else None
        if row is None:
            raise self._err(web.HTTPBadRequest, "not_found")
        channel = guild.get_channel(row["channel_id"])
        if not isinstance(channel, discord.abc.Messageable):
            raise self._err(web.HTTPBadRequest, "bad_channel")
        await self._writer_permissions(sess, guild, channel)
        try:
            message = await channel.fetch_message(row["message_id"])
        except discord.NotFound:
            self.db.delete_announcement(gid, ann_id)
            self._delete_announce_image(row["image_url"])
            raise self._err(web.HTTPBadRequest, "msg_gone")
        except _DISCORD_ERRORS:
            raise self._err(web.HTTPBadRequest, "send_failed")

        # Bild: neu hochgeladen / entfernen / behalten. Das alte bleibt liegen, bis Discord
        # die Änderung angenommen hat, denn das veröffentlichte Embed verweist noch darauf.
        upload = self._announce_upload(data)
        old_url = row["image_url"]
        kept_url = None if upload or self._flag(data, "remove_image") else old_url
        kept_roles = str(row["ping_roles"] or "").split(",")  # Bearbeiten pingt nicht erneut

        async def checked_fields():
            permissions = await self._writer_permissions(sess, guild, channel)
            return self._announce_fields(
                data, guild, bool(upload or kept_url),
                lambda role: role.mentionable or permissions.mention_everyone or str(role.id) in kept_roles,
            )

        title, content, as_embed, body, role_ids, mentions = await checked_fields()
        color_hex = self._norm_hex(self._field(data, "color"))
        new_url = await self._save_announce_image(guild, upload, as_embed) if upload else None
        image_url = new_url or kept_url
        try:
            if upload:  # wie beim Senden
                await self._check_access(request)
                title, content, as_embed, body, role_ids, mentions = await checked_fields()
            if as_embed:
                embed = self._build_announce_embed(title, content, color_hex, image_url)
                await message.edit(content=body or None, embed=embed,
                                   attachments=[], allowed_mentions=mentions)
            else:
                file = self._announce_image_file(image_url)
                await message.edit(
                    content=body or None, embed=None,
                    attachments=[file] if file is not None else [],
                    allowed_mentions=mentions,
                )
        except Exception as exc:
            self._delete_announce_image(new_url)
            if isinstance(exc, _DISCORD_ERRORS):
                raise self._announce_error(exc)
            raise
        self.db.update_announcement(
            gid, ann_id, as_embed, title or None, content or None, color_hex, image_url,
            ",".join(str(r) for r in role_ids),
        )
        if old_url != image_url:
            self._delete_announce_image(old_url)
        return web.json_response({"ok": True, "id": ann_id})

    async def api_announce_delete(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        ann_id = self._id_field(data, "id")
        async with self._announcement_lock(gid, ann_id):
            await self._check_access(request)
            return await self._delete_announcement(sess, gid, ann_id, bool(data.get("delete_message")))

    async def _delete_announcement(
        self, sess: dict, gid: int, ann_id: int | None, delete_message: bool,
    ) -> web.Response:
        row = self.db.get_announcement(gid, ann_id) if ann_id else None
        if row is None:
            return web.json_response({"ok": True})
        guild = self.bot.get_guild(gid)
        channel = guild.get_channel(row["channel_id"]) if guild else None
        if isinstance(channel, discord.abc.Messageable):
            # Auch ohne die Nachricht verschwände ihr Bild, es liegt auf diesem Server.
            await self._writer_permissions(sess, guild, channel)
            if delete_message:
                await self._delete_bot_message(channel, row["message_id"])
        self.db.delete_announcement(gid, ann_id)
        self._delete_announce_image(row["image_url"])
        return web.json_response({"ok": True})

    async def _delete_bot_message(self, channel: discord.abc.Messageable, message_id: int) -> None:
        """Löscht eine Nachricht des Bots. Wirft, wenn sie danach noch in Discord steht."""
        try:
            await (await channel.fetch_message(message_id)).delete()
        except discord.NotFound:
            pass
        except discord.Forbidden:
            raise self._err(web.HTTPForbidden, "delete_forbidden")
        except _DISCORD_ERRORS:
            raise self._err(web.HTTPBadGateway, "delete_failed")

    # --- AutoMod / Honeypot ---------------------------------------------------

    async def api_automod(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        guild = self.bot.get_guild(gid)
        cfg = self.db.get_automod_config(gid)
        channels = [{"id": str(c.id), "name": c.name} for c in guild.text_channels] if guild else []
        return web.json_response({
            "enabled": cfg["enabled"],
            "delete_mass_mentions": cfg["delete_mass_mentions"],
            "exempt_role_ids": [str(rid) for rid in cfg["exempt_role_ids"]],
            "honeypot_channel_ids": [str(cid) for cid in cfg["honeypot_channel_ids"]],
            "honeypot_ban": cfg["honeypot_ban"],
            "honeypot_delete_seconds": cfg["honeypot_delete_seconds"],
            "channels": channels,
            # Per Command lassen sich auch Integrationsrollen ausnehmen. Fehlten sie hier,
            # würde das Speichern der Seite sie still entfernen.
            "roles": self._requirement_roles(guild, managed=True),
            "can_ban_members": bool(guild and guild.me and guild.me.guild_permissions.ban_members),
            "can_manage_messages": bool(guild and guild.me and guild.me.guild_permissions.manage_messages),
        })

    async def api_automod_save(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        guild = self.bot.get_guild(gid)
        channel_ids = self._id_list(data, "honeypot_channel_ids")
        if guild is not None:
            valid_channels = {c.id for c in guild.text_channels}
            channel_ids = [cid for cid in channel_ids if cid in valid_channels]
        exempt_role_ids = self._id_list(data, "exempt_role_ids")
        if guild is not None:
            valid_roles = {r.id for r in guild.roles}
            exempt_role_ids = [rid for rid in exempt_role_ids if rid in valid_roles]
        try:
            delete_seconds = int(data.get("honeypot_delete_seconds", 604800) or 0)
        except (TypeError, ValueError, OverflowError):
            raise self._err(web.HTTPBadRequest, "bad_request")
        delete_seconds = min(604800, max(0, delete_seconds))
        after = {"enabled": bool(data.get("enabled")), "honeypot_ban": bool(data.get("honeypot_ban", True)),
                 "honeypot_channel_ids": channel_ids}
        if guild is not None and arms_banning_honeypot(self.db.get_automod_config(gid), after):
            await self._require_permission(sess, guild, "ban_members")
        self.db.set_automod_config(
            gid,
            enabled=bool(data.get("enabled")),
            delete_mass_mentions=bool(data.get("delete_mass_mentions", True)),
            exempt_role_ids=exempt_role_ids,
            honeypot_channel_ids=channel_ids,
            honeypot_ban=bool(data.get("honeypot_ban", True)),
            honeypot_delete_seconds=delete_seconds,
        )
        return web.json_response({"ok": True})

    # --- Join-to-Create Voice -------------------------------------------------

    async def api_voice(self, request: web.Request) -> web.Response:
        _sess, gid = self._require_guild_api(request)
        guild = self.bot.get_guild(gid)
        cfg = self.db.get_voice_config(gid)
        lobby = guild.get_channel(cfg["lobby_id"]) if guild and cfg["lobby_id"] else None
        category = (
            guild.get_channel(cfg["category_id"])
            if guild and cfg["category_id"]
            else None
        )
        me = guild.me if guild else None
        permissions = me.guild_permissions if me else None
        active = []
        temporary_ids: set[int] = set()
        if guild:
            for row in self.db.list_temp_voice_channels(gid):
                temporary_ids.add(int(row["channel_id"]))
                channel = guild.get_channel(int(row["channel_id"]))
                if isinstance(channel, discord.VoiceChannel):
                    owner = guild.get_member(int(row["owner_id"]))
                    active.append({
                        "id": str(channel.id),
                        "name": channel.name,
                        "owner": owner.display_name if owner else str(row["owner_id"]),
                        "members": len([member for member in channel.members if not member.bot]),
                    })
        return web.json_response({
            "enabled": cfg["enabled"],
            "lobby_id": str(cfg["lobby_id"]) if cfg["lobby_id"] else None,
            "lobby_name": lobby.name if isinstance(lobby, discord.VoiceChannel) else None,
            "category_id": str(cfg["category_id"]) if cfg["category_id"] else None,
            "category_name": category.name if isinstance(category, discord.CategoryChannel) else None,
            "categories": [
                {"id": str(item.id), "name": item.name}
                for item in (guild.categories if guild else [])
            ],
            "voice_channels": [
                {
                    "id": str(item.id),
                    "name": item.name,
                    "category_id": str(item.category.id) if item.category else None,
                }
                for item in (guild.voice_channels if guild else [])
                if item.id not in temporary_ids
            ],
            "active_channels": active,
            "can_manage_channels": bool(permissions and permissions.manage_channels),
            "can_move_members": bool(permissions and permissions.move_members),
        })

    async def api_voice_save(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        guild = self.bot.get_guild(gid)
        if guild is None:
            raise self._err(web.HTTPNotFound, "guild_not_found")
        await self._require_permission(sess, guild, "manage_channels")
        member = await self._acting_member(sess, guild)
        enabled = bool(data.get("enabled"))
        current = self.db.get_voice_config(gid)
        if enabled:
            category_id = self._id_field(data, "category_id")
            if category_id is not None and not isinstance(
                guild.get_channel(category_id), discord.CategoryChannel
            ):
                raise self._err(web.HTTPBadRequest, "invalid_voice_category")
            lobby_id = self._id_field(data, "lobby_id")
            if lobby_id is not None and not isinstance(
                guild.get_channel(lobby_id), discord.VoiceChannel
            ):
                raise self._err(web.HTTPBadRequest, "invalid_voice_lobby")
            raw_lobby_name = data.get("lobby_name")
            lobby_name = str(raw_lobby_name).strip()[:100] if raw_lobby_name else None
            if lobby_id is None and lobby_name is None:
                lobby_name = "➕ Eigenen Channel erstellen"
            voice_cog = self.bot.get_cog("VoiceMasterCog")
            if voice_cog is None or not hasattr(voice_cog, "ensure_voice_setup"):
                raise self._err(web.HTTPServiceUnavailable, "voice_cog_unavailable")
            create = {"create_lobby": True} if data.get("create_lobby") else {}
            try:
                _category, lobby = await voice_cog.ensure_voice_setup(  # type: ignore[attr-defined]
                    guild,
                    actor=member,
                    actor_label=f"WebPanel: {sess.get('username', sess['user_id'])}",
                    category_id=category_id,
                    lobby_id=lobby_id,
                    lobby_name=lobby_name,
                    **create,
                )
            except ChannelForbidden:
                raise self._err(web.HTTPForbidden, "voice_forbidden")
            except discord.Forbidden:
                raise self._err(web.HTTPForbidden, "bot_missing_voice_permissions")
            except discord.HTTPException:
                raise self._err(web.HTTPBadGateway, "discord_voice_setup_failed")
            return web.json_response({"ok": True, "lobby_id": str(lobby.id)})

        lobby = guild.get_channel(current["lobby_id"]) if current["lobby_id"] else None
        delete_lobby = bool(data.get("delete_lobby"))
        # Zuerst abschalten: Das muss auch klappen, wenn sich die Lobby nicht löschen lässt.
        self.db.set_voice_config(gid, **{**current, "enabled": False})
        if delete_lobby and isinstance(lobby, discord.VoiceChannel):
            # Abgeschaltet ist schon: Ein Fehlerstatus sähe aus, als wäre nichts passiert.
            if not may_manage(member, lobby):
                return web.json_response({"ok": True, "lobby_error": "voice_forbidden"})
            try:
                await lobby.delete(reason=f"Voice-System im WebPanel deaktiviert durch {sess['user_id']}")
            except discord.NotFound:
                pass
            except discord.Forbidden:
                return web.json_response({"ok": True, "lobby_error": "bot_missing_voice_permissions"})
            except (discord.HTTPException, aiohttp.ClientError, OSError) as exc:
                logger.warning("Voice-Lobby %s konnte nicht gelöscht werden: %s", lobby.id, exc)
                return web.json_response({"ok": True, "lobby_error": "discord_voice_disable_failed"})
            self.db.set_voice_config(gid, **{**current, "enabled": False, "lobby_id": None})
        return web.json_response({"ok": True})

    # --- Audit-Log ------------------------------------------------------------

    async def api_audit(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        guild = self.bot.get_guild(gid)
        category = request.query.get("category") or None
        if category and category not in AUDIT_CATEGORIES:
            category = None
        try:
            limit = max(1, min(200, int(request.query.get("limit", "100"))))
        except ValueError:
            limit = 100

        entries = []
        for e in self.db.list_audit_log(gid, category, limit):
            ch = guild.get_channel(e["channel_id"]) if guild and e["channel_id"] else None
            entries.append({
                "id": e["id"],
                "ts": e["ts"],
                "category": e["category"],
                "event_type": e["event_type"],
                "summary": e["summary"],
                "detail": e["detail"],
                "actor": self._uname(e["actor_id"]) if e["actor_id"] else None,
                "target": self._uname(e["target_id"]) if e["target_id"] else None,
                "channel_name": ch.name if ch else None,
            })

        settings = [
            {"key": key, "label": label, "enabled": self.db.is_audit_enabled(gid, key)}
            for key, (label, _color) in AUDIT_CATEGORIES.items()
        ]
        chan_id = self.db.get_audit_channel(gid)
        channels = [{"id": str(c.id), "name": c.name} for c in guild.text_channels] if guild else []
        return web.json_response({
            "entries": entries,
            "settings": settings,
            "channel_id": str(chan_id) if chan_id else None,
            "channels": channels,
        })

    async def api_audit_settings(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        category = self._field(data, "category")
        if category not in AUDIT_CATEGORIES:
            raise self._err(web.HTTPBadRequest, "bad_category")
        self.db.set_audit_setting(gid, category, bool(data.get("enabled")))
        return web.json_response({"ok": True})

    async def api_audit_channel(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        channel_id = self._id_field(data, "channel_id")
        guild = self.bot.get_guild(gid)
        channel = guild.get_channel_or_thread(channel_id) if guild and channel_id else None
        if channel_id and channel is None:
            raise self._err(web.HTTPBadRequest, "channel_unknown")
        if channel is not None and channel_id != self.db.get_audit_channel(gid):
            await self._writer_permissions(sess, guild, channel)
        self.db.set_audit_channel(gid, channel_id)
        return web.json_response({"ok": True})

    async def api_audit_clear(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        self.db.clear_audit_log(gid)
        return web.json_response({"ok": True})

    # --- Ticket-System --------------------------------------------------------

    async def api_tickets(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        guild = self.bot.get_guild(gid)
        cfg = self.db.get_ticket_config(gid)
        cats = self.db.list_ticket_categories(gid)
        channels = [{"id": str(c.id), "name": c.name} for c in guild.text_channels] if guild else []
        panel = guild.get_channel(cfg["panel_channel_id"]) if guild and cfg["panel_channel_id"] else None
        return web.json_response({
            "enabled": cfg["enabled"],
            "panel_channel_id": str(cfg["panel_channel_id"]) if cfg["panel_channel_id"] else None,
            "panel_channel_name": panel.name if panel else None,
            "support_role_id": str(cfg["support_role_id"]) if cfg["support_role_id"] else None,
            "log_channel_id": str(cfg["log_channel_id"]) if cfg["log_channel_id"] else None,
            "title": cfg["title"],
            "text": cfg["text"],
            "default_title": self.db.DEFAULT_TICKET_TITLE,
            "default_text": self.db.DEFAULT_TICKET_TEXT,
            "categories": [
                {"id": c["id"], "label": c["label"], "emoji": c["emoji"], "description": c["description"]}
                for c in cats
            ],
            "open_count": len(self.db.list_open_tickets(gid)),
            "tickets": [
                {
                    "number": t["number"],
                    "category": t["category_label"],
                    "opener": self._uname(t["opener_id"]),
                    "claimed_by": self._uname(t["claimed_by"]) if t["claimed_by"] else None,
                    "status": t["status"],
                    "created_at": t["created_at"],
                    "thread_link": f"https://discord.com/channels/{gid}/{t['thread_id']}",
                }
                for t in self.db.list_tickets(gid, 200)
            ],
            "transcripts": [
                {
                    "token": r["token"],
                    "number": r["number"],
                    "category": r["category_label"],
                    "opener": r["opener_name"],
                    "closed_by": r["closed_by_name"],
                    "closed_at": r["closed_at"],
                    "messages": r["message_count"],
                    "url": f"{self.base_url}/t/{r['token']}" if self.base_url else f"/t/{r['token']}",
                }
                for r in self.db.list_ticket_transcripts(gid, 100)
            ],
            "roles": self._assignable_roles(guild),
            "channels": channels,
        })

    async def api_tickets_config(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        role = self._id_field(data, "support_role_id")
        log = self._id_field(data, "log_channel_id")
        title = self._field(data, "title")
        text = self._field(data, "text")
        # Panel ist ein Embed → Titel/Beschreibung an Discord-Limits halten.
        self._require_len(title, EMBED_TITLE_MAX)
        self._require_len(text, EMBED_DESC_MAX)
        guild = self.bot.get_guild(gid)
        before = self.db.get_ticket_config(gid)
        await self._check_posting(
            sess, gid, {"enabled": True, "channel_id": before["log_channel_id"]},
            {"enabled": True, "channel_id": log},
        )
        support = guild.get_role(role) if guild and role and role != before["support_role_id"] else None
        if support is not None:  # wird bei jedem neuen Ticket gepingt
            self._require_mentionable(support, (await self._acting_member(sess, guild)).guild_permissions)
        after = {"title": title or self.db.DEFAULT_TICKET_TITLE, "text": text or self.db.DEFAULT_TICKET_TEXT}
        await self._check_panel_edit(sess, gid, before, after)
        self.db.set_ticket_config(
            gid,
            support_role_id=role,
            log_channel_id=log,
            **after,
        )
        cog = self.bot.get_cog("TicketCog")
        if guild and cog:
            await cog.refresh_panel(guild)
        return web.json_response({"ok": True})

    async def _check_panel_edit(self, sess: dict, gid: int, config: dict, change: dict) -> None:
        """Änderungen am Ticket-Panel erscheinen sofort in dem Channel, in dem es steht."""
        config = {**config, "enabled": bool(config["panel_message_id"]), "channel_id": config["panel_channel_id"]}
        await self._check_posting(sess, gid, config, {**config, **change})

    async def api_tickets_panel(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        guild = self.bot.get_guild(gid)
        cog = self.bot.get_cog("TicketCog")
        if guild is None or cog is None:
            raise self._err(web.HTTPBadRequest, "no_guild")
        channel = guild.get_channel(self._id_field(data, "channel_id") or 0)
        if not isinstance(channel, discord.TextChannel):
            raise self._err(web.HTTPBadRequest, "bad_channel")
        await self._writer_permissions(sess, guild, channel)
        try:
            await cog.post_panel(guild, channel)
        except discord.Forbidden:
            raise self._err(web.HTTPForbidden, "forbidden_channel")
        except discord.HTTPException:
            raise self._err(web.HTTPBadRequest, "send_failed")
        return web.json_response({"ok": True})

    async def api_tickets_disable(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        guild = self.bot.get_guild(gid)
        cfg = self.db.get_ticket_config(gid)
        if guild and cfg["panel_channel_id"] and cfg["panel_message_id"]:
            ch = guild.get_channel(cfg["panel_channel_id"])
            if isinstance(ch, discord.TextChannel):
                try:
                    await self._delete_bot_message(ch, cfg["panel_message_id"])
                except web.HTTPForbidden:
                    pass  # Abschalten muss auch gehen, wenn der Bot den Channel nicht mehr sieht.
        self.db.set_ticket_panel(gid, None, None)
        self.db.set_ticket_config(gid, enabled=False)
        return web.json_response({"ok": True})

    async def api_tickets_cat_add(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        label = self._field(data, "label")[:100]
        if not label:
            raise self._err(web.HTTPBadRequest, "fields")
        await self._check_panel_edit(sess, gid, self.db.get_ticket_config(gid), {"category": label})
        if len(self.db.list_ticket_categories(gid)) >= 25:
            raise self._err(web.HTTPBadRequest, "too_many")
        from cogs.tickets import normalize_category_emoji
        try:
            emoji = normalize_category_emoji(self._field(data, "emoji"))
        except ValueError:
            raise self._err(web.HTTPBadRequest, "invalid_emoji")
        desc = self._field(data, "description")[:100] or None
        self.db.add_ticket_category(gid, label, emoji, desc)
        guild = self.bot.get_guild(gid)
        cog = self.bot.get_cog("TicketCog")
        if guild and cog:
            await cog.refresh_panel(guild)
        return web.json_response({"ok": True})

    async def api_tickets_cat_remove(self, request: web.Request) -> web.Response:
        sess, gid = self._require_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        cat_id = self._id_field(data, "id")
        if cat_id is None:
            raise self._err(web.HTTPBadRequest, "fields")
        self.db.remove_ticket_category(gid, cat_id)
        guild = self.bot.get_guild(gid)
        cog = self.bot.get_cog("TicketCog")
        if guild and cog:
            await cog.refresh_panel(guild)
        return web.json_response({"ok": True})

    # --- Öffentliche Transcript-Ansicht (/t/<token>) --------------------------

    async def h_transcript(self, request: web.Request) -> web.Response:
        token = request.match_info.get("token", "")
        # Lange Tickets ergeben Seiten mit vielen Megabyte. Eine nach der anderen und außerhalb
        # des Event-Loops, sonst steht so lange der ganze Bot.
        async with self._transcript_lock:
            row = self.db.get_ticket_transcript(token)
            if not row:
                return web.Response(
                    text=self._transcript_error_html(), status=404, content_type="text/html"
                )
            guild = self.bot.get_guild(row["guild_id"])
            name = guild.name if guild else "Server"
            page = await asyncio.to_thread(lambda: self._render_transcript_html(row, name).encode())
        return web.Response(
            body=page, content_type="text/html", charset="utf-8", zlib_executor_size=64 * 1024,
        )

    @staticmethod
    def _md_inline(text: str) -> str:
        """HTML-sicheres Mini-Markdown: escapen, dann **fett**/*kursiv*/`code`/Links/Zeilen."""
        links: list[str] = []

        def keep_link(match: re.Match) -> str:
            url, rest = _split_link(match.group(), text[:match.start()])
            links.append(url)
            return f"\0{len(links) - 1}\0{rest}"

        # Links zuerst herausnehmen: Sternchen und Unterstriche darin sind keine Formatierung.
        text = text.replace("\0", "")
        s = html.escape(_LINK.sub(keep_link, text))
        s = re.sub(r"```([^`]+)```", r"<pre>\1</pre>", s, flags=re.S)
        s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        s = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", s)
        s = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<i>\1</i>", s)
        s = re.sub(r"__([^_]+)__", r"<u>\1</u>", s)

        def link(match: re.Match) -> str:
            url = html.escape(links[int(match.group(1))])
            return f'<a href="{url}" target="_blank" rel="noreferrer noopener">{url}</a>'

        return re.sub("\0(\\d+)\0", link, s).replace("\n", "<br>")

    def _render_transcript_html(self, row: dict, guild_name: str) -> str:
        try:
            messages = json.loads(row["data"])
        except (ValueError, TypeError):
            messages = []
        when = time.strftime("%d.%m.%Y %H:%M", time.localtime(row["closed_at"]))
        rows_html: list[str] = []
        for m in messages:
            ts = time.strftime("%d.%m.%Y %H:%M", time.localtime(m.get("ts", 0)))
            name = html.escape(str(m.get("author_name", "?")))
            avatar = html.escape(str(m.get("avatar", "")))
            bot_tag = '<span class="bot">BOT</span>' if m.get("bot") else ""
            body = self._md_inline(m.get("content", "")) if m.get("content") else ""
            atts = []
            for a in m.get("attachments", []):
                url = html.escape(str(a.get("url") or ""))
                if a.get("expired") or not url:
                    # Wegen der Speichergrenze gelöscht, siehe cogs/tickets.py.
                    nm = html.escape(str(a.get("name") or "Datei"))
                    atts.append(f'<span class="att-file att-gone">📎 {nm} (nicht mehr gespeichert)</span>')
                elif a.get("is_image"):
                    atts.append(f'<a href="{url}" target="_blank" rel="noreferrer noopener">'
                                f'<img class="att-img" src="{url}" alt=""></a>')
                else:
                    nm = html.escape(str(a.get("name", "Datei")))
                    atts.append(f'<a class="att-file" href="{url}" target="_blank" '
                                f'rel="noreferrer noopener" download="{nm}">📎 {nm}</a>')
            atts_html = f'<div class="atts">{"".join(atts)}</div>' if atts else ""
            body_html = f'<div class="content">{body}</div>' if body else ""
            rows_html.append(
                f'<div class="msg"><img class="av" src="{avatar}" alt="">'
                f'<div class="mc"><div class="meta"><span class="name">{name}</span>'
                f'{bot_tag}<span class="ts">{ts}</span></div>{body_html}{atts_html}</div></div>'
            )
        body_block = "\n".join(rows_html) or '<div class="empty">Keine Nachrichten im Transcript.</div>'
        cat = html.escape(str(row["category_label"] or "Support"))
        opener = html.escape(str(row["opener_name"] or "?"))
        closer = html.escape(str(row["closed_by_name"] or "?"))
        server = html.escape(guild_name)
        num = f"{row['number']:04d}"
        return _TRANSCRIPT_PAGE.format(
            num=num, cat=cat, server=server, opener=opener, closer=closer,
            when=when, count=row["message_count"], body=body_block,
        )

    @staticmethod
    def _transcript_error_html() -> str:
        return (
            "<!doctype html><html lang='de'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>Transcript nicht gefunden</title>"
            "<style>body{background:#0b0b12;color:#e8e8f0;font-family:system-ui,sans-serif;"
            "display:grid;place-items:center;height:100vh;margin:0;text-align:center}"
            "h1{font-size:1.4rem}p{color:#9a9ab0}</style></head><body><div>"
            "<h1>🎫 Transcript nicht gefunden</h1>"
            "<p>Der Link ist ungültig oder das Transcript wurde entfernt.</p>"
            "</div></body></html>"
        )

    # --- User-Dashboard (eigene Daten) ----------------------------------------

    async def api_user_dashboard(self, request: web.Request) -> web.Response:
        sess, gid = self._require_member_guild_api(request)
        uid = sess["user_id"]
        guild = self.bot.get_guild(gid)

        def _ri(rarity: str) -> int:
            return RARITY_ORDER.index(rarity) if rarity in RARITY_ORDER else 99

        # Spiel-Sammelkarten als vollständige Albumseiten. Anders als die alte
        # Grid-Ansicht enthält jede Seite auch unentdeckte Karten (count=0).
        by_game: dict[str, dict] = {}
        for cid, n, r, u, g in self.db.list_custom_cards(gid):
            by_game.setdefault(g or "", {})[cid] = (n, r, u)
        owned = self.db.get_collection(gid, uid)
        owned_packs = self.db.list_packs(gid, uid)
        games = []
        for g, cat in sorted(by_game.items(), key=lambda kv: (kv[0] == "", kv[0].lower())):
            cards = [
                self._web_card(cid, *meta, count=owned.get(cid, 0))
                for cid, meta in cat.items()
            ]
            cards.sort(key=lambda c: (_ri(c["rarity"]), c["name"].lower()))
            display_game = g or "Ohne Spiel"
            games.append({
                "game": display_game,
                "cards": cards,
                "fusable": fusable_counts(cat, owned),
                "booster_count": owned_packs.get(_game_pack_type(g), 0) if g else 0,
                "booster_cost": game_booster_shard_cost(
                    {meta[1] for meta in cat.values()}, CARD_SHARD_REWARDS, GAME_BOOSTER_SHARD_COST
                ),
            })

        # Yami-Karten
        yami_cat = {cid: (n, r, u) for cid, n, r, u in self.db.list_server_cards(gid)}
        yami_owned = self.db.get_server_collection(gid, uid)
        yami_cards = [self._web_card(cid, *yami_cat.get(cid, (cid, "common", None)), count=cnt)
                      for cid, cnt in yami_owned.items()]
        yami_cards.sort(key=lambda c: (_ri(c["rarity"]), c["name"].lower()))

        # Stats
        from cogs.leveling import level_from_total, xp_needed
        row = self.db.get_user(gid, uid)
        total_xp = int(row["xp"])
        level, into = level_from_total(total_xp)
        coins = int(row["coins"])

        return web.json_response({
            "guild": {"id": str(gid), "name": guild.name if guild else ""},
            "username": sess["username"],
            "avatar": sess.get("avatar"),
            "is_admin": gid in sess.get("guilds", {}),
            "stats": {
                "level": level, "xp_into": into, "xp_needed": xp_needed(level),
                "total_xp": total_xp, "coins": coins,
            },
            "games": games,
            "card_album": {
                "shards": self.db.get_card_shards(gid, uid),
                "dismantle_rewards": CARD_SHARD_REWARDS,
            },
            "yami": {"cards": yami_cards, "fusable": fusable_counts(yami_cat, yami_owned)},
            "fusable_rarities": FUSABLE,
        })

    async def api_user_card_dismantle(self, request: web.Request) -> web.Response:
        """Zerlegt ein Spielkarten-Duplikat; das letzte Exemplar bleibt erhalten."""
        sess, gid = self._require_member_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        uid = int(sess["user_id"])
        card_id = self._field(data, "card_id")
        catalog = {
            cid: (name, rarity, game)
            for cid, name, rarity, _url, game in self.db.list_custom_cards(gid)
        }
        if card_id not in catalog:
            raise self._err(web.HTTPNotFound, "card_not_found")
        name, rarity, game = catalog[card_id]
        reward = CARD_SHARD_REWARDS.get(rarity, 0)
        ok, shards, remaining = self.db.dismantle_card_duplicate(gid, uid, card_id, reward)
        if not ok:
            raise self._err(web.HTTPBadRequest, "no_duplicate")
        return web.json_response({
            "ok": True,
            "card": {"id": card_id, "name": name, "rarity": rarity, "game": game or ""},
            "reward": reward,
            "shards": shards,
            "remaining": remaining,
        })

    async def api_user_booster_exchange(self, request: web.Request) -> web.Response:
        """Tauscht Arkansplitter gegen ein vorhandenes Spiel-Booster-Inventaritem."""
        sess, gid = self._require_member_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        uid = int(sess["user_id"])
        game = self._field(data, "game").lower()
        cards = self.db.list_custom_cards_for_game(gid, game)
        if not game or not cards:
            raise self._err(web.HTTPNotFound, "game_not_found")
        cost = game_booster_shard_cost({c[2] for c in cards}, CARD_SHARD_REWARDS, GAME_BOOSTER_SHARD_COST)
        ok, shards, booster_count = self.db.exchange_card_shards_for_pack(
            gid, uid, _game_pack_type(game), cost,
        )
        if not ok:
            raise self._err(web.HTTPBadRequest, "not_enough_shards")
        return web.json_response({
            "ok": True,
            "game": game,
            "cost": cost,
            "shards": shards,
            "booster_count": booster_count,
        })

    async def api_user_achievements(self, request: web.Request) -> web.Response:
        """Eigene Achievements plus Vergleichsdaten bestätigter /friend-add-Freunde."""
        sess, gid = self._require_member_guild_api(request)
        uid = int(sess["user_id"])
        guild = self.bot.get_guild(gid)

        def _identity(user_id: int) -> tuple[str, str | None]:
            user = (guild.get_member(user_id) if guild else None) or self.bot.get_user(user_id)
            if user is None:
                return f"User {user_id}", None
            return user.display_name, user.display_avatar.url

        own_items = user_achievement_payload(self.db, gid, uid)
        friends = []
        for friend_id, friendship_xp in self.db.list_friends(gid, uid):
            name, avatar = _identity(friend_id)
            # Geheime Achievements sind privat – auch nach ihrer Freischaltung.
            items = friend_achievement_payload(self.db, gid, friend_id)
            friends.append({
                "id": str(friend_id),
                "username": name,
                "avatar": avatar,
                "friendship_xp": friendship_xp,
                "unlocked_count": sum(1 for item in items if item["unlocked"]),
                "achievements": items,
            })

        return web.json_response({
            "guild": {"id": str(gid), "name": guild.name if guild else ""},
            "user": {
                "id": str(uid),
                "username": sess["username"],
                "avatar": sess.get("avatar"),
                "unlocked_count": sum(1 for item in own_items if item["unlocked"]),
                "achievements": own_items,
            },
            "friends": friends,
        })

    async def api_user_fuse(self, request: web.Request) -> web.Response:
        sess, gid = self._require_member_guild_api(request)
        data = await self._json(request)
        self._check_csrf(sess, request, data)
        uid = sess["user_id"]
        kind = self._field(data, "kind")
        rarity = self._field(data, "rarity")
        if kind == "game":
            res = fuse_game(self.db, gid, uid, self._field(data, "game"), rarity)
        elif kind == "yami":
            res = fuse_yami(self.db, gid, uid, rarity)
        else:
            raise self._err(web.HTTPBadRequest, "bad_kind")
        if not res["ok"]:
            raise self._err(web.HTTPBadRequest, res["error"])
        r = res["result"]
        r["rarity_label"] = _rarity_label(r["rarity"])
        r["color"] = _color(r["rarity"])
        r["url"] = _local_static_url(r["url"])
        return web.json_response({"ok": True, "result": r})

    # --- SPA-Auslieferung -----------------------------------------------------

    @staticmethod
    def _frontend_file(rel: str) -> Path | None:
        """Datei aus dem Frontend-Build oder None. Pfade außerhalb von dist zählen nicht."""
        try:
            candidate = (FRONTEND_DIST / rel).resolve()
            return candidate if FRONTEND_DIST in candidate.parents and candidate.is_file() else None
        except (OSError, ValueError):  # zu langer Name oder Nullbyte
            return None

    async def h_spa(self, request: web.Request) -> web.StreamResponse:
        """Liefert statische Frontend-Dateien bzw. index.html (Client-Routing).

        Unbekannte /api-Pfade dürfen NICHT die index.html bekommen — sonst würden
        Tippfehler in API-Aufrufen als HTML-200 zurückkommen.
        """
        rel = request.match_info.get("tail", "")
        if rel.startswith("api/"):
            raise self._err(web.HTTPNotFound, "not_found")
        # Fehlende Build-Assets (z. B. ein veralteter Chunk nach einem Deploy)
        # dürfen NICHT die index.html bekommen — sonst erhält der Browser HTML
        # statt JS und die Lazy-Imports brechen still. Lieber sauber 404.
        file = self._frontend_file(rel)
        if file is not None:
            return web.FileResponse(file)
        if rel.startswith("appassets/"):
            raise self._err(web.HTTPNotFound, "not_found")

        if FRONTEND_DIST.is_dir():
            index = FRONTEND_DIST / "index.html"
            if index.is_file():
                return web.FileResponse(index)

        return web.Response(text=PLACEHOLDER_HTML, content_type="text/html")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(WebPanelCog(bot))
