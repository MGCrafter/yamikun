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
from twitch_chat.overlays import (
    DEFAULTS, OVERLAY_SCOPES, REWARD_EVENT, REWARD_SCOPE, badge_images, chat_payload, event_condition,
)
from twitch_chat.service import SCOPES, TwitchError
from twitch_chat.store import DEFAULTS as CHAT_DEFAULTS
from webpanel import overlays as overlay_panel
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
async def test_overlay_settings_based_on_an_outdated_page_are_refused(panel_client):
    panel, client = panel_client
    client.session.cookie_jar.update_cookies({SESSION: "100"})
    opened = (await (await client.get("/api/twitch/overlays")).json())["widgets"]

    async def save(source, version, **changes):
        response = await client.post("/api/twitch/overlays/" + source, json={**DEFAULTS[source], **changes},
                                     headers={**CSRF, "X-Settings-Version": version})
        return response.status, await response.json()

    status, first = await save("chat", opened["chat"]["version"], limit=12)
    assert status == 200
    row = tuple(panel.service.overlays.widget("100", "chat"))
    assert await save("chat", opened["chat"]["version"], duration=90) == (409, {"error": "settings_changed"})
    assert tuple(panel.service.overlays.widget("100", "chat")) == row
    # The answer to the first save got lost: sending the same input again overwrites nothing.
    status, again = await save("chat", opened["chat"]["version"], limit=12)
    assert status == 200 and again["widgets"]["chat"]["version"] == first["widgets"]["chat"]["version"]
    # Renewing the URL or saving another source does not outdate the chat settings.
    await client.post("/api/twitch/overlays/chat/rotate", headers=CSRF)
    assert (await save("activity", opened["activity"]["version"], limit=5))[0] == 200
    dashboard = (await (await client.get("/api/twitch/overlays")).json())["widgets"]["chat"]
    assert dashboard["version"] == first["widgets"]["chat"]["version"]
    status, second = await save("chat", dashboard["version"], limit=12, duration=90)
    assert status == 200
    settings = second["widgets"]["chat"]["settings"]
    assert (settings["limit"], settings["duration"]) == (12, 90)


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
async def test_a_burst_reaches_the_source_completely_but_old_alerts_do_not(panel_client):
    panel, client = panel_client
    client.session.cookie_jar.update_cookies({SESSION: "100"})
    alerts = await setup_source(client, "alerts")
    store, now = panel.service.overlays, time.time()
    with panel.store.conn:
        panel.store.conn.execute("UPDATE twitch_overlay_widgets SET enabled_since=0")
    for index in range(-1, 300):
        store.append("100", "activity", "follow", f"follow-{index}", "", now - 91 if index < 0 else now,
                     {"kind": "follow", "name": f"Fan{index}", "amount": 1}, ("alerts",))
        if index == 24:
            feed = await (await client.get("/api/overlay/feed", headers=alerts, params={"cursor": 0})).json()
            assert [item["name"] for item in feed["events"]] == [f"Fan{fan}" for fan in range(25)]
    feed = await (await client.get("/api/overlay/feed", headers=alerts, params={"cursor": 0})).json()
    assert [item["name"] for item in feed["events"]] == [f"Fan{fan}" for fan in range(180, 300)]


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


def badge_set(set_id, version, title):
    return {"set_id": set_id, "versions": [
        {"id": version, "title": title, "image_url_2x": f"https://static-cdn.jtvnw.net/{title}.png"},
    ]}


async def vip_message(panel, client):
    await webhook(panel, client, "channel.chat.message", {
        "message_id": "vip-message", "chatter_user_id": "77", "chatter_user_login": "luna",
        "message": {"text": "Hallo"}, "badges": [{"set_id": "vip", "id": "1"}],
    }, "delivery-vip")


async def shown_badges(client, source):
    feed = await (await client.get("/api/overlay/feed", headers=source)).json()
    return [badge["title"] for event in feed["events"] for badge in event.get("badges", [])]


async def eventually(check, expected):
    async with asyncio.timeout(3):
        while await check() != expected:
            await asyncio.sleep(.02)


@pytest.mark.asyncio
async def test_badges_load_and_react_to_the_toggle_while_the_eventsub_sync_fails(panel_client):
    panel, client = panel_client
    client.session.cookie_jar.update_cookies({SESSION: "100"})
    source = await setup_source(client, "chat")
    await vip_message(panel, client)
    service = panel.service

    async def api(method, path, **kwargs):
        if path == "chat/badges/global":
            return {"data": [badge_set("vip", "1", "VIP")]}
        if path == "chat/badges":
            return {"data": []}
        raise TwitchError("twitch_503", 503)

    service.api, service.user_token = api, AsyncMock(return_value="test-access")
    await service.start()
    try:
        await eventually(lambda: shown_badges(client, source), ["VIP"])
        await setup_source(client, "chat", show_badges=False)
        assert await shown_badges(client, source) == []

        async def cached_channels():
            return set(service.overlays.badges)
        await eventually(cached_channels, {""})
        await setup_source(client, "chat", show_badges=True)
        await eventually(cached_channels, {"", "100"})
        assert await shown_badges(client, source) == ["VIP"]
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_a_hanging_badge_request_does_not_delay_the_eventsub_sync(panel_client):
    panel, client = panel_client
    client.session.cookie_jar.update_cookies({SESSION: "100"})
    await setup_source(client, "chat")
    service = panel.service
    badge_request, syncs = asyncio.Event(), 0

    async def api(method, path, **kwargs):
        nonlocal syncs
        if path.startswith("chat/badges"):
            badge_request.set()
            await asyncio.Event().wait()
        if method == "GET" and path == "eventsub/subscriptions":
            syncs += 1
        return {"data": []}

    async def synced_again():
        return syncs >= 2

    service.api, service.user_token = api, AsyncMock(return_value="test-access")
    await service.start()
    try:
        await asyncio.wait_for(badge_request.wait(), 3)
        service.wakeup.set()
        await eventually(synced_again, True)
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_a_finished_login_reloads_badges(panel_client):
    panel, _ = panel_client
    service = panel.service
    service.request = AsyncMock(side_effect=[
        {"access_token": "test-access", "refresh_token": "test-refresh", "expires_in": 3600},
        {"client_id": "test-app", "user_id": "100", "scopes": sorted(SCOPES["channel"])},
        {"data": [{"login": "yami100", "display_name": "Yami"}]},
    ])
    assert await service.authorize("test-code", "channel") == "100"
    assert service.badge_wakeup.is_set() and service.wakeup.is_set()


@pytest.mark.asyncio
async def test_failed_badge_refresh_keeps_images_names_the_channel_and_waits_before_retrying(panel_client, caplog):
    panel, client = panel_client
    client.session.cookie_jar.update_cookies({SESSION: "100"})
    source = await setup_source(client, "chat")
    await vip_message(panel, client)
    service, cache = panel.service, panel.service.overlays.badges
    service.api = AsyncMock(side_effect=[{"data": []}, {"data": [badge_set("vip", "1", "Kanal-VIP")]}])
    await service.refresh_overlay_badges()
    assert await shown_badges(client, source) == ["Kanal-VIP"]

    for cid, (_, images) in list(cache.items()):
        cache[cid] = (0, images)
    service.api = AsyncMock(side_effect=TwitchError("twitch_503", 503))
    await service.refresh_overlay_badges()
    assert await shown_badges(client, source) == ["Kanal-VIP"]
    assert "channel=100" in caplog.text and "channel=global" in caplog.text
    await service.refresh_overlay_badges()
    assert service.api.await_count == 2
    assert all(0 < expires - time.monotonic() <= 60 for expires, _ in cache.values())


def test_badges_use_the_sharpest_available_image():
    sizes = {f"image_url_{size}": f"https://static-cdn.jtvnw.net/{size}.png" for size in ("1x", "2x", "4x")}

    def chosen(**images):
        return badge_images({"data": [{"set_id": "vip", "versions": [{"id": "1", "title": "VIP", **images}]}]})["vip", "1"]["url"]

    assert chosen(**sizes) == sizes["image_url_4x"]
    assert chosen(**{**sizes, "image_url_4x": ""}) == sizes["image_url_2x"]
    assert chosen(image_url_1x=sizes["image_url_1x"]) == sizes["image_url_1x"]


def test_a_full_length_emote_message_keeps_every_emote():
    fragments = [{"type": "text", "text": " "} if index % 2 else {"type": "emote", "text": "LUL", "emote": {"id": "425618"}}
                 for index in range(249)]
    text = "".join(fragment["text"] for fragment in fragments)
    assert len(text) <= 500
    payload = chat_payload({"message": {"text": text, "fragments": fragments}, "chatter_user_id": "77",
                            "chatter_user_login": "luna"}, "999", "!")
    assert sum("emote" in part for part in payload["parts"]) == 125


@pytest.mark.asyncio
async def test_chat_sources_saved_before_badges_existed_stay_without_badges(panel_client):
    panel, client = panel_client
    client.session.cookie_jar.update_cookies({SESSION: "100"})
    fresh = (await (await client.get("/api/twitch/overlays")).json())["widgets"]["chat"]["settings"]
    assert fresh["show_badges"] is True
    source = await setup_source(client, "chat")
    older = {key: value for key, value in DEFAULTS["chat"].items() if key not in {"message_layout", "show_badges"}}
    older["enabled"] = True
    with panel.store.conn:
        panel.store.conn.execute("UPDATE twitch_overlay_widgets SET settings=? WHERE channel_id='100' AND widget='chat'",
                                 (json.dumps(older),))
    feed = await (await client.get("/api/overlay/feed", headers=source)).json()
    assert feed["settings"]["show_badges"] is False and feed["settings"]["message_layout"] == "compact"
    saved = await client.post("/api/twitch/overlays/chat", headers=CSRF, json=older)
    assert (await saved.json())["widgets"]["chat"]["settings"]["show_badges"] is False


@pytest.mark.asyncio
async def test_feed_names_the_current_overlay_build_even_without_changes(panel_client, monkeypatch, tmp_path):
    panel, client = panel_client
    client.session.cookie_jar.update_cookies({SESSION: "100"})
    source = await setup_source(client, "chat")
    monkeypatch.setattr(overlay_panel, "FRONTEND_DIST", tmp_path)
    builds = []
    for content in ("first", "second"):
        (tmp_path / "overlay.html").write_text(content)
        builds.append(overlay_panel.OverlayPanel(panel).version)
    assert all(builds) and builds[0] != builds[1]

    panel.overlays.version = builds[0]
    changed = await client.get("/api/overlay/feed", headers=source)
    assert changed.status == 200 and changed.headers["X-Overlay-Version"] == builds[0]
    revision = (await changed.json())["revision"]
    pending = asyncio.create_task(client.get("/api/overlay/feed", headers=source, params={"revision": revision}))
    async with asyncio.timeout(3):
        while not panel.service.overlays.waiters:
            await asyncio.sleep(.01)
    panel.service.overlays.notify("100", "chat")
    unchanged = await pending
    assert unchanged.status == 204 and unchanged.headers["X-Overlay-Version"] == builds[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("extra,status", [(0, 201), (1, 413)])
async def test_sound_upload_limit_is_exact(panel_client, extra, status):
    _, client = panel_client
    client.session.cookie_jar.update_cookies({SESSION: "100"})
    content = wave_clip().ljust(2 * 1024 * 1024 + extra, b"\x00")
    response = await client.post("/api/twitch/overlays/alerts/sounds", headers=CSRF, data=content)
    assert response.status == status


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


def with_clip(kind, clip):
    events = DEFAULTS["alerts"]["events"]
    return {**events, kind: {**events[kind], "clip": clip, "sound_mode": "clip"}}


@pytest.mark.asyncio
async def test_unused_uploads_make_room_for_a_new_sound(panel_client):
    panel, client = panel_client
    large = wave_clip().ljust(2 * 1024 * 1024, b"\x00")

    async def upload(keep=()):
        result = await client.post("/api/twitch/overlays/alerts/sounds", data=large,
                                   headers={**CSRF, "X-Sound-Keep": ",".join(keep)})
        return (await result.json()).get("id") if result.status == 201 else (result.status, await result.json())

    client.session.cookie_jar.update_cookies({SESSION: "200"})
    foreign = await upload()
    client.session.cookie_jar.update_cookies({SESSION: "100"})
    saved, tested, draft = [await upload() for _ in range(3)]
    await setup_source(client, "alerts", events=with_clip("follow", saved))
    test = {"kind": "follow", "audio": {"mode": "clip", "clip": tested, "volume": 50}}
    assert (await client.post("/api/twitch/overlays/alerts/test", headers=CSRF, json=test)).status == 200
    unused = [await upload([draft]) for _ in range(10)]
    stored = panel.service.overlays.sound_names("100").keys()
    assert stored == {saved, tested, draft, *unused[-5:]}

    # Only sounds that are still needed are left: the upload is refused and nothing is deleted.
    needed = [draft, *unused[-5:]]
    assert await upload(needed) == (409, {"error": "sound_storage"})
    assert panel.service.overlays.sound_names("100").keys() == stored
    assert panel.service.overlays.sound_names("200").keys() == {foreign}
    # Removing one of them from the open alert is enough.
    assert isinstance(await upload(needed[1:]), str)
    assert draft not in panel.service.overlays.sound_names("100")


@pytest.mark.asyncio
async def test_an_unreadable_compressed_upload_is_a_client_error(panel_client):
    _, client = panel_client
    client.session.cookie_jar.update_cookies({SESSION: "100"})
    response = await client.post("/api/twitch/overlays/alerts/sounds", data=b"not packed",
                                 headers={**CSRF, "Content-Encoding": "gzip"})
    assert response.status == 415


@pytest.mark.asyncio
async def test_many_small_uploads_stay_bounded(panel_client):
    panel, client = panel_client
    store = panel.service.overlays
    for index in range(70):
        assert store.save_sound("100", f"clip{index:020}", "Klang", "audio/wav", b"x")
    assert set(store.sound_names("100")) == {f"clip{index:020}" for index in range(6, 70)}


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
