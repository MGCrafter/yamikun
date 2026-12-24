import pytest

from cogs.gamecards import _collection_choices
from db import Database
from game_stubs import Bot, Guild, Interaction, Member


def test_merged_and_existing_global_levels_follow_total_xp(tmp_path):
    path = str(tmp_path / 'bot.db')
    db = Database(path)
    db.conn.executemany(
        'INSERT INTO levels (guild_id,user_id,xp,level,coins) VALUES (?,42,1000,4,600)',
        [(111,), (222,)],
    )
    db.conn.execute('INSERT INTO levels (guild_id,user_id,xp,level,coins) VALUES (0,43,2000,4,1200)')
    db.conn.commit()
    db.close()
    for _ in range(2):
        db = Database(path)
        for uid in (42, 43):
            row = db.get_user(111, uid)
            assert (row['xp'], row['level'], row['coins']) == (2000, 6, 1200)
        db.close()


def test_card_collisions_preserve_definitions_inventory_and_favorites(tmp_path):
    path = str(tmp_path / 'bot.db')
    db = Database(path)
    for table, inventory in [('custom_cards', 'card_inventory'), ('server_cards', 'server_inventory')]:
        db.conn.executemany(
            f'INSERT INTO {table} (guild_id,card_id,name,rarity) VALUES (?,?,?,?)',
            [(0, 'hero', 'Hero', 'common'), (111, 'hero', 'Hero', 'common'),
             (222, 'hero', 'Hero', 'legendary'),
             (333, 'hero-guild-222', 'Other', 'rare')],
        )
        db.conn.executemany(
            f'INSERT INTO {inventory} (guild_id,user_id,card_id,count) VALUES (?,42,?,?)',
            [(0, 'hero', 1), (111, 'hero', 2), (222, 'hero', 4), (333, 'hero-guild-222', 1)],
        )
    db.conn.execute("INSERT INTO fav_game_cards VALUES (222,42,'game','hero')")
    db.conn.execute("INSERT INTO profiles (guild_id,user_id,fav_card) VALUES (222,42,'hero')")
    db.conn.commit()
    db.close()
    for _ in range(2):
        db = Database(path)
        for table, inventory in [('custom_cards', 'card_inventory'), ('server_cards', 'server_inventory')]:
            rows = db.conn.execute(f'SELECT * FROM {table}').fetchall()
            assert len(rows) == 3
            assert all(r['guild_id'] == 0 for r in rows)
            legendary = next(r['card_id'] for r in rows if r['rarity'] == 'legendary')
            assert legendary == 'hero-guild-222-2'
            owned = {r['card_id']: r['count'] for r in db.conn.execute(f'SELECT * FROM {inventory}')}
            assert owned == {'hero': 3, legendary: 4, 'hero-guild-222': 1}
        assert db.get_fav_game_cards(222, 42) == {'game': legendary}
        assert db.get_fav_card(222, 42) == legendary
        db.close()


def test_negative_balances_are_raised_to_zero_after_merging(tmp_path):
    path = str(tmp_path / 'bot.db')
    db = Database(path)
    db.conn.executemany(
        'INSERT INTO levels (guild_id,user_id,coins) VALUES (?,?,?)',
        # User 44 hat Schulden auf einem alten Server: erst verrechnen, dann anheben.
        [(0, 42, -400), (0, 43, 250), (111, 44, -400), (222, 44, 1000)],
    )
    db.conn.commit()
    db.close()
    for _ in range(2):
        db = Database(path)
        assert [db.get_user(1, uid)['coins'] for uid in (42, 43, 44)] == [0, 250, 600]
        db.close()


def test_long_card_ids_are_shortened_everywhere(tmp_path):
    path = str(tmp_path / 'bot.db')
    long, twin, deleted = 'custom_' + 'x' * 180, 'custom_' + 'x' * 181, 'custom_' + 'y' * 150
    yami = 'srv_' + 'z' * 120
    fits = 'custom_' + 'k' * 93  # genau 100 Zeichen
    db = Database(path)
    # Alte Datenbank mit Karten je Server; beim Zusammenlegen werden die IDs noch länger.
    db.conn.executemany(
        'INSERT INTO custom_cards (guild_id,card_id,name,rarity,game) VALUES (?,?,?,?,?)',
        [(111, long, 'Held', 'common', 'lol'), (222, long, 'Anderer Held', 'mythic', 'lol'),
         (111, twin, 'Zwilling', 'rare', 'lol'), (111, fits, 'Passt', 'rare', 'lol')],
    )
    db.conn.execute('INSERT INTO server_cards (guild_id,card_id,name,rarity) VALUES (111,?,?,?)', (yami, 'Yami', 'epic'))
    db.conn.executemany(
        'INSERT INTO card_inventory (guild_id,user_id,card_id,count) VALUES (?,42,?,?)',
        [(111, long, 2), (222, long, 4), (111, twin, 1), (111, deleted, 7), (111, fits, 3)],
    )
    db.conn.execute('INSERT INTO server_inventory (guild_id,user_id,card_id,count) VALUES (111,42,?,5)', (yami,))
    db.conn.execute("INSERT INTO fav_game_cards VALUES (222,42,'lol',?)", (long,))
    db.conn.execute('INSERT INTO profiles (guild_id,user_id,fav_card) VALUES (222,42,?)', (long,))
    db.conn.commit()
    db.close()

    seen = []
    for _ in range(2):  # der zweite Start ändert nichts mehr
        db = Database(path)
        names = {cid: name for cid, name, *_rest in db.list_custom_cards(0)}
        owned = db.get_collection(0, 42)
        assert {names.get(cid, 'gelöscht'): count for cid, count in owned.items()} == {
            'Held': 2, 'Anderer Held': 4, 'Zwilling': 1, 'gelöscht': 7, 'Passt': 3,
        }
        assert names[fits] == 'Passt'
        assert names[db.get_fav_game_cards(0, 42)['lol']] == 'Anderer Held'
        assert names[db.get_fav_card(222, 42)] == 'Anderer Held'
        yami_ids = [card[0] for card in db.list_server_cards(0)]
        assert db.get_server_collection(0, 42) == {yami_ids[0]: 5}
        choices = _collection_choices(Interaction(Member(42, Guild()), Bot(db)), 42, '')
        assert len(choices) == 5
        assert all(len(cid) <= 100 for cid in [*names, *owned, *yami_ids, *(c.value for c in choices)])
        seen.append((names, owned))
        db.close()
    assert seen[0] == seen[1]


@pytest.mark.parametrize('space', [' ', '\u00a0', '\t', '\r\n', '\u2003\u3000'])
def test_spaces_around_old_game_names_are_removed(tmp_path, space):
    path = str(tmp_path / 'bot.db')
    db = Database(path)
    db.conn.executemany(
        'INSERT INTO reward_games (guild_id,game,interval_min,booster_emoji) VALUES (?,?,?,?)',
        [(111, f'minecraft{space}', 45, 'mc'), (222, f'minecraft{space}', 45, None), (222, 'minecraft', 60, None), (222, space, 30, None)],
    )
    db.conn.executemany(
        'INSERT INTO reward_game_aliases (guild_id,alias,game) VALUES (?,?,?)',
        [(111, 'mc launcher', f'minecraft{space}'), (222, f'{space}mc{space}', f'minecraft{space}'), (222, 'mc', 'minecraft')],
    )
    db.conn.executemany(
        'INSERT INTO custom_cards (guild_id,card_id,name,rarity,game) VALUES (0,?,?,?,?)',
        [('a', 'Creeper', 'common', f'minecraft{space}'), ('b', 'Steve', 'common', 'minecraft')],
    )
    db.conn.executemany(
        'INSERT INTO fav_game_cards VALUES (0,?,?,?)',
        [(42, f'minecraft{space}', 'a'), (43, f'minecraft{space}', 'a'), (43, 'minecraft', 'b')],
    )
    db.conn.commit()
    db.close()
    for _ in range(2):
        db = Database(path)
        assert db.list_reward_games_full(111) == [('minecraft', 45, 12, 'mc')]
        assert db.list_reward_games_full(222) == [('minecraft', 60, 12, None)]
        assert db.match_reward_game(111, 'MC Launcher') == db.match_reward_game(222, 'MC') == 'minecraft'
        assert db.list_reward_game_aliases(222) == [('mc', 'minecraft')]
        assert {card[1] for card in db.list_custom_cards_for_game(0, 'minecraft')} == {'Creeper', 'Steve'}
        assert db.get_fav_game_cards(0, 42) == {'minecraft': 'a'}
        assert db.get_fav_game_cards(0, 43) == {'minecraft': 'b'}
        db.close()
