"""Begrenztes Einlesen von Anfragen an die Panel-API.

aiohttp liest Formulare ohne enge Grenzen und prüft JSON erst gegen das große Upload-Limit.
Eine kleine Anfrage könnte damit den Event-Loop und so den ganzen Bot minutenlang aufhalten.
"""

from __future__ import annotations

import asyncio
import warnings
from collections.abc import Callable
from tempfile import SpooledTemporaryFile

from aiohttp import BodyPartReader, web
from aiohttp.helpers import parse_mimetype
from aiohttp.http import HttpProcessingError

from webpanel.constants import DATA_DIR
from webpanel.images import disk_is_full

# Alles außer Bildern: JSON und Textfelder. Discord nimmt höchstens 4096 Zeichen je Text an,
# lange Rollen- und Channel-Listen brauchen ein paar Kilobyte.
MAX_TEXT_BYTES = 256 * 1024
MAX_FORM_FIELDS = 20  # das größte Formular im Panel hat neun
# Mit anderen Zeichensätzen (etwa punycode) braucht Python für wenige Kilobyte Minuten.
_CHARSETS = {None, "utf-8", "utf8"}
_MALFORMED = (ValueError, LookupError, RuntimeError, AssertionError, HttpProcessingError, web.RequestPayloadError)
_FILE_CHUNK = 256 * 1024
_FILE_IN_MEMORY = 2 * 1024 * 1024


# Felder eines gelesenen Formulars, abgelegt in der Anfrage. Ältere aiohttp-Versionen kennen
# RequestKey nicht, neuere warnen vor einfachen Texten als Schlüssel.
FORM = web.RequestKey("form", dict) if hasattr(web, "RequestKey") else "form"


class BodyRejected(ValueError):
    """Anfrage nicht lesbar. ``code``: "file_size", "text_size", "disk_full" oder "malformed"."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def accepts_file(max_bytes: int, code: str = "size"):
    """Kennzeichnet Handler, die ein Bild annehmen. Alle anderen bekommen nur kleine Textdaten.

    ``code`` ist der Fehlercode fürs Panel, wenn die Datei zu groß ist.
    """
    def mark(handler: Callable):
        handler.max_file_bytes, handler.file_size_code = max_bytes, code
        return handler
    return mark


async def read_body(request: web.Request, max_file_bytes: int = 0) -> web.Request:
    """Liest den ganzen Body und liefert die Anfrage, mit der der Handler weiterarbeitet.

    Danach kommen ``json()`` und ``read()`` aus dem Speicher. Felder eines Formulars stehen
    in ``request[FORM]``.
    """
    is_form = request.content_type == "multipart/form-data"
    limit = MAX_TEXT_BYTES + (max_file_bytes if is_form else 0)
    if is_form and not max_file_bytes:
        raise BodyRejected("malformed")
    if (request.content_length or 0) > limit:
        raise BodyRejected("file_size" if is_form else "text_size")
    if is_form:
        request[FORM] = await _read_form(request, max_file_bytes)
        return request
    if (request.charset and request.charset.lower()) not in _CHARSETS:
        raise BodyRejected("malformed")
    request = request.clone(client_max_size=limit)
    try:
        await request.read()
        if request.content_type == "application/x-www-form-urlencoded":
            request[FORM] = dict(await request.post())
    except web.HTTPRequestEntityTooLarge:
        raise BodyRejected("text_size") from None
    except _MALFORMED as exc:
        raise BodyRejected("malformed") from exc
    return request


def close_files(request: web.Request) -> None:
    """Gibt den Platz hochgeladener Dateien sofort frei."""
    _close(request.get(FORM) or {})


def _close(form: dict) -> None:
    for value in form.values():
        if isinstance(value, web.FileField):
            value.file.close()


async def _read_form(request: web.Request, max_file_bytes: int) -> dict:
    form: dict[str, str | web.FileField] = {}
    # Beide Grenzen gelten für alle Felder zusammen. Ohne Längenangabe fällt sonst niemandem auf,
    # dass ein Formular viele Dateien enthält, die einzeln klein genug sind.
    files_left, text_left = max_file_bytes, MAX_TEXT_BYTES
    try:
        await _require_boundary_first(request)
        reader = await request.multipart()
        while (part := await reader.next()) is not None:
            if (
                not isinstance(part, BodyPartReader) or not part.name
                or part.name in form or len(form) == MAX_FORM_FIELDS
            ):
                raise BodyRejected("malformed")
            if part.filename:
                # Der Temp-Ordner des Systems ist je nach Container winzig oder liegt auf derselben
                # Platte wie die Datenbank. Im Datenordner ist klar, wessen Platz zu prüfen ist.
                file = SpooledTemporaryFile(_FILE_IN_MEMORY, dir=DATA_DIR)
                # Gleich eintragen, damit die Datei auch nach einem Abbruch geschlossen wird.
                form[part.name] = web.FileField(
                    part.name, part.filename, file, "application/octet-stream", part.headers,
                )
                files_left -= await _copy_file(part, file, files_left)
            else:
                data = await _read_text(part, text_left)
                text_left -= len(data)
                form[part.name] = data.decode()
    except BaseException as exc:
        _close(form)
        if isinstance(exc, BodyRejected):
            raise
        if isinstance(exc, _MALFORMED):
            raise BodyRejected("malformed") from exc
        raise
    return form


async def _require_boundary_first(request: web.Request) -> None:
    """Lehnt Text vor dem ersten Feld ab.

    Browser schicken dort nichts. aiohttp würde den Text Zeile für Zeile und ohne Grenze lesen.
    """
    # Genauso verglichen wie in aiohttp, sonst sucht es nach der Prüfung doch noch weiter.
    boundary = parse_mimetype(request.headers["Content-Type"]).parameters["boundary"]
    line = await request.content.readline()
    if line.rstrip() != b"--" + boundary.encode():
        raise BodyRejected("malformed")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)  # aiohttp nutzt es selbst so
        request.content.unread_data(line)


async def _copy_file(part: BodyPartReader, file, max_bytes: int) -> int:
    """Schreibt das Feld in ``file`` und liefert seine Größe."""
    size = 0
    while chunk := await part.read_chunk(_FILE_CHUNK):
        size += len(chunk)
        if size > max_bytes:
            raise BodyRejected("file_size")
        # Bis zu dieser Grenze liegt alles im Speicher und kommt dann auf einmal auf die Platte.
        in_memory = size - len(chunk) <= _FILE_IN_MEMORY
        await asyncio.to_thread(_write_chunk, file, chunk, size if in_memory else len(chunk))
    file.seek(0)
    return size


def _write_chunk(file, chunk: bytes, needed: int) -> None:
    # Prüfen und schreiben im selben Thread: So kommen sich nur wenige Uploads in die Quere,
    # egal wie viele offen sind.
    if disk_is_full(DATA_DIR, needed):
        raise BodyRejected("disk_full")
    file.write(chunk)


async def _read_text(part: BodyPartReader, max_bytes: int) -> bytearray:
    data = bytearray()
    while chunk := await part.read_chunk():
        data += chunk
        if len(data) > max_bytes:
            raise BodyRejected("text_size")
    return data
