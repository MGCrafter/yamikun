from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Muss vor jedem Import des Projekts stehen: db.py und webpanel lesen DATA_DIR beim
# Import. Sonst öffnet und migriert ein Testlauf die echte bot.db im Projektordner.
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="yamikun-tests-")
atexit.register(shutil.rmtree, os.environ["DATA_DIR"], ignore_errors=True)
