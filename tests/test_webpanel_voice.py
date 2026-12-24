from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import aiohttp
import discord
import pytest

from cogs.webpanel import WebPanelCog
from discord_stubs import http_error


def admin(uid):
    return SimpleNamespace(id=uid, guild_permissions=SimpleNamespace(manage_channels=True))


class FakeRequest:
    def __init__(self, payload: dict):
        self.payload = payload

    async def json(self) -> dict:
        return self.payload


class FakeVoiceCog:
    def __init__(self) -> None:
        self.calls = []

    async def ensure_voice_setup(self, guild, **kwargs):
        self.calls.append((guild, kwargs))
        return SimpleNamespace(id=10), SimpleNamespace(id=20)


@pytest.mark.asyncio
async def test_webpanel_can_enable_and_configure_join_to_create():
    voice = FakeVoiceCog()
    guild = SimpleNamespace(id=123, get_member=admin, get_channel=lambda _cid: None)
    saved = []
    db = SimpleNamespace(
        get_voice_config=lambda _gid: {"enabled": False, "lobby_id": None, "category_id": None},
        set_voice_config=lambda *args, **kwargs: saved.append((args, kwargs)),
    )
    bot = SimpleNamespace(
        get_guild=lambda gid: guild if gid == 123 else None,
        get_cog=lambda name: voice if name == "VoiceMasterCog" else None,
    )
    cog = cast(Any, WebPanelCog.__new__(WebPanelCog))
    cog.bot = bot
    cog.db = db
    cog._require_guild_api = lambda _request: ({"user_id": 7, "username": "Jessy"}, 123)
    cog._check_csrf = lambda *_args, **_kwargs: None

    response = await cog.api_voice_save(FakeRequest({
        "enabled": True,
        "category_id": None,
        "lobby_name": "➕ Gaming Lounge erstellen",
    }))

    assert response.status == 200
    assert json.loads(response.text) == {"ok": True, "lobby_id": "20"}
    assert len(voice.calls) == 1
    called_guild, kwargs = voice.calls[0]
    assert called_guild is guild
    assert kwargs.pop("actor").id == 7
    assert kwargs == {
        "actor_label": "WebPanel: Jessy",
        "category_id": None,
        "lobby_id": None,
        "lobby_name": "➕ Gaming Lounge erstellen",
    }
    assert saved == []  # Der Voice-Cog speichert erst nach erfolgreicher Discord-Erstellung.


@pytest.mark.asyncio
async def test_webpanel_can_disable_voice_without_deleting_existing_lobby():
    guild = SimpleNamespace(id=123, get_member=admin, get_channel=lambda _cid: None)
    saved = []
    db = SimpleNamespace(
        get_voice_config=lambda _gid: {"enabled": True, "lobby_id": 20, "category_id": 10},
        set_voice_config=lambda *args, **kwargs: saved.append((args, kwargs)),
    )
    bot = SimpleNamespace(get_guild=lambda _gid: guild, get_cog=lambda _name: None)
    cog = cast(Any, WebPanelCog.__new__(WebPanelCog))
    cog.bot = bot
    cog.db = db
    cog._require_guild_api = lambda _request: ({"user_id": 7, "username": "Jessy"}, 123)
    cog._check_csrf = lambda *_args, **_kwargs: None

    response = await cog.api_voice_save(FakeRequest({"enabled": False, "delete_lobby": False}))

    assert response.status == 200
    assert saved == [((123,), {"enabled": False, "lobby_id": 20, "category_id": 10})]


@pytest.mark.asyncio
async def test_webpanel_can_use_an_existing_voice_channel(monkeypatch):
    class ExistingVoiceChannel:
        def __init__(self, channel_id: int) -> None:
            self.id = channel_id

    monkeypatch.setattr("cogs.webpanel.discord.VoiceChannel", ExistingVoiceChannel)
    voice = FakeVoiceCog()
    existing = ExistingVoiceChannel(77)
    guild = SimpleNamespace(id=123, get_member=admin, get_channel=lambda cid: existing if cid == 77 else None)
    db = SimpleNamespace(
        get_voice_config=lambda _gid: {"enabled": False, "lobby_id": None, "category_id": None},
    )
    bot = SimpleNamespace(
        get_guild=lambda gid: guild if gid == 123 else None,
        get_cog=lambda name: voice if name == "VoiceMasterCog" else None,
    )
    cog = cast(Any, WebPanelCog.__new__(WebPanelCog))
    cog.bot = bot
    cog.db = db
    cog._require_guild_api = lambda _request: ({"user_id": 7, "username": "Jessy"}, 123)
    cog._check_csrf = lambda *_args, **_kwargs: None

    response = await cog.api_voice_save(FakeRequest({
        "enabled": True,
        "category_id": None,
        "lobby_id": "77",
        "lobby_name": None,
    }))

    assert response.status == 200
    assert voice.calls[0][1].pop("actor").id == 7
    assert voice.calls[0][1] == {
        "actor_label": "WebPanel: Jessy",
        "category_id": None,
        "lobby_id": 77,
        "lobby_name": None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("error, reported", [
    (http_error(403, discord.Forbidden), "bot_missing_voice_permissions"),
    (http_error(503), "discord_voice_disable_failed"),
    (aiohttp.ServerDisconnectedError(), "discord_voice_disable_failed"),
    (http_error(404, discord.NotFound), None),
])
async def test_disabling_works_even_if_the_lobby_cannot_be_deleted(monkeypatch, error, reported):
    class Lobby:
        id = 20
        permissions_for = Mock(return_value=discord.Permissions(view_channel=True, manage_channels=True))

        async def delete(self, *, reason):
            raise error

    monkeypatch.setattr("cogs.webpanel.discord.VoiceChannel", Lobby)
    guild = SimpleNamespace(id=123, get_member=admin, get_channel=lambda _cid: Lobby())
    saved = []
    cog = cast(Any, WebPanelCog.__new__(WebPanelCog))
    cog.bot = SimpleNamespace(get_guild=lambda _gid: guild, get_cog=lambda _name: None)
    cog.db = SimpleNamespace(
        get_voice_config=lambda _gid: {"enabled": True, "lobby_id": 20, "category_id": 10},
        set_voice_config=lambda *args, **kwargs: saved.append((args, kwargs)),
    )
    cog._require_guild_api = lambda _request: ({"user_id": 7, "username": "Jessy"}, 123)
    cog._check_csrf = lambda *_args, **_kwargs: None

    response = await cog.api_voice_save(FakeRequest({"enabled": False, "delete_lobby": True}))
    # Kein Fehlerstatus: Das Panel würde sonst weiter „Aktiv“ anzeigen.
    assert response.status == 200
    assert json.loads(response.text) == {"ok": True, **({"lobby_error": reported} if reported else {})}
    assert saved[0] == ((123,), {"enabled": False, "lobby_id": 20, "category_id": 10})
    assert saved[-1][1]["lobby_id"] == (20 if reported else None)
