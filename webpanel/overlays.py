"""Owner settings and the read-only OBS browser source API."""
from __future__ import annotations

import asyncio
import re
import secrets
import time
from urllib.parse import urlencode

from aiohttp import web

from twitch_chat.overlays import ALERTS, OVERLAY_SCOPES, TEST_NAMES, WIDGETS, event_types, validate
from twitch_chat.service import TwitchError

PRIVATE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def response(data, status=200):
    return web.json_response(data, status=status, headers=PRIVATE)


class OverlayPanel:
    def __init__(self, twitch):
        self.twitch = twitch
        self.service = twitch.service
        self.store = self.service.overlays
        self.waiting = 0

    def register(self, app):
        app.add_routes([
            web.get("/api/twitch/overlays", self.dashboard, allow_head=False),
            web.get("/api/overlay/feed", self.feed, allow_head=False),
            web.post("/api/twitch/overlays/{widget}", self.save),
            web.post("/api/twitch/overlays/{widget}/rotate", self.rotate),
            web.post("/api/twitch/overlays/alerts/test", self.test_alert),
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
                    url = self.service.base_url + "/overlay.html#" + fragment
                except TwitchError:
                    pass
            statuses = {event: self.service.overlay_status.get((cid, event), "connecting")
                        for event in sorted(event_types(widget, settings))}
            widgets[widget] = {"settings": settings, "url": url, "issued": row is not None, "events": statuses}
        account = self.twitch.store.account(cid)
        return {
            "csrf": session["csrf"], "login": account["login"], "widgets": widgets,
            "configured": not self.service.missing,
            "needs_permission": not OVERLAY_SCOPES.issubset(self.service.overlay_scopes(cid)),
            "bot_ready": bool(self.twitch.store.account(self.service.bot_id, "bot")),
        }

    async def dashboard(self, request):
        return response(self.dashboard_data(self.twitch.session(request)))

    async def save(self, request):
        session = self.twitch.session(request, mutate=True)
        cid, widget = session["user_id"], self.widget(request)
        try:
            config = validate(widget, await request.clone(client_max_size=16_384).json())
        except (ValueError, TypeError):
            return response({"error": "invalid_overlay"}, 400)
        if self.service.missing:
            return response({"error": "not_configured"}, 503)
        row = self.store.widget(cid, widget)
        previous = self.store.settings(widget, row)
        token_hash, token = (row["token_hash"], row["token"]) if row else self.issue()
        self.store.save(cid, widget, config, token_hash, token)
        if event_types(widget, previous) != event_types(widget, config):
            self.service.wakeup.set()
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
            data = await request.clone(client_max_size=512).json()
            kind = data["kind"]
            name, amount = TEST_NAMES[kind]
        except (KeyError, ValueError, TypeError):
            return response({"error": "invalid_overlay"}, 400)
        row = self.store.widget(cid, "alerts")
        if not row or not row["enabled"]:
            return response({"error": "source_disabled"}, 409)
        now = time.time()
        previous = self.store.conn.execute("""
            SELECT 1 FROM twitch_overlay_events WHERE channel_id=? AND stream='test' AND created>=? LIMIT 1
            """, (cid, now - 2)).fetchone()
        if previous:
            return response({"error": "test_cooldown"}, 429)
        self.store.append(cid, "test", kind, secrets.token_urlsafe(12), "", now,
                          {"kind": kind, "name": name, "amount": amount, "test": True}, ("alerts",))
        return response({"ok": True})

    async def feed(self, request):
        authorization = request.headers.get("Authorization", "")
        if not re.fullmatch(r"Bearer [a-zA-Z0-9_-]{43}", authorization):
            return response({"error": "source_missing"}, 404)
        digest = self.twitch.store.digest(authorization[7:])
        row = self.authorized_source(digest)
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
            row = self.authorized_source(digest)
            if not row:
                return response({"error": "source_missing"}, 404)
            if row["revision"] == revision:
                return web.Response(status=204, headers=PRIVATE)
        return response({"source": row["widget"], **self.store.snapshot(row, cursor, time.time())})

    def authorized_source(self, digest):
        row = self.store.conn.execute("SELECT * FROM twitch_overlay_widgets WHERE token_hash=?", (digest,)).fetchone()
        return row if row and self.twitch.store.account(row["channel_id"]) else None

    @staticmethod
    def counter(value):
        if value is None:
            return None
        if not re.fullmatch(r"[0-9]{1,16}", value) or int(value) > 2**53 - 1:
            raise ValueError("cursor")
        return int(value)
