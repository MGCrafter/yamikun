from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from discord import app_commands

from cogs import roulette, slots
from cogs.slots import BASE_COPY, LUCK_COPY, PAYOUTS
from game_stubs import Bot, Guild, Interaction, Member, db, http_error  # noqa: F401


def _win_chance(copy_chance: float) -> float:
    # Walze 2 und 3 treffen das erste Symbol durch Kopieren oder zufällig.
    return (copy_chance + (1 - copy_chance) / len(PAYOUTS)) ** 2


def _return(copy_chance: float) -> float:
    return _win_chance(copy_chance) * sum(PAYOUTS.values()) / len(PAYOUTS)


def test_normal_spin_keeps_win_chance_and_returns_about_90_percent():
    assert _win_chance(BASE_COPY) == pytest.approx(0.0434, abs=0.0001)
    assert _return(BASE_COPY) == pytest.approx(0.90, abs=0.01)


def test_lucky_charm_helps_but_never_creates_coins():
    assert _return(BASE_COPY) + 0.05 < _return(LUCK_COPY) < 1
    assert _return(LUCK_COPY) == pytest.approx(0.99, abs=0.005)


# --- Anzeige bei Störungen --------------------------------------------------------


def _play(monkeypatch, db, game: str):
    """Gewinn mit 100 Coins Einsatz, ohne Wartezeit zwischen den Bildern."""
    guild = Guild()
    bot = Bot(db, guild)
    db.add_coins(0, 1, 1000)
    interaction = Interaction(Member(1, guild), bot)
    module = slots if game == "slots" else roulette
    monkeypatch.setattr(module, "REEL_DELAY", 0)
    if game == "slots":
        monkeypatch.setattr(slots.random, "choice", lambda _symbols: "token")
        return interaction, slots.SlotsCog.slots.callback(slots.SlotsCog(bot), interaction, 100), 6900
    monkeypatch.setattr(roulette.random, "randint", lambda _low, _high: 7)
    bet = app_commands.Choice(name="Zahl", value="zahl")
    return interaction, roulette.RouletteCog.roulette.callback(
        roulette.RouletteCog(bot), interaction, 100, bet, 7
    ), 4500


def _shows_win(entry: dict, balance: int) -> bool:
    return f"Kontostand: **{balance:,}**".replace(",", ".") in entry["embed"].description


@pytest.mark.asyncio
@pytest.mark.parametrize("game", ["slots", "roulette"])
@pytest.mark.parametrize("failing", [{1}, {2, 3}, {1, 2, 3, 4, 5}])
async def test_result_is_shown_when_an_edit_fails(monkeypatch, db, game, failing):
    interaction, play, balance = _play(monkeypatch, db, game)
    edits = 0

    async def edit(**kwargs) -> None:
        nonlocal edits
        edits += 1
        if edits in failing:
            raise http_error() if edits % 2 else OSError("Verbindung weg")
        interaction.log.append(kwargs)

    # discord.py leitet auch message.edit() an edit_original_response weiter.
    monkeypatch.setattr(interaction, "edit_original_response", edit)
    monkeypatch.setattr(interaction, "original_response", AsyncMock(return_value=SimpleNamespace(edit=edit)))
    await play

    assert _shows_win(interaction.last, balance)
    assert int(db.get_user(0, 1)["coins"]) == balance


@pytest.mark.asyncio
@pytest.mark.parametrize("game", ["slots", "roulette"])
async def test_result_is_shown_when_the_first_message_fails(monkeypatch, db, game):
    interaction, play, balance = _play(monkeypatch, db, game)
    send, calls = interaction.response.send_message, []

    async def fail_once(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise http_error()
        return await send(**kwargs)

    interaction.response.send_message = fail_once
    await play

    assert len(interaction.log) == 1 and _shows_win(interaction.last, balance)


@pytest.mark.asyncio
@pytest.mark.parametrize("game", ["slots", "roulette"])
async def test_animation_ends_with_the_result(monkeypatch, db, game):
    interaction, play, balance = _play(monkeypatch, db, game)

    await play

    assert len(interaction.log) == {"slots": 4, "roulette": 5}[game]
    assert [_shows_win(entry, balance) for entry in interaction.log][-2:] == [False, True]
