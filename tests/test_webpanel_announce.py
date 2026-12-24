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


# --- Löschen --------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["fetch_message", "delete"])
@pytest.mark.parametrize("failure,code", [
    (discord.DiscordServerError(SimpleNamespace(status=503, reason=""), "down"), "delete_failed"),
    (ClientConnectionError("weg"), "delete_failed"), (FORBIDDEN, "delete_forbidden"),
])
async def test_a_message_that_is_still_in_discord_stays_in_the_list(panel, channel, step, failure, code):
    db, message = panel.cog.db, channel.fetch_message.return_value
    data = {"id": (await announce(panel, image=OLD, content="Alt"))[1]["id"], "delete_message": True}
    broken = channel.fetch_message if step == "fetch_message" else message.delete
    broken.side_effect = failure
    assert (await post(panel, "announce/delete", data))[1]["error"] == code
    assert len(db.list_announcements(111)) == 1 and len(images(panel)) == 1
    broken.side_effect = discord.NotFound(SimpleNamespace(status=404, reason=""), "Unknown Message")
    assert (await post(panel, "announce/delete", data))[0] == 200
    assert db.list_announcements(111) == [] and images(panel) == []


@pytest.mark.asyncio
async def test_the_ticket_system_stays_on_if_its_panel_could_not_be_removed(panel, channel):
    db = panel.cog.db
    db.set_ticket_panel(111, 8, 900)
    db.set_ticket_config(111, enabled=True)
    channel.fetch_message.side_effect = discord.DiscordServerError(SimpleNamespace(status=503, reason=""), "down")
    assert (await post(panel, "tickets/disable", {}))[1]["error"] == "delete_failed"
    assert db.get_ticket_config(111)["enabled"] and db.get_ticket_config(111)["panel_message_id"] == 900
    channel.fetch_message.side_effect = FORBIDDEN  # ohne Zugriff muss Abschalten trotzdem gehen
    assert (await post(panel, "tickets/disable", {}))[0] == 200
    assert not db.get_ticket_config(111)["enabled"]


@pytest.mark.asyncio
@pytest.mark.parametrize("second", ["image", "text", "delete"])
async def test_changes_to_one_message_happen_one_after_the_other(panel, channel, second):
    """Während Discord noch das neue Bild einträgt, ändert ein zweiter Admin dieselbe Nachricht."""
    message_id = (await announce(panel, image=OLD, content="Alt", as_embed=1))[1]["id"]
    entered, gates, edits = asyncio.Event(), [asyncio.Event(), asyncio.Event()], []

    async def slow_edit(**kwargs):
        edits.append(kwargs)
        entered.set()
        await gates[len(edits) - 1].wait()

    channel.fetch_message.return_value.edit = slow_edit
    first = asyncio.create_task(announce(panel, "edit", id=message_id, content="Alt", as_embed=1, image=NEW))
    await entered.wait()
    other = asyncio.create_task(
        post(panel, "announce/delete", {"id": message_id, "delete_message": True}) if second == "delete"
        else announce(panel, "edit", id=message_id, content="Neu", as_embed=1, **({"image": OLD} if second == "image" else {}))
    )
    await asyncio.sleep(0.1)
    gates[0].set()
    assert (await first)[0] == 200
    gates[1].set()
    assert (await other)[0] == 200
    row = panel.cog.db.get_announcement(111, message_id)
    if second == "delete":
        assert row is None and images(panel) == []
        return
    assert row["content"] == "Neu" and edits[1]["embed"].image.url == row["image_url"]
    assert images(panel) == [row["image_url"].rpartition("/")[2]]
    assert (panel.static / "announce" / images(panel)[0]).read_bytes() == (OLD if second == "image" else NEW)
    assert not panel.cog._announce_locks


@pytest.mark.asyncio
async def test_images_are_shown_after_the_panel_moved_to_another_domain(panel, channel):
    panel.cog.base_url = "https://frueher.test"
    assert (await announce(panel, image=OLD, content="Alt"))[0] == 200
    panel.guild.emojis = []
    image, = [m["image"] for m in (await (await panel.client.get("/api/g/111/announce")).json())["messages"]]
    assert await (await panel.client.get(image)).read() == OLD
