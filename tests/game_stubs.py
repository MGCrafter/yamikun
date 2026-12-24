"""Discord-Attrappen für die Tests der Spiel-, Karten- und Economy-Cogs."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from db import Database


@pytest.fixture
def db(tmp_path):
    database = Database(str(tmp_path / "bot.db"))
    yield database
    database.close()


def http_error(status: int = 503, cls: type = discord.HTTPException) -> discord.HTTPException:
    return cls(SimpleNamespace(status=status, reason="Fehler"), {"message": "Fehler", "code": 0})


class Guild:
    def __init__(self, guild_id: int = 111) -> None:
        self.id = guild_id
        self.owner_id = 1
        self.name = f"Server {guild_id}"
        self.emojis: list[Any] = []
        self.voice_channels: list[Any] = []
        self.afk_channel = None
        self.channels: dict[int, Any] = {}
        self._members: dict[int, Any] = {}

    @property
    def members(self) -> list[Any]:
        return list(self._members.values())

    def get_member(self, user_id: int):
        return self._members.get(user_id)

    def get_channel(self, channel_id: int):
        return self.channels.get(channel_id)


class Member:
    def __init__(self, user_id: int, guild: Guild, name: str | None = None) -> None:
        self.id = user_id
        self.guild = guild
        self.bot = False
        self.display_name = self.name = name or f"User {user_id}"
        self.mention = f"<@{user_id}>"
        self.display_avatar = SimpleNamespace(url=f"https://cdn.example/{user_id}.png")
        self.activities: list[Any] = []
        self.voice = None
        self.sent: list[dict] = []
        guild._members[user_id] = self

    async def send(self, **kwargs) -> None:
        self.sent.append(kwargs)


class Channel(discord.abc.Messageable):
    """Text-Channel, der Nachrichten sammelt oder mit ``error`` scheitert."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.sent: list[dict] = []

    async def _get_channel(self):
        return self

    async def send(self, content=None, **kwargs):  # type: ignore[override]
        if self.error is not None:
            raise self.error
        self.sent.append({"content": content, **kwargs})


class Message:
    def __init__(self, log: list[dict], error: Exception | None = None) -> None:
        self.log = log
        self.error = error

    async def edit(self, **kwargs) -> None:
        if self.error is not None:
            raise self.error
        self.log.append(kwargs)


class Interaction:
    """Sammelt alle Antworten in ``log``; ``latency`` hält sie wie ein echter Request auf."""

    def __init__(self, user: Member, bot, *, log=None, latency: float = 0, error=None, partner=None) -> None:
        self.user = user
        self.guild = user.guild
        self.guild_id = user.guild.id
        self.client = bot
        self.data: dict = {}
        self.log: list[dict] = [] if log is None else log
        self.latency = latency
        self.error = error
        self.deferred = 0
        self.namespace = SimpleNamespace(user=partner)  # bisher ausgefüllte Command-Optionen
        self.response = SimpleNamespace(
            send_message=self._send, edit_message=self._send, defer=self._defer, is_done=lambda: bool(self.log),
        )
        self.followup = SimpleNamespace(send=self._send)

    async def _send(self, content=None, **kwargs) -> Message:
        if self.error is not None:
            raise self.error
        await asyncio.sleep(self.latency)
        self.log.append({"content": content, **kwargs})
        return Message(self.log)

    async def _defer(self, **_kwargs) -> None:
        self.deferred += 1
        await asyncio.sleep(self.latency)

    async def original_response(self) -> Message:
        return Message(self.log)

    async def edit_original_response(self, **kwargs) -> None:
        if self.error is not None:  # ohne angekommene Antwort gibt es nichts zu bearbeiten
            raise self.error
        self.log.append(kwargs)

    @property
    def last(self) -> dict:
        return self.log[-1]


class Bot:
    def __init__(self, db, *guilds: Guild) -> None:
        self.db = db
        self.guilds = list(guilds)
        self.intents = SimpleNamespace(presences=True)

    def get_guild(self, guild_id: int):
        return next((g for g in self.guilds if g.id == guild_id), None)

    async def wait_until_ready(self) -> None:
        pass


def listen(view: discord.ui.View) -> None:
    """Startet die View wie nach dem Senden (inklusive Timeout)."""
    view._start_listening_from_store(SimpleNamespace(remove_view=lambda _view: None))


class Emoji(SimpleNamespace):
    """Server-Emoji: ``str()`` ergibt wie bei discord.py den Code, den Discord anzeigt."""

    def __str__(self) -> str:
        return f"<:{self.name}:1234567890123456789>"


async def click(item, interaction: Interaction, *, wait: bool = True):
    """Klick über discord.pys eigenen Dispatch. ``wait=False`` lässt ihn parallel laufen."""
    task = item.view._dispatch_item(item, interaction)
    if wait and task is not None:
        await task
    return task


async def click_all(*clicks) -> None:
    """Klicks (Button, Interaction), die alle ankommen, bevor der erste ausgeführt wird."""
    await asyncio.gather(*[await click(item, interaction, wait=False) for item, interaction in clicks])
