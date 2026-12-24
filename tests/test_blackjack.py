from __future__ import annotations

import asyncio

import discord
import pytest

import cogs.blackjack as blackjack
from cogs.blackjack import BlackjackCog, DuelChallengeView, DuelGameView, is_blackjack
from db import Database
from game_stubs import Bot, Guild, Interaction, Member, Message, click, click_all, db, http_error, listen  # noqa: F401


@pytest.fixture
def table(db):
    guild = Guild()
    bot = Bot(db, guild)
    players = [Member(1, guild, "Anna"), Member(2, guild, "Ben")]
    for player in players:
        db.add_coins(guild.id, player.id, 1000)
    return bot, BlackjackCog(bot), *players


def _coins(db, *user_ids: int) -> list[int]:
    return [int(db.get_user(0, uid)["coins"]) for uid in user_ids]


def _open_stakes(db) -> int:
    return db.conn.execute("SELECT COUNT(*) FROM open_stakes").fetchone()[0]


def _deal(monkeypatch, *cards: str) -> None:
    """Legt fest, welche Karten der Reihe nach gezogen werden (danach nur Fünfen)."""
    monkeypatch.setattr(
        blackjack, "make_deck", lambda: [("5", "♠")] * 30 + [(rank, "♥") for rank in reversed(cards)]
    )


async def _start_duel(monkeypatch, table, *cards: str, bet: int = 300, starter: int = 0) -> DuelGameView:
    """Startet ein Duell; ``starter`` ist das Ergebnis der Auslosung (0 = Anna, 1 = Ben)."""
    bot, cog, anna, ben = table
    _deal(monkeypatch, *cards)
    monkeypatch.setattr(blackjack.random, "randrange", lambda _players: starter)
    challenge = DuelChallengeView(cog, anna, ben, bet)
    listen(challenge)
    interaction = Interaction(ben, bot)
    challenge.message = Message(interaction.log)
    await click(challenge.accept, interaction)
    return interaction.last["view"]


# --- Einzelspiel ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_first_message_refunds_the_bet(monkeypatch, db, table):
    bot, cog, anna, _ben = table
    _deal(monkeypatch, "9", "7", "8", "6")

    with pytest.raises(discord.HTTPException):
        await BlackjackCog.blackjack.callback(cog, Interaction(anna, bot, error=http_error()), 400)

    assert _coins(db, 1) == [1000]
    assert _open_stakes(db) == 0


@pytest.mark.asyncio
async def test_restart_refunds_open_bets_exactly_once(monkeypatch, db, table):
    bot, cog, anna, _ben = table
    _deal(monkeypatch, "9", "7", "5", "6")  # Dealer 9/7, Anna 5/6
    interaction = Interaction(anna, bot)
    await BlackjackCog.blackjack.callback(cog, interaction, 200)
    view = interaction.last["view"]
    listen(view)
    monkeypatch.setattr(view, "_refresh", lambda _interaction: asyncio.sleep(0))
    await click(view.double, Interaction(anna, bot))
    assert _coins(db, 1) == [600]

    path = db.conn.execute("PRAGMA database_list").fetchone()["file"]
    restarted = Database(path)
    try:
        for _ in range(2):
            await BlackjackCog(Bot(restarted)).cog_load()
            assert _coins(restarted, 1) == [1000]
    finally:
        restarted.close()

    # Eine noch laufende alte Partie darf danach nichts mehr auszahlen.
    view._settle()
    assert _coins(db, 1) == [1000]


@pytest.mark.asyncio
async def test_finished_game_pays_out_and_clears_the_stake(monkeypatch, db, table):
    bot, cog, anna, _ben = table
    _deal(monkeypatch, "10", "7", "10", "9")  # Dealer 17, Anna 19
    interaction = Interaction(anna, bot)
    await BlackjackCog.blackjack.callback(cog, interaction, 200)
    view = interaction.last["view"]
    listen(view)
    assert _open_stakes(db) == 1

    await click(view.stand, interaction)

    assert _coins(db, 1) == [1200]
    assert _open_stakes(db) == 0
    assert "+200" in interaction.last["embed"].description


async def _start_solo(monkeypatch, table, *cards: str, bet: int = 200):
    bot, cog, anna, _ben = table
    _deal(monkeypatch, *cards)
    interaction = Interaction(anna, bot)
    await BlackjackCog.blackjack.callback(cog, interaction, bet)
    view = interaction.last["view"]
    listen(view)
    return view


@pytest.mark.asyncio
async def test_result_is_shown_when_the_answer_to_the_click_fails(monkeypatch, db, table):
    bot, _cog, anna, _ben = table
    view = await _start_solo(monkeypatch, table, "10", "7", "10", "9")
    log: list[dict] = []
    view.message = Message(log)

    await click(view.stand, Interaction(anna, bot, error=http_error()))

    assert _coins(db, 1) == [1200]
    assert "Ergebnis" in log[-1]["embed"].title and "+200" in log[-1]["embed"].description
    assert view.is_finished() and all(child.disabled for child in view.children)


@pytest.mark.asyncio
@pytest.mark.parametrize("later", ["click", "timeout"])
async def test_result_is_shown_later_when_discord_is_completely_down(monkeypatch, db, table, later):
    bot, _cog, anna, _ben = table
    view = await _start_solo(monkeypatch, table, "10", "7", "10", "9")
    view.message = Message([], error=http_error())
    monkeypatch.setattr(view, "on_error", lambda *_args: asyncio.sleep(0))
    await click(view.stand, Interaction(anna, bot, error=http_error()))
    log: list[dict] = []
    view.message = Message(log)

    if later == "click":
        await click(view.hit, Interaction(anna, bot, log=log))
    else:
        view._dispatch_timeout()
        await asyncio.sleep(0.01)

    assert "+200" in log[-1]["embed"].description
    assert _coins(db, 1) == [1200] and _open_stakes(db) == 0


@pytest.mark.asyncio
async def test_queued_clicks_after_the_last_card_change_nothing(monkeypatch, db, table):
    bot, _cog, anna, _ben = table
    view = await _start_solo(monkeypatch, table, "10", "7", "10", "9")
    errors: list[Exception] = []

    async def on_error(_interaction, error, _item) -> None:
        errors.append(error)

    monkeypatch.setattr(view, "on_error", on_error)
    log: list[dict] = []
    await click_all(*[(button, Interaction(anna, bot, log=log)) for button in (view.stand, view.hit, view.double)])

    assert errors == []
    assert len(view.hands[0].cards) == 2
    assert _coins(db, 1) == [1200]
    assert all("+200" in entry["embed"].description for entry in log)


@pytest.mark.asyncio
async def test_drawn_card_is_shown_when_the_answer_to_the_click_fails(monkeypatch, db, table):
    bot, _cog, anna, _ben = table
    view = await _start_solo(monkeypatch, table, "10", "7", "2", "3")
    log: list[dict] = []
    view.message = Message(log)

    await click(view.hit, Interaction(anna, bot, error=http_error()))

    assert "(**10**)" in log[-1]["embed"].fields[1].value
    assert not view.is_finished()


@pytest.mark.asyncio
async def test_natural_blackjack_is_shown_on_the_second_try(monkeypatch, db, table):
    bot, cog, anna, _ben = table
    _deal(monkeypatch, "10", "7", "A", "K")
    interaction = Interaction(anna, bot)
    send = interaction.response.send_message
    interaction.response.send_message = Interaction(anna, bot, error=http_error())._send
    interaction.followup.send = send

    await BlackjackCog.blackjack.callback(cog, interaction, 200)

    assert _coins(db, 1) == [1300]
    assert "+300" in interaction.last["embed"].description


# --- Duell ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_duel_starter_is_drawn_at_random(monkeypatch, db, table):
    for uid in (1, 2):
        db.add_coins(0, uid, 100_000)
    starters = set()
    for _ in range(40):
        bot, cog, anna, ben = table
        _deal(monkeypatch, "10", "8", "10", "2")
        challenge = DuelChallengeView(cog, anna, ben, 10)
        listen(challenge)
        interaction = Interaction(ben, bot)
        await click(challenge.accept, interaction)
        game = interaction.last["view"]
        assert f"{game._current_player().mention} ist am Zug" in interaction.last["embed"].description
        starters.add(game._current_player().id)

    assert starters == {1, 2}


@pytest.mark.asyncio
@pytest.mark.parametrize("starter", [0, 1])
async def test_duel_lets_both_play_whoever_starts(monkeypatch, db, table, starter):
    bot, _cog, *players = table
    game = await _start_duel(monkeypatch, table, "10", "8", "10", "2", starter=starter)  # Anna 18, Ben 12
    first, second = players[starter], players[1 - starter]
    listen(game)
    early = Interaction(second, bot)

    await click(game.stand, early)
    await click(game.stand, Interaction(first, bot))
    await click(game.stand, Interaction(second, bot))

    assert "nicht am Zug" in early.last["content"]
    assert _coins(db, 1, 2) == [1300, 700] and _open_stakes(db) == 0


@pytest.mark.asyncio
async def test_duel_skips_a_drawn_starter_who_already_has_21(monkeypatch, db, table):
    game = await _start_duel(monkeypatch, table, "10", "8", "A", "K", starter=1)  # Ben hat 21

    assert game._current_player().id == 1


@pytest.mark.asyncio
async def test_duel_result_is_shown_when_the_answer_to_the_click_fails(monkeypatch, db, table):
    bot, _cog, anna, ben = table
    game = await _start_duel(monkeypatch, table, "10", "8", "10", "2")
    listen(game)
    log: list[dict] = []
    game.message = Message(log)

    await click(game.stand, Interaction(anna, bot, error=http_error()))
    assert "<@2> ist am Zug" in log[-1]["embed"].description
    await click(game.stand, Interaction(ben, bot, error=http_error()))

    assert "<@1> gewinnt" in log[-1]["embed"].description
    assert _coins(db, 1, 2) == [1300, 700]


@pytest.mark.asyncio
@pytest.mark.parametrize("later", ["click", "timeout"])
async def test_duel_result_is_shown_later_when_discord_is_completely_down(monkeypatch, db, table, later):
    bot, _cog, anna, ben = table
    game = await _start_duel(monkeypatch, table, "10", "8", "10", "2")
    listen(game)
    monkeypatch.setattr(game, "on_error", lambda *_args: asyncio.sleep(0))
    await click(game.stand, Interaction(anna, bot))
    game.message = Message([], error=http_error())
    await click(game.stand, Interaction(ben, bot, error=http_error()))
    log: list[dict] = []
    game.message = Message(log)

    if later == "click":
        await click(game.hit, Interaction(anna, bot, log=log))
    else:
        game._dispatch_timeout()
        await asyncio.sleep(0.01)

    assert "<@1> gewinnt" in log[-1]["embed"].description
    assert _coins(db, 1, 2) == [1300, 700]


@pytest.mark.asyncio
async def test_immediate_duel_result_is_shown_when_the_answer_fails(monkeypatch, db, table):
    bot, cog, anna, ben = table
    _deal(monkeypatch, "K", "A", "K", "A")
    challenge = DuelChallengeView(cog, anna, ben, 300)
    listen(challenge)
    log: list[dict] = []
    challenge.message = Message(log)

    await click(challenge.accept, Interaction(ben, bot, error=http_error()))

    assert "Push" in log[-1]["embed"].description and log[-1]["view"] is None
    assert _coins(db, 1, 2) == [1000, 1000]


@pytest.mark.asyncio
async def test_expired_challenge_cannot_be_accepted_by_a_queued_click(monkeypatch, db, table):
    bot, cog, anna, ben = table
    challenge = DuelChallengeView(cog, anna, ben, 300)
    listen(challenge)
    challenge.message = Message([])

    await asyncio.gather(challenge.on_timeout(), click_all((challenge.accept, Interaction(ben, bot))))

    assert _coins(db, 1, 2) == [1000, 1000] and _open_stakes(db) == 0


@pytest.mark.asyncio
async def test_duel_timeout_gives_the_other_player_a_turn(monkeypatch, db, table):
    bot, _cog, _anna, ben = table
    game = await _start_duel(monkeypatch, table, "10", "8", "10", "2")  # Anna 18, Ben 12
    log: list[dict] = []
    game.message = Message(log)

    await game.on_timeout()  # Anna reagiert nicht

    assert _coins(db, 1, 2) == [700, 700]
    follow_up = log[-1]["view"]
    assert follow_up is not game and follow_up.timeout == blackjack.GAME_TIMEOUT
    assert log[-1]["embed"].description.startswith("⏱️ <@1>")
    listen(follow_up)
    await click(follow_up.hit, Interaction(ben, bot))
    await click(follow_up.stand, Interaction(ben, bot))
    # 12 + 5 = 17, Anna gewinnt mit 18, aber Ben durfte spielen.
    assert _coins(db, 1, 2) == [1300, 700]
    assert _open_stakes(db) == 0


@pytest.mark.asyncio
async def test_duel_settles_when_both_players_time_out(monkeypatch, db, table):
    game = await _start_duel(monkeypatch, table, "10", "2", "10", "8")
    log: list[dict] = []
    game.message = Message(log)

    await game.on_timeout()
    await log[-1]["view"].on_timeout()

    assert _coins(db, 1, 2) == [700, 1300]
    assert "Ergebnis" in log[-1]["embed"].title


@pytest.mark.asyncio
async def test_duel_is_refunded_when_the_next_turn_cannot_be_shown(monkeypatch, db, table):
    game = await _start_duel(monkeypatch, table, "10", "8", "10", "2")
    game.message = Message([], error=http_error(404, discord.NotFound))

    await game.on_timeout()

    assert _coins(db, 1, 2) == [1000, 1000]
    assert _open_stakes(db) == 0


@pytest.mark.asyncio
async def test_accept_and_withdraw_at_the_same_time_only_count_once(monkeypatch, db, table):
    bot, cog, anna, ben = table
    _deal(monkeypatch, "10", "8", "10", "2")
    challenge = DuelChallengeView(cog, anna, ben, 300)
    listen(challenge)
    log: list[dict] = []
    clicks = [
        await click(challenge.accept, Interaction(ben, bot, log=log, latency=0.02), wait=False),
        await click(challenge.decline, Interaction(anna, bot, log=log), wait=False),
        await click(challenge.accept, Interaction(ben, bot, log=log), wait=False),
    ]
    await asyncio.gather(*clicks)

    assert _coins(db, 1, 2) == [700, 700]
    assert len(log) == 1 and isinstance(log[0]["view"], DuelGameView)


@pytest.mark.asyncio
async def test_withdrawn_duel_cannot_be_accepted(db, table):
    bot, cog, anna, ben = table
    challenge = DuelChallengeView(cog, anna, ben, 300)
    listen(challenge)
    log: list[dict] = []
    clicks = [
        await click(challenge.decline, Interaction(anna, bot, log=log, latency=0.02), wait=False),
        await click(challenge.accept, Interaction(ben, bot, log=log), wait=False),
    ]
    await asyncio.gather(*clicks)

    assert _coins(db, 1, 2) == [1000, 1000]
    assert [entry["content"] for entry in log] == ["❌ Duell zurückgezogen."]


@pytest.mark.asyncio
async def test_duel_takes_no_stake_when_one_player_is_short(db, table):
    bot, cog, anna, ben = table
    challenge = DuelChallengeView(cog, anna, ben, 300)
    listen(challenge)
    db.spend_coins(0, 2, 900)
    interaction = Interaction(ben, bot)

    await click(challenge.accept, interaction)

    assert _coins(db, 1, 2) == [1000, 100]
    assert _open_stakes(db) == 0
    assert "<@2>" in interaction.last["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("button", "text"), [("decline", "abgelehnt"), ("accept", "nicht mehr genug Coins")])
async def test_cancelled_duel_is_shown_when_the_answer_to_the_click_fails(db, table, button, text):
    bot, cog, anna, ben = table
    challenge = DuelChallengeView(cog, anna, ben, 300)
    listen(challenge)
    log: list[dict] = []
    challenge.message = Message(log)
    db.spend_coins(0, 2, 900)

    await click(getattr(challenge, button), Interaction(ben, bot, error=http_error()))

    assert text in log[-1]["content"]
    assert all(child.disabled for child in log[-1]["view"].children)


@pytest.mark.asyncio
async def test_failed_duel_start_refunds_both_players(db, table):
    bot, cog, anna, ben = table
    challenge = DuelChallengeView(cog, anna, ben, 300)
    listen(challenge)
    log: list[dict] = []
    challenge.message = Message(log)

    await click(challenge.accept, Interaction(ben, bot, error=http_error()))

    assert _coins(db, 1, 2) == [1000, 1000]
    assert "zurück" in log[-1]["content"]


@pytest.mark.asyncio
async def test_duel_with_two_naturals_ends_immediately(monkeypatch, db, table):
    bot, cog, anna, ben = table
    _deal(monkeypatch, "K", "A", "K", "A")
    challenge = DuelChallengeView(cog, anna, ben, 300)
    listen(challenge)
    interaction = Interaction(ben, bot)

    await click(challenge.accept, interaction)

    assert is_blackjack([("K", "♥"), ("A", "♥")])
    assert "Push" in interaction.last["embed"].description
    assert interaction.last["view"] is None
    assert _coins(db, 1, 2) == [1000, 1000]
    assert _open_stakes(db) == 0
