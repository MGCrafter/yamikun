"""Reine Helper-Funktionen für WebPanel-Payloads und Validierung."""

from __future__ import annotations

import re
import urllib.parse

from cogs.gamecards import RARITIES, RARITY_ORDER


def color_for_rarity(rarity: str) -> str:
    """Seltenheits-Farbe als #RRGGBB."""
    return f"#{RARITIES.get(rarity, RARITIES['common'])['color']:06X}"


def rarity_label(rarity: str) -> str:
    return RARITIES.get(rarity, RARITIES["common"])["label"]


def discord_avatar(user_id: int, avatar_hash: str | None) -> str:
    """Profilbild-URL aus OAuth-Daten (mit animiertem GIF-Support, sonst Default)."""
    if avatar_hash:
        ext = "gif" if avatar_hash.startswith("a_") else "png"
        return f"https://cdn.discordapp.com/avatars/{user_id}/{avatar_hash}.{ext}?size=128"
    return f"https://cdn.discordapp.com/embed/avatars/{(user_id >> 22) % 6}.png"


def rarities_meta() -> list[dict]:
    """Seltenheiten in Anzeige-Reihenfolge mit Label + Farbe — für das Frontend."""
    keys = list(RARITY_ORDER) + [r for r in RARITIES if r not in RARITY_ORDER]
    return [{"key": r, "label": RARITIES[r]["label"], "color": color_for_rarity(r)} for r in keys]


def card_payload(
    cid: str,
    name: str,
    rarity: str,
    url: str | None,
    game: str | None = None,
    count: int | None = None,
) -> dict:
    payload = {
        "id": cid,
        "name": name,
        "rarity": rarity,
        "rarity_label": rarity_label(rarity),
        "color": color_for_rarity(rarity),
        "url": url,
    }
    if game is not None:
        payload["game"] = game
    if count is not None:
        payload["count"] = count
    return payload


def local_static_url(url: str | None) -> str | None:
    """Gibt lokal gehostete WebPanel-Dateien als origin-relative URL zurück.

    Ältere Karteneinträge speichern die komplette Domain in der Datenbank. Wenn
    die öffentliche Domain später wechselt, laden Browser sonst die alte URL und
    laufen in Redirect-/DNS-Probleme. Für alles unter /static/ reicht im WebPanel
    eine relative URL; externe Quellen wie Discord-CDN bleiben unverändert.
    """
    if not url:
        return url
    raw = url.strip()
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return raw
    if parsed.path.startswith("/static/"):
        return urllib.parse.urlunparse(("", "", parsed.path, "", parsed.query, parsed.fragment))
    return raw


IMAGE_URL_MAX = 2048  # mehr nimmt Discord in einem Embed nicht an
_HOST = re.compile(r"[\w-]+(\.[\w-]+)+\.?", re.ASCII)


def is_http_url(url: str) -> bool:
    """True nur für http(s)-URLs, die Discord als Bildadresse annimmt.

    Blockt auch javascript:/data:/file:. Leerzeichen, Steuerzeichen oder zu lange Adressen
    ließen die ganze Nachricht scheitern.
    """
    raw = url.strip()
    if len(raw) > IMAGE_URL_MAX or re.search(r'[\s\x00-\x1f\x7f\\<>"]', raw):
        return False
    try:
        parsed = urllib.parse.urlsplit(raw)
        parsed.port  # wirft bei einem ungültigen Port
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(_HOST.fullmatch(parsed.hostname or ""))


def is_panel_page(url: str, hosts: set[str]) -> bool:
    """True für Adressen des Panels selbst, hinter denen keine Bilddatei liegt.

    Als Bild eingebunden ruft sie der Browser jedes Betrachters auf, zum Beispiel /logout.
    """
    parsed = urllib.parse.urlsplit(url.strip())
    if (parsed.hostname or "").rstrip(".") not in hosts:
        return False
    path = urllib.parse.unquote(parsed.path)
    return not path.startswith(("/static/", "/assets/")) or ".." in path.split("/")
