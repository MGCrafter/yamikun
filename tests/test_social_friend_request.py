from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import discord
import pytest
from discord.app_commands.transformers import MemberTransformer
from discord.components import _component_factory
from discord.ui.view import ViewStore

from cogs.social import FriendAcceptButton, FriendRequestView, SocialCog, friend_request_embed
from game_stubs import Bot, Guild, Interaction, Member, Message, db, http_error  # noqa: F401


def _user(user_id: int, name: str):
    return SimpleNamespace(
        id=user_id,
        display_name=name,
        mention=f"<@{user_id}>",
        display_avatar=SimpleNamespace(url=f"https://cdn.example/{user_id}.png"),
    )


def test_friend_request_embed_has_branded_copy_and_both_users():
    requester = _user(10, "Alice")
    target = _user(20, "Jessy")

    embed = friend_request_embed(cast(Any, requester), cast(Any, target))

    assert embed.title == "Eine neue Verbindung wartet"
    assert requester.mention in (embed.description or "")
    assert "öffentlichen Achievements" in (embed.description or "")
    assert embed.author.name == "Alice"
    assert (embed.thumbnail.url or "").endswith("/20.png")


@pytest.mark.asyncio
async def test_friend_request_view_contains_accept_button():
    view = FriendRequestView(10, 20)

    assert len(view.children) == 1
    button = cast(FriendAcceptButton, view.children[0]).item
    assert button.label == "Freundschaft annehmen"
    assert button.style is discord.ButtonStyle.success
    assert view.is_persistent()


async def _click_after_restart(view: discord.ui.View, interaction: Interaction) -> None:
    """Klick auf eine Nachricht, deren View der Bot nach einem Neustart nicht mehr kennt."""
    store = ViewStore(cast(Any, SimpleNamespace(allowed_mentions=None)))
    store.add_dynamic_items(FriendAcceptButton)
    interaction.message = SimpleNamespace(
        id=1, edit=Message(interaction.log).edit, flags=SimpleNamespace(components_v2=False),
        components=[_component_factory(row) for row in view.to_components()],
    )
    interaction.data = {"component_type": 2}
    button = cast(FriendAcceptButton, view.children[0])
    store.dispatch_view(button.type.value, button.custom_id, cast(Any, interaction))
    await asyncio.gather(*(task for task in asyncio.all_tasks() if "dynamic-item" in task.get_name()))


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [None, http_error()])  # auch, wenn die Antwort auf den Klick scheitert
async def test_accept_button_works_after_a_restart(db, error):
    guild = Guild()
    requester, target = Member(10, guild), Member(20, guild)
    db.send_friend_request(0, requester.id, target.id)
    view = FriendRequestView(requester.id, target.id)

    interaction = Interaction(target, Bot(db, guild), error=error)
    await _click_after_restart(view, interaction)

    assert db.get_friend_row(0, 10, 20)["status"] == "accepted"
    assert interaction.last["embed"].title == "Freundschaft geschlossen"
    button = interaction.last["view"].children[0].item
    assert button.disabled and button.label == "Freundschaft angenommen"


@pytest.mark.asyncio
async def test_only_the_invited_person_can_accept(db):
    guild = Guild()
    db.send_friend_request(0, 10, 20)
    interaction = Interaction(Member(30, guild), Bot(db, guild))

    await _click_after_restart(FriendRequestView(10, 20), interaction)

    assert db.get_friend_row(0, 10, 20)["status"] == "pending"
    assert interaction.last["ephemeral"]


@pytest.mark.asyncio
async def test_closed_request_can_no_longer_be_accepted(db):
    guild = Guild()
    interaction = Interaction(Member(20, guild), Bot(db, guild))

    await _click_after_restart(FriendRequestView(10, 20), interaction)

    assert "nicht mehr offen" in interaction.last["content"]


def test_friend_commands_also_accept_people_who_left_the_server():
    for command in (SocialCog.accept, SocialCog.remove):
        assert not isinstance(command._params["user"]._annotation, MemberTransformer)
