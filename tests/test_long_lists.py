from __future__ import annotations

import pytest

from cogs.booster import BoosterCog
from cogs.fun import FunCog
from cogs.gamecards import GameCardsCog
from cogs.marry import MarryCog
from cogs.pages import split_text
from cogs.shop import ShopCog
from cogs.social import SocialCog
from game_stubs import Bot, Emoji, Guild, Interaction, Member, click, db, listen  # noqa: F401


def test_split_text_respects_the_limit_and_keeps_everything():
    assert split_text([], 10) == []
    assert split_text(["aaaa", "bbbb", "cccc"], 9) == ["aaaa\nbbbb", "cccc"]
    assert split_text(["x" * 20], 5) == ["xxxxx"]


async def _all_pages(interaction: Interaction) -> str:
    """Blättert bis zum Ende und prüft dabei jede Seite gegen Discords Limits."""
    view = interaction.last["view"]
    listen(view)
    texts = [interaction.last["embed"].description]
    while not view.next_button.disabled:
        await click(view.next_button, interaction)
        texts.append(interaction.last["embed"].description)
        assert len(interaction.last["embed"]) <= 6000
    assert len(texts) > 1 and all(len(text) <= 4096 for text in texts)
    assert f"Seite {len(texts)}/{len(texts)}" in interaction.last["embed"].footer.text
    return "\n".join(texts)


@pytest.mark.asyncio
async def test_large_yami_collection_and_catalog_are_paged(db):
    guild = Guild()
    bot = Bot(db, guild)
    cog = BoosterCog(bot)
    for i in range(300):
        db.add_server_card(0, f"s{i}", f"Yamikun Karte {i:03d}", "common", "https://x/x.png")
        db.add_server_card_owned(0, 1, f"s{i}", 3)
    collection, catalog = (Interaction(Member(1, guild), bot) for _ in range(2))

    await BoosterCog.collection.callback(cog, collection)
    await BoosterCog.list_.callback(cog, catalog)

    for interaction in (collection, catalog):
        text = await _all_pages(interaction)
        assert all(f"Yamikun Karte {i:03d}" in text for i in range(300))


@pytest.mark.asyncio
async def test_only_the_caller_can_turn_pages(db):
    guild = Guild()
    bot = Bot(db, guild)
    for i in range(300):
        db.add_custom_card(0, f"c{i}", f"Eine Karte {i:03d}", "rare", "https://x/x.png", "lol")
    interaction = Interaction(Member(1, guild), bot)
    await GameCardsCog.listcards.callback(GameCardsCog(bot), interaction, "lol")
    view = interaction.last["view"]
    listen(view)
    stranger = Interaction(Member(2, guild), bot)

    await click(view.next_button, stranger)

    assert view.index == 0 and stranger.last["ephemeral"]


@pytest.mark.asyncio
async def test_long_friend_list_is_paged(db):
    guild = Guild()
    bot = Bot(db, guild)
    for uid in range(1000, 1090):
        Member(uid, guild, f"Freundname {uid}")
        db.send_friend_request(0, 1, uid)
        db.accept_friend(0, uid, 1)
    interaction = Interaction(Member(1, guild), bot)

    await SocialCog.list_.callback(SocialCog(bot), interaction)

    assert "Freundname 1089" in await _all_pages(interaction)


@pytest.mark.asyncio
async def test_friend_requests_and_marriages_are_paged(db):
    guild = Guild()
    bot = Bot(db, guild)
    first = 123456789012345000
    for uid in range(first, first + 200):
        db.send_friend_request(0, uid, 1)
        db.add_marriage(guild.id, 1, uid, 1.7e9)
    requests, marriages = (Interaction(Member(1, guild), bot) for _ in range(2))

    await SocialCog.requests.callback(SocialCog(bot), requests)
    await MarryCog.marriages.callback(MarryCog(bot), marriages)

    assert requests.last["ephemeral"]
    for interaction in (requests, marriages):
        text = await _all_pages(interaction)
        assert all(f"<@{uid}>" in text for uid in range(first, first + 200))


@pytest.mark.asyncio
async def test_packs_and_reward_games_are_paged(db):
    guild = Guild()
    guild.emojis = [Emoji(name="game_booster")]
    bot = Bot(db, guild)
    for i in range(100):
        game = f"counter-strike global {i:02d}"
        db.add_reward_game(guild.id, game)
        db.set_reward_game_emoji(guild.id, game, "game_booster")
        db.add_packs(0, 1, f"game:{game}", 12)
    # Allein die Aliase dieses Spiels sind länger als eine Seite.
    for i in range(80):
        db.add_reward_game_alias(guild.id, "counter-strike global 50", f"alias {i:02d} " + "x" * 80)
    db.add_packs(0, 1, "standard", 3)
    packs, games = (Interaction(Member(1, guild), bot) for _ in range(2))

    await BoosterCog.packs.callback(BoosterCog(bot), packs)
    await GameCardsCog.listgames.callback(GameCardsCog(bot), games)

    assert "aktiv" in games.last["embed"].footer.text
    for interaction in (packs, games):
        assert interaction.last["ephemeral"]
        text = await _all_pages(interaction)
        assert all(f"counter-strike global {i:02d}" in text for i in range(100))
    assert all(f"`alias {i:02d} " in text for i in range(80))


@pytest.mark.asyncio
@pytest.mark.parametrize("games", [1, 12, 40])
async def test_shop_fits_into_one_message_with_many_games(db, games):
    guild = Guild()
    guild.emojis = [Emoji(name="YamiToken"), Emoji(name="Yamicard_booster"), Emoji(name="game_booster")]
    bot = Bot(db, guild)
    for i in range(games):
        game = f"counter-strike global {i:02d}"
        db.add_custom_card(0, f"c{i}", "Karte", "common", "https://x/x.png", game)
        db.add_reward_game(guild.id, game)
        db.set_reward_game_emoji(guild.id, game, "game_booster")
    interaction = Interaction(Member(1, guild), bot)

    await ShopCog.shop.callback(ShopCog(bot), interaction)

    embed = interaction.last["embed"]
    text = "\n".join(field.value for field in embed.fields)
    assert len(embed) <= 6000 and len(embed.fields) <= 25
    assert all(len(field.value) <= 1024 for field in embed.fields)
    assert text.count("**counter-strike") == min(games, 30)
    assert ("und 10 weitere" in text) == (games == 40)
    assert "/booster buygame" in text


@pytest.mark.asyncio
async def test_shop_fits_into_one_message_with_long_game_names(db):
    guild = Guild()
    guild.emojis = [Emoji(name=name.ljust(32, "x")) for name in ("a", "b")] + [Emoji(name="YamiToken")]
    bot = Bot(db, guild)
    for i in range(30):
        game = f"{i:02d}".ljust(100, "x")
        db.add_custom_card(0, f"c{i}", "Karte", "common", "https://x/x.png", game)
        db.add_reward_game(guild.id, game)
        db.set_reward_game_emoji(guild.id, game, guild.emojis[0].name)
    interaction = Interaction(Member(1, guild), bot)

    await ShopCog.shop.callback(ShopCog(bot), interaction)

    embed = interaction.last["embed"]
    text = "\n".join(field.value for field in embed.fields)
    shown = sum(f"**{i:02d}xx" in text for i in range(30))
    assert len(embed) <= 6000 and all(len(field.value) <= 1024 for field in embed.fields)
    assert shown >= 15 and f"und {30 - shown} weitere" in text


def test_eightball_question_fits_into_an_embed_field():
    assert FunCog.eightball.parameters[0].max_value == 1024
