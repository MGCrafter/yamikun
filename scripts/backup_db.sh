#!/usr/bin/env bash
set -euo pipefail

# Kein cd nach ROOT: Relative Pfade gelten für das Verzeichnis des Aufrufers.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

DB_PATH="${1:-$ROOT/bot.db}"
BACKUP_ROOT="${2:-$ROOT/backups}"

if [[ ! -f "$DB_PATH" ]]; then
  printf 'Fehler: Datenbank nicht gefunden: %s\n' "$DB_PATH" >&2
  exit 1
fi

STAMP="$(date +%Y-%m-%d_%H-%M-%S)"
DATE_DIR="${STAMP%%_*}"
TIME_DIR="${STAMP##*_}"
OUT_DIR="$BACKUP_ROOT/$DATE_DIR/$TIME_DIR"
WORK_DIR="$(mktemp -d)"
OUT="$OUT_DIR/bot-db_${STAMP}.tar.gz"

cleanup() {
  rm -rf "$WORK_DIR" "$OUT.tmp"
}
trap cleanup EXIT

DB_PATH="$DB_PATH" WORK_DIR="$WORK_DIR" python3 - <<'PY'
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

source = Path(os.environ["DB_PATH"])
target = Path(os.environ["WORK_DIR"]) / "bot.db"

# Die Backup-API kopiert beschädigte Seiten unbemerkt mit, daher die Kopie prüfen.
try:
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)
        problems = [row[0] for row in dst.execute("PRAGMA integrity_check(5)") if row[0] != "ok"]
except sqlite3.Error as exc:
    problems = [str(exc)]
if problems:
    sys.exit("Fehler: Die Datenbank ist beschädigt oder nicht lesbar. Es wurde kein Backup erstellt.\n"
             + "\n".join(problems))
PY

cat > "$WORK_DIR/MANIFEST.txt" <<EOF
Yumikun SQLite-Backup
Erstellt: $STAMP
Quelle: $DB_PATH
Inhalt: bot.db (mit PRAGMA integrity_check geprüft)

Wiederherstellen:
1. Bot stoppen.
2. bot.db, bot.db-wal und bot.db-shm im Datenordner an einen anderen Ort verschieben.
   Bleibt die alte bot.db-wal liegen, schreibt SQLite deren Stand über das Backup.
3. Die bot.db aus diesem Archiv in den Datenordner kopieren.
4. Bot starten und prüfen.
EOF

mkdir -p "$OUT_DIR"
tar -C "$WORK_DIR" -czf "$OUT.tmp" bot.db MANIFEST.txt
mv "$OUT.tmp" "$OUT"
printf 'Backup erstellt:\n%s\n' "$OUT"
