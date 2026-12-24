"""Start, Herunterfahren und Fehlertexte von bot.py, jeweils ohne Discord-Verbindung."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
posix_only = pytest.mark.skipif(os.name != "posix", reason="SIGTERM gibt es nur unter POSIX")

# Startet den echten Einstieg bot.main(); nur Login und Gateway sind ersetzt.
STUB = '''
import asyncio, os, sys, threading
import discord
import bot

UNLOAD = os.environ["UNLOAD"]

class Probe(discord.ext.commands.Cog):
    async def cog_unload(self):
        print("unload", bot.bot.db.add_coins(1, 42, 5), flush=True)
        if UNLOAD == "hang":
            await asyncio.sleep(60)

async def login(self, token):
    self.tree.sync = no_sync
    await self.setup_hook()

async def no_sync(**_kwargs):
    return []

async def connect(self, *, reconnect=True):
    await self.add_cog(Probe())
    print("ready", flush=True)
    if os.environ.get("SELF_TERM"):
        threading.Timer(0.2, os.kill, (os.getpid(), 15)).start()
    await asyncio.Event().wait()

bot.COGS = ()
bot.SHUTDOWN_TIMEOUT = float(os.environ.get("SHUTDOWN_TIMEOUT", "8"))
discord.Client.login = login
discord.Client.connect = connect
bot.main()
try:
    bot.bot.db.conn.execute("SELECT 1")
except Exception as exc:
    print("db", exc, flush=True)
'''


def bot_process(tmp_path, *, prefix=(), unload="ok", **env):
    script = tmp_path / "stub.py"
    script.write_text(STUB, encoding="utf-8")
    return subprocess.Popen(
        [*prefix, sys.executable, str(script)], text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={**os.environ, "PYTHONPATH": str(ROOT), "DATA_DIR": str(tmp_path), "GUILD_ID": "",
             "DISCORD_TOKEN": "test", "PYTHONDONTWRITEBYTECODE": "1", "UNLOAD": unload, **env},
    )


def finish(process, timeout=15):
    try:
        return process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        pytest.fail("Der Bot hat sich nicht beendet.")


@posix_only
def test_sigterm_unloads_cogs_before_closing_the_database(tmp_path):
    process = bot_process(tmp_path)
    assert process.stdout.readline() == "ready\n"
    process.send_signal(signal.SIGTERM)
    out, err = finish(process)
    assert out.splitlines() == ["unload 5", "db Cannot operate on a closed database."], err
    assert process.returncode == 0
    assert "Traceback" not in err
    # Ein sauber geschlossenes SQLite hinterlässt keine WAL-Datei.
    assert not (tmp_path / "bot.db-wal").exists()


@posix_only
def test_sigterm_works_as_pid_1(tmp_path):
    prefix = ("unshare", "--user", "--map-root-user", "--pid", "--fork", "--kill-child")
    if not shutil.which("unshare") or subprocess.run([*prefix, "true"], capture_output=True).returncode:
        pytest.skip("Kein eigener PID-Namespace verfügbar")
    # Ohne Handler ignoriert der Kernel SIGTERM für PID 1, wie bei `docker stop`.
    process = bot_process(tmp_path, prefix=prefix, SELF_TERM="1")
    out, err = finish(process)
    assert out.splitlines()[:2] == ["ready", "unload 5"], err
    assert process.returncode == 0


@posix_only
def test_second_sigterm_stops_a_hanging_shutdown_at_once(tmp_path):
    process = bot_process(tmp_path, unload="hang", SHUTDOWN_TIMEOUT="60")
    assert process.stdout.readline() == "ready\n"
    process.send_signal(signal.SIGTERM)
    assert process.stdout.readline() == "unload 5\n"
    process.send_signal(signal.SIGTERM)
    finish(process, timeout=5)
    assert process.returncode == 128 + signal.SIGTERM


@posix_only
def test_hanging_cog_does_not_keep_the_database_open(tmp_path):
    process = bot_process(tmp_path, unload="hang", SHUTDOWN_TIMEOUT="0.3")
    assert process.stdout.readline() == "ready\n"
    process.send_signal(signal.SIGTERM)
    out, err = finish(process, timeout=10)
    assert "db Cannot operate on a closed database." in out, err
    assert process.returncode == 0
    assert "dauert zu lange" in err


@posix_only
def test_ctrl_c_still_shuts_down_cleanly(tmp_path):
    process = bot_process(tmp_path)
    assert process.stdout.readline() == "ready\n"
    process.send_signal(signal.SIGINT)
    out, err = finish(process)
    assert out.splitlines() == ["unload 5", "db Cannot operate on a closed database."], err


def test_data_dir_from_env_file_applies_to_the_database(tmp_path):
    app, data = tmp_path / "app", tmp_path / "data"
    app.mkdir()
    data.mkdir()
    for name in ("bot.py", "db.py"):
        shutil.copy(ROOT / name, app / name)
    (app / ".env").write_text(f"DATA_DIR={data.as_posix()}\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in {"DATA_DIR", "PYTHONPATH"}}
    result = subprocess.run(
        [sys.executable, "-c", "import bot; bot.bot.db.close()"], cwd=app, text=True, capture_output=True,
        env={**env, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert result.returncode == 0, result.stderr
    assert (data / "bot.db").is_file()
    assert not (app / "bot.db").exists()


@pytest.mark.parametrize("missing,expected", [
    (["manage_messages"], "Dafür brauchst du die Berechtigung **Nachrichten verwalten**."),
    (["manage_channels"], "Dafür brauchst du die Berechtigung **Kanäle verwalten**."),
    (["manage_guild", "manage_roles"], "Dafür brauchst du die Berechtigungen **Server verwalten** und **Rollen verwalten**."),
    (["some_future_permission"], "Dafür fehlt dir eine Berechtigung."),
    (["manage_guild", "some_future_permission"], "Dafür fehlt dir eine Berechtigung."),
])
def test_missing_permissions_are_named_correctly(tmp_path, missing, expected):
    code = f"import bot; print(bot.missing_permissions_text({missing!r})); bot.bot.db.close()"
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, text=True, capture_output=True, encoding="utf-8",
        env={**os.environ, "DATA_DIR": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"},
    )
    assert result.stdout.strip() == f"⛔ {expected}", result.stderr


def test_the_test_run_never_uses_the_real_database():
    """Vor einem Push laufen die Tests oft im Ordner eines lokalen Bots."""
    import db
    from webpanel import constants

    assert ROOT not in Path(db.DB_FILE).resolve().parents
    assert ROOT not in constants.STATIC_DIR.resolve().parents
