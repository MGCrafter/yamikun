from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace
from typing import Any, cast

import discord
import pytest
from discord.app_commands.transformers import MemberTransformer

from cogs.marry import ABANDONED_GIF_CATEGORIES, ProposalView
from game_stubs import Bot, Guild, Interaction, Member, click, db, http_error, listen  # noqa: F401


class FakeCog:
    def __init__(self) -> None:
        self.category = None

    async def _fetch_gif(self, category: str) -> discord.File:
        self.category = category
        return discord.File(io.BytesIO(b"GIF89a"), filename="abandoned.gif")


class FakeMessage:
    def __init__(self) -> None:
        self.edit_kwargs = None

    async def edit(self, **kwargs) -> None:
        self.edit_kwargs = kwargs


@pytest.mark.asyncio
async def test_expired_proposal_uses_alter_message_and_random_gif_category():
    cog = FakeCog()
    proposer = SimpleNamespace(id=1, mention="<@1>")
    target = SimpleNamespace(id=2, mention="<@2>")
    view = ProposalView(
        cast(Any, cog), cast(Any, proposer), cast(Any, target)
    )
    message = FakeMessage()
    view.message = cast(Any, message)

    await view.on_timeout()

    assert view.done is True
    assert cog.category in ABANDONED_GIF_CATEGORIES
    assert len(ABANDONED_GIF_CATEGORIES) >= 5
    assert message.edit_kwargs is not None
    embed = message.edit_kwargs["embed"]
    assert embed.title == "🥀 Am Altar allein gelassen …"
    assert "am Altar allein gelassen" in embed.description
    assert embed.image.url == "attachment://abandoned.gif"
    assert len(message.edit_kwargs["attachments"]) == 1
    assert all(button.disabled for button in view.children)


@pytest.mark.asyncio
@pytest.mark.parametrize("first, second, married, text", [
    ("yes", "no", True, "verheiratet"),
    ("no", "yes", False, "abgelehnt"),
])
async def test_only_the_first_answer_counts_while_the_gif_loads(db, first, second, married, text):
    guild = Guild()
    proposer, target = Member(1, guild), Member(2, guild)

    class SlowCog:
        def __init__(self) -> None:
            self.db = db

        async def _fetch_gif(self, category: str) -> None:
            await asyncio.sleep(0.02)

    view = ProposalView(cast(Any, SlowCog()), cast(Any, proposer), cast(Any, target))
    listen(view)
    log: list[dict] = []
    clicks = [
        await click(getattr(view, name), Interaction(target, Bot(db, guild), log=log), wait=False)
        for name in (first, second)
    ]
    await asyncio.gather(*clicks)

    assert db.are_married(guild.id, 1, 2) is married
    assert text in log[-1]["embed"].description
    # Schon die erste Antwort zeigt die Buttons gesperrt, noch bevor das GIF da ist.
    assert "embed" not in log[0] and all(button.disabled for button in log[0]["view"].children)
    assert len(log) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("answer, text", [("yes", "verheiratet"), ("no", "abgelehnt")])
async def test_answer_is_shown_when_discord_fails_once(db, answer, text):
    guild = Guild()
    proposer, target = Member(1, guild), Member(2, guild)
    cog = FakeCog()
    cog.db = db
    view = ProposalView(cast(Any, cog), cast(Any, proposer), cast(Any, target))
    listen(view)
    message = FakeMessage()
    view.message = cast(Any, message)

    await click(getattr(view, answer), Interaction(target, Bot(db, guild), error=http_error()))

    assert db.are_married(guild.id, 1, 2) is (answer == "yes")
    assert text in message.edit_kwargs["embed"].description
    assert len(message.edit_kwargs["attachments"]) == 1
    assert all(button.disabled for button in message.edit_kwargs["view"].children)


def test_divorce_also_accepts_people_who_left_the_server():
    from cogs.marry import MarryCog

    annotation = MarryCog.divorce._params["user"]._annotation
    assert not isinstance(annotation, MemberTransformer)
