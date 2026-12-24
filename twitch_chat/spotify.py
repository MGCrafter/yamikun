"""Read a Twitch channel's connected Spotify playback on demand."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from urllib.parse import urlencode

import aiohttp
from cryptography.fernet import InvalidToken

logger = logging.getLogger("oaken-tower-bot")

SCOPE = "user-read-playback-state"
COMMAND = "spotify"
DESCRIPTION = "Aktuellen Spotify-Song und laufende öffentliche Playlist verlinken"
ACCOUNTS = "https://accounts.spotify.com"
API = "https://api.spotify.com/v1"
UNAVAILABLE = "Spotify ist gerade nicht erreichbar. Bitte versuche es später erneut."
RECONNECT = "Der Streamer muss Spotify im Yami-Dashboard erneut verbinden."
NOT_ALLOWED = "Dieses Spotify-Konto ist für Yami noch nicht freigeschaltet. Der Betreiber muss es in der Spotify-App eintragen."
NO_PLAYBACK = "Gerade läuft kein teilbarer Song und keine öffentliche Playlist auf Spotify."
SLOW_PAUSE = 30.0
TRACK_ID = re.compile(r"[a-zA-Z0-9]{22}")
PLAYLIST_URI = re.compile(r"spotify:playlist:([a-zA-Z0-9]{22})")


def custom_command_uses_spotify(commands: list[dict]) -> bool:
    return any(COMMAND in (command["name"], *command["aliases"]) for command in commands)


class SpotifyError(Exception):
    def __init__(self, status: int, *, invalid_grant: bool = False):
        self.status = status
        self.invalid_grant = invalid_grant


class Spotify:
    def __init__(self, conn, base_url: str, fernet):
        self.conn = conn
        self.fernet = fernet
        self.client_id = os.environ.get("SPOTIFY_CLIENT_ID", "").strip()
        self.client_secret = os.environ.get("SPOTIFY_CLIENT_SECRET", "").strip()
        self.redirect_uri = base_url + "/twitch/callback/spotify"
        self.retry_at: dict[str, float] = {}  # per endpoint, playlists as one
        self.slow_until = 0.0

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret and self.fernet)

    def authorize_url(self, state: str) -> str:
        return ACCOUNTS + "/authorize?" + urlencode({
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": SCOPE,
            "state": state,
            "show_dialog": "true",
        })

    async def request(self, http, method: str, url: str, **kwargs) -> dict:
        # Quotas are per endpoint: exhausted playlist requests must not hide the song.
        endpoint = API + "/playlists/" if url.startswith(API + "/playlists/") else url
        if time.monotonic() < self.retry_at.get(endpoint, 0):
            raise SpotifyError(429)
        async with http.request(method, url, allow_redirects=False, **kwargs) as response:
            if response.status == 204:
                return {}
            if response.status == 429:
                retry_after = response.headers.get("Retry-After", "")
                delay = int(retry_after) if re.fullmatch(r"[0-9]{1,9}", retry_after) else 30
                self.retry_at[endpoint] = time.monotonic() + max(1, delay)
            if response.status != 200:
                invalid_grant = False
                if method == "POST" and response.status == 400:
                    payload = await response.json()
                    invalid_grant = isinstance(payload, dict) and payload.get("error") == "invalid_grant"
                raise SpotifyError(response.status, invalid_grant=invalid_grant)
            payload = await response.json()
            if not isinstance(payload, dict):
                raise SpotifyError(502)
            return payload

    async def token(self, http, data: dict) -> dict:
        try:
            payload = await self.request(http, "POST", ACCOUNTS + "/api/token",
                                         auth=aiohttp.BasicAuth(self.client_id, self.client_secret),
                                         data=data, timeout=aiohttp.ClientTimeout(total=4))
        except SpotifyError as exc:
            if exc.status in {401, 403}:
                # This endpoint authenticates the app, not the listener.
                raise SpotifyError(502) from None
            raise
        access = payload.get("access_token")
        refresh = payload.get("refresh_token", data.get("refresh_token"))
        lifetime = payload.get("expires_in")
        scopes = payload.get("scope", SCOPE if data["grant_type"] == "refresh_token" else "")
        if not (isinstance(access, str) and access.isascii() and access.isprintable() and access
                and isinstance(refresh, str) and refresh
                and type(lifetime) is int and 0 < lifetime <= 86400
                and isinstance(scopes, str) and SCOPE in scopes.split()):
            raise SpotifyError(502)
        return {"access_token": access, "refresh_token": refresh, "expires_at": time.time() + lifetime}

    async def exchange(self, http, code: str) -> str:
        token = await self.token(http, {"grant_type": "authorization_code", "code": code,
                                        "redirect_uri": self.redirect_uri})
        # Spotify lets everyone authorize, but answers 403 for accounts missing in User Management.
        try:
            await self.request(http, "GET", API + "/me/player", timeout=aiohttp.ClientTimeout(total=4),
                               headers={"Authorization": "Bearer " + token["access_token"]})
        except SpotifyError as exc:
            if exc.status == 403:
                raise
        except (aiohttp.ClientError, TimeoutError, ValueError):
            pass
        return self.fernet.encrypt(json.dumps(token).encode()).decode()

    def update_credentials(self, uid: str, link_id: str, previous: str, credentials: str) -> bool:
        with self.conn:
            return bool(self.conn.execute("""UPDATE twitch_chat_spotify SET credentials=?
                WHERE channel_id=? AND link_id=? AND credentials=?""",
                (credentials, uid, link_id, previous)).rowcount)

    async def playback_reply(self, http, uid: str, link_id: str) -> str | None:
        row = self.conn.execute("SELECT credentials FROM twitch_chat_spotify WHERE channel_id=? AND link_id=?",
                                (uid, link_id)).fetchone()
        if not row:
            return None
        if not self.configured or http is None:
            return UNAVAILABLE
        encrypted = row[0]
        if not encrypted:
            return RECONNECT
        try:
            token = json.loads(self.fernet.decrypt(encrypted.encode()))
            access, refresh, expires = token["access_token"], token["refresh_token"], float(token["expires_at"])
        except (InvalidToken, KeyError, ValueError, TypeError):
            self.update_credentials(uid, link_id, encrypted, "")
            return RECONNECT
        # All channels share one reply queue. During an outage only the first request may wait.
        if time.monotonic() < self.slow_until:
            return UNAVAILABLE
        try:
            async with asyncio.timeout(4):
                if expires > time.time() + 30:
                    try:
                        return await self.playback(http, access)
                    except SpotifyError as exc:
                        if exc.status != 401:
                            raise
                token = await self.token(http, {"grant_type": "refresh_token", "refresh_token": refresh})
                new_encrypted = self.fernet.encrypt(json.dumps(token).encode()).decode()
                if not self.update_credentials(uid, link_id, encrypted, new_encrypted):
                    return None
                encrypted = new_encrypted
                return await self.playback(http, token["access_token"])
        except SpotifyError as exc:
            if not exc.invalid_grant and exc.status != 401:
                logger.warning("Spotify: Wiedergabe nicht abrufbar (channel=%s, HTTP %s).", uid, exc.status)
                return NOT_ALLOWED if exc.status == 403 else UNAVAILABLE
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            if isinstance(exc, TimeoutError):
                self.slow_until = time.monotonic() + SLOW_PAUSE
            logger.warning("Spotify: Wiedergabe nicht abrufbar (channel=%s, %s).", uid, type(exc).__name__)
            return UNAVAILABLE
        self.update_credentials(uid, link_id, encrypted, "")
        return RECONNECT

    async def playback(self, http, access_token: str) -> str:
        headers = {"Authorization": "Bearer " + access_token}
        playback = await self.request(http, "GET", API + "/me/player", headers=headers)
        device = playback.get("device")
        if (playback.get("is_playing") is not True
                or not isinstance(device, dict) or device.get("is_private_session") is not False):
            return NO_PLAYBACK

        links = []
        item = playback.get("item")
        if isinstance(item, dict) and item.get("type") == "track" and item.get("is_local") is not True:
            track_id = item.get("id")
            if isinstance(track_id, str) and TRACK_ID.fullmatch(track_id):
                links.append(f"Song: https://open.spotify.com/track/{track_id}")

        try:
            playlist_url = await self.public_playlist_url(http, headers, playback.get("context"))
        except (SpotifyError, aiohttp.ClientError, TimeoutError, ValueError):
            if not links:
                raise
            playlist_url = None
        if playlist_url:
            links.append(f"Playlist: {playlist_url}")
        return "🎵 Spotify · " + " | ".join(links) if links else NO_PLAYBACK

    async def public_playlist_url(self, http, headers: dict, context: object) -> str | None:
        if not isinstance(context, dict) or context.get("type") != "playlist":
            return None
        uri = context.get("uri")
        match = PLAYLIST_URI.fullmatch(uri) if isinstance(uri, str) else None
        if not match:
            return None
        playlist_id = match[1]
        try:
            playlist = await self.request(http, "GET", API + "/playlists/" + playlist_id,
                                          headers=headers, params={"fields": "public"},
                                          timeout=aiohttp.ClientTimeout(total=1.5))
        except SpotifyError as exc:
            if exc.status not in {403, 404}:
                raise
            return None
        if playlist.get("public") is True:
            return f"https://open.spotify.com/playlist/{playlist_id}"
        return None
