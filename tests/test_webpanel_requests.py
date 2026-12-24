"""Ungewöhnliche, aber mögliche Eingaben im WebPanel: klare 400er statt 500er."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from yarl import URL

import cogs.tickets
from test_access_control import Role, db, panel, post  # noqa: F401

FORMS = {
    "cards/add", "cards/replace", "yami/add", "yami/replace", "welcome/upload", "boost/upload",
    "botprofile/avatar", "announce/send", "announce/edit",
}
HUGE = "9" * 25


def json_routes(client):
    for route in client.app.router.routes():
        path = route.resource.canonical if route.resource else ""
        if route.method == "POST" and path.startswith("/api/") and path.split("/", 4)[-1] not in FORMS:
            yield path.replace("{gid}", "111")


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["", "{bad", "[1]", "null", '"text"', "[" * 100_000, '{"message": "\\ud83d"}'])
async def test_json_routes_reject_bodies_that_are_no_json_object(panel, body):
    routes = list(json_routes(panel.client))
    assert len(routes) > 30
    for path in routes:
        response = await panel.client.post(
            path, data=body, headers={**panel.client.csrf, "Content-Type": "application/json"})
        assert (response.status, (await response.json())["error"]) == (400, "bad_request"), path


@pytest.mark.asyncio
@pytest.mark.parametrize("path,data", [
    ("channel", {"channel_id": HUGE}),
    ("channel", {"channel_id": "²"}),
    ("channel", {"channel_id": "abc"}),
    ("welcome", {"enabled": True, "channel_id": HUGE}),
    ("boost", {"enabled": True, "channel_id": HUGE}),
    ("levelup", {"channel_id": HUGE}),
    ("audit/channel", {"channel_id": HUGE}),
    ("twitch", {"enabled": False, "mention_role_id": HUGE}),
    ("tickets/config", {"support_role_id": HUGE}),
    ("tickets/config", {"log_channel_id": "²"}),
    ("tickets/category/remove", {"id": int(HUGE)}),
    ("reactionroles/delete", {"message_id": HUGE, "emoji": "x"}),
    ("reactionroles/add", {"channel_id": "²", "message_id": "1", "role_id": "5", "emoji": "x"}),
    ("announce/delete", {"id": HUGE}),
    ("economy/coins", {"user_id": HUGE, "amount": 5}),
    ("inventory/remove", {"user_id": HUGE, "card_id": "x"}),
])
async def test_impossible_ids_are_rejected(panel, path, data):
    status, body = await post(panel, path, data)
    assert (status, body["error"]) == (400, "bad_id")


@pytest.mark.asyncio
@pytest.mark.parametrize("path,data", [
    ("automod", {"honeypot_delete_seconds": "abc"}),
    ("automod", {"honeypot_channel_ids": 5}),
    ("automod", {"exempt_role_ids": {"5": 1}}),
    ("autoroles", {"role_ids": 5}),
])
async def test_wrong_value_types_are_rejected(panel, path, data):
    status, body = await post(panel, path, data)
    assert (status, body["error"]) == (400, "bad_request")


@pytest.mark.asyncio
async def test_other_odd_values_do_not_crash(panel):
    status, _ = await post(panel, "games/add", {"game": "x", "interval": "--5", "cap": "²"})
    assert status == 200 and panel.cog.db.list_reward_games_full(111)[0][1:3] == (30, 12)
    response = await panel.client.get(f"/api/g/111/inventory/user/{HUGE}")
    assert (response.status, (await response.json())["error"]) == (400, "bad_user")


@pytest.mark.asyncio
@pytest.mark.parametrize("gid", ["+111", "1_11", "%20111", "%D9%A1%D9%A1%D9%A1"])
async def test_other_spellings_of_a_server_id_do_not_skip_the_live_permission_check(panel, gid):
    panel.member.guild_permissions = discord.Permissions()
    for area in ("g", "u"):
        path = "audit" if area == "g" else "dashboard"
        panel.guild.members.clear()
        panel.cog._member_cache.clear()
        response = await panel.client.get(URL(f"/api/{area}/{gid}/{path}", encoded=True))
        assert (response.status, (await response.json())["error"]) == (400, "bad_guild")


@pytest.mark.asyncio
async def test_null_means_empty_instead_of_the_word_none(panel):
    db = panel.cog.db
    await post(panel, "welcome", {"enabled": False, "channel_id": None, "message": None})
    await post(panel, "levelup", {"channel_id": None, "message": None})
    await post(panel, "tickets/config", {"title": None, "text": None})
    assert db.get_welcome(111)["message"] is None and db.get_levelup_config(111)["message"] is None
    assert db.get_ticket_config(111)["title"] == db.DEFAULT_TICKET_TITLE
    assert (await post(panel, "games/add", {"game": None}))[0] == 400
    assert (await post(panel, "cards/rename", {"card_id": "x", "newname": None}))[0] == 400
    assert (await post(panel, "welcome/image", {"url": None}))[0] == 200
    assert db.list_reward_games(111) == []


@pytest.mark.asyncio
async def test_twitch_live_can_be_switched_off_after_its_channel_was_deleted(panel):
    db = panel.cog.db
    db.set_twitch_config(111, True, "streamer", 999, "Live", 888)
    saved = await (await panel.client.get("/api/g/111/twitch")).json()
    fields = {key: saved[key] for key in ("login", "channel_id", "message", "mention_role_id")}
    status, body = await post(panel, "twitch", {"enabled": True, **fields})
    assert (status, body["error"]) == (400, "twitch_config")
    assert (await post(panel, "twitch", {"enabled": False, **fields}))[0] == 200
    config = db.get_twitch_config(111)
    assert (config["enabled"], config["login"], config["channel_id"], config["mention_role_id"]) == (
        False, "streamer", None, None)


@pytest.mark.asyncio
async def test_twitch_live_forgets_a_deleted_role_but_keeps_a_valid_one(panel):
    fields = {"enabled": True, "login": "streamer", "channel_id": "7", "message": ""}
    assert (await post(panel, "twitch", {**fields, "mention_role_id": "888"}))[0] == 200
    assert panel.cog.db.get_twitch_config(111)["mention_role_id"] is None
    assert (await post(panel, "twitch", {**fields, "mention_role_id": "5"}))[0] == 200
    assert panel.cog.db.get_twitch_config(111)["mention_role_id"] == 5


@pytest.mark.asyncio
async def test_bot_profile_shows_the_current_nickname(panel):
    panel.bot.user = None
    panel.cog.db.set_bot_nick(111, "Alt")
    panel.guild.me.nick = None
    assert (await (await panel.client.get("/api/g/111/botprofile")).json())["nick"] == ""
    panel.guild.me.nick = "Neu"
    assert (await (await panel.client.get("/api/g/111/botprofile")).json())["nick"] == "Neu"


@pytest.mark.asyncio
async def test_automod_page_offers_managed_roles_but_never_everyone(panel):
    panel.guild.roles += [Role(6, 6, managed=True), Role(111, 0, default=True)]
    panel.guild.premium_subscriber_role = None
    panel.guild.emojis = []
    roles = {role["id"] for role in (await (await panel.client.get("/api/g/111/automod")).json())["roles"]}
    assert "6" in roles and "111" not in roles
    page = await (await panel.client.get("/api/g/111/reactionroles")).json()
    assert "6" not in {role["id"] for role in page["requirement_roles"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("status,code,expected", [
    (400, 10014, "invalid_emoji"), (400, 30010, "too_many_reactions"), (400, 50083, "thread_archived"),
    (400, 50035, "reaction_rejected"), (503, 0, "discord_busy"),
    # Der Code zählt, auch wenn der Status nach fehlenden Rechten oder falscher ID klingt.
    (403, 30010, "too_many_reactions"), (404, 10014, "invalid_emoji"),
    (403, 50013, "forbidden_reaction"), (404, 10008, "message_not_found"),
])
async def test_reaction_role_names_the_real_reason(panel, status, code, expected):
    kind = {403: discord.Forbidden, 404: discord.NotFound}.get(status, discord.HTTPException)
    error = kind(SimpleNamespace(status=status, reason=""), {"code": code, "message": ""})
    panel.bot.cogs["ReactionRolesCog"] = SimpleNamespace(bind=AsyncMock(side_effect=error))
    body = {"channel_id": "7", "message_id": "8", "emoji": "🎮", "role_id": "5"}
    assert (await post(panel, "reactionroles/add", body))[1]["error"] == expected
    texts = (Path(__file__).parents[1] / "frontend/src/lib/api.ts").read_text(encoding="utf-8")
    assert f"\n  {expected}: " in texts


@pytest.mark.asyncio
async def test_booster_emojis_must_fit_into_a_title(panel):
    longest = f"<a:{'n' * 32}:{'9' * 20}>"
    assert (await post(panel, "games/add", {"game": "x", "emoji": longest}))[0] == 200
    status, body = await post(panel, "games/add", {"game": "y", "emoji": "e" * 101})
    assert (status, body["error"]) == (400, "too_long")
    assert [row[3] for row in panel.cog.db.list_reward_games_full(111)] == [longest]


# --- Tickets und Voice ----------------------------------------------------------

@pytest.mark.asyncio
async def test_ticket_topics_only_store_emojis_discord_accepts(panel, monkeypatch):
    def normalize(raw):
        if raw == ":ticket:":
            raise ValueError(raw)
        return raw.replace("\N{VARIATION SELECTOR-16}", "") or None

    monkeypatch.setattr(cogs.tickets, "normalize_category_emoji", normalize, raising=False)
    status, body = await post(panel, "tickets/category/add", {"label": "Hilfe", "emoji": ":ticket:"})
    assert (status, body["error"]) == (400, "invalid_emoji")
    assert panel.cog.db.list_ticket_categories(111) == []
    for emoji in ("❤️", "", None):
        assert (await post(panel, "tickets/category/add", {"label": "Hilfe", "emoji": emoji}))[0] == 200
    assert [topic["emoji"] for topic in panel.cog.db.list_ticket_categories(111)] == ["❤", None, None]


@pytest.mark.asyncio
@pytest.mark.parametrize("error,expected", [
    (discord.HTTPException, (400, "send_failed")), (discord.Forbidden, (403, "forbidden_channel")),
])
async def test_ticket_panel_reports_a_rejected_message(panel, error, expected):
    channel = Mock(spec=discord.TextChannel, id=8)
    panel.guild.channels[8] = channel
    failure = error(SimpleNamespace(status=400, reason="Bad Request"), "Invalid Form Body")
    panel.bot.cogs["TicketCog"] = SimpleNamespace(post_panel=AsyncMock(side_effect=failure))
    status, body = await post(panel, "tickets/panel", {"channel_id": "8"})
    assert (status, body["error"]) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("extra,expected", [({}, {}), ({"create_lobby": False}, {}), ({"create_lobby": True}, {"create_lobby": True})])
async def test_voice_only_creates_a_new_lobby_when_asked(panel, extra, expected):
    setup = AsyncMock(return_value=(SimpleNamespace(id=1), SimpleNamespace(id=2)))
    panel.member.guild_permissions = discord.Permissions(manage_guild=True, manage_channels=True)
    panel.bot.cogs["VoiceMasterCog"] = SimpleNamespace(ensure_voice_setup=setup)
    assert (await post(panel, "voice", {"enabled": True, "lobby_name": "Neu", **extra}))[0] == 200
    options = setup.await_args.kwargs
    assert {key: value for key, value in options.items() if key == "create_lobby"} == expected
