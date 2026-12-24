from __future__ import annotations

import asyncio

import pytest
from discord import app_commands

import cogs.booster as booster
from cogs.booster import BoosterCog, resolve_booster_emoji
from game_stubs import Bot, Emoji, Guild, Interaction, Member, Message, click, click_all, db, http_error, listen  # noqa: F401

RARITIES = ["common", "uncommon", "rare", "epic", "legendary", "mythic"]
STANDARD = app_commands.Choice(name="Standard-Pack", value="standard")


@pytest.fixture
def shop(db):
    guild = Guild()
    guild.emojis = [Emoji(name="valo_booster")]
    bot = Bot(db, guild)
    db.add_reward_game(guild.id, "valorant")
    db.set_reward_game_emoji(guild.id, "valorant", "valo_booster")
    for rarity in RARITIES:
        db.add_custom_card(0, f"g_{rarity}", f"Spiel {rarity}", rarity, "https://x/x.png", "valorant")
        db.add_server_card(0, f"y_{rarity}", f"Yami {rarity}", rarity, "https://x/x.png")
    return BoosterCog(bot), bot, Member(1, guild)


async def _open(shop, kind: str, count: int = 1) -> Interaction:
    cog, bot, member = shop
    interaction = Interaction(member, bot)
    if kind == "yami":
        await BoosterCog.open.callback(cog, interaction, STANDARD, count)
    else:
        await BoosterCog.opengame.callback(cog, interaction, "valorant", count)
    return interaction


def _pack_type(kind: str) -> str:
    return "standard" if kind == "yami" else "game:valorant"


def _owned(db, kind: str) -> int:
    collection = db.get_server_collection(0, 1) if kind == "yami" else db.get_collection(0, 1)
    return sum(collection.values())


# --- Anzeige --------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 3])
async def test_custom_booster_emoji_is_only_used_where_discord_renders_it(monkeypatch, db, shop, count):
    monkeypatch.setattr(booster, "GODPACK_CHANCE", 0)
    db.add_packs(0, 1, "game:valorant", count)

    embed = (await _open(shop, "game", count)).last["embed"]

    assert "<:" not in embed.author.name and "<:" not in embed.footer.text
    assert "<:valo_booster:1234567890123456789>" in embed.description
    assert "Spiel-Booster (valorant)" in embed.description


@pytest.mark.asyncio
async def test_godpack_is_announced_once_in_the_embed(monkeypatch, db, shop):
    monkeypatch.setattr(booster, "GODPACK_CHANCE", 1)
    db.add_packs(0, 1, "game:valorant", 1)

    embed = (await _open(shop, "game")).last["embed"]

    text = "\n".join([embed.title, embed.author.name, embed.description])
    assert text.count("GODPACK") == 1 and "(valorant)" in text


def test_deleted_booster_emoji_falls_back_to_the_default(db, shop):
    _cog, bot, member = shop
    guild = member.guild
    assert resolve_booster_emoji(guild, db, "valorant") == "<:valo_booster:1234567890123456789>"

    guild.emojis = []

    assert resolve_booster_emoji(guild, db, "valorant") == "🎴"
    for direct in ("🎯", "🇩🇪", "1️⃣", "<a:x:12345678901234567>"):
        db.set_reward_game_emoji(guild.id, "valorant", direct)
        assert resolve_booster_emoji(guild, db, "valorant") == direct


@pytest.mark.asyncio
async def test_collection_counts_only_existing_cards_as_different(db, shop):
    cog, bot, member = shop
    for rarity in RARITIES:
        db.add_server_card_owned(0, 1, f"y_{rarity}")
    db.remove_server_card(0, "y_mythic")
    interaction = Interaction(member, bot)

    await BoosterCog.collection.callback(cog, interaction)

    footer = interaction.last["embed"].footer.text
    assert footer.startswith("5/5 verschiedene") and "6 Karten" in footer


@pytest.mark.asyncio
@pytest.mark.parametrize("clicked", [False, True])
async def test_pack_buttons_are_disabled_after_the_timeout(db, shop, clicked):
    _cog, bot, member = shop
    db.add_packs(0, 1, "standard", 2)
    interaction = await _open(shop, "yami", 2)
    view = interaction.last["view"]
    listen(view)
    if clicked:
        interaction = Interaction(member, bot)
        await click(view._next, interaction)

    view._dispatch_timeout()
    await asyncio.sleep(0.01)

    # Wer lange blättert, überschreitet die 15 Minuten der ersten Interaction. Deshalb
    # läuft die Bearbeitung über den letzten Klick.
    assert interaction.last["view"] is view
    assert all(child.disabled for child in view.children)


@pytest.mark.asyncio
async def test_queued_click_does_not_replace_the_overview(db, shop):
    _cog, bot, member = shop
    db.add_packs(0, 1, "standard", 2)
    view = (await _open(shop, "yami", 2)).last["view"]
    listen(view)
    log: list[dict] = []

    await click_all(*[(button, Interaction(member, bot, log=log)) for button in (view._skip, view._next)])

    assert [entry["embed"] for entry in log] == [view.summary]


@pytest.mark.asyncio
@pytest.mark.parametrize("position", ["first", "last"])
async def test_overview_opens_on_the_second_try_when_discord_fails_once(db, shop, position):
    _cog, bot, member = shop
    db.add_packs(0, 1, "standard", 2)
    view = (await _open(shop, "yami", 2)).last["view"]
    listen(view)
    if position == "last":
        view.idx = len(view.cards) - 2
        await click(view._next, Interaction(member, bot))
    log: list[dict] = []

    # Ein „Weiter", das während der gescheiterten Antwort wartet, darf nichts verstellen.
    await click_all(
        (view._skip, Interaction(member, bot, log=log, error=http_error())),
        (view._next, Interaction(member, bot, log=log)),
    )
    assert view._next.disabled is (position == "last") and not view._skip.disabled
    await click(view._skip, Interaction(member, bot, log=log))

    assert log[-1]["embed"] is view.summary
    assert all(child.disabled for child in view.children) and view.is_finished()


@pytest.mark.asyncio
@pytest.mark.parametrize("button", ["_next", "_skip"])
async def test_pack_buttons_are_disabled_after_a_failed_last_click(db, shop, button):
    _cog, bot, member = shop
    db.add_packs(0, 1, "standard", 2)
    opened = await _open(shop, "yami", 2)
    view = opened.last["view"]
    listen(view)
    await click(getattr(view, button), Interaction(member, bot, error=http_error()))

    view._dispatch_timeout()
    await asyncio.sleep(0.01)

    # Der gescheiterte Klick gibt keinen Zugang zur Nachricht, der vorherige schon.
    assert len(opened.log) == 2 and opened.last["view"] is view
    assert all(child.disabled for child in view.children)


# --- Öffnen und Kaufen als eine Transaktion ---------------------------------------


def _count_commits(db) -> list[str]:
    commits: list[str] = []
    db.conn.set_trace_callback(lambda sql: commits.append(sql) if sql.strip().upper() == "COMMIT" else None)
    return commits


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["yami", "game"])
async def test_many_packs_are_opened_in_one_transaction(monkeypatch, db, shop, kind):
    monkeypatch.setattr(booster, "GODPACK_CHANCE", 0)
    db.add_packs(0, 1, _pack_type(kind), 70)
    commits = _count_commits(db)

    interaction = await _open(shop, kind, 100)

    assert len(commits) == 1
    assert _owned(db, kind) == 350 and db.get_pack_count(0, 1, _pack_type(kind)) == 0
    assert len(interaction.last["view"].cards) == 350


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["yami", "game"])
@pytest.mark.parametrize("failing_call", [1, 7, 500])
async def test_failed_opening_loses_neither_packs_nor_cards(monkeypatch, db, shop, kind, failing_call):
    monkeypatch.setattr(booster, "GODPACK_CHANCE", 0)
    db.add_packs(0, 1, _pack_type(kind), 100)
    roll, calls = booster._roll, []

    def failing_roll(*args):
        calls.append(args)
        if len(calls) == failing_call:
            raise OSError("Speicher voll")
        return roll(*args)

    monkeypatch.setattr(booster, "_roll", failing_roll)
    with pytest.raises(OSError):
        await _open(shop, kind, 100)
    db.add_coins(0, 1, 1)  # Der nächste Schreibvorgang speichert keine halbe Öffnung.

    assert _owned(db, kind) == 0
    assert db.get_pack_count(0, 1, _pack_type(kind)) == 100
    monkeypatch.setattr(booster, "_roll", roll)
    await _open(shop, kind, 100)
    assert _owned(db, kind) == 500 and db.get_pack_count(0, 1, _pack_type(kind)) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["yami", "game"])
async def test_failed_purchase_costs_nothing(monkeypatch, db, shop, kind):
    cog, bot, member = shop
    db.add_coins(0, 1, 1_000_000)
    db.conn.execute("CREATE TRIGGER full BEFORE INSERT ON packs BEGIN SELECT RAISE(ABORT, 'voll'); END")
    interaction = Interaction(member, bot)

    with pytest.raises(Exception, match="voll"):
        if kind == "yami":
            await BoosterCog.buy.callback(cog, interaction, STANDARD, 2)
        else:
            await BoosterCog.buygame.callback(cog, interaction, "valorant", 2)

    assert db.get_user(0, 1)["coins"] == 1_000_000


@pytest.mark.asyncio
async def test_purchase_without_enough_coins_gives_no_packs(db, shop):
    cog, bot, member = shop
    db.add_coins(0, 1, 100)
    yami, game = (Interaction(member, bot) for _ in range(2))

    await BoosterCog.buy.callback(cog, yami, STANDARD, 1)
    await BoosterCog.buygame.callback(cog, game, "valorant", 1)

    assert db.list_packs(0, 1) == {} and db.get_user(0, 1)["coins"] == 100
    assert "Du hast nur" in yami.last["content"] and "Du hast nur" in game.last["content"]


@pytest.mark.parametrize("kind", ["yami", "game"])
def test_fusion_is_one_transaction(db, shop, kind):
    from cogs import fusion

    add = db.add_server_card_owned if kind == "yami" else db.add_card
    prefix = "y" if kind == "yami" else "g"
    add(0, 1, f"{prefix}_common", 5)

    def fuse():
        return fusion.fuse_yami(db, 0, 1, "common") if kind == "yami" else fusion.fuse_game(db, 0, 1, "valorant", "common")

    table = "server_inventory" if kind == "yami" else "card_inventory"
    db.conn.execute(f"CREATE TRIGGER full BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT, 'voll'); END")
    with pytest.raises(Exception, match="voll"):
        fuse()
    assert _owned(db, kind) == 5
    db.conn.execute("DROP TRIGGER full")
    commits = _count_commits(db)

    assert fuse()["ok"]

    assert _owned(db, kind) == 1 and len(commits) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("item", ["luck", "xp"])
async def test_failed_shop_purchase_costs_nothing(db, shop, item):
    from cogs.shop import ShopCog

    _cog, bot, member = shop
    db.add_coins(0, 1, 50_000)
    db.conn.execute("CREATE TRIGGER full BEFORE INSERT ON effects BEGIN SELECT RAISE(ABORT, 'voll'); END")

    with pytest.raises(Exception, match="voll"):
        await ShopCog.buy.callback(ShopCog(bot), Interaction(member, bot), app_commands.Choice(name=item, value=item))

    assert db.get_user(0, 1)["coins"] == 50_000
