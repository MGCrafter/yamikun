"""Nachrichten aus dem WebPanel: Längen, Rollen-Pings und Bilder bei Fehlern."""
from __future__ import annotations

import asyncio
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from aiohttp import ClientConnectionError, FormData
from PIL import Image

from test_access_control import Role, db, panel, post  # noqa: F401

REJECTED = discord.HTTPException(SimpleNamespace(status=400, reason="Bad Request"), "Invalid Form Body")
FORBIDDEN = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Access")


def picture(color="red", size=(8, 8), kind="PNG"):
    out = BytesIO()
    Image.new("RGB", size, color).save(out, format=kind)
    return out.getvalue()


OLD, NEW = picture("red"), picture("blue")


@pytest.fixture
def channel(panel):
    panel.guild.roles.append(Role(111, 0, default=True))
    message = SimpleNamespace(id=900, edit=AsyncMock(), delete=AsyncMock())
    channel = Mock(spec=discord.TextChannel, id=8)
    channel.name = "ziel"
    channel.send, channel.fetch_message = AsyncMock(return_value=message), AsyncMock(return_value=message)
    channel.permissions_for.return_value = discord.Permissions(view_channel=True, send_messages=True, mention_everyone=True)
    panel.guild.channels[8] = channel
    return channel


async def announce(panel, action="send", *, image=None, **fields):
    form = FormData()
    for key, value in ({"channel_id": "8"} if action == "send" else {}).items() | fields.items():
        form.add_field(key, str(value))
    if image:
        form.add_field("image", image, filename="bild.png")
    response = await panel.client.post(f"/api/g/111/announce/{action}", data=form, headers=panel.client.csrf)
    return response.status, await response.json()


def images(panel):
    folder = panel.static / "announce"
    return sorted(path.name for path in folder.iterdir()) if folder.is_dir() else []


# --- Bilder ----------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("failure,fields,code", [
    (None, {"content": "x" * 2001}, "too_long"),
    (REJECTED, {"content": "Text"}, "send_failed"),
    (FORBIDDEN, {"content": "Text", "as_embed": 1}, "forbidden_channel"),
])
async def test_a_message_that_was_not_sent_leaves_no_image_behind(panel, channel, failure, fields, code):
    channel.send.side_effect = failure
    assert (await announce(panel, image=OLD, **fields))[1]["error"] == code
    assert images(panel) == [] and panel.cog.db.list_announcements(111) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"image": NEW}, {"remove_image": 1}])
@pytest.mark.parametrize("failure,content,code", [
    (None, "x" * 5000, "too_long"), (REJECTED, "Neu", "send_failed"), (FORBIDDEN, "Neu", "forbidden_channel"),
])
async def test_a_failed_edit_keeps_the_published_image(panel, channel, change, failure, content, code):
    db = panel.cog.db
    message_id = (await announce(panel, image=OLD, content="Alt", as_embed=1))[1]["id"]
    before, stored = dict(db.get_announcement(111, message_id)), images(panel)
    channel.fetch_message.return_value.edit.side_effect = failure
    status, body = await announce(panel, "edit", id=message_id, content=content, as_embed=1, **change)
    assert status in (400, 403) and body["error"] == code
    assert dict(db.get_announcement(111, message_id)) == before and images(panel) == stored
    url = before["image_url"].removeprefix(panel.cog.base_url)
    assert await (await panel.client.get(url)).read() == OLD


@pytest.mark.asyncio
async def test_a_successful_edit_removes_only_the_old_image(panel, channel):
    message_id = (await announce(panel, image=OLD, content="Alt", as_embed=1))[1]["id"]
    old = images(panel)
    assert (await announce(panel, "edit", id=message_id, content="Neu", as_embed=1))[0] == 200
    assert images(panel) == old
    assert (await announce(panel, "edit", id=message_id, content="Neu", as_embed=1, image=NEW))[0] == 200
    assert len(images(panel)) == 1 and images(panel) != old
    assert (await announce(panel, "edit", id=message_id, content="Neu", remove_image=1))[0] == 200
    assert images(panel) == [] and panel.cog.db.get_announcement(111, message_id)["image_url"] is None


@pytest.mark.asyncio
async def test_a_message_deleted_in_discord_also_removes_its_image(panel, channel):
    message_id = (await announce(panel, image=OLD, content="Alt"))[1]["id"]
    channel.fetch_message.side_effect = discord.NotFound(SimpleNamespace(status=404, reason=""), "Unknown Message")
    assert (await announce(panel, "edit", id=message_id, content="Neu"))[1]["error"] == "msg_gone"
    assert images(panel) == [] and panel.cog.db.list_announcements(111) == []


# --- Längen ------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["send", "edit"])
async def test_the_length_limit_counts_what_discord_receives(panel, channel, action):
    fields = {}
    if action == "edit":
        fields["id"] = (await announce(panel, content="Alt"))[1]["id"]
    ping = "<@&5>\n"
    status, body = await announce(panel, action, content="x" * 2000, ping_roles="5", **fields)
    assert (status, body["error"]) == (400, "too_long")
    assert (await announce(panel, action, content="x" * (2000 - len(ping)), ping_roles="5", **fields))[0] == 200


@pytest.mark.asyncio
async def test_windows_line_breaks_from_the_form_count_once(panel, channel):
    lines = "\r\n".join(["x"] * 1000)  # 1999 Zeichen in Discord, 2998 im Formular
    assert (await announce(panel, content=lines))[0] == 200
    assert channel.send.await_args.kwargs["content"] == "\n".join(["x"] * 1000)


# --- Rollen-Pings --------------------------------------------------------------------

def pinged(call):
    return sorted(role.id for role in call.kwargs["allowed_mentions"].roles or [])


@pytest.mark.asyncio
async def test_roles_written_in_the_text_are_pinged_if_they_exist_on_this_server(panel, channel):
    text = "Hallo <@&5>, <@&999>, <@&111> und @everyone"
    assert (await announce(panel, content=text))[0] == 200
    call = channel.send.await_args
    assert call.kwargs["content"] == text and pinged(call) == [5]
    assert call.kwargs["allowed_mentions"].everyone is False
    assert panel.cog.db.list_announcements(111)[0]["ping_roles"] == ""

    message_id = panel.cog.db.list_announcements(111)[0]["id"]
    assert (await announce(panel, "edit", id=message_id, content="<@&10>", ping_roles="5"))[0] == 200
    call = channel.fetch_message.return_value.edit.await_args
    assert call.kwargs["content"] == "<@&5>\n<@&10>" and pinged(call) == [5, 10]


@pytest.mark.asyncio
async def test_unknown_or_everyone_roles_are_never_added_as_ping(panel, channel):
    assert (await announce(panel, content="Text", ping_roles="5,5,999,111,x,²," + "9" * 25))[0] == 200
    call = channel.send.await_args
    assert call.kwargs["content"] == "<@&5>\nText" and pinged(call) == [5]
    assert (await announce(panel, ping_roles="999"))[1]["error"] == "empty"
