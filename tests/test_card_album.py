from __future__ import annotations

from itertools import combinations
from pathlib import Path

import pytest

from cogs.booster import GAMECARD_PACK
from cogs.webpanel import CARD_SHARD_REWARDS
from db import Database
from test_access_control import db, panel  # noqa: F401


ROOT = Path(__file__).resolve().parents[1]


def test_dismantle_keeps_last_copy_and_persists_global_shards(tmp_path):
    path = tmp_path / "bot.db"
    db = Database(str(path))
    try:
        db.add_card(111, 42, "card-a", 3)

        ok, shards, remaining = db.dismantle_card_duplicate(111, 42, "card-a", 80)
        assert (ok, shards, remaining) == (True, 80, 2)

        # Karten und Splitter sind serverübergreifend global.
        ok, shards, remaining = db.dismantle_card_duplicate(999, 42, "card-a", 80)
        assert (ok, shards, remaining) == (True, 160, 1)

        ok, shards, remaining = db.dismantle_card_duplicate(111, 42, "card-a", 80)
        assert (ok, shards, remaining) == (False, 160, 1)
    finally:
        db.close()

    reopened = Database(str(path))
    try:
        assert reopened.get_card_shards(555, 42) == 160
        assert reopened.get_collection(555, 42)["card-a"] == 1
    finally:
        reopened.close()


def test_shards_exchange_is_atomic_and_uses_existing_game_pack_inventory(tmp_path):
    db = Database(str(tmp_path / "bot.db"))
    try:
        pack_type = "game:elden ring"
        ok, shards, packs = db.exchange_card_shards_for_pack(1, 7, pack_type, 400)
        assert (ok, shards, packs) == (False, 0, 0)

        db.add_card(1, 7, "duplicate", 2)
        assert db.dismantle_card_duplicate(1, 7, "duplicate", 500)[0]

        ok, shards, packs = db.exchange_card_shards_for_pack(1, 7, pack_type, 400)
        assert (ok, shards, packs) == (True, 100, 1)
        assert db.list_packs(999, 7)[pack_type] == 1

        # Fehlgeschlagener zweiter Tausch verändert weder Guthaben noch Packbestand.
        ok, shards, packs = db.exchange_card_shards_for_pack(1, 7, pack_type, 400)
        assert (ok, shards, packs) == (False, 100, 1)
    finally:
        db.close()


async def _album(panel, *rarities: str) -> tuple[dict, dict]:
    """Legt ein Spiel mit je einer Karte dieser Seltenheiten an; (Spiel im Album, Eintausch-Antwort)."""
    game = "+".join(rarities)
    for rarity in rarities:
        panel.cog.db.add_custom_card(0, f"{game}_{rarity}", rarity, rarity, None, game)
    dashboard = await (await panel.client.get("/api/u/111/dashboard")).json()
    entry = next(g for g in dashboard["games"] if g["game"] == game)
    response = await panel.client.post(
        "/api/u/111/boosters/exchange", json={"game": game}, headers=panel.client.csrf
    )
    return entry, await response.json()


@pytest.mark.asyncio
async def test_duplicates_of_one_pack_never_pay_for_the_next(panel):
    weights = GAMECARD_PACK["weights"]
    panel.cog.db.conn.execute("INSERT INTO card_shards (guild_id, user_id, balance) VALUES (0, 42, 1000000)")
    for size in range(1, 7):
        for rarities in combinations(weights, size):
            album, paid = await _album(panel, *rarities)
            # Wer alle Karten hat, zerlegt jede gezogene Karte.
            worth = GAMECARD_PACK["cards"] * sum(
                weights[r] * CARD_SHARD_REWARDS[r] for r in rarities
            ) / sum(weights[r] for r in rarities)
            assert worth <= 0.7 * paid["cost"], rarities
            assert album["booster_cost"] == paid["cost"], rarities
            assert paid["cost"] == 400 or "common" not in rarities, rarities
    balance = panel.cog.db.get_card_shards(0, 42)
    assert (await _album(panel, "legendary"))[1]["shards"] == balance - 2400


@pytest.mark.asyncio
async def test_exchange_without_enough_shards_for_a_rare_game_is_refused(panel):
    panel.cog.db.conn.execute("INSERT INTO card_shards (guild_id, user_id, balance) VALUES (0, 42, 599)")

    album, answer = await _album(panel, "rare")

    assert album["booster_cost"] == 600 and answer["error"] == "not_enough_shards"
    assert panel.cog.db.get_card_shards(0, 42) == 599 and panel.cog.db.list_packs(0, 42) == {}


def test_profile_uses_animated_game_card_album_and_real_api_actions():
    dashboard = (ROOT / "frontend/src/pages/UserDashboard.tsx").read_text(encoding="utf-8")
    album = (ROOT / "frontend/src/components/ui/CardAlbum.tsx").read_text(encoding="utf-8")
    webpanel = (ROOT / "cogs/webpanel.py").read_text(encoding="utf-8")

    assert "<CardAlbum" in dashboard
    assert "/cards/dismantle" in dashboard
    assert "/boosters/exchange" in dashboard
    assert "album-flip" in album
    assert "Noch nicht entdeckt" in album
    assert "api_user_card_dismantle" in webpanel
    assert "api_user_booster_exchange" in webpanel
