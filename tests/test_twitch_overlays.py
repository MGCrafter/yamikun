from __future__ import annotations

import asyncio
import hmac
import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from cryptography.fernet import Fernet

from db import Database
from twitch_chat.overlays import DEFAULTS, OVERLAY_SCOPES, event_condition
from twitch_chat.store import DEFAULTS as CHAT_DEFAULTS
from webpanel.twitch_chat import SESSION, TwitchChatPanel

CSRF = {"X-CSRF-Token": "test-csrf"}


@pytest_asyncio.fixture
async def panel_client(tmp_path, monkeypatch):
    for key, value in {
        "TWITCH_CHAT_ENABLED": "1", "TWITCH_CLIENT_ID": "test-app", "TWITCH_CLIENT_SECRET": "test-secret",
        "TWITCH_BOT_USER_ID": "999", "TWITCH_EVENTSUB_SECRET": "test" * 10,
        "TWITCH_TOKEN_KEY": Fernet.generate_key().decode(),
    }.items():
        monkeypatch.setenv(key, value)
    db = Database(str(tmp_path / "overlay.db"))
    panel = TwitchChatPanel(SimpleNamespace(db=db, base_url="https://example.test", _session=lambda _: None))
    for uid in ("100", "200"):
        panel.store.save_account(uid, "channel", "yami" + uid, "Yami", panel.service.encrypt({"scope": list(OVERLAY_SCOPES)}))
        with db.conn:
            db.conn.execute("INSERT INTO twitch_chat_sessions VALUES(?,?,?,?)",
                            (panel.store.digest(uid), uid, CSRF["X-CSRF-Token"], time.time() + 3600))
    app = web.Application()
    panel.register(app)
    try:
        async with TestClient(TestServer(app)) as client:
            yield panel, client
    finally:
        db.close()


async def setup_source(client, source, **changes):
    response = await client.post("/api/twitch/overlays/" + source, headers=CSRF,
                                 json={**DEFAULTS[source], "enabled": True, **changes})
    assert response.status == 200
    url = (await response.json())["widgets"][source]["url"]
    key = parse_qs(urlsplit(url).fragment)["key"][0]
    return {"Authorization": f"Bearer {key}"}


async def webhook(panel, client, event_type, payload, delivery, cid="100"):
    target = "to_broadcaster_user_id" if event_type == "channel.raid" else "broadcaster_user_id"
    raw = json.dumps({
        "subscription": {"type": event_type, "version": "2" if event_type == "channel.follow" else "1",
                         "condition": event_condition(event_type, cid, "999")},
        "event": {target: cid, **payload},
    }).encode()
    stamp = datetime.now(timezone.utc).isoformat()
    signature = hmac.new(panel.service.secret.encode(), (delivery + stamp).encode() + raw, "sha256").hexdigest()
    response = await client.post("/twitch/eventsub", data=raw, headers={
        "Twitch-Eventsub-Message-Type": "notification", "Twitch-Eventsub-Message-Id": delivery,
        "Twitch-Eventsub-Message-Timestamp": stamp, "Twitch-Eventsub-Message-Signature": f"sha256={signature}",
    })
    assert response.status == 204


@pytest.mark.asyncio
async def test_overlay_url_is_owner_only_read_only_and_revocable(panel_client):
    panel, client = panel_client
    assert (await client.get("/api/twitch/overlays")).status == 401
    client.session.cookie_jar.update_cookies({SESSION: "100"})
    assert (await client.post("/api/twitch/overlays/alerts", json={})).status == 403
    assert (await client.post("/api/twitch/overlays/alerts", headers=CSRF,
                              json={**DEFAULTS["alerts"], "width": 10})).status == 400
    headers = await setup_source(client, "alerts")
    row = panel.service.overlays.widget("100", "alerts")
    key = headers["Authorization"].split()[1]
    assert key not in row["token"] and key not in row["token_hash"]
    assert (await client.get("/api/overlay/feed")).status == 404
    feed = await client.get("/api/overlay/feed", headers=headers)
    assert feed.headers["Cache-Control"] == "no-store"
    assert (await feed.json())["source"] == "alerts"
    assert await setup_source(client, "alerts", accent="#abcded") == headers
    edited = await (await client.get("/api/overlay/feed", headers=headers)).json()
    assert edited["settings"]["accent"] == "#abcded"

    client.session.cookie_jar.update_cookies({SESSION: "200"})
    dashboard = await (await client.get("/api/twitch/overlays")).json()
    assert not dashboard["widgets"]["alerts"]["url"]
    assert (await client.post("/api/twitch/overlays/alerts/rotate", headers=CSRF)).status == 404

    client.session.cookie_jar.update_cookies({SESSION: "100"})
    assert (await client.post("/api/twitch/overlays/alerts/rotate", headers=CSRF)).status == 200
    assert (await client.get("/api/overlay/feed", headers=headers)).status == 404


@pytest.mark.asyncio
async def test_alert_feed_wakes_on_events_and_filters_replays_and_tests(panel_client):
    panel, client = panel_client
    client.session.cookie_jar.update_cookies({SESSION: "100"})
    alerts = await setup_source(client, "alerts")
    activity = await setup_source(client, "activity")
    initial = await (await client.get("/api/overlay/feed", headers=alerts)).json()
    pending = asyncio.create_task(client.get("/api/overlay/feed", headers=alerts,
                                            params={"revision": initial["revision"], "cursor": initial["cursor"]}))
    await webhook(panel, client, "channel.follow", {"user_name": "Luna"}, "follow-1")
    await webhook(panel, client, "channel.follow", {"user_name": "Luna"}, "follow-1")
    await webhook(panel, client, "channel.follow", {"user_name": "Kuro"}, "other-channel", cid="200")
    feed = await (await asyncio.wait_for(pending, 2)).json()
    assert [(event["kind"], event["name"]) for event in feed["events"]] == [("follow", "Luna")]
    assert (await client.post("/api/twitch/overlays/alerts/test", json={"kind": "gift"}, headers=CSRF)).status == 200
    await webhook(panel, client, "channel.subscribe", {"user_name": "Empfänger", "is_gift": True}, "gift-recipient")
    await webhook(panel, client, "channel.subscription.gift", {"is_anonymous": True, "total": 5}, "gift-1")
    await webhook(panel, client, "channel.raid", {"from_broadcaster_user_name": "Noctis", "viewers": 12}, "raid-1")
    next_feed = await (await client.get("/api/overlay/feed", headers=alerts, params={"cursor": feed["cursor"]})).json()
    assert [(item["kind"], item["amount"]) for item in next_feed["events"]] == [("gift", 5), ("gift", 5), ("raid", 12)]
    assert next_feed["events"][0]["test"]
    assert next_feed["events"][1]["name"] == "Anonym"
    assert not (await (await client.get("/api/overlay/feed", headers=alerts)).json())["events"]
    activity_feed = await (await client.get("/api/overlay/feed", headers=activity)).json()
    assert [item["kind"] for item in activity_feed["events"]] == ["raid", "gift", "follow"]
    assert not any(item.get("test") for item in activity_feed["events"])


@pytest.mark.asyncio
async def test_chat_overlay_filters_link_codes_and_moderation_including_out_of_order_events(panel_client):
    panel, client = panel_client
    client.session.cookie_jar.update_cookies({SESSION: "100"})
    source = await setup_source(client, "chat", hide_commands=False)

    async def message(mid, text, actor="77", **changes):
        await webhook(panel, client, "channel.chat.message", {
            "message_id": mid, "chatter_user_id": actor, "chatter_user_login": "luna", "message": {"text": text}, **changes,
        }, "delivery-" + mid)

    await webhook(panel, client, "channel.chat.message_delete", {"message_id": "hidden", "target_user_id": "77"}, "delete-1")
    await message("hidden", "Diese Nachricht kommt verspätet an")
    await message("private", "!link one-time-code")
    await message("shared", "Anderer Kanal", source_broadcaster_user_id="123")
    await message("yami", "Botantwort", actor="999")
    await message("first", "Hallo")
    feed = await (await client.get("/api/overlay/feed", headers=source)).json()
    assert [item["parts"] for item in feed["events"]] == [[{"text": "Hallo"}]]
    await webhook(panel, client, "channel.chat.clear_user_messages", {"target_user_id": "77"}, "clear-user")
    await message("second", "Nach dem Timeout")
    await message("third", "Noch eine Nachricht", actor="88")
    await webhook(panel, client, "channel.chat.message_delete", {"message_id": "third", "target_user_id": "88"}, "delete-2")
    feed = await (await client.get("/api/overlay/feed", headers=source)).json()
    assert [item["parts"] for item in feed["events"]] == [[{"text": "Nach dem Timeout"}]]
    await webhook(panel, client, "channel.chat.clear", {}, "clear-chat")
    assert not (await (await client.get("/api/overlay/feed", headers=source)).json())["events"]

    panel.store.configure("100", True, {**CHAT_DEFAULTS, "automod_enabled": True, "blocked_words": ["gesperrt"]})
    await message("blocked", "gesperrt")
    await message("clean", "Alles gut")
    assert not (await (await client.get("/api/overlay/feed", headers=source)).json())["events"]
    worker = asyncio.create_task(panel.service.process())
    try:
        await asyncio.sleep(.05)
        feed = await (await client.get("/api/overlay/feed", headers=source)).json()
        assert [item["parts"] for item in feed["events"]] == [[{"text": "Alles gut"}]]
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_overlay_eventsub_shares_chat_subscription_and_respects_channel_grants(panel_client):
    panel, client = panel_client
    client.session.cookie_jar.update_cookies({SESSION: "100"})
    await setup_source(client, "alerts")
    await setup_source(client, "chat")
    service = panel.service
    panel.store.save_account("999", "bot", "yami", "Yami", service.encrypt({}))
    panel.store.save_account("100", "channel", "streamer", "Streamer", service.encrypt({"scope": ["moderator:read:followers"]}))
    service.user_token = AsyncMock(return_value="test-access")
    callback = service.base_url + "/twitch/eventsub"
    current = [
        {"id": "keep", "type": "channel.chat.message", "status": "enabled",
         "condition": event_condition("channel.chat.message", "100", "999"), "transport": {"callback": callback}},
        {"id": "unrelated", "type": "channel.raid", "status": "enabled", "version": "1",
         "condition": {"from_broadcaster_user_id": "100", "to_broadcaster_user_id": ""}, "transport": {"callback": callback}},
    ]
    service.api = AsyncMock(return_value={"data": current})
    await service.reconcile()
    requests = [item.kwargs["json"] for item in service.api.await_args_list if item.args[0] == "POST"]
    assert {item["type"] for item in requests} == {
        "channel.follow", "channel.raid", "channel.chat.clear", "channel.chat.clear_user_messages", "channel.chat.message_delete",
    }
    assert not [item for item in service.api.await_args_list if item.args[0] == "DELETE"]
    follow = next(item for item in requests if item["type"] == "channel.follow")
    assert follow["version"] == "2" and follow["condition"]["moderator_user_id"] == "100"
    assert service.overlay_status[("100", "channel.chat.message")] == "connected"
    assert service.overlay_status[("100", "channel.cheer")] == "permission"
    assert not panel.store.channel("100")["enabled"]
