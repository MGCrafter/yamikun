"""Twitch OAuth, encrypted credentials and a persistent EventSub worker."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
from contextlib import suppress
from urllib.parse import urlsplit

import aiohttp
from cryptography.fernet import Fernet, InvalidToken

from twitch_chat.commands import Engine
from twitch_chat.spotify import Spotify, custom_command_uses_spotify
from twitch_chat.overlays import (
    ALERTS, ALERT_TYPES, CHAT_MESSAGE, OVERLAY_SCOPES, OverlayStore, badge_images, event_condition,
    event_types, subscription_channel,
)
from twitch_chat.store import Store

logger = logging.getLogger("oaken-tower-bot")
OAUTH = "https://id.twitch.tv/oauth2"
HELIX = "https://api.twitch.tv/helix/"
BROADCAST_SCOPE = "channel:manage:broadcast"
SCOPES = {
    "bot": {"user:read:chat", "user:write:chat", "user:bot"},
    "channel": {"channel:bot", "moderator:manage:chat_messages", "moderator:manage:banned_users", BROADCAST_SCOPE, *OVERLAY_SCOPES},
}


class TwitchError(RuntimeError):
    def __init__(self, code: str, status: int = 502, *, reason: str = "", retry_after: float = 0):
        super().__init__(code)
        self.code, self.status = code, status
        self.retry_after = retry_after
        # Only machine-readable reasons; never retain upstream messages or tokens.
        self.reason = reason if isinstance(reason, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", reason) else ""

    @property
    def diagnostic(self):
        return f"code={self.code}, status={self.status}" + (f", reason={self.reason}" if self.reason else "")


def delivery_error(exc, moderation: bool) -> str:
    action = "AutoMod-Aktion" if moderation else "Chat-Antwort"
    if not isinstance(exc, TwitchError):
        return f"Die {action} konnte wegen eines Verbindungsfehlers zu Twitch nicht bestätigt werden ({type(exc).__name__})."
    hints = {
        "bot_authorization_missing": "Die Bot-Freigabe fehlt. Als Botkonto anmelden und unter „Yamis Botkonto“ die Freigabe erneuern.",
        "channel_authorization_missing": "Die Channel-Freigabe fehlt. Als Streamer erneut mit Twitch anmelden und die Freigabe bestätigen.",
        "automod_held": "Twitch AutoMod hält die Bot-Antwort zur Prüfung zurück. Prüfe die Moderationswarteschlange bei Twitch.",
        "msg_verified_email": "Twitch verlangt ein verifiziertes Botkonto. Bestätige die E-Mail-Adresse des Botkontos bei Twitch.",
        "msg_requires_verified_phone_number": "Twitch verlangt eine verifizierte Telefonnummer für das Botkonto. Prüfe dessen Twitch-Sicherheitseinstellungen.",
        "msg_banned": "Das Botkonto ist in diesem Channel gesperrt. Prüfe den Bann bei Twitch.",
        "msg_timedout": "Das Botkonto hat in diesem Channel einen Timeout. Prüfe den Timeout bei Twitch.",
        "msg_duplicate": "Twitch hat eine identische Bot-Antwort innerhalb kurzer Zeit abgelehnt.",
        "msg_ratelimit": "Twitch begrenzt gerade die Anzahl der Bot-Nachrichten. Bitte später erneut versuchen.",
        "msg_slowmode": "Der Slowmode dieses Channels begrenzt die Bot-Nachrichten.",
        "msg_subsonly": "Der Abonnentenmodus dieses Channels verhindert die Bot-Antwort.",
        "msg_emoteonly": "Der Emote-Modus dieses Channels verhindert die Bot-Antwort.",
    }
    hint = hints.get(exc.reason)
    if not hint and exc.reason.startswith("msg_followersonly"):
        hint = "Der Follower-Modus dieses Channels verhindert die Bot-Antwort. Prüfe die Chat-Einstellungen bei Twitch."
    if not hint:
        hint = {
            401: "Twitch hat die Anmeldung oder Freigabe abgelehnt. Botkonto- und Channel-Freigaben prüfen.",
            403: "Twitch verweigert diese Aktion. Freigaben, Sperren und Chat-Beschränkungen prüfen.",
            422: "Die Bot-Antwort überschreitet Twitchs Nachrichtenlimit.",
            429: "Twitch begrenzt gerade die Anfragen. Bitte später erneut versuchen.",
        }.get(exc.status, "Twitch konnte diese Aktion nicht bestätigen. Bitte den Fehlercode im Server-Log prüfen.")
    return f"{action} fehlgeschlagen: {hint} ({exc.diagnostic})"


class Service:
    def __init__(self, conn, base_url: str):
        self.store = Store(conn)
        self.overlays = OverlayStore(conn)
        self.overlay_status: dict[tuple[str, str], str] = {}
        self.base_url = base_url.rstrip("/")
        self.client_id = os.environ.get("TWITCH_CLIENT_ID", "")
        self.client_secret = os.environ.get("TWITCH_CLIENT_SECRET", "")
        self.bot_id = os.environ.get("TWITCH_BOT_USER_ID", "")
        self.secret = os.environ.get("TWITCH_EVENTSUB_SECRET", "")
        self.enabled = os.environ.get("TWITCH_CHAT_ENABLED") == "1"
        self.fernet = None
        try:
            self.fernet = Fernet(os.environ.get("TWITCH_TOKEN_KEY", "").encode())
        except (ValueError, TypeError):
            pass
        self.spotify = Spotify(conn, self.base_url, self.fernet)
        self.engine = Engine(self.store, self.bot_id)
        self.http: aiohttp.ClientSession | None = None
        self.tasks: list[asyncio.Task] = []
        self._app_token = ""
        self._app_expiry = 0.0
        self._app_lock = asyncio.Lock()
        self._account_lock = asyncio.Lock()
        self._validated: dict[tuple[str, str], float] = {}
        self.wakeup = asyncio.Event()
        self.badge_wakeup = asyncio.Event()
        self._live: dict[str, tuple[float, bool]] = {}

    @property
    def missing(self):
        items = []
        for key, value in (("TWITCH_CHAT_ENABLED=1", self.enabled), ("TWITCH_CLIENT_ID", self.client_id),
                           ("TWITCH_CLIENT_SECRET", self.client_secret), ("TWITCH_BOT_USER_ID", self.bot_id.isdigit()),
                           ("TWITCH_TOKEN_KEY", self.fernet),
                           ("TWITCH_EVENTSUB_SECRET (32–100 ASCII-Zeichen)", self.secret.isascii() and 32 <= len(self.secret) <= 100),
                           ("WEB_BASE_URL mit HTTPS", urlsplit(self.base_url).scheme == "https" and urlsplit(self.base_url).hostname)):
            if not value:
                items.append(key)
        return items

    async def start(self):
        if self.missing:
            if self.enabled:
                logger.warning("Twitch-Chat nicht gestartet: %s", ", ".join(self.missing))
            return
        self.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        self.tasks = [asyncio.create_task(self.maintain(), name="twitch-chat-maintain"),
                      asyncio.create_task(self.maintain_badges(), name="twitch-chat-badges"),
                      asyncio.create_task(self.process(), name="twitch-chat-process"),
                      asyncio.create_task(self.deliver(False), name="twitch-chat-send"),
                      asyncio.create_task(self.deliver(True), name="twitch-chat-moderate"),
                      asyncio.create_task(self.auto_messages(), name="twitch-chat-timers")]

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.http:
            await self.http.close()

    async def request(self, method, url, **kwargs):
        if self.http is None:
            raise TwitchError("not_configured", 503)
        async with self.http.request(method, url, **kwargs) as response:
            if response.status >= 400:
                retry_after = 0.0
                if response.status == 429:
                    try:
                        reset = float(response.headers.get("Ratelimit-Reset", ""))
                        if math.isfinite(reset):
                            retry_after = max(0, reset - time.time())
                    except ValueError:
                        pass
                # Classify known permission errors without logging the response body.
                reason = ""
                try:
                    body = await response.json()
                    message = body.get("message", "") if isinstance(body, dict) else ""
                    if isinstance(message, str) and "must have authorized" in message.lower():
                        if "user:bot" in message or "user:write:chat" in message:
                            reason = "bot_authorization_missing"
                        elif "channel:bot" in message:
                            reason = "channel_authorization_missing"
                except (ValueError, aiohttp.ClientError, asyncio.TimeoutError):
                    pass
                raise TwitchError(f"twitch_{response.status}", response.status, reason=reason, retry_after=retry_after)
            if response.status == 204:
                return {}
            return await response.json()

    async def app_token(self, force=False):
        async with self._app_lock:
            if not force and self._app_token and time.time() < self._app_expiry - 60:
                return self._app_token
            data = await self.request("POST", OAUTH + "/token", data={"client_id": self.client_id, "client_secret": self.client_secret, "grant_type": "client_credentials"})
            self._app_token = data["access_token"]
            self._app_expiry = time.time() + data["expires_in"]
            return self._app_token

    async def api(self, method, path, *, account=None, **kwargs):
        for attempt in range(2):
            token = await self.user_token(*account, force=bool(attempt)) if account else await self.app_token(force=bool(attempt))
            try:
                return await self.request(method, HELIX + path, headers={"Client-Id": self.client_id, "Authorization": "Bearer " + token}, **kwargs)
            except TwitchError as exc:
                if exc.status != 401 or attempt:
                    raise

    def encrypt(self, data):
        if not self.fernet:
            raise TwitchError("not_configured", 503)
        return self.fernet.encrypt(json.dumps(data).encode()).decode()

    def decrypt(self, value):
        try:
            return json.loads(self.fernet.decrypt(value.encode()))
        except (InvalidToken, AttributeError, ValueError):
            raise TwitchError("token_key_changed", 503) from None

    async def validate(self, token):
        return await self.request("GET", OAUTH + "/validate", headers={"Authorization": "OAuth " + token})

    def check_identity(self, valid, uid, role):
        # Older grants can still run the chatbot.
        required = SCOPES[role] - {BROADCAST_SCOPE, *OVERLAY_SCOPES} if role == "channel" else SCOPES[role]
        if valid.get("client_id") != self.client_id or valid.get("user_id") != uid or not required.issubset(valid.get("scopes", [])):
            raise TwitchError("missing_scopes", 403)

    async def authorize(self, code: str, role: str):
        data = await self.request("POST", OAUTH + "/token", data={
            "client_id": self.client_id, "client_secret": self.client_secret, "code": code,
            "grant_type": "authorization_code", "redirect_uri": self.base_url + "/twitch/callback",
        })
        valid = await self.validate(data["access_token"])
        uid = str(valid.get("user_id", ""))
        if not uid.isdigit() or (role == "bot" and uid != self.bot_id):
            raise TwitchError("wrong_bot_account", 403)
        self.check_identity(valid, uid, role)
        profile = await self.request("GET", HELIX + "users", headers={"Client-Id": self.client_id, "Authorization": "Bearer " + data["access_token"]})
        user = profile["data"][0]
        data["expires_at"] = time.time() + data["expires_in"]
        data["scope"] = valid.get("scopes") or []
        async with self._account_lock:
            self.store.save_account(uid, role, user["login"], user["display_name"], self.encrypt(data))
            self._validated[(uid, role)] = time.time()
        self.wakeup.set()
        self.badge_wakeup.set()
        return uid

    async def user_token(self, uid, role="channel", force=False):
        # Refresh tokens rotate: serialize refresh and validation across workers.
        async with self._account_lock:
            row = self.store.account(uid, role)
            if not row:
                raise TwitchError("reauth", 401)
            data = self.decrypt(row["credentials"])
            if force or time.time() > data.get("expires_at", 0) - 90:
                try:
                    refreshed = await self.request("POST", OAUTH + "/token", data={
                        "client_id": self.client_id, "client_secret": self.client_secret,
                        "grant_type": "refresh_token", "refresh_token": data["refresh_token"],
                    })
                except TwitchError as exc:
                    if exc.status in {400, 401}:
                        self.store.forget_account(uid, role)
                    raise
                data.update(refreshed)
                data["expires_at"] = time.time() + refreshed["expires_in"]
                self.store.save_account(uid, role, row["login"], row["display_name"], self.encrypt(data))
                self._validated.pop((uid, role), None)
            if time.time() - self._validated.get((uid, role), 0) >= 3600:
                try:
                    valid = await self.validate(data["access_token"])
                    self.check_identity(valid, uid, role)
                except TwitchError as exc:
                    if exc.status in {401, 403}:
                        self.store.forget_account(uid, role)
                    raise
                scopes = valid.get("scopes") or []
                if data.get("scope") != scopes:
                    data["scope"] = scopes
                    self.store.save_account(uid, role, row["login"], row["display_name"], self.encrypt(data))
                self._validated[(uid, role)] = time.time()
            return data["access_token"]

    def overlay_scopes(self, cid):
        account = self.store.account(cid)
        if not account:
            return set()
        try:
            return set(self.decrypt(account["credentials"]).get("scope") or ())
        except TwitchError:
            return set()

    def overlay_plan(self, bot_ready):
        desired, status, scopes = set(), {}, {}
        for row in self.overlays.enabled_widgets():
            cid, widget = row["channel_id"], row["widget"]
            if not self.store.account(cid):
                continue
            if cid not in scopes:
                scopes[cid] = self.overlay_scopes(cid)
            for event_type in event_types(widget, self.overlays.settings(widget, row)):
                key = (cid, event_type)
                required = ALERTS[ALERT_TYPES[event_type]][2] if event_type in ALERT_TYPES else None
                if required and required not in scopes[cid]:
                    status[key] = "permission"
                elif event_type not in ALERT_TYPES and not bot_ready:
                    status[key] = "bot"
                else:
                    desired.add(key)
        return desired, status

    async def create_subscription(self, cid, event_type, callback):
        version = ALERTS[ALERT_TYPES[event_type]][1] if event_type in ALERT_TYPES else "1"
        await self.api("POST", "eventsub/subscriptions", json={
            "type": event_type, "version": version,
            "condition": event_condition(event_type, cid, self.bot_id),
            "transport": {"method": "webhook", "callback": callback, "secret": self.secret},
        })

    async def reconcile(self):
        self.engine.expire_games()
        self.store.cleanup()
        self.overlays.cleanup()
        # Validate even inactive channel grants because browser sessions still exist.
        accounts = self.store.conn.execute("SELECT user_id,role FROM twitch_chat_accounts").fetchall()
        for uid, role in accounts:
            try:
                await self.user_token(uid, role)
            except (TwitchError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                if role == "channel":
                    self.store.status(uid, "error", "Twitch-Freigabe prüfen oder erneut anmelden.")
                logger.warning("Twitch-Chat: Tokenprüfung fehlgeschlagen (%s).", exc.diagnostic if isinstance(exc, TwitchError) else type(exc).__name__)
        bot_ready = bool(self.store.account(self.bot_id, "bot"))
        desired = {c["user_id"]: c for c in self.store.channels() if c["enabled"] and bot_ready and self.store.account(c["user_id"])}
        subscriptions, cursor = [], ""
        while True:
            data = await self.api("GET", "eventsub/subscriptions", params={"first": "100", **({"after": cursor} if cursor else {})})
            subscriptions.extend(data.get("data", []))
            cursor = data.get("pagination", {}).get("cursor")
            if not cursor:
                break
        callback = self.base_url + "/twitch/eventsub"
        overlay_desired, overlay_status = self.overlay_plan(bot_ready)
        managed = overlay_desired | {(cid, CHAT_MESSAGE) for cid in desired}
        found = set()
        for sub in subscriptions:
            # Do not touch the existing Discord live notification integration or other apps.
            if sub.get("transport", {}).get("callback") != callback:
                continue
            cid = subscription_channel(sub, self.bot_id)
            if not cid:
                continue
            event_type = sub["type"]
            key = cid, event_type
            current = sub["status"]
            if key not in managed or current not in {"enabled", "webhook_callback_verification_pending"}:
                try:
                    await self.api("DELETE", "eventsub/subscriptions", params={"id": sub["id"]})
                except TwitchError as exc:
                    if exc.status != 404:
                        logger.warning("Twitch-EventSub: Entfernen fehlgeschlagen (%s, %s).", event_type, exc.diagnostic)
                continue
            found.add(key)
            state = "connected" if current == "enabled" else "connecting"
            if event_type == CHAT_MESSAGE and cid in desired:
                self.store.status(cid, state)
            if key in overlay_desired:
                overlay_status[key] = state
        # Preserve priority for the chatbot when Twitch applies a request or subscription limit.
        for cid, event_type in sorted(managed - found, key=lambda key: (key[1] != CHAT_MESSAGE, key)):
            try:
                await self.create_subscription(cid, event_type, callback)
                state = "connecting"
            except (TwitchError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                state = "error"
                logger.warning("Twitch-EventSub: Anmeldung fehlgeschlagen (%s, %s).", event_type,
                               exc.diagnostic if isinstance(exc, TwitchError) else type(exc).__name__)
            if event_type == CHAT_MESSAGE and cid in desired:
                self.store.status(cid, state, "Twitch konnte den Chat nicht verbinden. Freigaben und Botkonto prüfen." if state == "error" else "")
            if (cid, event_type) in overlay_desired:
                overlay_status[(cid, event_type)] = state
        self.overlay_status = overlay_status
        if not bot_ready:
            for channel in self.store.channels():
                if channel["enabled"]:
                    self.store.status(channel["user_id"], "error", "Das Botkonto muss erneut mit Twitch verbunden werden.")

    async def refresh_overlay_badges(self):
        channels = {
            row["channel_id"] for row in self.overlays.enabled_widgets()
            if row["widget"] == "chat" and self.overlays.settings("chat", row)["show_badges"]
            and self.store.account(row["channel_id"])
        }
        cache = self.overlays.badges
        for cid in cache.keys() - channels - {""}:
            del cache[cid]
        if not channels:
            return

        async def refresh(cid):
            expires, previous = cache.get(cid, (0, {}))
            if expires > time.monotonic():
                return False
            try:
                if cid:
                    data = await self.api("GET", "chat/badges", params={"broadcaster_id": cid})
                else:
                    data = await self.api("GET", "chat/badges/global")
                images = badge_images(data)
            except (TwitchError, aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                logger.warning("Twitch-Chat: Abzeichen konnten nicht geladen werden (channel=%s, %s).", cid or "global",
                               exc.diagnostic if isinstance(exc, TwitchError) else type(exc).__name__)
                cache[cid] = (time.monotonic() + 60, previous)
                return False
            cache[cid] = (time.monotonic() + 3600, images)
            return images != previous

        global_changed = await refresh("")
        channel_ids = sorted(channels)
        for start in range(0, len(channel_ids), 5):
            batch = channel_ids[start:start + 5]
            updated = await asyncio.gather(*(refresh(cid) for cid in batch))
            changed = [cid for cid, did_update in zip(batch, updated) if global_changed or did_update]
            if changed:
                self.overlays.notify_badges(changed)

    async def maintain_badges(self):
        # Separate from maintain(): slow badge requests must not delay EventSub subscriptions.
        while True:
            self.badge_wakeup.clear()
            try:
                await self.refresh_overlay_badges()
            except Exception:
                logger.exception("Twitch-Chat: Unerwarteter Fehler beim Laden der Abzeichen.")
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.badge_wakeup.wait(), timeout=60)

    async def maintain(self):
        while True:
            self.wakeup.clear()
            try:
                await self.reconcile()
            except (TwitchError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                logger.warning("Twitch-Chat: Abgleich fehlgeschlagen (%s).", exc.diagnostic if isinstance(exc, TwitchError) else type(exc).__name__)
            except Exception:
                logger.exception("Twitch-Chat: Unerwarteter Fehler beim Abgleich.")
            with suppress(asyncio.TimeoutError):
                delay = 10 if "connecting" in self.overlay_status.values() else 60
                await asyncio.wait_for(self.wakeup.wait(), timeout=delay)

    async def process(self):
        while True:
            rows = self.store.conn.execute("SELECT * FROM twitch_chat_events WHERE processed=0 ORDER BY created LIMIT 50").fetchall()
            for row in rows:
                try:
                    result = self.engine.process(dict(row))
                except Exception:
                    logger.exception("Twitch-Chat: Nachricht konnte nicht verarbeitet werden.")
                    # A broken event must not block the queue or mutate balances repeatedly.
                    self.store.finish(row["id"], "failed")
                    continue
                if "moderate" in result or time.time() - row["created"] >= 120 or "_overlay_created" not in row["payload"]:
                    continue
                try:
                    event = json.loads(row["payload"])
                    created = event.get("_overlay_created")
                    cid = row["channel_id"]
                    channel = self.store.channel(cid)
                    if created and channel and channel["enabled"] and self.store.account(cid):
                        self.overlays.ingest(cid, CHAT_MESSAGE, event, "", created, self.bot_id, channel["settings"]["prefix"])
                except Exception:
                    logger.exception("Twitch-Overlay: Geprüfte Chatnachricht konnte nicht angezeigt werden.")
            await asyncio.sleep(.2)

    async def refresh_live(self, ids: set[str]):
        # Twitch accepts up to 100 user IDs per request. Cache for at most a minute.
        now = time.monotonic()
        stale = sorted(uid for uid in ids if self._live.get(uid, (0, False))[0] <= now)
        for start in range(0, len(stale), 100):
            batch = stale[start:start + 100]
            result = await self.api("GET", "streams", params=[("first", "100"), *[("user_id", uid) for uid in batch]])
            rows = result.get("data")
            if not isinstance(rows, list) or any(not isinstance(row, dict) or "user_id" not in row for row in rows):
                raise TwitchError("streams_response_invalid")
            live = {row["user_id"] for row in rows}
            for uid in batch:
                self._live[uid] = (time.monotonic() + 60, uid in live)
            with self.store.conn:
                for uid in batch:
                    self.store.conn.execute("""INSERT INTO twitch_chat_activity(channel_id,last_live_check,live) VALUES(?,?,?)
                        ON CONFLICT(channel_id) DO UPDATE SET last_live_check=excluded.last_live_check,live=excluded.live,live_error=''""",
                        (uid, time.time(), uid in live))

    async def schedule_auto_messages(self, now: float | None = None):
        if not self.store.account(self.bot_id, "bot"):
            return
        now = time.time() if now is None else now
        due = self.store.due_messages(now)
        live_ids = {uid for uid, message in due if message["live_only"]}
        try:
            await self.refresh_live(live_ids)
        except (TwitchError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
            # Offline-capable timers do not depend on the Streams API.
            with self.store.conn:
                for uid in live_ids:
                    if self._live.get(uid, (0, False))[0] <= time.monotonic():
                        self.store.conn.execute("""INSERT INTO twitch_chat_activity(channel_id,live_error) VALUES(?,?)
                            ON CONFLICT(channel_id) DO UPDATE SET live_error=excluded.live_error""",
                            (uid, "Livestatus konnte nicht geprüft werden; Live-Timer warten."))
            logger.warning("Twitch-Chat: Livestatus für Timer nicht verfügbar (%s).",
                           exc.diagnostic if isinstance(exc, TwitchError) else type(exc).__name__)
        queued = set()
        # Re-read after the API await: settings or the bot's authorization may change.
        if not self.store.account(self.bot_id, "bot"):
            return
        for uid, message in self.store.due_messages(now):
            if uid in queued or not self.store.account(uid):
                continue
            checked_until, live = self._live.get(uid, (0, False))
            if message["live_only"] and (not live or checked_until <= time.monotonic()):
                continue
            if not self.store.reply_capacity(uid, now):
                continue
            if self.store.conn.execute("SELECT COUNT(*) FROM twitch_chat_events WHERE delivered=0").fetchone()[0] >= 5000:
                break
            self.store.queue_auto_message(uid, message, now)
            queued.add(uid)

    async def auto_messages(self):
        while True:
            try:
                await self.schedule_auto_messages()
            except (TwitchError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                logger.warning("Twitch-Chat: Autonachrichten konnten nicht geplant werden (%s).",
                               exc.diagnostic if isinstance(exc, TwitchError) else type(exc).__name__)
            except Exception:
                logger.exception("Twitch-Chat: Unerwarteter Fehler bei Autonachrichten.")
            await asyncio.sleep(15)

    def command_active(self, row) -> bool:
        channel = self.store.channel(row["channel_id"])
        current = self.store.conn.execute("SELECT delivered FROM twitch_chat_events WHERE id=?", (row["id"],)).fetchone()
        return bool(channel and channel["enabled"] and current and not current[0] and time.time() - row["created"] < 120)

    async def stream_reply(self, row, command: dict) -> str | None:
        cid, name, value = row["channel_id"], command["command"], command["value"]
        try:
            if not value:
                info = await self.api("GET", "channels", params={"broadcaster_id": cid})
                data = info.get("data", [])
                if not data:
                    return "Die Streaminformationen sind gerade nicht verfügbar."
                label, key = ("Aktueller Titel", "title") if name == "title" else ("Aktuelle Kategorie", "game_name")
                return f"{label}: {data[0].get(key) or 'Noch nicht gesetzt'}."
            if name == "title":
                body, reply = {"title": value}, f"Streamtitel geändert: {value}"
            else:
                data = await self.api("GET", "search/categories", params={"query": value, "first": "100"})
                matches = data.get("data", [])
                exact = [item for item in matches if item["name"].casefold() == value.casefold()]
                if len(exact) == 1:
                    category = exact[0]
                elif len(matches) == 1 and not data.get("pagination", {}).get("cursor"):
                    category = matches[0]
                elif not matches:
                    return "Keine passende Twitch-Kategorie gefunden. Bitte den vollständigen Kategorienamen angeben."
                else:
                    suggestions = " | ".join(item["name"] for item in matches[:5])
                    return f"Kategorie nicht eindeutig. Bitte genauer angeben: {suggestions}"
                body, reply = {"game_id": category["id"]}, f"Kategorie geändert: {category['name']}"
            # Category lookup may yield while the channel is paused or the event expires.
            if not self.command_active(row):
                return None
            # Mark the write before the network await. If the worker stops while
            # Twitch applies it, a restart sends this hint instead of replaying it.
            event = json.loads(row["payload"])
            pending = {"reply": f"@{event['chatter_user_login']} Streamänderung konnte nicht bestätigt werden. Bitte den aktuellen Stand auf Twitch prüfen."}
            with self.store.conn:
                self.store.conn.execute("UPDATE twitch_chat_events SET result=? WHERE id=?", (json.dumps(pending), row["id"]))
            await self.api("PATCH", "channels", account=(cid, "channel"), params={"broadcaster_id": cid}, json=body)
            return reply
        except (TwitchError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
            logger.warning("Twitch-Chat: Streaminformationen nicht bestätigt (channel=%s, %s).", cid,
                           exc.diagnostic if isinstance(exc, TwitchError) else type(exc).__name__)
            if isinstance(exc, TwitchError):
                if value and exc.status in {401, 403}:
                    return "Streamänderung nicht möglich. Der Streamer muss auf yamikun.eu/twitch die Twitch-Freigabe für Titel und Kategorie erneuern."
                if exc.status == 400:
                    return "Twitch hat die Streamänderung abgelehnt. Bitte Titel oder Kategorie prüfen."
                if exc.status == 429:
                    return "Twitch begrenzt gerade die Anfragen. Bitte später erneut versuchen."
            return "Streaminformationen konnten nicht bestätigt werden. Bitte auf Twitch prüfen und später erneut versuchen."

    async def deliver(self, moderation: bool):
        action = "moderation" if moderation else "send"
        while True:
            self.store.expire_deliveries(time.time())
            row = self.store.next_delivery(moderation, time.time())
            if not row:
                await asyncio.sleep(.2)
                continue
            cid = row["channel_id"]
            channel = self.store.channel(cid)
            result = json.loads(row["result"] or "{}")
            if not result or not channel or not channel["enabled"] or time.time() - row["created"] > 120:
                self.store.finish(row["id"], "expired" if time.time() - row["created"] >= 120 else "cancelled")
                continue
            await asyncio.sleep(0)
            # Pause/removal can happen after selection or during a live-status request.
            if not self.store.channel(cid)["enabled"]:
                self.store.finish(row["id"], "cancelled")
                continue
            attempted_delivery = False
            try:
                automatic = result.get("auto_message")
                if automatic:
                    if automatic["live_only"]:
                        await self.refresh_live({cid})
                    if (not self.store.auto_message_active(cid, automatic)
                            or not self.store.account(self.bot_id, "bot") or not self.store.account(cid)
                            or not self.store.auto_message_can_send(cid, time.time())
                            or (automatic["live_only"] and not self._live[cid][1])):
                        self.store.finish(row["id"], "cancelled")
                        continue
                # Timer edits cancel pending copies, including one already waiting here.
                current = self.store.conn.execute("SELECT delivered FROM twitch_chat_events WHERE id=?", (row["id"],)).fetchone()
                if not current or current[0] or time.time() - row["created"] > 120:
                    self.store.finish(row["id"], "expired")
                    continue
                if not self.store.channel(cid)["enabled"]:
                    self.store.finish(row["id"], "cancelled")
                    continue
                event = json.loads(row["payload"])
                if not moderation and result.get("stream_update"):
                    reply = await self.stream_reply(row, result["stream_update"])
                    if reply is None or not self.command_active(row):
                        self.store.finish(row["id"], "expired" if time.time() - row["created"] >= 120 else "cancelled")
                        continue
                    result = {"reply": f"@{event['chatter_user_login']} {reply}"[:500]}
                    # Persist the resolved reply before sending. A chat retry must never
                    # apply an older stream change again after a newer command.
                    with self.store.conn:
                        self.store.conn.execute("UPDATE twitch_chat_events SET result=? WHERE id=?", (json.dumps(result), row["id"]))
                spotify_link = result.get("spotify_link_id")
                if not moderation and spotify_link:
                    reply = await self.spotify.playback_reply(self.http, cid, spotify_link)
                    if (reply is None or not self.command_active(row) or self.store.spotify_link_id(cid) != spotify_link
                            or custom_command_uses_spotify(self.store.channel(cid)["settings"]["custom_commands"])):
                        self.store.finish(row["id"], "cancelled")
                        continue
                    result["reply"] = f"@{event['chatter_user_login']} {reply}"
                self.store.dispatch_attempt(cid, moderation, time.time())
                attempted_delivery = True
                if moderation:
                    mod = result["moderate"]
                    params = {"broadcaster_id": cid, "moderator_id": cid}
                    if mod["duration"]:
                        await self.api("POST", "moderation/bans", account=(cid, "channel"), params=params,
                                       json={"data": {"user_id": event["chatter_user_id"], "duration": mod["duration"], "reason": "Yami AutoMod: " + mod["reason"]}})
                    else:
                        await self.api("DELETE", "moderation/chat", account=(cid, "channel"), params={**params, "message_id": event["message_id"]})
                    with self.store.conn:
                        self.store.conn.execute("UPDATE twitch_chat_modlog SET outcome='ok' WHERE id=?", (mod["log_id"],))
                else:
                    sent = await self.api("POST", "chat/messages", json={"broadcaster_id": cid, "sender_id": self.bot_id,
                                               "message": result["reply"], "for_source_only": True})
                    items = sent.get("data")
                    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
                        raise TwitchError("chat_response_invalid", 200)
                    if not items[0].get("is_sent"):
                        dropped = items[0].get("drop_reason")
                        reason = dropped.get("code", "") if isinstance(dropped, dict) else ""
                        raise TwitchError("chat_message_dropped", 200, reason=reason)
                    if automatic:
                        self.store.auto_message_sent(cid, time.time())
                self.store.delivery_status(cid, action)
                self.store.finish(row["id"], "sent")
            except (TwitchError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                retry = isinstance(exc, TwitchError) and (exc.status == 429 or exc.status >= 500) and row["attempts"] < 2
                # Network timeouts are ambiguous: do not send the same payout message
                # again. Its committed result remains in SQLite for diagnosis.
                with self.store.conn:
                    retry_at = time.time() + max(5, exc.retry_after if isinstance(exc, TwitchError) else 0)
                    self.store.conn.execute("UPDATE twitch_chat_events SET attempts=attempts+1,next_attempt=? WHERE id=?", (retry_at, row["id"]))
                    if isinstance(exc, TwitchError) and exc.status == 429 and attempted_delivery:
                        # Chat sends share a bot-wide bucket; moderation uses the broadcaster's token.
                        self.store.defer_dispatch(cid if moderation else "*", action, retry_at)
                    if moderation:
                        self.store.conn.execute("UPDATE twitch_chat_modlog SET outcome=? WHERE id=?", ("retry" if retry else "failed", result["moderate"]["log_id"]))
                if not retry:
                    self.store.finish(row["id"], "failed")
                self.store.delivery_status(cid, action, delivery_error(exc, moderation))
                logger.warning("Twitch-Chat: Zustellung fehlgeschlagen (channel=%s, action=%s, %s).", cid, action,
                               exc.diagnostic if isinstance(exc, TwitchError) else type(exc).__name__)
            except Exception:
                logger.exception("Twitch-Chat: Unerwarteter Zustellungsfehler.")
                self.store.finish(row["id"], "failed")
