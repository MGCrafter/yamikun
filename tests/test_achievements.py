from __future__ import annotations

from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from db import Database
from cogs.achievements import (
    ACHIEVEMENTS,
    AchievementCog,
    achievement_payload,
    can_view_achievements,
    friend_achievement_payload,
    sync_user_achievements,
)


def _achievement(key: str):
    return next(item for item in ACHIEVEMENTS if item.key == key)


def test_secret_achievement_stays_hidden_until_unlocked():
    achievement = _achievement("lucky_century")

    locked = achievement_payload(achievement, {"games": 40}, unlocked_at=None)
    unlocked = achievement_payload(achievement, {"games": 100}, unlocked_at=1234.0)

    assert locked["title"] == "Geheimes Achievement"
    assert locked["description"] == "Details werden erst nach dem Freischalten enthüllt."
    assert locked["progress"] is None
    assert locked["hint"]
    assert unlocked["title"] == "Das Haus kennt dich"
    assert unlocked["hint"] is None
    assert unlocked["progress"] == {"current": 100, "target": 100, "percent": 100}


def test_public_achievement_shows_clamped_progress():
    achievement = _achievement("first_steps")

    payload = achievement_payload(achievement, {"level": 99}, unlocked_at=None)

    assert payload["description"] == "Erreiche Level 1."
    assert payload["progress"] == {"current": 1, "target": 1, "percent": 100}


def test_database_achievement_snapshot_and_unlock_roundtrip(tmp_path):
    db = Database(str(tmp_path / "bot.db"))
    try:
        db.get_user(1, 10)
        db.update_user(1, 10, xp=500, level=5, coins=2500)
        db.record_game(1, 10, "coinflip", "win")
        db.add_card(1, 10, "card-a", 7)
        db.add_server_card_owned(1, 10, "yami-a", 3)
        assert db.send_friend_request(1, 10, 20) == "requested"
        assert db.accept_friend(1, 20, 10)
        db.add_friend_xp(1, 10, 20, 250)

        snapshot = db.achievement_snapshot(1, 10)
        assert snapshot["level"] == 5
        assert snapshot["coins"] == 2500
        assert snapshot["games"] == 1
        assert snapshot["wins"] == 1
        assert snapshot["cards"] == 7
        assert snapshot["yami_cards"] == 3
        assert snapshot["friends"] == 1
        assert snapshot["friend_xp"] == 250

        assert db.unlock_achievement(10, "first_steps", unlocked_at=42.0)
        assert not db.unlock_achievement(10, "first_steps", unlocked_at=99.0)
        assert db.get_unlocked_achievements(10) == {"first_steps": 42.0}
    finally:
        db.close()


def test_first_sync_backfills_silently_then_live_sync_reports_new_unlock(tmp_path):
    db = Database(str(tmp_path / "bot.db"))
    try:
        db.get_user(1, 10)
        db.update_user(1, 10, xp=0, level=1, coins=0)

        first = sync_user_achievements(db, 1, 10, notify_limit=1)
        assert first == []
        assert "first_steps" in db.get_unlocked_achievements(10)
        assert db.achievements_initialized(10)

        db.update_user(1, 10, xp=0, level=5, coins=0)
        newly_unlocked = sync_user_achievements(db, 1, 10, notify_limit=1)

        assert [item.key for item in newly_unlocked] == ["rising_star"]
        assert "rising_star" in db.get_unlocked_achievements(10)
    finally:
        db.close()


@pytest.mark.asyncio
async def test_achievement_notifications_command_changes_only_current_server(tmp_path):
    path = str(tmp_path / "bot.db")
    db = Database(path)
    try:
        cog = AchievementCog(SimpleNamespace(db=db))
        command = cog.achievement_notifications
        send = AsyncMock()
        interaction = SimpleNamespace(
            guild_id=1,
            permissions=discord.Permissions.none(),
            response=SimpleNamespace(send_message=send),
        )
        await command.callback(cog, interaction, "aus")
        assert db.achievement_notifications_enabled(1)
        assert "Server verwalten" in send.await_args.args[0]

        interaction.permissions = discord.Permissions(manage_guild=True)
        await command.callback(cog, interaction, "aus")
        assert db.achievement_notifications_enabled(2)
        assert "**aus**" in send.await_args.args[0]
        assert send.await_args.kwargs["ephemeral"]
    finally:
        db.close()

    db = Database(path)
    try:
        cog = AchievementCog(SimpleNamespace(db=db))
        send.reset_mock()
        await cog.achievement_notifications.callback(cog, interaction)
        assert "**aus**" in send.await_args.args[0]

        await cog.achievement_notifications.callback(cog, interaction, "an")
        assert db.achievement_notifications_enabled(1)
        assert "**an**" in send.await_args.args[0]
    finally:
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["message", "command"])
async def test_muted_achievements_unlock_without_later_notifications(event):
    db = Database(":memory:")
    try:
        cog = AchievementCog(SimpleNamespace(db=db))
        member = SimpleNamespace(id=10, bot=False, display_name="Yami")
        send = AsyncMock()
        if event == "message":
            message = SimpleNamespace(guild=SimpleNamespace(id=1), author=member, reply=send)
            dispatch = partial(cog.on_message, message)
        else:
            interaction = SimpleNamespace(guild_id=1, user=member, followup=SimpleNamespace(send=send))
            dispatch = partial(cog.on_app_command_completion, interaction, cog.achievements)

        db.get_user(1, 10)
        db.mark_achievements_initialized(10)
        db.set_achievement_notifications(1, False)
        db.update_user(1, 10, xp=0, level=5, coins=0)
        await dispatch()
        send.assert_not_awaited()
        assert set(db.get_unlocked_achievements(10)) == {"first_steps", "rising_star"}

        db.set_achievement_notifications(1, True)
        await dispatch()
        send.assert_not_awaited()

        db.update_user(1, 10, xp=0, level=10, coins=0)
        await dispatch()
        send.assert_awaited_once()
        assert "Zweistellig" in send.await_args.kwargs["embed"].description
    finally:
        db.close()


def test_achievement_visibility_is_limited_to_self_or_accepted_friends(tmp_path):
    db = Database(str(tmp_path / "bot.db"))
    try:
        assert can_view_achievements(db, 1, 10, 10)
        assert not can_view_achievements(db, 1, 10, 20)

        assert db.send_friend_request(1, 10, 20) == "requested"
        assert not can_view_achievements(db, 1, 10, 20)
        assert db.accept_friend(1, 20, 10)
        assert can_view_achievements(db, 999, 10, 20)
    finally:
        db.close()


def test_catalog_is_expanded_and_contains_many_hintable_secrets():
    secrets = [item for item in ACHIEVEMENTS if item.secret]

    assert len(ACHIEVEMENTS) >= 30
    assert len(secrets) >= 10
    assert all(item.hint for item in secrets)


def test_friend_payload_never_exposes_secret_achievements_even_when_unlocked(tmp_path):
    db = Database(str(tmp_path / "bot.db"))
    try:
        db.get_user(1, 20)
        db.unlock_achievement(20, "lucky_century", unlocked_at=1234.0)

        items = friend_achievement_payload(db, 1, 20)

        assert items
        assert all(not item["secret"] for item in items)
        assert "lucky_century" not in {item["id"] for item in items}
        assert "Das Haus kennt dich" not in {item["title"] for item in items}
    finally:
        db.close()


def test_looking_at_a_friend_does_not_swallow_the_unlock_message(tmp_path):
    db = Database(str(tmp_path / "bot.db"))
    try:
        db.get_user(1, 20)
        db.mark_achievements_initialized(20)
        db.add_coins(1, 20, 1_000)

        items = friend_achievement_payload(db, 1, 20)

        purse = next(item for item in items if item["id"] == "first_purse")
        assert not purse["unlocked"] and purse["progress"]["percent"] == 100
        assert [item.key for item in sync_user_achievements(db, 1, 20, notify_limit=1)] == ["first_purse"]
    finally:
        db.close()


def test_friend_view_still_backfills_members_from_before_the_achievements(tmp_path):
    db = Database(str(tmp_path / "bot.db"))
    try:
        db.add_coins(1, 20, 1_000)

        items = friend_achievement_payload(db, 1, 20)

        assert next(item for item in items if item["id"] == "first_purse")["unlocked"]
    finally:
        db.close()
