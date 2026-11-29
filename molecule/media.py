"""Local media: scanning folders, subtitle conversion and HTTP byte-range parsing."""
from __future__ import annotations

import hashlib
import re
import threading
import time
from pathlib import Path

from . import config

FORMATS = {".mp4", ".m4v", ".webm", ".mov", ".mkv", ".avi"}
SUBTITLE_TYPES = {".vtt", ".srt"}
SUBTITLE_LIMIT = 2 * 1024 * 1024
CHUNK = 256 * 1024


def media_id(private_library, name: str) -> str:
    return hashlib.sha256(f"{int(private_library)}:{name}".encode()).hexdigest()


def scan(private_library):
    """Yield (id, path, relative name) for each playable file under the chosen library root."""
    root = config.settings.roots[int(private_library)]
    for path in root.rglob("*"):
        if path.suffix.lower() not in FORMATS or path.is_symlink() or not path.is_file():
            continue
        if not path.resolve().is_relative_to(root):
            continue
        name = path.relative_to(root).as_posix()
        yield media_id(private_library, name), path, name


_cache: dict = {}
_lock = threading.Lock()


def index(private_library, max_age: float = 10):
    """Map media IDs to (path, name). Cached briefly so seeking in a video does not rescan the disk."""
    private_library = bool(private_library)
    with _lock:
        stamp, found = _cache.get(private_library, (0, None))
        if found is None or time.monotonic() - stamp > max_age:
            found = {key: (path, name) for key, path, name in scan(private_library)}
            _cache[private_library] = (time.monotonic(), found)
        return found


def invalidate(private_library=None) -> None:
    with _lock:
        if private_library is None:
            _cache.clear()
        else:
            _cache.pop(bool(private_library), None)


def title_for(path: Path) -> str:
    return re.sub(r"[._]+", " ", path.stem).strip() or path.stem


def subtitle_files(video: Path, root: Path) -> list[Path]:
    """Subtitle files beside a video that share its name, such as Movie.srt or Movie.en.srt."""
    found = []
    try:
        for other in sorted(video.parent.iterdir()):
            if (other.suffix.lower() in SUBTITLE_TYPES and other.name.lower().startswith(video.stem.lower() + ".")
                    and not other.is_symlink() and other.is_file() and other.resolve().is_relative_to(root)):
                found.append(other)
    except OSError:
        pass
    return found[:10]


def subtitle_label(subtitle: Path, video: Path) -> tuple[str, str]:
    rest = subtitle.name[len(video.stem) + 1:]
    middle = rest.rsplit(".", 1)[0] if "." in rest else ""
    language = re.fullmatch(r"([A-Za-z]{2,3})(?:[-_][A-Za-z]{2,4})?", middle)
    return (middle.upper() if language else middle or "Subtitles"), (language[1].lower() if language else "")


def subtitles_as_vtt(path: Path) -> bytes:
    """Read a .srt or .vtt file and return WebVTT bytes the browser can show."""
    with path.open("rb") as file:
        raw = file.read(SUBTITLE_LIMIT + 1)
    if len(raw) > SUBTITLE_LIMIT:
        raise ValueError("Subtitle file is too large.")
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("latin-1")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not text.lstrip().startswith("WEBVTT"):
        text = "WEBVTT\n\n" + re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", text)
    return text.encode()


class RangeNotSatisfiable(ValueError):
    pass


def parse_range(header: str | None, size: int) -> tuple[int, int, bool]:
    """Resolve a Range header against a file size. Returns (start, end inclusive, partial).

    Only a single ``bytes=a-b``, ``bytes=a-`` or ``bytes=-n`` range is supported. Raises
    RangeNotSatisfiable when the range is malformed or outside the file.
    """
    if not header:
        return 0, size - 1, False
    match = re.fullmatch(r"bytes=(\d{0,20})-(\d{0,20})", header.strip())
    if not match or not any(match.groups()):
        raise RangeNotSatisfiable
    first, last = match.groups()
    if first:
        start = int(first)
        end = min(size - 1, int(last)) if last else size - 1
    else:
        start, end = max(0, size - int(last)), size - 1
    if size == 0 or start > end:
        raise RangeNotSatisfiable
    return start, end, True
