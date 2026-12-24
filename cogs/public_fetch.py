"""Abruf fremder Adressen, die Mitglieder eingeben, ohne Zugriff auf das interne Netz."""

from __future__ import annotations

import ipaddress
from typing import Any

import aiohttp
from aiohttp.abc import AbstractResolver
from yarl import URL

MAX_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 5
TIMEOUT = aiohttp.ClientTimeout(total=20)


# Öffentliche IPv6-Adressen liegen alle in 2000::/3. Außerhalb davon und in 2002::/16 (6to4)
# gibt es Schreibweisen, die nur eine IPv4-Adresse verpacken, z.B. NAT64 (64:ff9b::/96).
# Darüber käme man sonst ins interne Netz.
_PUBLIC_V6 = ipaddress.ip_network("2000::/3")
_6TO4 = ipaddress.ip_network("2002::/16")


def is_public(ip: str) -> bool:
    """False für lokale, private und reservierte Adressen."""
    address = ipaddress.ip_address(ip)
    address = getattr(address, "ipv4_mapped", None) or address
    if address.version == 6 and (address not in _PUBLIC_V6 or address in _6TO4):
        return False
    return address.is_global and not address.is_multicast


class _PublicResolver(AbstractResolver):
    """Prüft die Adresse, zu der wirklich verbunden wird. Eine Prüfung vorab könnte ein
    DNS-Server umgehen, der beim zweiten Mal anders antwortet."""

    def __init__(self) -> None:
        self._resolver = aiohttp.DefaultResolver()

    async def resolve(self, host: str, *args: Any, **kwargs: Any) -> list:
        found = await self._resolver.resolve(host, *args, **kwargs)
        public = [entry for entry in found if is_public(entry["host"])]
        if not public:
            raise OSError(f"Keine öffentliche Adresse: {host}")
        return public

    async def close(self) -> None:
        await self._resolver.close()


def public_session(**kwargs: Any) -> aiohttp.ClientSession:
    return aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=_PublicResolver()), **kwargs)


def _check(url: URL) -> None:
    if url.scheme not in ("http", "https") or not url.host:
        raise ValueError("Nur http- und https-Adressen sind erlaubt.")
    try:
        address = ipaddress.ip_address(url.host)
    except ValueError:
        return  # Hostname, den prüft der Resolver
    if not is_public(str(address)):  # für IP-Adressen fragt aiohttp den Resolver nicht
        raise ValueError("Interne Adressen sind nicht erlaubt.")


async def fetch_public(session: aiohttp.ClientSession, url: str) -> bytes:
    """Lädt eine öffentliche Adresse mit begrenzter Größe. ``session`` stammt aus public_session."""
    target = URL(url)
    for _ in range(MAX_REDIRECTS + 1):
        _check(target)
        async with session.get(target, allow_redirects=False, timeout=TIMEOUT) as resp:
            if resp.status in (301, 302, 303, 307, 308) and "Location" in resp.headers:
                target = resp.url.join(URL(resp.headers["Location"]))
                continue
            resp.raise_for_status()
            body = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                body += chunk
                if len(body) > MAX_BYTES:
                    raise ValueError("Die Antwort ist zu groß.")
            return bytes(body)
    raise ValueError("Zu viele Weiterleitungen.")
