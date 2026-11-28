"""Screen recorder pure pieces: part names, splitmux location pattern, part timing, config."""

import asyncio
import os
from pathlib import Path

import pytest

from spielberg.adapters.screen.parts import PartBook, check_basename, location_pattern, part_filename
from spielberg.config import ScreenConfig, load_config
from spielberg.core.ports import ScreenPart

S = 1_000_000_000


def test_location_pattern_and_names():
    assert location_pattern("/v/s1", "screen_03", "mp4") == "/v/s1/screen_03_p%d.mp4"
    # AD-8-like: the first part is the clip name, a split appends _p2, _p3, ...
    assert part_filename("screen_03", 1, "mp4") == "screen_03.mp4"
    assert part_filename("screen_03", 2, "mp4") == "screen_03_p2.mp4"
    assert part_filename("screen_01", 123, "mkv") == "screen_01_p123.mkv"


@pytest.mark.parametrize("bad", ["", "a/b", "../x", "x%02d", "has space", ".hidden"])
def test_bad_basenames(bad: str):
    with pytest.raises(ValueError):
        check_basename(bad)


def test_part_book_maps_running_time_to_hub_ns():
    base = 5_000 * S
    book = PartBook("screen_01", "mp4", base)
    p1 = book.opened("/out/screen_01.mp4", 0)
    assert p1 == ScreenPart(1, "screen_01.mp4", base, base, None)
    c1 = book.closed("/out/screen_01.mp4", 600 * S)
    p2 = book.opened("/out/screen_01_p2.mp4", 600 * S)
    c2 = book.closed("/out/screen_01_p2.mp4", 754 * S + 5)
    assert c1 == ScreenPart(1, "screen_01.mp4", base, base, base + 600 * S)
    assert c2 == ScreenPart(2, "screen_01_p2.mp4", base, base + 600 * S, base + 754 * S + 5)
    assert p2.end_hub_ns is None
    assert book.parts == [c1, c2]
    assert c2.start_hub_ns == c1.end_hub_ns  # contiguous: no gap between parts


def test_part_book_rejects_foreign_files_and_unopened_parts():
    book = PartBook("screen_01", "mp4", 0)
    with pytest.raises(ValueError):
        book.opened("/out/other_01.mp4", 0)
    with pytest.raises(ValueError):
        book.opened("/out/screen_01.mkv", 0)
    with pytest.raises(ValueError):
        book.opened("/out/screen_01_p1.mp4", 0)  # part 1 has no suffix
    with pytest.raises(ValueError):
        book.closed("/out/screen_01.mp4", 0)


def test_close_open_parts_after_a_crash():
    book = PartBook("s", "mkv", 10)
    book.opened("/o/s.mkv", 0)
    book.closed("/o/s.mkv", 5)
    book.opened("/o/s_p2.mkv", 5)
    assert book.close_open_parts(99) == [ScreenPart(2, "s_p2.mkv", 10, 15, 99)]
    assert all(p.end_hub_ns is not None for p in book.parts)


def test_screen_config(tmp_path: Path):
    p = tmp_path / "hub.toml"
    p.write_text("")
    assert load_config(p).screen == ScreenConfig()
    p.write_text('[screen]\npart_max_s = 300\ncodec = "h265"\ncontainer = "mkv"\naudio = false\n')
    assert load_config(p).screen == ScreenConfig(300.0, "h265", "mkv", False)
    for body in ('[screen]\ncodec = "av1"\n', '[screen]\npart_max_s = 0\n', '[screen]\ncontainer = "avi"\n'):
        p.write_text(body)
        with pytest.raises(ValueError):
            load_config(p)


def test_pipeline_description_needs_gi():
    pytest.importorskip("gi", reason="system PyGObject not visible (venv without --system-site-packages)")
    from spielberg.adapters.screen.recorder import build_pipeline_description

    d = build_pipeline_description(73, "h264", "mp4", True, 30, 2.0)
    assert "pipewiresrc path=73" in d and "framerate=30/1" in d and "key-int-max=60" in d
    assert "vah264enc" in d and "avenc_aac" in d and "provide-clock=false" in d
    d = build_pipeline_description(73, "h265", "mkv", False, 30, 2.0)
    assert "vah265enc" in d and "h265parse" in d and "pulsesrc" not in d


@pytest.mark.skipif(os.environ.get("SPIELBERG_SCREEN_TEST") != "1",
                    reason="records the real screen; set SPIELBERG_SCREEN_TEST=1 (needs gi + session D-Bus)")
def test_real_screen_recording(tmp_path: Path):
    from spielberg.adapters.screen.recorder import GstScreenRecorder

    seen: list[ScreenPart] = []

    async def run() -> list[ScreenPart]:
        rec = GstScreenRecorder()
        await rec.start(str(tmp_path), "screen_01", 2, on_part=seen.append)  # 2 s parts: expect a split
        await asyncio.sleep(5)
        parts = await rec.stop()
        await asyncio.sleep(0.1)  # let the last on_part callbacks run
        return parts

    parts = asyncio.run(run())
    # The split arrives through on_part: opened (no end yet), then closed with its size.
    assert any(p.filename == "screen_01_p2.mp4" and p.end_hub_ns is None for p in seen)
    assert any(p.filename == "screen_01_p2.mp4" and p.end_hub_ns is not None and p.bytes for p in seen)
    assert parts and parts[0].filename == "screen_01.mp4"
    assert [p.filename for p in parts[1:2]] == ["screen_01_p2.mp4"]
    for p in parts:
        assert p.end_hub_ns is not None and p.bytes == (tmp_path / p.filename).stat().st_size > 0
