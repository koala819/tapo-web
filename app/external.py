"""Recordings written by another recorder, browsed read-only.

The only layout so far is Frigate's: short segments stored as
``<root>/YYYY-MM-DD/HH/<camera>/MM.SS.mp4``, with the date and the hour in UTC.
A segment is only a few seconds long, so the app lists one entry per camera and hour and
plays an hour by joining its segments on the fly (ffmpeg, no re-encoding).

Nothing in this module writes to, renames or deletes anything under the folder. Every path
is rebuilt from values checked against a strict pattern and never taken from a request as
given, and a link that leads outside the folder is ignored.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
import subprocess
import tempfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from . import config

LAYOUTS = ("frigate",)

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_HOUR = re.compile(r"^([01]\d|2[0-3])$")
_CAMERA = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SEGMENT = re.compile(r"^([0-5]\d)\.([0-5]\d)\.mp4$")

# Frigate cuts a segment about every ten seconds. Only used to estimate where an hour ends.
SEGMENT_SECONDS = 10


def root() -> Path | None:
    """The folder to browse, or None when the feature is off or the folder is missing."""
    if not config.EXTERNAL_DIR or config.EXTERNAL_LAYOUT not in LAYOUTS:
        return None
    path = Path(config.EXTERNAL_DIR)
    return path if path.is_dir() else None


def enabled() -> bool:
    return root() is not None


def valid_date(value: str) -> bool:
    if not _DATE.match(value or ""):
        return False
    try:
        dt.date.fromisoformat(value)
    except ValueError:
        return False
    return True


def valid_hour(value: str) -> bool:
    return bool(_HOUR.match(value or ""))


def valid_camera(value: str) -> bool:
    return bool(_CAMERA.match(value or "")) and ".." not in value


def _subdir(base: Path, name: str) -> Path | None:
    """A direct sub-folder of ``base``, refusing a link that leads outside it."""
    try:
        resolved = (base / name).resolve(strict=True)
        resolved.relative_to(base.resolve())
    except (OSError, ValueError):
        return None
    return resolved if resolved.is_dir() else None


def _folders(base: Path, accept) -> list[str]:
    """Names of the real sub-folders of ``base`` that pass ``accept``."""
    try:
        with os.scandir(base) as entries:
            return sorted(e.name for e in entries if e.is_dir(follow_symlinks=False) and accept(e.name))
    except OSError:
        return []


def days() -> list[str]:
    """Days that have a folder, newest first."""
    base = root()
    return sorted(_folders(base, valid_date), reverse=True) if base else []


@dataclass(frozen=True)
class Segment:
    path: Path
    start: int   # seconds since the epoch, UTC
    size: int


def _epoch(date: str, hour: str, minute: int, second: int) -> int:
    year, month, day = (int(part) for part in date.split("-"))
    moment = dt.datetime(year, month, day, int(hour), minute, second, tzinfo=dt.timezone.utc)
    return int(moment.timestamp())


def segments(date: str, hour: str, camera: str) -> list[Segment]:
    """The segments of one camera during one hour, oldest first. Empty when anything is off."""
    base = root()
    if base is None or not (valid_date(date) and valid_hour(hour) and valid_camera(camera)):
        return []
    folder = _subdir(base, date)
    folder = _subdir(folder, hour) if folder else None
    folder = _subdir(folder, camera) if folder else None
    if folder is None:
        return []
    found = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                match = _SEGMENT.match(entry.name)
                if not match or not entry.is_file(follow_symlinks=False):
                    continue
                size = entry.stat().st_size
                if size > 0:
                    found.append(Segment(Path(entry.path), _epoch(date, hour, int(match[1]), int(match[2])), size))
    except OSError:
        return []
    return sorted(found, key=lambda s: s.start)


def hours(date: str) -> list[dict]:
    """One entry per camera and hour of a day, latest hour first."""
    base = root()
    day = _subdir(base, date) if base and valid_date(date) else None
    if day is None:
        return []
    wanted = []
    for hour in sorted(_folders(day, valid_hour), reverse=True):
        hour_dir = _subdir(day, hour)
        if hour_dir is None:
            continue
        wanted += [(hour, camera) for camera in sorted(_folders(hour_dir, valid_camera))]

    def one(item):
        hour, camera = item
        found = segments(date, hour, camera)
        if not found:
            return None
        return {"date": date, "hour": hour, "camera": camera, "segments": len(found),
                "size": sum(s.size for s in found), "first": found[0].start,
                "last": found[-1].start + SEGMENT_SECONDS}

    # Many small folders: on a network share the waiting dominates, so scan several at once.
    with ThreadPoolExecutor(max_workers=8) as pool:
        return [row for row in pool.map(one, wanted) if row]


def thumbnail(date: str, hour: str, camera: str) -> Path | None:
    """A small picture from the first segment of the hour, made once and kept."""
    found = segments(date, hour, camera)
    if not found:
        return None
    cache = config.DATA_DIR / ".external-thumbs"
    cache.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha1(f"{date}/{hour}/{camera}/{found[0].start}".encode()).hexdigest()[:20]
    thumb = cache / f"{key}.jpg"
    if thumb.exists():
        return thumb
    try:
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-ss", "1", "-i", str(found[0].path),
                        "-frames:v", "1", "-vf", "scale=320:-2", str(thumb)], timeout=20, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return thumb if thumb.exists() else None


def _quote(path: Path) -> str:
    """A path as ffmpeg's concat list wants it: single quotes, a quote inside is escaped."""
    return "'" + str(path).replace("'", "'\\''") + "'"


def _join(found: list[Segment]) -> Iterator[bytes]:
    """Join the segments into one fragmented MP4 that a browser can play while it arrives."""
    with tempfile.TemporaryDirectory(prefix="tapo-external-") as tmp:
        listing = Path(tmp) / "list.txt"
        listing.write_text("".join(f"file {_quote(s.path)}\n" for s in found), encoding="utf-8")
        proc = subprocess.Popen(
            ["ffmpeg", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(listing),
             "-c", "copy", "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-f", "mp4", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            while True:
                chunk = proc.stdout.read(64 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            proc.kill()
            proc.wait()


def stream(date: str, hour: str, camera: str) -> Iterator[bytes] | None:
    """The whole hour as one MP4 stream, or None when there is nothing to play."""
    found = segments(date, hour, camera)
    return _join(found) if found else None
