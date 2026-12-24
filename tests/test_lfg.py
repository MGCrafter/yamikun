"""LFG-Posts: fester Ablauf, Neustart, erlaubte Rollen-Pings und Feldlängen."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

import cogs.lfg as lfg
from cogs.lfg import LFGCog, LFGView
from db import Database
from discord_stubs import GUILD_ID, Interaction, channel, http_error, make_guild, member, role

HOST, GUEST, TEXT, VOICE, POST = 42, 43, 300, 301, 5000
LFG_ROLE, OPEN_ROLE, CLOSED_ROLE = 5, 6, 7


class Post:
    """Partielle Nachricht: nur Channel- und Nachrichten-ID, ohne Interaction-Token."""

    def __init__(self):
        self.edits: list[dict] = []
        self.error: Exception | None = None
        self.fetch_error: Exception | None = None
        self.embeds: list[discord.Embed] = []

    async def fetch(self):
        if self.fetch_error:
            raise self.fetch_error
        return self

    async def edit(self, **kwargs):
        if self.error:
            raise self.error
        self.edits.append(kwargs)

    @property
    def status(self):
        return self.edits[-1]["embed"].fields[-1].value


@pytest.fixture
def db(tmp_path):
    database = Database(str(tmp_path / "bot.db"))
    yield database
    database.close()


class Server:
    def __init__(self, db):
        self.guild = make_guild(
            [role(LFG_ROLE, 1), role(OPEN_ROLE, 2, mentionable=True), role(CLOSED_ROLE, 3)],
            [member(HOST), member(GUEST)], [channel(TEXT), channel(VOICE, 2)],
        )
        self.db = db
        self.post = Post()
        self.opened: list[tuple[int, int]] = []
        self.cog = self.new_cog()
        db.set_lfg_role(GUILD_ID, LFG_ROLE)

    def new_cog(self):
        def messageable(channel_id, **_kwargs):
            def partial(message_id):
                self.opened.append((channel_id, message_id))
                return self.post
            return SimpleNamespace(get_partial_message=partial)
        return LFGCog(SimpleNamespace(
            db=self.db, get_partial_messageable=messageable, wait_until_ready=AsyncMock()
        ))

    async def start(self, rolle=None, note="Ranked", **permissions):
        async def original_response():
            return SimpleNamespace(id=POST, channel=self.guild.get_channel(TEXT))
        interaction = Interaction(
            self.guild.get_member(HOST), self.guild, self.guild.get_channel(TEXT),
            permissions=discord.Permissions(**permissions), original_response=original_response,
        )
        await LFGCog.start.callback(
            self.cog, interaction, 3, note, self.guild.get_channel(VOICE),
            self.guild.get_role(rolle) if rolle else None,
        )
        return interaction

    def click(self, uid=GUEST, **extra):
        return Interaction(self.guild.get_member(uid), self.guild, self.guild.get_channel(TEXT), **extra)


@pytest.mark.asyncio
async def test_post_expires_through_the_channel_at_a_fixed_time(db, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(lfg.time, "monotonic", lambda: now)
    server = Server(db)
    view = (await server.start()).sent[0][2]["view"]
    assert view.timeout is None

    now += lfg.LFG_TIMEOUT - 1
    await view.children[0].callback(server.click())
    await server.cog.expire_posts()
    assert server.post.edits == []

    now += 2  # Der Klick eben hat die Laufzeit nicht verlängert.
    await server.cog.expire_posts()
    assert server.opened == [(TEXT, POST)]
    assert server.post.status == "⏱️ Abgelaufen."
    assert server.post.edits[0]["view"] is None and view.is_finished()
    assert f"<@{GUEST}>" in str(server.post.edits[0]["embed"].to_dict())

    await server.cog.expire_posts()
    assert len(server.post.edits) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("readable", [True, False])
async def test_open_posts_are_marked_as_expired_after_a_restart(db, readable):
    server = Server(db)
    embed = (await server.start(note="Ranked ab 20 Uhr")).sent[0][2]["embed"]
    server.post.embeds = [embed]
    if not readable:
        server.post.fetch_error = http_error(403, discord.Forbidden)

    server.cog = server.new_cog()
    await server.cog.cog_load()
    await asyncio.sleep(0.05)
    await server.cog.cog_unload()
    server.cog.bot.wait_until_ready.assert_awaited_once()
    assert server.post.status == "⏱️ Abgelaufen." and server.post.edits[0]["view"] is None
    assert ("Ranked ab 20 Uhr" in str(server.post.edits[0]["embed"].to_dict())) is readable
    assert db.list_lfg_posts() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("error, open_posts", [
    (http_error(404, discord.NotFound), 0), (http_error(403, discord.Forbidden), 0),
    (http_error(503, discord.DiscordServerError), 1),
])
async def test_only_a_discord_outage_is_retried(db, error, open_posts):
    server = Server(db)
    await server.start()
    server.cog = server.new_cog()
    server.post.error, server.post.embeds = error, [discord.Embed(title="LFG")]
    await server.cog.expire_posts()
    assert len(db.list_lfg_posts()) == open_posts
    server.post.error = None
    await server.cog.expire_posts()
    assert db.list_lfg_posts() == [] and len(server.post.edits) == open_posts


@pytest.mark.asyncio
async def test_post_that_the_host_could_not_delete_is_marked_as_expired(db):
    server = Server(db)
    view = (await server.start()).sent[0][2]["view"]

    async def delete():
        raise http_error(500)
    await view.children[1].callback(server.click(HOST, message=SimpleNamespace(delete=delete)))
    await server.cog.expire_posts()
    assert server.post.status == "⏱️ Abgelaufen."


@pytest.mark.asyncio
@pytest.mark.parametrize("rolle, permissions, pinged", [
    (None, {}, LFG_ROLE), (LFG_ROLE, {}, LFG_ROLE), (OPEN_ROLE, {}, OPEN_ROLE),
    (CLOSED_ROLE, {}, None), (CLOSED_ROLE, {"mention_everyone": True}, CLOSED_ROLE),
    (GUILD_ID, {"mention_everyone": True}, None),
])
async def test_start_only_pings_roles_the_member_may_mention(db, rolle, permissions, pinged):
    server = Server(db)
    interaction = await server.start(rolle, **permissions)
    _kind, text, kwargs = interaction.sent[0]
    if pinged is None:
        assert "nicht pingen" in text and kwargs["ephemeral"] and "view" not in kwargs
        assert db.list_lfg_posts() == []
        return
    assert text == f"<@&{pinged}>"
    assert kwargs["allowed_mentions"].to_dict() == {"parse": [], "roles": [pinged]}


@pytest.mark.asyncio
async def test_start_without_role_pings_nobody(db):
    server = Server(db)
    for configured in (None, GUILD_ID):
        db.set_lfg_role(GUILD_ID, configured)
        db.remove_lfg_post(POST)
        _kind, text, kwargs = (await server.start()).sent[0]
        assert text is None and kwargs["allowed_mentions"].to_dict() == {"parse": []}


@pytest.mark.asyncio
async def test_description_and_a_full_group_fit_into_the_embed(db):
    note = next(param for param in LFGCog.start.parameters if param.name == "beschreibung")
    assert (note.min_value, note.max_value) == (1, 1024)

    host = SimpleNamespace(id=10**19, mention=f"<@{10**19}>", display_name="x" * 32,
                           display_avatar=SimpleNamespace(url="https://example.com/a.png"))
    for size in (12, 25):
        view = LFGView(host, size, "x" * note.max_value, SimpleNamespace(mention=f"<#{10**19}>"))
        view.members = [host] * size
        embed = view.render()
        assert all(len(field.value) <= 1024 for field in embed.fields) and len(embed) <= 6000
