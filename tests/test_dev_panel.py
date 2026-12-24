"""Die lokale Vorschau muss alle Seiten zeigen und immer mit einer frischen Kopie starten."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Eigener Prozess: dev_panel setzt beim Import Umgebungsvariablen.
PAGES = """
import asyncio, sys
from pathlib import Path
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import dev_panel
from webpanel.routes import register_routes

folder = Path(sys.argv[1])
dev_panel.DEV_DB = folder / "bot.db"

async def main():
    bot = dev_panel.FakeBot({111: 5})
    bot.db.add_reward_game(111, "spiel")
    bot.db.add_coins(111, 77, 5)
    cog = dev_panel.WebPanelCog(bot)
    dev_panel.skip_login(cog, bot, 77)
    app = web.Application(middlewares=[cog._access_mw])
    register_routes(app, cog, static_dir=folder, assets_dir=folder / "none")
    failed = []
    async with TestClient(TestServer(app)) as client:
        paths = {route.resource.canonical for route in app.router.routes() if route.method == "GET"}
        paths = {path for path in paths if path.startswith("/api/")}
        assert len(paths) > 20
        for path in sorted(paths):
            response = await client.get(path.format(gid=111, uid=77))
            if response.status != 200:
                failed.append((path, response.status))
        for path, data in (("autoroles", {"enabled": True, "role_ids": ["222"]}), ("audit/channel", {"channel_id": "1"})):
            response = await client.post(f"/api/g/111/{path}", json=data, headers={"X-CSRF-Token": "dev-csrf-token"})
            if response.status != 200:
                failed.append((path, response.status))
    assert not failed, failed

asyncio.run(main())
"""

COPY = """
import sqlite3, sys
from pathlib import Path
import dev_panel

source, target = Path(sys.argv[1]) / "bot.db", Path(sys.argv[1]) / "dev" / "bot.db"
def write(path, value):
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE IF NOT EXISTS t (v)")
    con.execute("DELETE FROM t")
    con.execute("INSERT INTO t VALUES (?)", (value,))
    con.commit()
    return con
write(source, "alt").close()
dev_panel.copy_database(source, target)
crashed = write(target, "letzte Vorschau")  # nie geschlossen: -wal bleibt liegen
assert target.with_name("bot.db-wal").exists()
write(source, "neu").close()
dev_panel.copy_database(source, target)
print(sqlite3.connect(target).execute("SELECT v FROM t").fetchone()[0])
"""


def run(script, folder):
    env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
    result = subprocess.run([sys.executable, "-c", script, str(folder)], cwd=folder, env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr[-3000:]
    return result.stdout.strip()


def test_every_page_of_the_preview_loads(tmp_path):
    run(PAGES, tmp_path)


def test_the_preview_starts_with_a_fresh_copy_after_a_crash(tmp_path):
    assert run(COPY, tmp_path).splitlines()[-1] == "neu"
