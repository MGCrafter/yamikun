from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from db import Database


def test_backup_script_creates_timestamped_sqlite_backup(tmp_path):
    db_path = tmp_path / "bot.db"
    with sqlite3.connect(db_path) as con:
        con.execute("CREATE TABLE notes (body TEXT NOT NULL)")
        con.execute("INSERT INTO notes VALUES ('backup-ok')")

    out_dir = tmp_path / "backups"
    result = subprocess.run(
        ["bash", "scripts/backup_db.sh", str(db_path), str(out_dir)],
        cwd=Path(__file__).resolve().parents[1],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )

    backup_path = Path(result.stdout.strip().splitlines()[-1])
    assert backup_path.is_file()
    assert backup_path.match(str(out_dir / "????-??-??" / "??-??-??" / "bot-db_????-??-??_??-??-??.tar.gz"))

    extract_dir = tmp_path / "extract"
    extract_dir.mkdir()
    with tarfile.open(backup_path, "r:gz") as archive:
        names = archive.getnames()
        assert "bot.db" in names
        assert "MANIFEST.txt" in names
        archive.extractall(extract_dir, filter="data")

    with sqlite3.connect(extract_dir / "bot.db") as con:
        row = con.execute("SELECT body FROM notes").fetchone()
    assert row == ("backup-ok",)


ROOT = Path(__file__).resolve().parents[1]


def run_backup(script, *args, cwd):
    return subprocess.run(["bash", str(script), *map(str, args)], cwd=cwd, text=True, capture_output=True)


def make_db(path, body="x", rows=1):
    with sqlite3.connect(path) as con:
        con.execute("CREATE TABLE notes (body TEXT NOT NULL)")
        con.executemany("INSERT INTO notes VALUES (?)", [(body,)] * rows)
    con.close()


def read_backup(result, target):
    with tarfile.open(result.stdout.strip().splitlines()[-1], "r:gz") as archive:
        archive.extractall(target, filter="data")


@pytest.mark.parametrize("damage", ["page", "header"])
def test_damaged_database_fails_and_leaves_no_archive(tmp_path, damage):
    db_path, out_dir = tmp_path / "bot.db", tmp_path / "backups"
    make_db(db_path, "x" * 500, rows=200)
    with db_path.open("r+b") as file:
        file.seek(4096 * 5 if damage == "page" else 0)
        file.write(b"\xff" * 4096)
    result = run_backup(ROOT / "scripts/backup_db.sh", db_path, out_dir, cwd=ROOT)
    assert result.returncode != 0
    assert "Backup erstellt" not in result.stdout
    assert "Fehler:" in result.stderr and "Traceback" not in result.stderr
    assert not out_dir.exists() or not [p for p in out_dir.rglob("*") if p.is_file()]


def test_relative_paths_belong_to_the_calling_directory(tmp_path):
    # Im Projektordner liegt eine andere bot.db, die nicht gemeint ist.
    repo, data = tmp_path / "repo", tmp_path / "data"
    (repo / "scripts").mkdir(parents=True)
    data.mkdir()
    shutil.copy(ROOT / "scripts/backup_db.sh", repo / "scripts")
    make_db(repo / "bot.db", "falsch")
    make_db(data / "bot.db", "richtig")

    result = run_backup(repo / "scripts/backup_db.sh", "bot.db", "backups", cwd=data)
    assert result.returncode == 0, result.stderr
    archives = list((data / "backups").rglob("*.tar.gz"))
    assert len(archives) == 1 and not (repo / "backups").exists()
    with tarfile.open(archives[0], "r:gz") as archive:
        archive.extractall(tmp_path / "out", filter="data")
    with sqlite3.connect(tmp_path / "out/bot.db") as con:
        assert con.execute("SELECT body FROM notes").fetchone() == ("richtig",)

    # Ohne Argumente bleibt es bei der Datenbank im Projektordner.
    result = run_backup(repo / "scripts/backup_db.sh", cwd=data)
    assert result.returncode == 0, result.stderr
    assert list((repo / "backups").rglob("*.tar.gz"))


def test_restoring_by_the_manifest_replaces_the_live_data(tmp_path):
    db_path = tmp_path / "bot.db"
    db = Database(str(db_path))
    db.add_coins(1, 42, 1000)
    db.close()
    read_backup(run_backup(ROOT / "scripts/backup_db.sh", db_path, tmp_path / "backups", cwd=ROOT), tmp_path / "out")

    # Danach ändert der Bot Daten und wird hart beendet: Die WAL-Datei bleibt liegen.
    code = ("import os, sys; from db import Database; db = Database(sys.argv[1]); "
            "db.spend_coins(1, 42, 1000); os._exit(9)")
    subprocess.run([sys.executable, "-c", code, str(db_path)], cwd=ROOT,
                   env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    wal, shm = Path(f"{db_path}-wal"), Path(f"{db_path}-shm")
    assert wal.exists()

    manifest = (tmp_path / "out/MANIFEST.txt").read_text(encoding="utf-8")
    assert "bot.db-wal" in manifest and "bot.db-shm" in manifest
    wal.unlink()
    shm.unlink(missing_ok=True)
    shutil.copy(tmp_path / "out/bot.db", db_path)
    db = Database(str(db_path))
    assert db.get_user(1, 42)["coins"] == 1000
    db.close()
