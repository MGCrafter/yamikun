from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import discord
import pytest
from discord import app_commands

import cogs.gamecards as gamecards
from cogs.fusion import fuse_game
from cogs.gamecards import CardPaginator, GameCardsCog, TradeOfferSelect
from cogs.profile import _build_favs
from game_stubs import Bot, Channel, Guild, Interaction, Member, Message, click, click_all, db, http_error, listen  # noqa: F401


def _choice(value: str) -> app_commands.Choice[str]:
    return app_commands.Choice(name=value.title(), value=value)


def _setup(db, *user_ids: int):
    guild = Guild()
    bot = Bot(db, guild)
    return GameCardsCog(bot), bot, guild, *(Member(uid, guild) for uid in user_ids)


def _reward_game(db, guild: Guild, game: str = "minecraft") -> None:
    db.add_custom_card(0, f"custom_{game}_x", "X", "common", "https://x/x.png", game)
    db.add_reward_game(guild.id, game, 30, 12)


# --- Spielzeit ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_members_already_playing_are_tracked_from_the_first_round(db):
    cog, _bot, guild, member = _setup(db, 1)
    _reward_game(db, guild)
    member.activities = [discord.Game("Minecraft")]

    await GameCardsCog.settle_loop.coro(cog)

    start, game, guild_id = cog.active[1]
    assert (game, guild_id) == ("minecraft", guild.id)
    assert start == pytest.approx(time.time(), abs=2)
    assert db.list_packs(0, 1) == {}


@pytest.mark.asyncio
async def test_playtime_is_not_counted_twice_across_servers_and_events(db):
    cog, bot, guild, member = _setup(db, 1)
    other = Guild(222)
    twin = Member(1, other)
    bot.guilds.append(other)
    for server in (guild, other):
        _reward_game(db, server)
    member.activities = twin.activities = [discord.Game("Minecraft")]
    cog.active[1] = (time.time() - 1800, "minecraft", guild.id)

    await GameCardsCog.settle_loop.coro(cog)
    await cog.on_presence_update(member, member)
    await cog.on_presence_update(twin, twin)
    await GameCardsCog.settle_loop.coro(cog)

    assert db.list_packs(0, 1) == {"game:minecraft": 1}
    assert db.get_playtime(0, 1, "minecraft")[0] < 5


@pytest.mark.asyncio
async def test_stop_event_during_credit_is_not_overwritten(db, monkeypatch):
    cog, _bot, guild, member = _setup(db, 1)
    _reward_game(db, guild)
    _reward_game(db, guild, "valorant")
    cog.active[1] = (time.time() - 60, "minecraft", guild.id)
    member.activities = [discord.Game("Valorant")]

    async def stop_playing(*_args) -> None:
        # Während die Gutschrift auf Discord wartet, beendet der User das Spiel.
        monkeypatch.undo()
        member.activities = []
        await cog.on_presence_update(member, member)

    monkeypatch.setattr(cog, "_credit", stop_playing)
    await cog.on_presence_update(member, member)

    assert cog.active == {}


@pytest.mark.asyncio
async def test_failed_drop_message_falls_back_to_dm_and_keeps_tracking(db):
    cog, _bot, guild, first, second = _setup(db, 1, 2)
    _reward_game(db, guild)
    guild.channels[5] = Channel(error=http_error(503))
    db.set_card_channel(guild.id, 5)
    for member in (first, second):
        member.activities = [discord.Game("Minecraft")]
        cog.active[member.id] = (time.time() - 1800, "minecraft", guild.id)

    await GameCardsCog.settle_loop.coro(cog)

    assert len(first.sent) == len(second.sent) == 1
    assert set(cog.active) == {1, 2}


@pytest.mark.asyncio
async def test_error_for_one_player_does_not_stop_the_others(db):
    cog, _bot, guild, first, second = _setup(db, 1, 2)
    _reward_game(db, guild)
    for member in (first, second):
        cog.active[member.id] = (time.time() - 1800, "minecraft", guild.id)

    async def broken(**_kwargs) -> None:
        raise OSError("Verbindung weg")

    first.send = broken
    await GameCardsCog.settle_loop.coro(cog)

    assert db.list_packs(0, 2) == {"game:minecraft": 1}


# --- Handel ---------------------------------------------------------------------


def _forty_cards(db, user_id: int) -> None:
    for i in range(40):
        db.add_custom_card(0, f"custom_lol_{i:02d}", f"Karte {i:02d}", "common", "https://x/x.png", "lol")
        db.add_card(0, user_id, f"custom_lol_{i:02d}")


def _dropdown(view) -> list[str]:
    return [o.value for o in next(c for c in view.children if isinstance(c, TradeOfferSelect)).options]


@pytest.mark.asyncio
async def test_trade_can_ask_for_a_card_beyond_the_dropdown(db):
    cog, bot, _guild, buyer, seller = _setup(db, 1, 2)
    _forty_cards(db, 2)
    db.add_coins(0, 1, 500)
    interaction = Interaction(buyer, bot)

    await GameCardsCog.trade.callback(cog, interaction, seller, None, 500, "karte 39")

    view = interaction.last["view"]
    listen(view)
    assert view.partner_card == "custom_lol_39"
    assert len(_dropdown(view)) == 25 and _dropdown(view)[0] == "custom_lol_39"
    await click(view.accept, Interaction(buyer, bot))
    assert db.get_collection(0, 1) == {}
    await click(view.accept, Interaction(seller, bot))
    assert db.get_collection(0, 1) == {"custom_lol_39": 1}
    assert db.get_user(0, 2)["coins"] == 500


async def _open_sale(db, bot, cog, buyer, seller, *, accepted_by=()):
    """Kauf für 10.000 Coins, bei dem beide Seiten mehrfach zahlen könnten."""
    db.add_custom_card(0, "c", "Karte", "mythic", "https://x/x.png", "lol")
    db.add_card(0, seller.id, "c", 3)
    db.add_coins(0, buyer.id, 50_000)
    interaction = Interaction(buyer, bot)
    await GameCardsCog.trade.callback(cog, interaction, seller, None, 10_000, "c")
    view = interaction.last["view"]
    listen(view)
    for member in accepted_by:
        await click(view.accept, Interaction(member, bot))
    return view


@pytest.mark.asyncio
async def test_queued_accept_clicks_trade_only_once(db):
    cog, bot, _guild, buyer, seller = _setup(db, 1, 2)
    view = await _open_sale(db, bot, cog, buyer, seller, accepted_by=[buyer])
    log: list[dict] = []

    await click_all(*[(view.accept, Interaction(seller, bot, log=log)) for _ in range(3)])

    assert [db.get_user(0, uid)["coins"] for uid in (1, 2)] == [40_000, 10_000]
    assert db.get_collection(0, 1) == {"c": 1} and db.get_collection(0, 2) == {"c": 2}
    assert len(log) == 1 and "abgeschlossen" in log[0]["embed"].title


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["accept", "decline"])
async def test_the_first_of_two_trade_answers_wins(db, first):
    cog, bot, _guild, buyer, seller = _setup(db, 1, 2)
    view = await _open_sale(db, bot, cog, buyer, seller, accepted_by=[buyer])
    log: list[dict] = []
    select = next(c for c in view.children if isinstance(c, TradeOfferSelect))
    choose = Interaction(seller, bot, log=log)
    choose.data = {"values": ["c"]}
    answers = [(view.accept, Interaction(seller, bot, log=log)), (view.decline, Interaction(seller, bot, log=log))]

    await click_all(*(answers if first == "accept" else reversed(answers)), (select, choose))

    assert db.get_collection(0, 1) == ({"c": 1} if first == "accept" else {})
    assert len(log) == 1


@pytest.mark.asyncio
async def test_expired_trade_cannot_be_accepted_by_a_queued_click(db):
    cog, bot, _guild, buyer, seller = _setup(db, 1, 2)
    view = await _open_sale(db, bot, cog, buyer, seller, accepted_by=[buyer])

    await asyncio.gather(view.on_timeout(), click_all((view.accept, Interaction(seller, bot))))

    assert db.get_collection(0, 1) == {}
    assert db.get_user(0, 1)["coins"] == 50_000


@pytest.mark.asyncio
async def test_failed_trade_changes_nothing(db, monkeypatch):
    db.add_card(0, 1, "a")
    db.add_card(0, 2, "b")
    db.add_coins(0, 1, 500)
    db.conn.execute("CREATE TRIGGER full BEFORE UPDATE OF coins ON levels BEGIN SELECT RAISE(ABORT, 'voll'); END")

    with pytest.raises(Exception, match="voll"):
        db.trade_with_coins(0, 1, "a", 2, "b", 500)
    db.conn.execute("DROP TRIGGER full")
    db.add_coins(0, 3, 1)  # Der nächste Schreibvorgang darf keinen halben Tausch speichern.

    assert db.get_collection(0, 1) == {"a": 1} and db.get_collection(0, 2) == {"b": 1}


@pytest.mark.asyncio
async def test_trade_result_is_shown_when_the_answer_to_the_click_fails(db):
    cog, bot, _guild, buyer, seller = _setup(db, 1, 2)
    view = await _open_sale(db, bot, cog, buyer, seller, accepted_by=[buyer])
    log: list[dict] = []
    view.message = Message(log)

    await click(view.accept, Interaction(seller, bot, error=http_error()))

    assert db.get_collection(0, 1) == {"c": 1}
    assert "abgeschlossen" in log[-1]["embed"].title


@pytest.mark.asyncio
async def test_trade_explains_a_shortened_dropdown(db):
    cog, bot, _guild, buyer, seller = _setup(db, 1, 2)
    _forty_cards(db, 2)
    db.add_coins(0, 1, 500)
    interaction = Interaction(buyer, bot)

    await GameCardsCog.trade.callback(cog, interaction, seller, None, 500)

    assert "25 von 40" in interaction.last["embed"].footer.text


@pytest.mark.asyncio
async def test_trade_rejects_a_wanted_card_the_partner_does_not_own(db):
    cog, bot, _guild, buyer, seller = _setup(db, 1, 2)
    db.add_card(0, 2, "custom_lol_a")
    db.add_coins(0, 1, 500)
    interaction = Interaction(buyer, bot)

    await GameCardsCog.trade.callback(cog, interaction, seller, None, 500, "gibt es nicht")

    assert "besitzt diese Karte nicht" in interaction.last["content"]


@pytest.mark.asyncio
async def test_partner_autocomplete_searches_the_chosen_member(db):
    _cog, bot, _guild, buyer = _setup(db, 1)
    _forty_cards(db, 2)

    found = await gamecards._partner_card_autocomplete(
        Interaction(buyer, bot, partner=SimpleNamespace(id=2)), "39"
    )
    nobody = await gamecards._partner_card_autocomplete(Interaction(buyer, bot), "")

    assert [c.value for c in found] == ["custom_lol_39"]
    assert nobody == []


@pytest.mark.asyncio
async def test_autocomplete_names_fit_the_discord_limit(db):
    _cog, bot, guild, member = _setup(db, 1)
    long = "x" * 100
    db.add_custom_card(0, "c", long, "common", "https://x/x.png", long)
    db.add_server_card(0, "s", long, "common", "https://x/x.png")
    db.add_card(0, 1, "c", 12)
    db.add_packs(0, 1, f"game:{long}", 3)
    db.add_reward_game(guild.id, long)

    from cogs import booster

    for complete in (
        gamecards._card_autocomplete, gamecards._custom_card_autocomplete,
        gamecards._game_autocomplete, gamecards._owned_card_autocomplete,
        booster._server_card_autocomplete, booster._game_with_cards_autocomplete,
        booster._owned_game_pack_autocomplete,
    ):
        choices = await complete(Interaction(member, bot), "")
        assert [len(c.name) for c in choices] == [100], complete.__name__


# --- Entfernen und verwaiste Karten ---------------------------------------------


@pytest.mark.asyncio
async def test_discard_only_removes_the_confirmed_amount_once(db):
    cog, bot, _guild, member = _setup(db, 1)
    db.add_custom_card(0, "c", "Karte", "common", "https://x/x.png", "lol")
    db.add_card(0, 1, "c", 10)
    interaction = Interaction(member, bot)
    await GameCardsCog.discard.callback(cog, interaction, "c", 3)
    view = interaction.last["view"]
    listen(view)

    first = await click(view.confirm, Interaction(member, bot, latency=0.02), wait=False)
    while db.get_collection(0, 1)["c"] == 10:
        await asyncio.sleep(0)
    await click(view.confirm, Interaction(member, bot))
    await first

    assert db.get_collection(0, 1) == {"c": 7}


@pytest.mark.asyncio
@pytest.mark.parametrize(("buttons", "left"), [
    (["confirm", "confirm"], 7), (["cancel", "confirm"], 10), (["confirm", "cancel"], 7),
])
async def test_queued_discard_clicks_count_only_once(db, buttons, left):
    cog, bot, _guild, member = _setup(db, 1)
    db.add_custom_card(0, "c", "Karte", "common", "https://x/x.png", "lol")
    db.add_card(0, 1, "c", 10)
    interaction = Interaction(member, bot)
    await GameCardsCog.discard.callback(cog, interaction, "c", 3)
    view = interaction.last["view"]
    listen(view)
    log: list[dict] = []

    await click_all(*[(getattr(view, name), Interaction(member, bot, log=log)) for name in buttons])

    assert db.get_collection(0, 1) == {"c": left}
    assert len(log) == 1


@pytest.mark.asyncio
async def test_discard_all_keeps_cards_received_after_the_question(db):
    cog, bot, _guild, member = _setup(db, 1)
    db.add_custom_card(0, "c", "Karte", "common", "https://x/x.png", "lol")
    db.add_card(0, 1, "c", 3)
    interaction = Interaction(member, bot)
    await GameCardsCog.discard.callback(cog, interaction, "Karte", None)
    view = interaction.last["view"]
    listen(view)
    db.add_card(0, 1, "c", 2)

    await click(view.confirm, interaction)

    assert db.get_collection(0, 1) == {"c": 2}
    assert "3× Karte" in interaction.last["content"]


@pytest.mark.asyncio
async def test_cards_without_definition_can_be_discarded_and_traded(db):
    cog, bot, _guild, member, partner = _setup(db, 1, 2)
    db.add_card(0, 1, "custom_lol_weg", 2)
    db.add_card(0, 2, "custom_lol_andere")
    discard = Interaction(member, bot)
    await GameCardsCog.discard.callback(cog, discard, "custom_lol_weg", 1)
    trade = Interaction(member, bot)
    await GameCardsCog.trade.callback(cog, trade, partner, "custom_lol_weg", 0)

    assert discard.last["view"].amount == 1
    assert trade.last["view"].initiator_card == "custom_lol_weg"


# --- Neue Karten ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_adding_an_existing_card_changes_nothing(db, monkeypatch):
    monkeypatch.setenv("WEB_OWNER_IDS", "1")
    cog, bot, _guild, owner = _setup(db, 1)
    add = GameCardsCog.addcard.callback
    await add(cog, Interaction(owner, bot), "valorant", "Jett", _choice("common"), "https://x/a.png")
    again = Interaction(owner, bot)

    await add(cog, again, "Valorant", "Jett ", _choice("mythic"), "https://x/b.png")
    await add(cog, Interaction(owner, bot), "valorant", "Jétt", _choice("rare"), "https://x/c.png")
    await add(cog, Interaction(owner, bot), "valorant", "Jtt", _choice("epic"), "https://x/d.png")

    cards = {c[1]: (c[0], c[2]) for c in db.list_custom_cards(0)}
    assert "schon" in again.last["content"]
    assert cards["Jett"] == ("custom_valorant_jett", "common")
    assert cards["Jétt"][1] == "rare" and cards["Jtt"][1] == "epic"
    assert cards["Jétt"][0] != cards["Jtt"][0]


@pytest.mark.asyncio
async def test_adding_an_existing_yami_card_changes_nothing(db, monkeypatch):
    from cogs.booster import BoosterCog

    monkeypatch.setenv("WEB_OWNER_IDS", "1")
    _cog, bot, _guild, owner = _setup(db, 1)
    cog = BoosterCog(bot)
    add = BoosterCog.add.callback
    await add(cog, Interaction(owner, bot), "Yami Gold", _choice("common"), "https://x/a.png")
    again = Interaction(owner, bot)

    await add(cog, again, "yami gold", _choice("mythic"), "https://x/b.png")
    await add(cog, Interaction(owner, bot), "Yami (Gold)", _choice("epic"), "https://x/c.png")

    assert "schon" in again.last["content"]
    assert [(c[1], c[2]) for c in db.list_server_cards(0)] == [("Yami Gold", "common"), ("Yami (Gold)", "epic")]


# --- Fusion, Lieblingskarte, Texte ----------------------------------------------


def _fusion_cards(db, **counts: int) -> None:
    db.add_custom_card(0, "ziel", "Ziel", "uncommon", "https://x/x.png", "lol")
    for cid, count in counts.items():
        db.add_custom_card(0, cid, cid, "common", "https://x/x.png", "lol")
        db.add_card(0, 1, cid, count)


def test_fusion_uses_duplicates_before_single_cards(db):
    _fusion_cards(db, a=1, b=1, c=1, z=20)

    assert fuse_game(db, 0, 1, "lol", "common")["ok"]
    assert db.get_collection(0, 1) == {"a": 1, "b": 1, "c": 1, "z": 15, "ziel": 1}


def test_fusion_takes_single_cards_when_duplicates_run_out(db):
    _fusion_cards(db, a=1, b=1, c=3)

    assert fuse_game(db, 0, 1, "lol", "common")["ok"]
    assert db.get_collection(0, 1) == {"ziel": 1}


def test_favorite_card_disappears_when_it_is_no_longer_owned(db):
    db.add_custom_card(0, "c", "Karte", "mythic", "https://x/x.png", "lol")
    db.add_card(0, 1, "c")
    db.set_fav_game_card(0, 1, "lol", "c")
    assert [fav[1] for fav in _build_favs(db, 0, 1)] == ["c"]

    db.remove_card(0, 1, "c")

    assert _build_favs(db, 0, 1) == []


@pytest.mark.asyncio
async def test_foreign_collection_is_not_called_yours(db):
    cog, _bot, _guild, viewer, owner = _setup(db, 1, 2)
    cards = [("Karte", "common", None, "lol", 3)]

    foreign = CardPaginator(cog, viewer_id=viewer.id, owner=owner, cards=cards).embed()
    own = CardPaginator(cog, viewer_id=viewer.id, owner=viewer, cards=cards).embed()

    assert "deiner" not in foreign.description and "**3×**" in foreign.description
    assert "In deiner Sammlung: **3×**" in own.description


@pytest.mark.asyncio
async def test_listcards_says_that_nothing_drops_without_cards(db):
    cog, bot, _guild, mod = _setup(db, 1)
    interaction = Interaction(mod, bot)

    await GameCardsCog.listcards.callback(cog, interaction, "valorant")

    assert "droppt dort nichts" in interaction.last["content"]
