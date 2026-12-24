"""Owner settings and the read-only OBS browser source API."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
import secrets
import time
import wave
from urllib.parse import unquote, urlencode

import aiohttp
from aiohttp import web

from twitch_chat.overlays import (
    CLIP_ID, OVERLAY_SCOPES, REWARD_ID, REWARD_SCOPE, TEST_NAMES, WIDGETS, alert_clip_ids, event_types, validate, validate_test_audio,
)
from twitch_chat.service import TwitchError
from webpanel.constants import FRONTEND_DIST

PRIVATE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
MAX_SOUND_BYTES = 2 * 1024 * 1024


def sound_mime(content):
    if content[:4] == b"RIFF" and content[8:12] == b"WAVE":
        try:
            with wave.open(io.BytesIO(content)) as audio:
                if audio.getnchannels() in {1, 2} and audio.getnframes() > 0 and audio.readframes(1):
                    return "audio/wav"
        except (wave.Error, EOFError):
            return None
    if content.startswith(b"OggS\x00") and (b"\x01vorbis" in content[:512] or b"OpusHead" in content[:512]):
        return "audio/ogg"
    start = 0
    if content.startswith(b"ID3") and len(content) >= 10:
        size = content[6:10]
        if any(byte >= 128 for byte in size):
            return None
        start = 10 + sum(byte << shift for byte, shift in zip(size, (21, 14, 7, 0))) + (10 if content[5] & 0x10 else 0)
    frame = content[start:start + 4]
    if (len(frame) == 4 and len(content) - start >= 32 and frame[0] == 255 and frame[1] & 0xE0 == 0xE0
            and frame[1] & 0x18 != 0x08 and frame[1] & 0x06 == 0x02
            and 0 < (frame[2] >> 4) < 15 and frame[2] & 0x0C != 0x0C):
        return "audio/mpeg"
    return None


def response(data, status=200):
    return web.json_response(data, status=status, headers=PRIVATE)


async def read_json(request, limit):
    """Parse a JSON body of at most `limit` bytes; everything else is a ValueError.

    aiohttp unpacks compressed bodies, so the limit applies to the unpacked size. The declared
    charset is ignored: JSON is UTF-8, and Python decodes some charsets extremely slowly.
    """
    try:
        return json.loads(await request.clone(client_max_size=limit).read())
    except (web.HTTPRequestEntityTooLarge, web.RequestPayloadError, RecursionError) as exc:
        raise ValueError("body") from exc


def settings_version(cid, settings):
    """Fingerprint of stored settings, so that a save can name the state it is based on."""
    return hashlib.sha256(json.dumps([cid, settings], sort_keys=True).encode()).hexdigest()[:16]


def outdated(request, cid, stored, wanted):
    """Whether saving `wanted` would overwrite settings that the page has never seen."""
    # Tabs opened before the version existed do not send one and may still save. If exactly this
    # is stored already, only the answer to the previous attempt got lost.
    version = request.headers.get("X-Settings-Version")
    return version is not None and wanted != stored and version != settings_version(cid, stored)


class OverlayPanel:
    def __init__(self, twitch):
        self.twitch = twitch
        self.service = twitch.service
        self.store = self.service.overlays
        self.waiting = 0
        self.source_url = self.service.base_url + "/overlay.html"
        self.version = ""
        try:
            self.version = hashlib.sha256((FRONTEND_DIST / "overlay.html").read_bytes()).hexdigest()[:12]
        except FileNotFoundError:
            pass
        else:
            self.source_url += "?" + urlencode({"v": self.version})

    def register(self, app):
        app.add_routes([
            web.get("/api/twitch/overlays", self.dashboard, allow_head=False),
            web.get("/api/twitch/overlays/rewards", self.rewards, allow_head=False),
            web.get("/api/overlay/feed", self.feed, allow_head=False),
            web.post("/api/twitch/overlays/{widget}", self.save),
            web.post("/api/twitch/overlays/{widget}/rotate", self.rotate),
            web.post("/api/twitch/overlays/alerts/test", self.test_alert),
            web.post("/api/twitch/overlays/alerts/sounds", self.upload_sound),
            web.get("/api/overlay/sounds/{clip_id}", self.sound, allow_head=False),
        ])

    def widget(self, request):
        widget = request.match_info["widget"]
        if widget not in WIDGETS:
            raise web.HTTPNotFound()
        return widget

    def issue(self):
        token = secrets.token_urlsafe(32)
        return self.twitch.store.digest(token), self.service.encrypt({"token": token})

    def dashboard_data(self, session):
        cid = session["user_id"]
        widgets = {}
        for widget in WIDGETS:
            row = self.store.widget(cid, widget)
            settings = self.store.settings(widget, row)
            url = None
            if row:
                try:
                    fragment = urlencode({"source": widget, "key": self.service.decrypt(row["token"])["token"]})
                    url = self.source_url + "#" + fragment
                except TwitchError:
                    pass
            statuses = {event: self.service.overlay_status.get((cid, event), "connecting")
                        for event in sorted(event_types(widget, settings))}
            widgets[widget] = {"settings": settings, "version": settings_version(cid, settings),
                               "url": url, "issued": row is not None, "events": statuses}
        account = self.twitch.store.account(cid)
        scopes = self.service.overlay_scopes(cid)
        return {
            "csrf": session["csrf"], "login": account["login"], "widgets": widgets,
            "configured": not self.service.missing,
            "needs_permission": not (OVERLAY_SCOPES - {REWARD_SCOPE}).issubset(scopes),
            "reward_permission": REWARD_SCOPE in scopes,
            "sounds": self.store.sound_names(cid),
            "bot_ready": bool(self.twitch.store.account(self.service.bot_id, "bot")),
        }

    async def dashboard(self, request):
        return response(self.dashboard_data(self.twitch.session(request)))

    async def rewards(self, request):
        cid = self.twitch.session(request)["user_id"]
        if REWARD_SCOPE not in self.service.overlay_scopes(cid):
            return response({"error": "reward_permission"}, 403)
        try:
            result = await self.service.api("GET", "channel_points/custom_rewards", account=(cid, "channel"),
                                            params={"broadcaster_id": cid, "only_manageable_rewards": "false"})
        except TwitchError as exc:
            if exc.status == 401:
                return response({"error": "reward_permission"}, 403)
            if exc.status == 403:
                return response({"error": "rewards_unavailable"}, 403)
            return response({"error": "twitch_unavailable"}, 502)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return response({"error": "twitch_unavailable"}, 502)
        rewards = []
        for item in result.get("data", []):
            rid, label, cost = item.get("id"), item.get("title"), item.get("cost")
            if (isinstance(rid, str) and REWARD_ID.fullmatch(rid) and isinstance(label, str)
                    and type(cost) is int and 1 <= cost <= 1_000_000_000):
                rewards.append({"id": rid, "label": label, "cost": cost, "enabled": item.get("is_enabled") is True})
        return response({"rewards": rewards})

    async def save(self, request):
        session = self.twitch.session(request, mutate=True)
        cid, widget = session["user_id"], self.widget(request)
        try:
            settings = await read_json(request, 160_000)
            row = self.store.widget(cid, widget)
            previous = self.store.settings(widget, row)
            config = validate(widget, settings, previous)
        except (ValueError, TypeError):
            return response({"error": "invalid_overlay"}, 400)
        if outdated(request, cid, previous, config):
            return response({"error": "settings_changed"}, 409)
        if self.service.missing:
            return response({"error": "not_configured"}, 503)
        if widget == "alerts" and alert_clip_ids(config) - self.store.sound_names(cid).keys():
            return response({"error": "sound_missing"}, 400)
        token_hash, token = (row["token_hash"], row["token"]) if row else self.issue()
        self.store.save(cid, widget, config, token_hash, token)
        if event_types(widget, previous) != event_types(widget, config):
            self.service.wakeup.set()
        if widget == "chat" and any(previous[key] != config[key] for key in ("enabled", "show_badges")):
            self.service.badge_wakeup.set()
        return response(self.dashboard_data(session))

    async def rotate(self, request):
        session = self.twitch.session(request, mutate=True)
        widget, cid = self.widget(request), session["user_id"]
        if not self.store.widget(cid, widget):
            return response({"error": "source_missing"}, 404)
        if self.service.missing:
            return response({"error": "not_configured"}, 503)
        self.store.rotate(cid, widget, *self.issue())
        return response(self.dashboard_data(session))

    async def test_alert(self, request):
        session = self.twitch.session(request, mutate=True)
        cid = session["user_id"]
        try:
            data = await read_json(request, 512)
            kind = data["kind"]
            audio = validate_test_audio(data["audio"]) if "audio" in data else None
            if kind != "reward":
                name, amount = TEST_NAMES[kind]
        except (KeyError, ValueError, TypeError):
            return response({"error": "invalid_overlay"}, 400)
        row = self.store.widget(cid, "alerts")
        if not row or not row["enabled"]:
            return response({"error": "source_disabled"}, 409)
        settings = self.store.settings("alerts", row)
        if kind == "reward":
            reward_id = data.get("reward_id")
            design = settings["rewards"].get(reward_id) if isinstance(reward_id, str) else None
            if not design:
                return response({"error": "reward_alert_missing"}, 409)
            payload = {"kind": kind, "name": "Mondfuchs", "amount": design["cost"], "reward": design["label"], "reward_id": reward_id}
        else:
            design = settings["events"][kind]
            payload = {"kind": kind, "name": name, "amount": amount}
        if audio is None:
            mode = settings["sound"] if design["sound_mode"] == "inherit" else design["sound_mode"]
            audio = {"mode": mode, "clip": design["clip"] if mode == "clip" else "", "volume": settings["volume"]}
        if audio["clip"] and audio["clip"] not in self.store.sound_names(cid):
            return response({"error": "sound_missing"}, 400)
        now = time.time()
        previous = self.store.conn.execute("""
            SELECT 1 FROM twitch_overlay_events WHERE channel_id=? AND stream='test' AND created>=? LIMIT 1
            """, (cid, now - 2)).fetchone()
        if previous:
            return response({"error": "test_cooldown"}, 429)
        self.store.append(cid, "test", kind, secrets.token_urlsafe(12), "", now,
                          {**payload, "test": True, "test_audio": audio}, ("alerts",))
        return response({"ok": True})

    async def upload_sound(self, request):
        session = self.twitch.session(request, mutate=True)
        try:
            content = await request.clone(client_max_size=MAX_SOUND_BYTES + 1).read()
        except web.HTTPRequestEntityTooLarge:
            return response({"error": "sound_size"}, 413)
        except web.RequestPayloadError:
            return response({"error": "sound_format"}, 415)
        # aiohttp versions differ on whether the limit itself is still accepted.
        if len(content) > MAX_SOUND_BYTES:
            return response({"error": "sound_size"}, 413)
        mime = sound_mime(content)
        if not mime:
            return response({"error": "sound_format"}, 415)
        name = unquote(request.headers.get("X-Sound-Name", ""))
        name = "".join(char for char in name if char.isprintable() and char not in "/\\").strip()[:100] or "Alert-Sound"
        clip = secrets.token_urlsafe(18)
        keep = request.headers.get("X-Sound-Keep", "").split(",")
        if not self.store.save_sound(session["user_id"], clip, name, mime, content, keep):
            return response({"error": "sound_storage"}, 409)
        return response({"id": clip, "name": name}, 201)

    async def sound(self, request):
        clip = request.match_info["clip_id"]
        if not CLIP_ID.fullmatch(clip):
            return response({"error": "sound_missing"}, 404)
        authorization = request.headers.get("Authorization")
        if authorization is None:
            cid = self.twitch.session(request)["user_id"]
        else:
            row = self.source_for_authorization(authorization)
            if not row or row["widget"] != "alerts" or not row["enabled"]:
                return response({"error": "sound_missing"}, 404)
            cid = row["channel_id"]
            if clip not in alert_clip_ids(self.store.settings("alerts", row)) and clip not in self.store.test_clip_ids(cid):
                return response({"error": "sound_missing"}, 404)
        track = self.store.sound(cid, clip)
        if not track:
            return response({"error": "sound_missing"}, 404)
        return web.Response(body=track["content"], content_type=track["mime"],
                            headers={**PRIVATE, "X-Content-Type-Options": "nosniff"})

    async def feed(self, request):
        authorization = request.headers.get("Authorization", "")
        row = self.source_for_authorization(authorization)
        if not row:
            return response({"error": "source_missing"}, 404)
        try:
            revision, cursor = (self.counter(request.query.get(key)) for key in ("revision", "cursor"))
        except ValueError:
            return response({"error": "invalid_cursor"}, 400)
        if revision is not None and revision == row["revision"]:
            channel_widget = row["channel_id"], row["widget"]
            waiters = self.store.waiters.setdefault(channel_widget, set())
            if self.waiting >= 256 or len(waiters) >= 8:
                if not waiters:
                    self.store.waiters.pop(channel_widget)
                return web.json_response({"error": "feed_busy"}, status=429, headers={**PRIVATE, "Retry-After": "5"})
            changed = asyncio.Event()
            waiters.add(changed)
            self.waiting += 1
            try:
                await asyncio.wait_for(changed.wait(), 15)
            except asyncio.TimeoutError:
                pass
            finally:
                self.waiting -= 1
                waiters.remove(changed)
                if not waiters:
                    self.store.waiters.pop(channel_widget)
            row = self.source_for_authorization(authorization)
            if not row:
                return response({"error": "source_missing"}, 404)
            if row["revision"] == revision:
                return web.Response(status=204, headers={**PRIVATE, "X-Overlay-Version": self.version})
        result = response({"source": row["widget"], **self.store.snapshot(row, cursor, time.time())})
        # Open browser sources reload themselves when the build changes.
        result.headers["X-Overlay-Version"] = self.version
        return result

    def source_for_authorization(self, authorization):
        if not re.fullmatch(r"Bearer [a-zA-Z0-9_-]{43}", authorization):
            return None
        digest = self.twitch.store.digest(authorization[7:])
        row = self.store.conn.execute("SELECT * FROM twitch_overlay_widgets WHERE token_hash=?", (digest,)).fetchone()
        return row if row and self.twitch.store.account(row["channel_id"]) else None

    @staticmethod
    def counter(value):
        if value is None:
            return None
        if not re.fullmatch(r"[0-9]{1,16}", value) or int(value) > 2**53 - 1:
            raise ValueError("cursor")
        return int(value)
