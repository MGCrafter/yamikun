"""Economy-Seite: Rangliste und Auswahl der Personen, deren Coins sich ändern lassen."""
from __future__ import annotations

from types import SimpleNamespace

import discord
import pytest

from test_access_control import Guild, db, panel, post  # noqa: F401


def person(uid, name, display=None, *, bot=False):
    return SimpleNamespace(id=uid, name=name, global_name=None, display_name=display or name, bot=bot)


def fill(panel, guild, members):
    """Mitglieder als Liste wie bei Discord; der eingeloggte Admin bleibt auffindbar."""
    guild.members = members
    guild.get_member = {42: panel.member}.get


async def economy(panel, query=""):
    response = await panel.client.get(f"/api/g/111/economy{query}")
    return response.status, await response.json()


def names(body):
    return [user["name"] for user in body["users"]]


@pytest.mark.asyncio
async def test_every_member_can_be_picked_even_without_coins_so_far(panel):
    fill(panel, panel.guild, [person(1000 + i, f"nutzer{i:03}") for i in range(73)] + [person(5, "helfer", bot=True)])
    for i in range(60):
        panel.cog.db.add_coins(111, 1000 + i, i + 1)
    status, body = await economy(panel)
    assert status == 200
    assert names(body) == [f"nutzer{i:03}" for i in range(73)]  # auch 60 bis 72, die noch nie Coins hatten
    assert body["users_more"] is False
    # Die Rangliste sagt dazu, dass sie abgeschnitten ist.
    assert (len(body["leaderboard"]), body["more"]) == (50, True)
    assert "1072" not in {row["user_id"] for row in body["leaderboard"]}
    assert (await post(panel, "economy/coins", {"user_id": body["users"][72]["id"], "amount": 5}))[0] == 200
    assert panel.cog.db.get_user(111, 1072)["coins"] == 5


@pytest.mark.asyncio
async def test_search_reaches_everyone_on_a_large_server(panel):
    members = [person(10_000 + i, f"nutzer{i:04}") for i in range(3000)]
    members += [person(770000000000000077, "luna_real", "Zoë ✨"), person(78, "mia", "Real Mia")]
    fill(panel, panel.guild, members)
    status, body = await economy(panel)
    assert (len(body["users"]), body["users_more"]) == (100, True)
    for search, expected in [
        ("zoë", ["Zoë ✨ (@luna_real)"]),
        ("@LUNA", ["Zoë ✨ (@luna_real)"]),
        ("%3C@770000000000000077%3E", ["Zoë ✨ (@luna_real)"]),
        ("nutzer2999", ["nutzer2999"]),
        ("12999", ["nutzer2999"]),
        ("real", ["Real Mia (@mia)", "Zoë ✨ (@luna_real)"]),  # Treffer am Anfang zuerst
        ("gibt es nicht", []),
    ]:
        status, body = await economy(panel, f"?search={search}")
        assert (status, names(body), body["users_more"]) == (200, expected, False), search
        assert "leaderboard" not in body


@pytest.mark.asyncio
async def test_all_servers_include_other_servers_and_people_who_left(panel):
    fill(panel, panel.guild, [person(1, "hier")])
    other = Guild(222)
    other.members = [person(2, "drüben"), person(1, "hier")]
    panel.bot.guilds.append(other)
    panel.cog.db.add_coins(222, 987654321, 10)
    assert names((await economy(panel))[1]) == ["hier"]
    assert names((await economy(panel, "?scope=all"))[1]) == ["drüben", "hier", "User 987654321"]
    assert names((await economy(panel, "?scope=all&search=9876"))[1]) == ["User 987654321"]


@pytest.mark.asyncio
async def test_other_admins_see_the_ranking_but_no_list_of_people(panel):
    fill(panel, panel.guild, [person(1, "hier")])
    panel.cog.db.add_coins(111, 1, 10)
    panel.cog.owner_ids = set()
    status, body = await economy(panel, "?scope=all")
    assert (status, body["users"], len(body["leaderboard"]), body["more"]) == (200, [], 1, False)
    status, body = await economy(panel, "?scope=all&search=hier")
    assert (status, body["error"]) == (403, "global_owner_only")
    panel.member.guild_permissions = discord.Permissions()
    assert (await economy(panel))[0] == 403
