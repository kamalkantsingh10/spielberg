"""Record the primary monitor (plus default audio) for N seconds, print the parts, ffprobe them.

    env -u PYTHONPATH uv run python tools/screen_probe.py --seconds 20 --out /tmp/x [--part-max 8]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

from spielberg.adapters.screen.recorder import GstScreenRecorder
from spielberg.core.ports import ScreenPart


def ffprobe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", str(path)],
        capture_output=True, text=True,
    )
    if out.returncode:
        return {"error": out.stderr.strip()}
    data = json.loads(out.stdout)
    streams = []
    for s in data.get("streams", []):
        info = {"type": s.get("codec_type"), "codec": s.get("codec_name"), "duration_s": float(s.get("duration", 0) or 0)}
        if s.get("codec_type") == "video":
            info |= {"size": f"{s.get('width')}x{s.get('height')}", "r_frame_rate": s.get("r_frame_rate"),
                     "avg_frame_rate": s.get("avg_frame_rate"), "frames": s.get("nb_frames")}
        else:
            info |= {"sample_rate": s.get("sample_rate"), "channels": s.get("channels")}
        streams.append(info)
    return {"duration_s": float(data["format"].get("duration", 0)), "size_bytes": int(data["format"].get("size", 0)), "streams": streams}


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seconds", type=float, default=20)
    ap.add_argument("--out", required=True, help="output folder")
    ap.add_argument("--basename", default="screen")
    ap.add_argument("--part-max", type=float, default=600, help="seconds per part (splitmuxsink max-size-time)")
    ap.add_argument("--codec", choices=["h264", "h265"], default="h264")
    ap.add_argument("--container", choices=["mp4", "mkv"], default="mp4")
    ap.add_argument("--no-audio", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    rec = GstScreenRecorder(codec=args.codec, container=args.container, audio=not args.no_audio)
    closed: list[ScreenPart] = []
    first = await rec.start(args.out, args.basename, args.part_max,
                            on_part=lambda p: closed.append(p) if p.end_hub_ns is not None else None)
    print(json.dumps({"event": "started", **asdict(first)}), flush=True)
    await asyncio.sleep(args.seconds)
    parts = await rec.stop()
    await asyncio.sleep(0)  # let the last on_part callbacks run
    if rec.error:
        print(json.dumps({"event": "error", "message": rec.error}))
    print(json.dumps({"event": "callbacks", "closed": [p.filename for p in closed]}))

    prev_end = None
    for p in parts:
        info = asdict(p)
        info["duration_hub_s"] = round((p.end_hub_ns - p.start_hub_ns) / 1e9, 3) if p.end_hub_ns else None
        info["gap_from_previous_ms"] = round((p.start_hub_ns - prev_end) / 1e6, 3) if prev_end else None
        info["ffprobe"] = ffprobe(Path(args.out) / p.filename)
        prev_end = p.end_hub_ns
        print(json.dumps(info, indent=2))
    return 0 if parts and not rec.error else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
