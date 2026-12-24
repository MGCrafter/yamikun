"""Echte discord.py-Objekte ohne Netzwerk für Tests der Community-Module."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
from discord.state import ConnectionState

BOT_ID = 999
GUILD_ID = 100


def http_error(status=500, cls=discord.HTTPException):
    return cls(SimpleNamespace(status=status, reason="Fehler"), "Fehler")


def role(rid, position, permissions=None, *, name=None, mentionable=False, managed=False):
    return {
        "id": str(rid), "name": name or f"rolle-{rid}", "color": 0, "hoist": False, "position": position,
        "permissions": str((permissions or discord.Permissions.none()).value),
        "managed": managed, "mentionable": mentionable,
        "colors": {"primary_color": 0, "secondary_color": None, "tertiary_color": None},
    }


def member(uid, *roles):
    return {
        "user": {"id": str(uid), "username": f"user{uid}", "discriminator": "0", "avatar": None, "bot": uid == BOT_ID},
        "roles": [str(rid) for rid in roles], "joined_at": "2020-01-01T00:00:00+00:00",
        "deaf": False, "mute": False, "flags": 0,
    }


def channel(cid, kind=0, *, parent=None, overwrites=(), name=None):
    return {
        "id": str(cid), "type": kind, "name": name or f"channel-{cid}", "position": 0,
        "permission_overwrites": [
            {"id": str(target), "type": type_, "allow": str(discord.Permissions(**allow).value),
             "deny": str(discord.Permissions(**deny).value)}
            for target, type_, allow, deny in overwrites
        ],
        "parent_id": str(parent) if parent else None, "bitrate": 64000, "user_limit": 0,
    }


def make_state():
    state = ConnectionState(
        dispatch=lambda *a, **k: None, handlers={}, hooks={}, http=AsyncMock(), intents=discord.Intents.all()
    )
    state.user = SimpleNamespace(id=BOT_ID)
    return state


def make_guild(roles=(), members=(), channels=(), *, owner_id=1, state=None, everyone=None):
    state = state or make_state()
    everyone = everyone or discord.Permissions(view_channel=True, connect=True, send_messages=True)
    guild = discord.Guild(state=state, data={
        "id": str(GUILD_ID), "name": "Testserver", "owner_id": str(owner_id),
        "roles": [role(GUILD_ID, 0, everyone, name="@everyone"), *roles],
        "members": list(members), "channels": list(channels), "emojis": [], "features": [], "stickers": [],
        "voice_states": [], "threads": [], "stage_instances": [], "guild_scheduled_events": [], "presences": [],
        "soundboard_sounds": [], "member_count": len(members), "verification_level": 0,
        "default_message_notifications": 0, "explicit_content_filter": 0, "mfa_level": 0, "nsfw_level": 0,
        "premium_tier": 0, "preferred_locale": "de", "system_channel_flags": 0, "afk_timeout": 0,
        "premium_progress_bar_enabled": False,
    })
    state._guilds[guild.id] = guild
    return guild


def make_thread(guild, tid, parent_id, *, private=True):
    thread = discord.Thread(guild=guild, state=guild._state, data={
        "id": str(tid), "parent_id": str(parent_id), "owner_id": str(BOT_ID), "name": f"thread-{tid}",
        "type": 12 if private else 11, "member_count": 1, "message_count": 1, "rate_limit_per_user": 0,
        "guild_id": str(guild.id),
        "thread_metadata": {"archived": False, "auto_archive_duration": 1440, "locked": False,
                            "archive_timestamp": "2024-01-01T00:00:00+00:00"},
    })
    guild._add_thread(thread)
    return thread


class Interaction(SimpleNamespace):
    """Zeichnet Antworten auf und lässt dabei wie Discord andere Aufgaben laufen."""

    def __init__(self, user, guild=None, channel=None, **extra):
        self.sent: list[tuple[str, str | None, dict]] = []
        super().__init__(
            user=user, guild=guild, guild_id=getattr(guild, "id", None), channel=channel,
            channel_id=getattr(channel, "id", None), **extra,
        )
        self._done = False
        self.response = SimpleNamespace(
            is_done=lambda: self._done, defer=self._record("defer"), send_message=self._record("send"),
            edit_message=self._record("edit"), send_modal=self._record("modal"),
        )
        self.followup = SimpleNamespace(send=self._record("followup"))

    def _record(self, kind):
        async def call(content=None, **kwargs):
            self._done = True
            self.sent.append((kind, content, kwargs))
            await asyncio.sleep(0)
        return call

    @property
    def kinds(self):
        return [kind for kind, _text, _kwargs in self.sent]

    @property
    def text(self):
        return next((text for _kind, text, _kwargs in reversed(self.sent) if text), None)
