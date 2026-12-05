"""Browsing recordings written by another recorder (Frigate layout), read-only.

Everything runs on small fake folders in a temporary directory; the tests that need ffmpeg
build their own tiny videos and are skipped without it.
"""
import datetime as dt
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from app import config, external

SEGMENTS = ("00.00", "00.10", "00.20")


def _hour(root, *, date="2026-12-05", hour="10", camera="garden", names=SEGMENTS, size=100):
    folder = root / date / hour / camera
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / f"{name}.mp4").write_bytes(b"x" * size)
    return folder


def _snapshot(root):
    return sorted((str(p.relative_to(root)), p.stat().st_size) for p in root.rglob("*"))


@pytest.fixture
def folder(tmp_path, monkeypatch):
    root = tmp_path / "recordings"
    root.mkdir()
    monkeypatch.setattr(config, "EXTERNAL_DIR", str(root))
    monkeypatch.setattr(config, "EXTERNAL_LAYOUT", "frigate")
    return root


# --------------------------------------------------------------------------- #
#  When the feature is on
# --------------------------------------------------------------------------- #
def test_off_without_a_folder(monkeypatch):
    monkeypatch.setattr(config, "EXTERNAL_DIR", "")
    assert not external.enabled() and external.days() == [] and external.hours("2026-12-05") == []


def test_off_when_the_folder_is_missing_or_the_layout_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "EXTERNAL_DIR", str(tmp_path / "nope"))
    assert not external.enabled()
    monkeypatch.setattr(config, "EXTERNAL_DIR", str(tmp_path))
    monkeypatch.setattr(config, "EXTERNAL_LAYOUT", "something-else")
    assert not external.enabled()


def test_days_newest_first_and_other_names_ignored(folder):
    for name in ("2026-12-04", "2026-12-05", "notes", "2026-13-40"):
        (folder / name).mkdir()
    (folder / "2026-12-06").write_text("a file, not a day")
    assert external.days() == ["2026-12-05", "2026-12-04"]


def test_hours_group_by_camera_and_hour(folder):
    _hour(folder, hour="09", camera="garden", names=("30.00", "30.10"))
    _hour(folder, hour="10", camera="garden")
    _hour(folder, hour="10", camera="drive", names=("00.00",), size=50)
    found = external.hours("2026-12-05")
    assert [(h["hour"], h["camera"]) for h in found] == [("10", "drive"), ("10", "garden"), ("09", "garden")]
    garden = found[1]
    ten = dt.datetime(2026, 12, 5, 10, 0, 0, tzinfo=dt.timezone.utc).timestamp()
    assert garden["segments"] == 3 and garden["size"] == 300
    assert garden["first"] == ten and garden["last"] == ten + 20 + external.SEGMENT_SECONDS
    assert found[0]["size"] == 50


def test_segments_keep_only_real_mp4_segments(folder):
    cam = _hour(folder, names=("00.00", "00.10"))
    (cam / "readme.txt").write_text("x")
    (cam / "00.20.mp4.part").write_bytes(b"x")
    (cam / "60.00.mp4").write_bytes(b"x")          # not a valid minute
    (cam / "00.30.mp4").write_bytes(b"")           # still being written
    (cam / "00.40.mp4").mkdir()                    # a folder with a segment's name
    found = external.segments("2026-12-05", "10", "garden")
    assert [s.path.name for s in found] == ["00.00.mp4", "00.10.mp4"]
    assert [s.start for s in found] == sorted(s.start for s in found)


def test_listing_never_changes_the_folder(folder):
    _hour(folder)
    before = _snapshot(folder)
    external.days(), external.hours("2026-12-05"), external.segments("2026-12-05", "10", "garden")
    assert _snapshot(folder) == before


# --------------------------------------------------------------------------- #
#  Nothing from outside reaches the disk
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("date,hour,camera", [
    ("../x", "10", "garden"), ("2026-13-40", "10", "garden"), ("2026-12-05", "24", "garden"),
    ("2026-12-05", "1", "garden"), ("2026-12-05", "10", ".."), ("2026-12-05", "10", "../garden"),
    ("2026-12-05", "10", "a/b"), ("2026-12-05", "10", "a\\b"), ("2026-12-05", "10", ""),
    ("2026-12-05", "10", "-rf"), ("2026-12-05", "10", "x" * 65), ("", "", ""),
])
def test_invalid_values_find_nothing(folder, date, hour, camera):
    _hour(folder)
    assert external.segments(date, hour, camera) == []
    assert external.stream(date, hour, camera) is None
    assert external.thumbnail(date, hour, camera) is None


def test_links_leading_outside_are_ignored(folder, tmp_path):
    outside = tmp_path / "outside"
    _hour(outside)
    try:
        (folder / "2026-12-06").symlink_to(outside / "2026-12-05", target_is_directory=True)
        (folder / "2026-12-04").mkdir()
        (folder / "2026-12-04" / "10").symlink_to(outside / "2026-12-05" / "10", target_is_directory=True)
    except OSError:
        pytest.skip("symbolic links are not available here")
    assert external.days() == ["2026-12-04"]
    assert external.hours("2026-12-04") == [] and external.segments("2026-12-04", "10", "garden") == []
    assert external.segments("2026-12-06", "10", "garden") == []


def test_concat_list_quotes_a_path_with_a_quote():
    assert external._quote(Path("a'b")) == "'a'\\''b'"


# --------------------------------------------------------------------------- #
#  Routes
# --------------------------------------------------------------------------- #
@pytest.fixture
def client():
    pytest.importorskip("httpx2")
    from fastapi.testclient import TestClient
    from app import main

    return TestClient(main.app)


def test_routes_report_when_the_source_is_off(client, monkeypatch):
    monkeypatch.setattr(config, "EXTERNAL_DIR", "")
    assert client.get("/api/external").json() == {"enabled": False, "layout": None}
    assert client.get("/api/external/days").status_code == 404
    assert client.get("/api/external/days/2026-12-05").status_code == 404
    assert client.get("/api/external/clips/2026-12-05/10/garden/play").status_code == 404


def test_routes_list_days_and_hours(client, folder):
    _hour(folder)
    assert client.get("/api/external").json() == {"enabled": True, "layout": "frigate"}
    assert client.get("/api/external/days").json() == {"days": ["2026-12-05"]}
    hours = client.get("/api/external/days/2026-12-05").json()["hours"]
    assert [(h["hour"], h["camera"], h["segments"]) for h in hours] == [("10", "garden", 3)]
    assert client.get("/api/external/days/2026-12-09").json()["hours"] == []


def test_routes_refuse_bad_values_and_missing_clips(client, folder):
    _hour(folder)
    assert client.get("/api/external/days/2026-13-40").status_code == 400
    assert client.get("/api/external/clips/2026-12-05/99/garden/play").status_code == 400
    assert client.get("/api/external/clips/2026-12-05/10/bad%20name/play").status_code == 400
    assert client.get("/api/external/clips/2026-12-05/11/garden/play").status_code == 404
    assert client.get("/api/external/clips/2026-12-05/11/garden/download").status_code == 404
    assert client.get("/api/external/clips/2026-12-05/11/garden/thumb").status_code == 404


def test_routes_cannot_change_anything(client, folder):
    _hour(folder)
    before = _snapshot(folder)
    url = "/api/external/clips/2026-12-05/10/garden"
    for verb in (client.delete, client.put, client.post, client.patch):
        for path in (url, url + "/play", "/api/external/days/2026-12-05"):
            assert verb(path).status_code in (404, 405)
    assert _snapshot(folder) == before


# --------------------------------------------------------------------------- #
#  With ffmpeg: real (tiny) videos
# --------------------------------------------------------------------------- #
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is needed")


def _duration(path):
    """Seconds, read from what ffmpeg prints about the file."""
    out = subprocess.run(["ffmpeg", "-i", str(path)], capture_output=True, text=True).stderr
    h, m, s = re.search(r"Duration: (\d+):(\d+):([\d.]+)", out).groups()
    return int(h) * 3600 + int(m) * 60 + float(s)


def _video(path):
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10",
                    "-t", "2", "-g", "5", "-pix_fmt", "yuv420p", "-c:v", "libx264", str(path)], check=True)


@needs_ffmpeg
def test_an_hour_plays_as_one_video_and_the_folder_is_untouched(folder, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    cam = folder / "2026-12-05" / "10" / "garden"
    cam.mkdir(parents=True)
    _video(cam / "00.00.mp4")
    shutil.copy(cam / "00.00.mp4", cam / "00.10.mp4")
    before = _snapshot(folder)

    data = b"".join(external.stream("2026-12-05", "10", "garden"))
    out = tmp_path / "joined.mp4"
    out.write_bytes(data)
    assert b"ftyp" in data[:64]
    assert _duration(out) >= 3.5          # two segments of 2 s each

    thumb = external.thumbnail("2026-12-05", "10", "garden")
    assert thumb and thumb.read_bytes()[:2] == b"\xff\xd8"
    assert tmp_path / "data" in thumb.parents  # kept next to the app's data, never in the folder
    assert _snapshot(folder) == before
