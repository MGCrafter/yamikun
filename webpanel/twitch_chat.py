"""Independent Twitch login, owner-only dashboard and signed EventSub ingress."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import sqlite3
import time
from datetime import datetime
from urllib.parse import urlencode

import aiohttp
from aiohttp import web

from twitch_chat.commands import COMMANDS, normalize_text
from twitch_chat.custom import BUILTIN_NAMES, has_content, validate_commands
from twitch_chat.overlays import CHAT_MESSAGE, subscription_channel
from twitch_chat.service import OAUTH, SCOPES, Service, TwitchError
from twitch_chat.spotify import COMMAND as SPOTIFY_COMMAND, DESCRIPTION as SPOTIFY_DESCRIPTION, SpotifyError, custom_command_uses_spotify
from twitch_chat.store import DEFAULTS
from webpanel.overlays import OverlayPanel, outdated, read_json, settings_version

logger = logging.getLogger("oaken-tower-bot")

SESSION = "yami_twitch_session"
STATE = "yami_twitch_state"
TTL = 7 * 86400
# Room for every list at its maximum length in four-byte characters.
MAX_SETTINGS_BYTES = 320_000


def error(status: int, code: str):
    return web.json_response({"error": code}, status=status)


def settings(data: dict) -> dict:
    """Strict whitelist; booleans must not pass as integers."""
    # Older browser tabs may omit the new field; save() preserves existing timers.
    if isinstance(data, dict) and "auto_messages" not in data:
        data = {**data, "auto_messages": []}
    if isinstance(data, dict) and "custom_commands" not in data:
        data = {**data, "custom_commands": []}
    if not isinstance(data, dict) or set(data) != set(DEFAULTS):
        raise ValueError("settings")
    for key in ("social_enabled", "gambling_enabled", "automod_enabled", "block_links", "block_caps", "block_spam"):
        if type(data[key]) is not bool:
            raise ValueError(key)
    for key, low, high in (("command_cooldown", 2, 120), ("max_bet", 1, 100000), ("daily_coins", 1, 10000), ("timeout_seconds", 0, 1209600)):
        if type(data[key]) is not int or not low <= data[key] <= high:
            raise ValueError(key)
    if not isinstance(data["prefix"], str) or not re.fullmatch(r"[!?.$]{1,3}", data["prefix"]):
        raise ValueError("prefix")
    words = data["blocked_words"]
    if not isinstance(words, list) or len(words) > 100 or any(not isinstance(w, str) or not 1 <= len(w.strip()) <= 80 or not normalize_text(w).strip() for w in words):
        raise ValueError("blocked_words")
    messages = data["auto_messages"]
    if not isinstance(messages, list) or len(messages) > 20:
        raise ValueError("auto_messages")
    cleaned, ids = [], set()
    for message in messages:
        if not isinstance(message, dict) or set(message) != {"id", "name", "text", "enabled", "interval_minutes", "min_messages", "live_only"}:
            raise ValueError("auto_messages")
        mid = message["id"]
        if not isinstance(mid, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", mid) or mid in ids:
            raise ValueError("auto_messages")
        ids.add(mid)
        for key in ("enabled", "live_only"):
            if type(message[key]) is not bool:
                raise ValueError("auto_messages")
        for key, low, high in (("interval_minutes", 1, 1440), ("min_messages", 0, 1000)):
            if type(message[key]) is not int or not low <= message[key] <= high:
                raise ValueError("auto_messages")
        for key, limit in (("name", 60), ("text", 500)):
            value = message[key]
            if not isinstance(value, str) or not 1 <= len(value.strip()) <= limit or not has_content(value):
                raise ValueError("auto_messages")
            if any(ord(c) < 32 or ord(c) == 127 for c in value):
                raise ValueError("auto_messages")
        cleaned.append({**message, "name": message["name"].strip(), "text": message["text"].strip()})
    return {**data, "blocked_words": list(dict.fromkeys(w.strip() for w in words)), "auto_messages": cleaned,
            "custom_commands": validate_commands(data["custom_commands"])}


class TwitchChatPanel:
    def __init__(self, webpanel):
        self.panel = webpanel
        self.service = Service(webpanel.db.conn, webpanel.base_url)
        self.store = self.service.store
        self.secure = webpanel.base_url.startswith("https://")
        self.overlays = OverlayPanel(self)

    def register(self, app):
        app.add_routes([
            web.get("/twitch/login", self.login), web.get("/twitch/callback", self.callback),
            web.post("/twitch/eventsub", self.eventsub),
            web.get("/api/twitch/me", self.me), web.post("/api/twitch/settings", self.save),
            web.post("/api/twitch/logout", self.logout),
            web.post("/api/twitch/discord-link", self.discord_link),
            web.post("/api/twitch/spotify/connect", self.spotify_connect),
            web.post("/api/twitch/spotify/disconnect", self.spotify_disconnect),
            web.get("/twitch/callback/spotify", self.spotify_callback, allow_head=False),
        ])
        self.overlays.register(app)

    def session(self, request, *, mutate=False):
        token = request.cookies.get(SESSION, "")
        row = self.store.conn.execute("SELECT * FROM twitch_chat_sessions WHERE token_hash=? AND expires>?", (self.store.digest(token), time.time())).fetchone() if token else None
        if not row or not self.store.account(row["user_id"]):
            raise web.HTTPUnauthorized(text='{"error":"unauthorized"}', content_type="application/json")
        if mutate and not secrets.compare_digest(request.headers.get("X-CSRF-Token", "").encode(), row["csrf"].encode()):
            raise web.HTTPForbidden(text='{"error":"bad_csrf"}', content_type="application/json")
        return dict(row)

    def redirect(self, path):
        response = web.HTTPFound(path, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
        response.del_cookie(STATE, path="/twitch")
        return response

    async def login(self, request):
        overlay = request.query.get("overlays") == "1"
        if self.service.missing or self.service.http is None:
            return self.redirect(("/twitch/overlays" if overlay else "/twitch") + "?error=not_configured")
        role = "bot" if request.query.get("bot") == "1" else "channel"
        state = secrets.token_urlsafe(32)
        self.store.cleanup()
        with self.store.conn:
            self.store.conn.execute("INSERT INTO twitch_chat_oauth VALUES(?,?,?)", (
                self.store.digest(state), "overlays" if overlay and role == "channel" else role, time.time() + 600))
        response = web.HTTPFound(OAUTH + "/authorize?" + urlencode({
            "client_id": self.service.client_id, "redirect_uri": self.service.base_url + "/twitch/callback",
            "response_type": "code", "scope": " ".join(sorted(SCOPES[role])), "state": state, "force_verify": "true",
        }), headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
        response.set_cookie(STATE, state, max_age=600, path="/twitch", httponly=True, secure=self.secure, samesite="Lax")
        return response

    async def callback(self, request):
        state = request.query.get("state", "")
        if not state or not secrets.compare_digest(state.encode(), request.cookies.get(STATE, "").encode()):
            return self.redirect("/twitch?error=state")
        with self.store.conn:
            row = self.store.conn.execute("SELECT * FROM twitch_chat_oauth WHERE state_hash=? AND expires>?", (self.store.digest(state), time.time())).fetchone()
            self.store.conn.execute("DELETE FROM twitch_chat_oauth WHERE state_hash=?", (self.store.digest(state),))
        if not row:
            return self.redirect("/twitch?error=state")
        destination = "/twitch/overlays" if row["role"] == "overlays" else "/twitch"
        if request.query.get("error") or not request.query.get("code"):
            return self.redirect(destination + "?error=denied")
        try:
            uid = await self.service.authorize(request.query["code"], "bot" if row["role"] == "bot" else "channel")
        except TwitchError as exc:
            return self.redirect(destination + "?error=" + exc.code)
        except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, ValueError):
            return self.redirect(destination + "?error=twitch_unavailable")
        if row["role"] == "bot":
            return self.redirect("/twitch?connected=bot")
        token = secrets.token_urlsafe(32)
        with self.store.conn:
            # Rotate the browser session after every successful login.
            self.store.conn.execute("DELETE FROM twitch_chat_sessions WHERE token_hash=?", (self.store.digest(request.cookies.get(SESSION, "")),))
            self.store.conn.execute("INSERT INTO twitch_chat_sessions VALUES(?,?,?,?)", (self.store.digest(token), uid, secrets.token_urlsafe(24), time.time() + TTL))
        response = self.redirect(destination)
        response.set_cookie(SESSION, token, max_age=TTL, path="/", httponly=True, secure=self.secure, samesite="Lax")
        return response

    async def me(self, request):
        bot = self.store.account(self.service.bot_id, "bot")
        result = {"authenticated": False, "configured": not self.service.missing,
                  "bot_ready": bool(bot), "bot_login": bot["login"] if bot else None,
                  "can_setup_bot": False,
                  "reserved_command_names": sorted(BUILTIN_NAMES),
                  "commands": [{"usage": u, "description": d} for u, d in COMMANDS]}
        try:
            sess = self.session(request)
        except web.HTTPUnauthorized:
            return web.json_response(result)
        uid = sess["user_id"]
        account = self.store.account(uid)
        link = self.store.conn.execute("SELECT discord_id,discord_name FROM twitch_chat_links WHERE twitch_id=?", (uid,)).fetchone()
        discord = self.panel._session(request)
        dashboard = self.store.dashboard(uid)
        dashboard["channel"]["version"] = settings_version(uid, dashboard["channel"]["settings"])
        result.update({"authenticated": True, "csrf": sess["csrf"],
                       "can_setup_bot": uid == self.service.bot_id,
                       "user": {"id": uid, "login": account["login"], "display_name": account["display_name"]},
                       "discord_link": {"id": str(link[0]), "name": link[1],
                                        "coins": self.service.engine.balance(uid, uid)} if link else None,
                       "discord_session": {"id": str(discord["user_id"]), "name": discord["username"]} if discord else None,
                       **dashboard})
        if uid != self.service.bot_id and result["channel"]:
            spotify = self.store.conn.execute("SELECT credentials <> '' FROM twitch_chat_spotify WHERE channel_id=?", (uid,)).fetchone()
            commands = result["channel"]["settings"]["custom_commands"]
            conflict = custom_command_uses_spotify(commands)
            result["spotify"] = {
                "configured": self.service.spotify.configured,
                "connected": bool(spotify and spotify[0]),
                "needs_reconnect": bool(spotify and not spotify[0]),
                "command_conflict": conflict,
            }
            if spotify and not conflict:
                result["commands"].append({"usage": SPOTIFY_COMMAND, "description": SPOTIFY_DESCRIPTION})
        return web.json_response(result)

    async def spotify_connect(self, request):
        sess = self.session(request, mutate=True)
        uid = sess["user_id"]
        if uid == self.service.bot_id or not self.store.channel(uid):
            return error(403, "unauthorized")
        spotify = self.service.spotify
        if not spotify.configured or self.service.http is None:
            return error(503, "spotify_not_configured")
        state = secrets.token_urlsafe(32)
        with self.store.conn:
            self.store.conn.execute("INSERT OR REPLACE INTO twitch_chat_spotify_oauth VALUES(?,?,?,?)",
                                    (uid, self.store.digest(state), sess["token_hash"], time.time() + 600))
        return web.json_response({"spotify_authorize_url": spotify.authorize_url(state)},
                                 headers={"Cache-Control": "no-store"})

    async def spotify_callback(self, request):
        def redirect(query):
            return web.HTTPFound("/twitch?" + query,
                                 headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

        try:
            sess = self.session(request)
        except web.HTTPUnauthorized:
            return redirect("error=spotify_state")
        state = request.query.get("state")
        if not state:
            return redirect("error=spotify_state")
        uid, session_hash = sess["user_id"], sess["token_hash"]
        state_hash = self.store.digest(state)
        claimed = "redeeming:" + state_hash
        with self.store.conn:
            started = self.store.conn.execute("""UPDATE twitch_chat_spotify_oauth SET state_hash=?
                WHERE channel_id=? AND state_hash=? AND session_hash=? AND expires>?""",
                (claimed, uid, state_hash, session_hash, time.time())).rowcount
        if not started:
            return redirect("error=spotify_state")

        spotify = self.service.spotify
        code = request.query.get("code")
        credentials = None
        failure = "spotify_denied"
        if not request.query.get("error") and code:
            failure = "spotify_not_configured"
            if spotify.configured and self.service.http is not None:
                try:
                    credentials = await spotify.exchange(self.service.http, code)
                except (SpotifyError, aiohttp.ClientError, TimeoutError, ValueError) as exc:
                    status = getattr(exc, "status", None)
                    failure = "spotify_not_allowed" if status == 403 else "spotify_unavailable"
                    logger.warning("Spotify: Verbindung fehlgeschlagen (channel=%s, %s, HTTP %s).",
                                   uid, type(exc).__name__, status)
        with self.store.conn:
            # A newer connect, logout or disconnect during exchange invalidates this result.
            if not self.store.conn.execute("""DELETE FROM twitch_chat_spotify_oauth
                WHERE channel_id=? AND state_hash=? AND session_hash=? AND expires>?
                AND EXISTS (SELECT 1 FROM twitch_chat_sessions WHERE token_hash=? AND expires>?)""",
                (uid, claimed, session_hash, time.time(), session_hash, time.time())).rowcount:
                return redirect("error=spotify_state")
            if credentials:
                self.store.conn.execute("INSERT OR REPLACE INTO twitch_chat_spotify VALUES(?,?,?)",
                                        (uid, state_hash, credentials))
        return redirect("connected=spotify" if credentials else "error=" + failure)

    async def spotify_disconnect(self, request):
        sess = self.session(request, mutate=True)
        uid = sess["user_id"]
        with self.store.conn:
            self.store.conn.execute("DELETE FROM twitch_chat_spotify_oauth WHERE channel_id=?", (uid,))
            self.store.conn.execute("DELETE FROM twitch_chat_spotify WHERE channel_id=?", (uid,))
        return await self.me(request)

    async def save(self, request):
        uid = self.session(request, mutate=True)["user_id"]
        try:
            data = await read_json(request, MAX_SETTINGS_BYTES)
            if not isinstance(data, dict) or not data or not set(data) <= {"enabled", "settings"}:
                raise ValueError("fields")
            channel = self.store.channel(uid)
            # What the page does not send stays as it is: saving must not wake a bot that was
            # paused in another tab, and pausing must not bring back that tab's old settings.
            enabled, cfg = data.get("enabled", channel["enabled"]), channel["settings"]
            if type(enabled) is not bool:
                raise ValueError("enabled")
            if "settings" in data:
                raw_settings = data["settings"]
                if isinstance(raw_settings, dict):
                    raw_settings = {**raw_settings, **{key: cfg[key] for key in ("auto_messages", "custom_commands") if key not in raw_settings}}
                cfg = settings(raw_settings)
        except (ValueError, TypeError):
            return error(400, "invalid_settings")
        if "settings" in data and outdated(request, uid, channel["settings"], cfg):
            return error(409, "settings_changed")
        if enabled and (self.service.missing or not self.store.account(self.service.bot_id, "bot")):
            return error(409, "bot_not_ready")
        if not enabled:
            # Settle open hands and return pending invitations before detaching.
            self.service.engine.expire_games(channel_id=uid)
        self.store.configure(uid, enabled, cfg)
        self.service.wakeup.set()
        return await self.me(request)

    async def logout(self, request):
        sess = self.session(request, mutate=True)
        with self.store.conn:
            self.store.conn.execute("DELETE FROM twitch_chat_sessions WHERE token_hash=?", (sess["token_hash"],))
        response = web.json_response({"ok": True})
        response.del_cookie(SESSION, path="/")
        return response

    async def discord_link(self, request):
        sess = self.session(request, mutate=True)
        uid = sess["user_id"]
        try:
            data = await read_json(request, 512)
            if not isinstance(data, dict) or set(data) != {"linked"} or type(data["linked"]) is not bool:
                raise ValueError()
        except (ValueError, TypeError):
            return error(400, "invalid_settings")
        self.service.engine.expire_games()
        if self.store.conn.execute("SELECT 1 FROM twitch_chat_games WHERE user_id=?", (uid,)).fetchone() or self.store.conn.execute("SELECT 1 FROM twitch_chat_duels WHERE challenger=? OR target=?", (uid, uid)).fetchone():
            return error(409, "game_in_progress")
        if data["linked"]:
            discord = self.panel._session(request)
            if not discord:
                return error(401, "discord_login_required")
            existing = self.store.conn.execute("SELECT discord_id FROM twitch_chat_links WHERE twitch_id=?", (uid,)).fetchone()
            if existing and existing[0] == discord["user_id"]:
                return await self.me(request)
            try:
                with self.store.conn:
                    self.store.conn.execute("INSERT INTO twitch_chat_links VALUES(?,?,?)", (uid, discord["user_id"], discord["username"]))
            except sqlite3.IntegrityError:
                return error(409, "account_already_linked")
        else:
            with self.store.conn:
                self.store.conn.execute("DELETE FROM twitch_chat_links WHERE twitch_id=?", (uid,))
        return await self.me(request)

    async def eventsub(self, request):
        if self.service.missing:
            return error(503, "not_configured")
        if request.content_length is not None and request.content_length > 65536:
            return error(413, "too_large")
        raw = await request.clone(client_max_size=65536).read()
        if len(raw) > 65536:
            return error(413, "too_large")
        message_id = request.headers.get("Twitch-Eventsub-Message-Id", "")
        stamp = request.headers.get("Twitch-Eventsub-Message-Timestamp", "")
        signature = request.headers.get("Twitch-Eventsub-Message-Signature", "")
        try:
            timestamp = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if not timestamp.tzinfo or not 1 <= len(message_id) <= 150 or not -60 <= time.time() - timestamp.timestamp() <= 600:
                raise ValueError()
        except ValueError:
            return error(403, "invalid_event")
        expected = "sha256=" + hmac.new(self.service.secret.encode(), (message_id + stamp).encode() + raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature.encode(), expected.encode()):
            return error(403, "invalid_signature")
        try:
            data = json.loads(raw)
            sub = data["subscription"]
            cid = subscription_channel(sub, self.service.bot_id)
            if not cid:
                raise ValueError()
            event_type = sub["type"]
            kind = request.headers.get("Twitch-Eventsub-Message-Type")
            if kind == "webhook_callback_verification":
                if not isinstance(data.get("challenge"), str):
                    raise ValueError()
                return web.Response(text=data["challenge"], content_type="text/plain")
            if kind == "revocation":
                channel = self.store.channel(cid)
                if event_type == CHAT_MESSAGE and channel and channel["enabled"]:
                    self.store.status(cid, "error", "Twitch hat die Chat-Verbindung beendet. Bitte neu anmelden.")
                self.service.overlay_status[(cid, event_type)] = "error"
                self.service.wakeup.set()
                return web.Response(status=204)
            event = data["event"]
            target = "to_broadcaster_user_id" if event_type == "channel.raid" else "broadcaster_user_id"
            if kind != "notification" or event[target] != cid:
                raise ValueError()
            if event_type == CHAT_MESSAGE and (
                any(not isinstance(event.get(k), str) or not event[k] for k in ("message_id", "chatter_user_id", "chatter_user_login"))
                or not isinstance(event["message"]["text"], str)
            ):
                raise ValueError()
            channel = self.store.channel(cid)
            defer_chat = (
                event_type == CHAT_MESSAGE and channel and channel["enabled"]
                and channel["settings"]["automod_enabled"] and event["chatter_user_id"] != self.service.bot_id
                and self.service.overlays.widget(cid, "chat")
            )
            if defer_chat:
                # The existing chat worker publishes these only after Yami AutoMod has inspected them.
                event["_overlay_created"] = timestamp.timestamp()
            elif channel and self.store.account(cid):
                self.service.overlays.ingest(cid, event_type, event, message_id, timestamp.timestamp(),
                                             self.service.bot_id, channel["settings"]["prefix"])
        except (ValueError, KeyError, TypeError, AttributeError):
            return error(400, "invalid_event")
        # Shared-chat relays must not debit coins or moderate in another channel.
        if event_type == CHAT_MESSAGE and channel and channel["enabled"] and event.get("source_broadcaster_user_id") in (None, "", cid):
            count = self.store.conn.execute("SELECT COUNT(*) FROM twitch_chat_events WHERE delivered=0").fetchone()[0]
            if count >= 5000:
                return error(503, "queue_full")
            self.store.enqueue(event, time.time())
        return web.Response(status=204)
