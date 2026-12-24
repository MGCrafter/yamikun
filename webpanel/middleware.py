"""aiohttp-Middlewares und kleine Response-Caches für das WebPanel."""

from __future__ import annotations

import asyncio
import os
import time
from weakref import WeakValueDictionary

from aiohttp import web

# --- Rate-Limiting (einfaches Fixed-Window pro IP) --------------------------
# Schützt OAuth-, API- und Transcript-Endpunkte vor Flooding. Bewusst grob: ergänzt (ersetzt
# nicht) den feineren GAME_REQUEST_COOLDOWN.
RATE_LIMITS = {
    "auth": (30, 300),
    "api": (300, 60),
    "transcript": (30, 60),
}
_rate_state: dict[tuple[str, str], tuple[float, int]] = {}
_PRUNE_INTERVAL = 60
_last_prune = 0.0


def _trusted_proxies() -> int:
    """Anzahl eigener Reverse-Proxys vor dem Panel (WEB_TRUSTED_PROXIES, Standard 1)."""
    try:
        return max(0, int(os.environ.get("WEB_TRUSTED_PROXIES", "") or 1))
    except ValueError:
        return 1


TRUSTED_PROXIES = _trusted_proxies()


def rate_bucket(path: str) -> str | None:
    if path.startswith(("/login", "/callback", "/twitch/login", "/twitch/callback")):
        return "auth"
    if path.startswith("/api/"):
        return "api"
    if path.startswith("/t/"):  # ohne Login erreichbar und bei langen Tickets teuer
        return "transcript"
    return None


def client_ip(request: web.Request) -> str:
    # Jeder Proxy hängt die Adresse, von der die Anfrage kam, rechts an X-Forwarded-For an.
    # Alles links davon kann der Aufrufer frei erfinden und so das Limit umgehen.
    header = ",".join(request.headers.getall("X-Forwarded-For", []))
    hops = [hop.strip() for hop in header.split(",") if hop.strip()]
    if TRUSTED_PROXIES and hops:
        return hops[-min(TRUSTED_PROXIES, len(hops))]
    return request.remote or "?"


@web.middleware
async def rate_limit_middleware(request: web.Request, handler):
    global _last_prune
    bucket = rate_bucket(request.path)
    if bucket is None:
        return await handler(request)
    max_req, window = RATE_LIMITS[bucket]
    now = time.time()
    key = (client_ip(request), bucket)
    start, count = _rate_state.get(key, (now, 0))
    if now - start >= window:
        start, count = now, 0
    count += 1
    _rate_state[key] = (start, count)
    # Gelegentlich abgelaufene Einträge wegräumen (begrenzt das Wachstum des Dicts).
    if now - _last_prune >= _PRUNE_INTERVAL:
        _last_prune = now
        for k, (s, _c) in list(_rate_state.items()):
            if now - s >= RATE_LIMITS[k[1]][1]:
                _rate_state.pop(k, None)
    if count > max_req:
        retry = max(int(window - (now - start)), 1)
        raise web.HTTPTooManyRequests(
            headers={"Retry-After": str(retry)}, text="Rate limit exceeded"
        )
    return await handler(request)


# --- Offene Transcript-Seiten --------------------------------------------------
# Lange Tickets ergeben Seiten mit vielen Megabyte, und jede bleibt im Speicher, bis der Besucher
# sie geladen hat. Deshalb gibt es je Adresse nur wenige auf einmal. Weitere Aufrufe warten, statt
# zu scheitern, und niemand hält damit Besucher von anderen Adressen auf.
MAX_OPEN_PAGES = 2
SEND_SECONDS = 300  # reicht auch bei langsamem Internet, danach wird die Verbindung getrennt
_open_pages: WeakValueDictionary[str, asyncio.Semaphore] = WeakValueDictionary()


@web.middleware
async def open_pages_middleware(request: web.Request, handler):
    if rate_bucket(request.path) != "transcript":
        return await handler(request)
    async with _open_pages.setdefault(client_ip(request), asyncio.Semaphore(MAX_OPEN_PAGES)):
        response = await handler(request)
        try:
            # Hier statt wie sonst erst nach allen Middlewares, damit der Platz bis zum Ende belegt ist.
            await response.prepare(request)
            await asyncio.wait_for(response.write_eof(), SEND_SECONDS)
        except (asyncio.TimeoutError, ConnectionError):
            if request.transport is not None:
                request.transport.abort()  # close() würde warten, bis alles abgeholt ist
        return response


# --- Kleiner TTL-Cache für teure, reine Lese-Endpunkte ----------------------
# Schlüssel z. B. "overview:<gid>". Daten sind pro Guild gleich (nicht pro User),
# daher unbedenklich teilbar. Kurze TTL → Staleness auf wenige Sekunden begrenzt.
RESP_CACHE_TTL = 15
_resp_cache: dict[str, tuple[float, dict]] = {}


def cache_get(key: str) -> dict | None:
    hit = _resp_cache.get(key)
    if hit and time.time() - hit[0] < RESP_CACHE_TTL:
        return hit[1]
    return None


def cache_set(key: str, value: dict) -> None:
    _resp_cache[key] = (time.time(), value)


# Content-Typen, die sich für gzip lohnen (Text/Code/JSON). Bilder/Webp/Fonts
# sind bereits komprimiert und werden NICHT erneut gepackt.
COMPRESSIBLE_PREFIXES = ("text/", "application/javascript", "application/json", "application/xml")
COMPRESSIBLE_EXACT = {"application/x-javascript", "image/svg+xml"}
# FileResponse kennt seinen Content-Type erst beim prepare() – in der Middleware
# ist er noch leer. Für statische Dateien daher zusätzlich per Endung entscheiden.
COMPRESSIBLE_EXT = (".js", ".mjs", ".css", ".html", ".json", ".svg", ".map", ".xml", ".txt")
# Mit diesen Headern kann eine Dateiantwort leer oder nur ein Ausschnitt sein.
_BODY_CONDITIONS = ("Range", "If-None-Match", "If-Modified-Since", "If-Match", "If-Unmodified-Since")


@web.middleware
async def cache_compress_middleware(request: web.Request, handler):
    """Setzt passende Cache-Control-/Security-Header und aktiviert gzip für Text/Code."""
    resp = await handler(request)
    path = request.path
    if "Cache-Control" not in resp.headers:
        if path.startswith("/appassets/"):
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif path.startswith(("/assets/", "/static/")):
            resp.headers["Cache-Control"] = "public, max-age=86400"
        elif path.startswith("/api/") or path == "/overlay.html":
            resp.headers["Cache-Control"] = "no-store"
        elif resp.content_type == "text/html" or isinstance(resp, web.FileResponse):
            # index.html und andere Dateien ohne Hash im Namen. Ohne Angabe raten Browser
            # selbst und laden nach einem Deploy Dateien, die es nicht mehr gibt.
            resp.headers["Cache-Control"] = "no-cache"
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "img-src 'self' data: blob: https:; "
        "font-src 'self' data: https://fonts.gstatic.com; "
        "connect-src 'self'; "
        "base-uri 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'none'",
    )
    ctype = (resp.content_type or "").lower()
    compressible = ctype.startswith(COMPRESSIBLE_PREFIXES) or ctype in COMPRESSIBLE_EXACT
    if not compressible:
        compressible = path.endswith(COMPRESSIBLE_EXT)
    # FileResponse entscheidet erst beim Senden, ob sie einen Body hat. Mit gzip schickt
    # aiohttp auch bei HEAD und 304 ein paar Bytes und zerstört die nächste Antwort.
    partial = isinstance(resp, web.FileResponse) and (
        request.method == "HEAD" or any(name in request.headers for name in _BODY_CONDITIONS)
    )
    if compressible and not partial:
        resp.enable_compression()
    return resp


async def never_cache_errors(_request: web.Request, response: web.StreamResponse) -> None:
    """Fehlerseiten nicht zwischenspeichern, sonst fehlt ein Bild noch, wenn es längst wieder da ist.

    Dateiantworten merken erst beim Senden, dass die Datei fehlt. Deshalb läuft das als
    ``on_response_prepare``-Signal und nicht in der Middleware.
    """
    if response.status >= 400:
        response.headers["Cache-Control"] = "no-store"
