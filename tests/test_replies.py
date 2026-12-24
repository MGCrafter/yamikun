"""Gemeinsame Antwort-Helfer und Emoji-Erkennung."""
from __future__ import annotations

import discord
import pytest

from cogs.replies import MESSAGE_LIMIT, fit_lines, mentions_for, send_lines, split_lines
from cogs.unicode_emoji import normalize_unicode_emoji
from discord_stubs import Interaction, channel, make_guild, member, role


def test_split_lines_keeps_every_line_within_the_limit():
    lines = [f"Zeile {number} " + "x" * 90 for number in range(50)]
    parts = split_lines(lines)
    assert len(parts) > 1 and all(len(part) <= MESSAGE_LIMIT for part in parts)
    assert "\n".join(parts).split("\n") == lines
    assert split_lines([]) == []
    assert split_lines(["a" * 30], 10) == ["a" * 9 + "…"]
    assert split_lines(["aaa", "bbb"], 5, "\n\n") == ["aaa", "bbb"]


def test_fit_lines_names_the_number_of_omitted_lines():
    assert fit_lines(["a", "b"], 10) == "a\nb"
    text = fit_lines([f"Thema {number}" for number in range(100)], 60)
    shown = text.split("\n")
    assert len(text) <= 60 and shown[-1] == f"+{100 - (len(shown) - 1)} weitere"
    assert fit_lines(["x" * 50], 20) == "+1 weitere"


@pytest.mark.asyncio
async def test_send_lines_answers_once_and_then_follows_up():
    interaction = Interaction(user=None)
    await send_lines(interaction, ["x" * 1500, "y" * 1500])
    assert interaction.kinds == ["send", "followup"]
    assert all(kwargs["ephemeral"] for _kind, _text, kwargs in interaction.sent)


def test_mentions_follow_the_permissions_of_the_member():
    guild = make_guild(
        [role(5, 1, mentionable=True), role(6, 2), role(7, 3, discord.Permissions(mention_everyone=True))],
        [member(42), member(43, 7)], [channel(300)],
    )
    text, target = "@everyone <@&5> <@&6> <@&5> <@&999>", guild.get_channel(300)
    limited = mentions_for(guild.get_member(42), target, text)
    assert not limited.everyone and [r.id for r in limited.roles] == [5]
    full = mentions_for(guild.get_member(43), target, text)
    assert [r.id for r in full.roles] == [5, 6]
    assert not full.everyone  # @everyone pingt niemand über den Bot, auch nicht mit dem Recht dazu


@pytest.mark.parametrize("emoji", ["🎫", "❤️", "⭐", "🛠️", "🇩🇪", "1️⃣", "👍🏽", "👨‍👩‍👧", "🏳️‍🌈", "🕵🏻‍♂️", "🏴󠁧󠁢󠁳󠁣󠁴󠁿"])
def test_unicode_emoji_is_accepted_unchanged(emoji):
    assert normalize_unicode_emoji(emoji) == emoji


def test_unicode_emoji_spelling_is_normalized():
    assert normalize_unicode_emoji("❤") == "❤️"
    assert normalize_unicode_emoji("⭐\ufe0f") == "⭐"
    assert normalize_unicode_emoji("1\u20e3") == "1️⃣"


@pytest.mark.parametrize("text", ["", " ", "Bug", ":bug:", "1", "→", "🎫🎟️", "🎫 ", "a🎫"])
def test_text_that_is_not_one_emoji_is_rejected(text):
    assert normalize_unicode_emoji(text) is None
