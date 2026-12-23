from __future__ import annotations

import asyncio
import hmac
import io
import json
import time
import wave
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
from twitch_chat.overlays import DEFAULTS, OVERLAY_SCOPES, REWARD_EVENT, REWARD_SCOPE, event_condition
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
async def test_obs_test_uses_the_selected_draft_sound_without_changing_live_alerts(panel_client):
    panel, client = panel_client
    upload_path = "/api/twitch/overlays/alerts/sounds"
    test_path = "/api/twitch/overlays/alerts/test"
    client.session.cookie_jar.update_cookies({SESSION: "200"})
    upload = await client.post(upload_path, headers=CSRF, data=wave_clip())
    foreign_clip = (await upload.json())["id"]
    client.session.cookie_jar.update_cookies({SESSION: "100"})
    alerts = await setup_source(client, "alerts", sound="chime")
    chat = await setup_source(client, "chat")
    upload = await client.post(upload_path, headers=CSRF, data=wave_clip())
    draft_clip = (await upload.json())["id"]
    audio = {"mode": "clip", "volume": 72, "clip": draft_clip}
    path = "/api/overlay/sounds/" + draft_clip
    assert (await client.get(path, headers=alerts)).status == 404
    foreign = await client.post(test_path, headers=CSRF, json={"kind": "follow", "audio": {**audio, "clip": foreign_clip}})
    assert foreign.status == 400
    invalid = await client.post(test_path, headers=CSRF, json={"kind": "follow", "audio": {**audio, "volume": 101}})
    assert invalid.status == 400
    test = await client.post(test_path, headers=CSRF, json={"kind": "follow", "audio": audio})
    assert test.status == 200
    await webhook(panel, client, "channel.follow", {"user_name": "Luna"}, "live-follow")

    snapshot = await (await client.get("/api/overlay/feed", headers=alerts, params={"cursor": 0})).json()
    test_event, live_event = snapshot["events"]
    assert test_event["test"] and test_event["test_audio"] == audio
    assert "test_audio" not in live_event
    assert snapshot["settings"]["sound"] == "chime"
    assert snapshot["settings"]["events"]["follow"]["clip"] == ""
    assert (await client.get(path, headers=alerts)).status == 200
    assert (await client.get(path, headers=chat)).status == 404
    with panel.store.conn:
        panel.store.conn.execute("UPDATE twitch_overlay_events SET created=? WHERE stream='test'", (time.time() - 91,))
    assert (await client.get(path, headers=alerts)).status == 404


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
async def test_chat_layout_and_twitch_badges_round_trip_in_an_open_source(panel_client):
    panel, client = panel_client
    client.session.cookie_jar.update_cookies({SESSION: "100"})
    source = await setup_source(client, "chat", message_layout="block")
    await webhook(panel, client, "channel.chat.message", {
        "message_id": "chat-with-badges", "chatter_user_id": "77", "chatter_user_login": "luna",
        "message": {"text": "Lange Nachricht " * 12},
        "badges": [
            {"set_id": "subscriber", "id": "3", "info": "3"}, {"set_id": "vip", "id": "1"},
            {"set_id": "unknown", "id": "1"}, {"set_id": "vip", "id": "1"},
        ],
    }, "delivery-with-badges")
    before = await (await client.get("/api/overlay/feed", headers=source)).json()
    assert "badges" not in before["events"][0] and "badge_ids" not in before["events"][0]

    def image(set_id, version, title):
        return {"set_id": set_id, "versions": [
            {"id": version, "title": title, "image_url_2x": f"https://static-cdn.jtvnw.net/{title}.png"},
        ]}

    panel.service.api = AsyncMock(side_effect=[
        {"data": [image("subscriber", "3", "Global"), image("vip", "1", "VIP")]},
        {"data": [image("subscriber", "3", "Subscriber")]},
    ])
    await panel.service.refresh_overlay_badges()
    await panel.service.refresh_overlay_badges()
    assert panel.service.api.await_count == 2
    after = await (await client.get("/api/overlay/feed", headers=source, params={"revision": before["revision"]})).json()
    assert after["settings"]["message_layout"] == "block"
    assert [badge["title"] for badge in after["events"][0]["badges"]] == ["Subscriber", "VIP"]
    assert "badge_ids" not in after["events"][0]

    assert await setup_source(client, "chat", message_layout="block", show_badges=False) == source
    edited = await (await client.get("/api/overlay/feed", headers=source)).json()
    assert "badges" not in edited["events"][0]

    legacy = {key: value for key, value in DEFAULTS["chat"].items() if key not in {"message_layout", "show_badges"}}
    saved = await client.post("/api/twitch/overlays/chat", headers=CSRF, json={**legacy, "enabled": True})
    config = (await saved.json())["widgets"]["chat"]["settings"]
    assert config["message_layout"] == "block" and config["show_badges"] is False
    invalid = await client.post("/api/twitch/overlays/chat", headers=CSRF, json={**config, "message_layout": "invalid"})
    assert invalid.status == 400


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


def wave_clip():
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as track:
        track.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        track.writeframes(b"\x00\x00" * 800)
    return buffer.getvalue()


@pytest.mark.asyncio
async def test_custom_audio_is_persistent_owner_scoped_and_exposed_only_to_the_alert_source(panel_client):
    panel, client = panel_client
    upload_path = "/api/twitch/overlays/alerts/sounds"
    client.session.cookie_jar.update_cookies({SESSION: "100"})
    assert (await client.post(upload_path, data=wave_clip())).status == 403
    assert (await client.post(upload_path, headers=CSRF, data=b"<html>not an audio stream</html>")).status == 415
    assert (await client.post(upload_path, headers=CSRF, data=b"0" * (2 * 1024 * 1024 + 1))).status == 413
    upload = await client.post(upload_path, headers={**CSRF, "X-Sound-Name": "Yami-Klang.wav"}, data=wave_clip())
    assert upload.status == 201
    clip = (await upload.json())["id"]
    path = "/api/overlay/sounds/" + clip
    alerts = await setup_source(client, "alerts")
    chat = await setup_source(client, "chat")
    assert (await client.get(path, headers=alerts)).status == 404
    assert (await client.get(path)).status == 200
    config = {
        **DEFAULTS["alerts"]["events"],
        "follow": {**DEFAULTS["alerts"]["events"]["follow"], "clip": clip, "sound_mode": "clip"},
    }

    client.session.cookie_jar.update_cookies({SESSION: "200"})
    assert (await client.get(path)).status == 404
    assert (await client.post("/api/twitch/overlays/alerts", headers=CSRF, json={**DEFAULTS["alerts"], "events": config})).status == 400
    client.session.cookie_jar.update_cookies({SESSION: "100"})
    assert await setup_source(client, "alerts", events=config) == alerts
    track = await client.get(path, headers=alerts)
    assert track.content_type == "audio/wav" and await track.read() == wave_clip()
    assert track.headers["Cache-Control"] == "no-store"
    assert (await client.get(path, headers=chat)).status == 404

    older_config = {**DEFAULTS["alerts"], "enabled": True, "events": {
        kind: {key: value for key, value in design.items() if key != "sound_mode"}
        for kind, design in config.items()
    }}
    with panel.store.conn:
        panel.store.conn.execute("UPDATE twitch_overlay_widgets SET settings=? WHERE channel_id='100' AND widget='alerts'",
                                 (json.dumps(older_config),))
    migrated = await (await client.get("/api/overlay/feed", headers=alerts)).json()
    assert migrated["settings"]["events"]["follow"]["sound_mode"] == "clip"

    legacy = {key: value for key, value in DEFAULTS["alerts"].items() if key != "rewards"}
    legacy["events"] = {kind: {key: value for key, value in design.items() if key not in {"clip", "sound_mode"}}
                        for kind, design in legacy["events"].items()}
    legacy["enabled"] = True
    saved = await client.post("/api/twitch/overlays/alerts", headers=CSRF, json=legacy)
    assert (await saved.json())["widgets"]["alerts"]["settings"]["events"]["follow"]["clip"] == clip
    config["follow"]["sound_mode"] = "chime"
    assert await setup_source(client, "alerts", events=config) == alerts
    feed = await (await client.get("/api/overlay/feed", headers=alerts)).json()
    assert feed["settings"]["events"]["follow"]["sound_mode"] == "chime"
    assert feed["settings"]["events"]["follow"]["clip"] == clip
    assert feed["settings"]["events"]["sub"]["sound_mode"] == "inherit"
    await setup_source(client, "alerts")
    assert (await client.get(path, headers=alerts)).status == 404


@pytest.mark.asyncio
async def test_reward_alerts_match_selected_reward_by_id_and_skip_duplicate_redemptions(panel_client):
    panel, client = panel_client
    client.session.cookie_jar.update_cookies({SESSION: "100"})
    rid = "032e4a6c-4aef-11eb-a9f5-1f703d1f0b92"
    other = "032e4a6c-4aef-11eb-a9f5-1f703d1f0b93"
    config = {"enabled": True, "title": "{name} löst {reward} ein!", "label": "Klang", "cost": 500, "image": "", "clip": ""}
    alerts = await setup_source(client, "alerts", rewards={rid: config})
    activity = await setup_source(client, "activity")
    desired, _ = panel.service.overlay_plan(False)
    assert ("100", REWARD_EVENT) in desired
    redemption = {"id": other, "user_name": "Luna", "user_input": "private text", "status": "unfulfilled",
                  "reward": {"id": rid, "title": "Umbenannter Klang", "cost": 700}}
    await webhook(panel, client, REWARD_EVENT, {**redemption, "reward": {**redemption["reward"], "id": other}}, "unconfigured")
    await webhook(panel, client, REWARD_EVENT, {**redemption, "status": "canceled"}, "canceled")
    await webhook(panel, client, REWARD_EVENT, redemption, "reward")
    await webhook(panel, client, REWARD_EVENT, redemption, "reward-duplicate")
    test = await client.post("/api/twitch/overlays/alerts/test", json={"kind": "reward", "reward_id": rid}, headers=CSRF)
    assert test.status == 200
    feed = await (await client.get("/api/overlay/feed", headers=alerts, params={"cursor": 0})).json()
    assert [(item["kind"], item["reward"], item["amount"]) for item in feed["events"]] == [
        ("reward", "Umbenannter Klang", 700), ("reward", "Klang", 500),
    ]
    assert "private text" not in json.dumps(feed)
    assert not (await (await client.get("/api/overlay/feed", headers=activity)).json())["events"]
    await setup_source(client, "alerts", rewards={rid: {**config, "enabled": False}})
    feed = await (await client.get("/api/overlay/feed", headers=alerts, params={"cursor": 0})).json()
    assert all(item.get("test") for item in feed["events"])


@pytest.mark.asyncio
async def test_reward_catalog_requests_only_the_authenticated_channel(panel_client):
    panel, client = panel_client
    client.session.cookie_jar.update_cookies({SESSION: "100"})
    service = panel.service
    reward_id = "032e4a6c-4aef-11eb-a9f5-1f703d1f0b92"
    service.api = AsyncMock(return_value={"data": [{"id": reward_id, "title": "Klang", "cost": 500, "is_enabled": True, "prompt": "privat"}]})
    result = await client.get("/api/twitch/overlays/rewards?broadcaster_id=200")
    assert result.status == 200
    assert (await result.json())["rewards"] == [{"id": reward_id, "label": "Klang", "cost": 500, "enabled": True}]
    service.api.assert_awaited_once_with("GET", "channel_points/custom_rewards", account=("100", "channel"),
                                         params={"broadcaster_id": "100", "only_manageable_rewards": "false"})
    panel.store.save_account("100", "channel", "yami100", "Yami", service.encrypt({"scope": list(OVERLAY_SCOPES - {REWARD_SCOPE})}))
    assert (await client.get("/api/twitch/overlays/rewards")).status == 403
    assert service.api.await_count == 1
