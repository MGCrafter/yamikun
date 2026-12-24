from __future__ import annotations

import asyncio
from types import SimpleNamespace

import discord
import pytest

from cogs.oaken import ConfigStore, OakenCog
from game_stubs import http_error


class CodeChannel:
    """Channel, in dem Laden und Löschen einer Nachricht etwas dauert."""

    id = 5

    def __init__(self) -> None:
        self.messages: dict[int, SimpleNamespace] = {}
        self.delete_error: Exception | None = None
        self._next_reply = 100

    def post(self, message_id: int, user_id: int = 1) -> SimpleNamespace:
        async def delete() -> None:
            await asyncio.sleep(0.01)
            if self.delete_error:
                raise self.delete_error
            self.messages.pop(message_id)

        async def reply(_content, **_kwargs) -> SimpleNamespace:
            await asyncio.sleep(0.01)
            self._next_reply += 1
            return self.post(self._next_reply, 999)

        message = SimpleNamespace(
            id=message_id, guild=object(), channel=self, content="A" * 250, delete=delete, reply=reply,
            author=SimpleNamespace(id=user_id, bot=False, mention=f"<@{user_id}>"),
        )
        self.messages[message_id] = message
        return message

    async def fetch_message(self, message_id: int) -> SimpleNamespace:
        await asyncio.sleep(0.01)
        if message_id not in self.messages:
            raise http_error(404, discord.NotFound)
        return self.messages[message_id]


@pytest.fixture
def oaken(tmp_path, monkeypatch):
    monkeypatch.setattr("cogs.oaken.CONFIG_FILE", str(tmp_path / "config.json"))
    cog = OakenCog(SimpleNamespace())
    cog.config = ConfigStore(str(tmp_path / "config.json"))
    cog.config.set_enabled(CodeChannel.id, True)
    return cog, CodeChannel()


@pytest.mark.asyncio
async def test_quickly_posted_codes_leave_only_the_newest(oaken):
    cog, channel = oaken
    cog.config.start_game(channel.id)
    await cog.on_message(channel.post(1))

    await asyncio.gather(*(cog.on_message(channel.post(i)) for i in (2, 3, 4)))

    # Übrig sind der neueste Code und genau die eine „Runde X“-Antwort dazu.
    assert [i for i in channel.messages if i < 100] == [4]
    assert len([i for i in channel.messages if i > 100]) == 1


@pytest.mark.asyncio
async def test_new_code_is_remembered_when_deleting_the_old_one_fails(oaken):
    cog, channel = oaken
    await cog.on_message(channel.post(1))
    channel.delete_error = http_error(503)

    with pytest.raises(discord.HTTPException):
        await cog.on_message(channel.post(2))

    assert cog.config.get_last_code(channel.id, 1) == 2
