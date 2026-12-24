"""Bild-Upload-Helfer für das WebPanel.

Karten werden für Discord bewusst als kompakte WebP-Dateien gespeichert. Sehr
große Originale und lange Animationen sind ein häufiger Grund dafür, dass ein
Embed-Bild erst deutlich nach der Nachricht erscheint.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import shutil
import sys
import time
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from typing import BinaryIO, TypeVar

from PIL import Image, ImageOps, ImageSequence

from webpanel.constants import MIN_FREE_BYTES

logger = logging.getLogger("oaken-tower-bot")


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        return default
    return max(minimum, min(maximum, value))


WEBP_QUALITY = _env_int("CARD_IMAGE_WEBP_QUALITY", 82, 1, 100)
WEBP_METHOD = 5
MAX_CARD_DIMENSION = _env_int("CARD_IMAGE_MAX_DIMENSION", 1200, 256, 4096)
MAX_ANIMATED_DIMENSION = _env_int("CARD_IMAGE_ANIMATED_MAX_DIMENSION", 960, 256, 2048)
MAX_ANIMATION_FRAMES = _env_int("CARD_IMAGE_MAX_FRAMES", 80, 1, 300)
MAX_CARD_BYTES = _env_int("CARD_IMAGE_MAX_BYTES", 6 * 1024 * 1024, 512 * 1024, 25 * 1024 * 1024)

# Grenzen für Originale, geprüft vor dem Dekodieren. Die Dateigröße sagt wenig aus: Ein GIF
# mit 2,5 MB kann ausgepackt mehrere Gigabyte belegen.
MAX_SOURCE_PIXELS = 50_000_000  # je Bild, reicht für 50-Megapixel-Fotos
MAX_SOURCE_FRAMES = 1500
MAX_SOURCE_VOLUME = 800_000_000  # Pixel aller Einzelbilder, z. B. 12 Sekunden Full HD mit 30 fps

_FORMATS = ("PNG", "JPEG", "GIF", "WEBP")
# Endung passend zum echten Inhalt. MPO sind Handyfotos und für alle anderen Programme JPEGs.
_EXTENSIONS = {"PNG": ".png", "JPEG": ".jpg", "MPO": ".jpg", "GIF": ".gif", "WEBP": ".webp"}
CHECK_SECONDS = 15
# Dateien, die nach dieser Zeit zu keiner Nachricht gehören, stammen von einem Abbruch.
_LEFTOVER_SECONDS = 3600
_T = TypeVar("_T")
# Ein einzelner Thread: Der Event-Loop bleibt frei, und nie liegen zwei große Bilder
# gleichzeitig im Speicher.
_WORKER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="card-image")


class ImageRejected(ValueError):
    """Bild nicht gespeichert. ``code`` ist der Fehlercode fürs Panel: "size", "type" oder "disk_full"."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def disk_is_full(directory: Path, needed: int) -> bool:
    """True, wenn nach ``needed`` weiteren Bytes zu wenig Platz für die Datenbank bliebe."""
    if shutil.disk_usage(directory).free - needed >= MIN_FREE_BYTES:
        return False
    logger.warning("Der Datenträger ist fast voll, das Panel nimmt keine Bilder mehr an.")
    return True


def _make_directory(directory: Path, needed: int) -> None:
    """Legt den Ordner an. Wirft, wenn dort kein Platz für ``needed`` Bytes ist."""
    directory.mkdir(parents=True, exist_ok=True)
    if disk_is_full(directory, needed):
        raise ImageRejected("disk_full")


async def run_image_job(job: Callable[..., _T], *args) -> _T:
    """Führt Bildarbeit außerhalb des Event-Loops aus, immer eine Aufgabe nach der anderen."""
    return await asyncio.get_running_loop().run_in_executor(_WORKER, job, *args)


def _thumbnail(image: Image.Image, max_dimension: int) -> Image.Image:
    image.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
    return image


def _static_frame(source: Image.Image) -> Image.Image:
    # JPEGs gleich verkleinert dekodieren (bei anderen Formaten wirkungslos).
    source.draft("RGB", (MAX_CARD_DIMENSION, MAX_CARD_DIMENSION))
    ImageOps.exif_transpose(source, in_place=True)
    return _thumbnail(source.convert("RGBA" if "A" in source.getbands() else "RGB"), MAX_CARD_DIMENSION)


def _is_animated(source: Image.Image) -> bool:
    # MPO sind Handyfotos mit angehängtem Zusatzbild, keine Animationen.
    return source.format != "MPO" and getattr(source, "n_frames", 1) > 1


def _check_source(source: Image.Image) -> None:
    pixels = source.width * source.height
    frames = getattr(source, "n_frames", 1) if pixels <= MAX_SOURCE_PIXELS else 1
    if pixels > MAX_SOURCE_PIXELS or frames > MAX_SOURCE_FRAMES or pixels * frames > MAX_SOURCE_VOLUME:
        raise ImageRejected("size")


def _save_static_webp(image: Image.Image, dest: Path, *, quality: int = WEBP_QUALITY) -> None:
    image.save(dest, format="WEBP", quality=quality, method=WEBP_METHOD)


def _animation_frames(source: Image.Image) -> tuple[list[Image.Image], list[int]]:
    default_duration = int(source.info.get("duration", 100) or 100)
    # Lange Animationen gleichmäßig ausdünnen. Die Dauer ausgelassener Frames
    # wird dem jeweils behaltenen Frame zugeschlagen, damit das Tempo gleich bleibt.
    step = math.ceil(getattr(source, "n_frames", 1) / MAX_ANIMATION_FRAMES)
    frames: list[Image.Image] = []
    durations: list[int] = []
    for index, frame in enumerate(ImageSequence.Iterator(source)):
        frame.load()  # WebP kennt die Dauer eines Frames erst danach
        duration = max(20, int(frame.info.get("duration", default_duration) or default_duration))
        if index % step:
            durations[-1] += duration
        else:
            frames.append(_thumbnail(frame.convert("RGBA"), MAX_ANIMATED_DIMENSION))
            durations.append(duration)
    return frames, durations


def _save_animated_webp(source: Image.Image, dest: Path) -> None:
    frames, durations = _animation_frames(source)
    first, *rest = frames
    first.save(
        dest,
        format="WEBP",
        save_all=bool(rest),
        append_images=rest,
        duration=durations,
        loop=int(source.info.get("loop", 0) or 0),
        quality=WEBP_QUALITY,
        method=WEBP_METHOD,
    )

    if dest.stat().st_size <= MAX_CARD_BYTES:
        return

    # Discord soll die Karte lieber sofort als Standbild zeigen als minutenlang
    # an einer übergroßen Animation zu laden.
    _save_static_webp(first, dest, quality=min(WEBP_QUALITY, 76))


@contextlib.contextmanager
def _rejecting_broken_images():
    try:
        yield
    except (ImageRejected, MemoryError):
        raise
    except Image.DecompressionBombError as exc:
        raise ImageRejected("size") from exc
    except Exception as exc:  # noqa: BLE001 - Pillow meldet defekte Dateien sehr unterschiedlich
        if getattr(exc, "errno", None):  # volle Platte o. Ä. liegt nicht am Bild
            raise
        raise ImageRejected("type") from exc


def _write_optimized_webp(raw: bytes, dest: Path) -> None:
    temp = dest.with_name(f".{dest.name}.tmp")
    try:
        with _rejecting_broken_images():
            with Image.open(BytesIO(raw), formats=_FORMATS) as source:
                _check_source(source)
                if _is_animated(source):
                    _save_animated_webp(source, temp)
                else:
                    _save_static_webp(_static_frame(source), temp)
            temp.replace(dest)
    finally:
        temp.unlink(missing_ok=True)


def save_card_upload(raw: bytes, ext: str, directory: Path, stem: str) -> Path:
    """Validiert und speichert ein Kartenbild als Discord-freundliches WebP.

    Wirft ImageRejected, wenn das Bild defekt oder zu groß ist oder der Platz ausgeht.
    """
    del ext  # Der echte Bildtyp wird von Pillow erkannt, nicht vom Dateinamen.
    _make_directory(directory, len(raw))
    dest = directory / f"{stem}.webp"
    _write_optimized_webp(raw, dest)
    return dest


def card_image_needs_optimization(path: Path) -> bool:
    """Prüft ohne Re-Encoding, ob eine lokale Karte noch dem alten Format entspricht."""
    if path.suffix.lower() != ".webp" or path.stat().st_size > MAX_CARD_BYTES:
        return True
    with Image.open(path) as image:
        animated = _is_animated(image)
        max_dimension = MAX_ANIMATED_DIMENSION if animated else MAX_CARD_DIMENSION
        if max(image.size) > max_dimension:
            return True
        return animated and getattr(image, "n_frames", 1) > MAX_ANIMATION_FRAMES


def optimize_existing_card_image(path: Path) -> Path:
    """Migriert ein vorhandenes lokales Kartenbild atomar zu optimiertem WebP."""
    dest = path.with_suffix(".webp")
    _write_optimized_webp(path.read_bytes(), dest)
    if path != dest:
        path.unlink(missing_ok=True)
    return dest


# --- Bilder, die unverändert bleiben (Nachrichten, Willkommen, Boost, Avatar) ---


async def store_original(source: BinaryIO, directory: Path, stem: str, slots: asyncio.Semaphore) -> Path:
    """Speichert ein Bild unverändert und liefert den Pfad mit der Endung des echten Formats.

    Unter dem endgültigen Namen gibt es die Datei erst, wenn sie vollständig und geprüft ist.
    Wirft ImageRejected, wenn sie kein lesbares Bild ist oder der Platz ausgeht.
    """
    temp = directory / f"{stem}.tmp"

    def copy() -> None:
        _make_directory(directory, source.seek(0, os.SEEK_END))
        source.seek(0)
        with temp.open("wb") as target:
            shutil.copyfileobj(source, target)

    try:
        async with slots:  # auch beim Kopieren, sonst zählen viele gleichzeitig denselben freien Platz
            await asyncio.to_thread(copy)
            extension = await _check_original(temp)
        return temp.replace(temp.with_suffix(extension))
    finally:
        temp.unlink(missing_ok=True)


async def _check_original(path: Path) -> str:
    """Prüft das Bild in einem eigenen Prozess und liefert die passende Endung.

    Präparierte Dateien können Pillow minutenlang beschäftigen. Einen Thread kann man dann nicht
    abbrechen, und bis dahin könnte kein anderer Server mehr ein Bild hochladen.
    """
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "webpanel.images", str(path.resolve()),
        cwd=Path(__file__).resolve().parent.parent,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(process.communicate(), CHECK_SECONDS)
    except asyncio.TimeoutError:
        raise ImageRejected("size") from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    answer = out.decode().strip()
    if answer in _EXTENSIONS.values():
        return answer
    if answer not in ("size", "type"):
        logger.warning("Bildprüfung abgebrochen (%s): %s", process.returncode, err.decode(errors="replace")[-500:])
    # Ein negativer Code heißt: vom System beendet, etwa wegen der Rechenzeit.
    raise ImageRejected("size" if answer == "size" or process.returncode < 0 else "type")


def _original_extension(path: str) -> str:
    with _rejecting_broken_images(), Image.open(path, formats=_FORMATS) as source:
        if source.width * source.height > MAX_SOURCE_PIXELS:
            raise ImageRejected("size")
        extension = _EXTENSIONS[source.format]
        source.draft("RGB", (1, 1))  # JPEGs verkleinert dekodieren, das spart viel Zeit
        source.load()
        return extension


def make_room(directory: Path, prefix: str, needed: int, limit: int, in_use: Collection[str]) -> bool:
    """True, wenn mit ``needed`` weiteren Bytes höchstens ``limit`` Bytes belegt sind.

    Löscht dafür nur Dateien, die nach einem Abbruch übrig blieben (nicht in ``in_use``).
    """
    total, leftovers = needed, []
    for path in directory.glob(f"{prefix}*"):
        try:
            info = path.stat()
        except FileNotFoundError:  # gerade gelöscht
            continue
        total += info.st_size
        if path.name not in in_use and time.time() - info.st_mtime > _LEFTOVER_SECONDS:
            leftovers.append((path, info.st_size))
    for path, size in leftovers:
        if total <= limit:
            break
        path.unlink(missing_ok=True)
        total -= size
    return total <= limit


if __name__ == "__main__":
    try:
        os.nice(10)  # Der Bot selbst hat Vorrang, auch auf einem Server mit nur einem Kern.
        import resource  # Falls der Bot stirbt, darf die Prüfung nicht endlos weiterlaufen.
        resource.setrlimit(resource.RLIMIT_CPU, (CHECK_SECONDS, CHECK_SECONDS))
    except (AttributeError, ImportError, OSError, ValueError):  # Windows oder schon strenger begrenzt
        pass
    try:
        print(_original_extension(sys.argv[1]))
    except ImageRejected as rejected:
        print(rejected.code)
