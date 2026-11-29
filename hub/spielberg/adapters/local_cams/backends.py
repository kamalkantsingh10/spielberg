"""Hub-local cameras on GStreamer: a USB webcam (V4L2) and an ONVIF/RTSP IP camera.

Each backend runs an always-on *source* pipeline ending in an appsink. Its frames feed the
snapshot/preview buffer and, while a clip records, a separate *clip* pipeline (appsrc -> mux ->
file) that exists only for that clip. So start/stop never reopens the camera, and a source that
fails or stalls (no frame for STALL_S) is rebuilt by its supervisor thread every RETRY_S until it
works again; a clip recording across that gap simply continues when frames return.

Clip files use qtmux with a reserved moov updated every second, so a clip stays playable even if
the hub dies mid-recording.
"""
from __future__ import annotations

import asyncio
import io
import logging
import math
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

from .onvif import OnvifError, OnvifMedia2, OnvifPtz  # noqa: E402

log = logging.getLogger("spielberg.local_cams")

RETRY_S = 3.0
STALL_S = 6.0
FINALIZE_S = 10.0
DEFAULT_FPS = 25  # as the hub asks (hub.toml default_fps); create_session sends the real one
# qtmux "robust muxing": the moov lives in reserved space at the start and is rewritten every
# second, so an interrupted clip is still a valid file. Reserved for 2 h (about 8 MB of padding
# per clip at 25-30 fps); a longer recording splits into parts every part_max_s (at most 6900 s).
QTMUX = "qtmux reserved-max-duration=7200000000000 reserved-moov-update-period=1000000000"
DEFAULT_PART_MAX_S = 3600.0
# The next part's pipeline is built this long before the split is due (off the streaming thread),
# so the switch itself is just a pointer swap at a keyframe and no frame waits for it.
PREPARE_S = 5.0
PREPARE_RETRY_S = 10.0  # of clip time, after a next part's pipeline failed to start


class NodeError(Exception):
    """A protocol error for a command reply: error {code, message}."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


_gst_ready = False


def init_gst() -> None:
    global _gst_ready
    if not _gst_ready:
        Gst.init(None)
        _gst_ready = True


def _bytes(buf: Gst.Buffer) -> bytes:
    return buf.extract_dup(0, buf.get_size())


# --- source pipeline with a supervisor ------------------------------------------------------

class Source:
    """An always-on pipeline ending in `appsink name=out`, rebuilt whenever it fails or stalls.
    `on_sample(sample)` runs on the streaming thread and must be quick."""

    def __init__(self, name: str, describe: Callable[[], str | None], on_sample: Callable[[Gst.Sample], None],
                 on_start: Callable[[], None] | None = None) -> None:
        self.name = name
        self.describe = describe
        self.on_sample = on_sample
        self.on_start = on_start
        self.last_frame = 0.0
        self.restarts = 0
        self.ok = False
        self._stop = threading.Event()
        self._rebuild = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"src-{name}", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def rebuild(self) -> None:
        """Rebuild the pipeline now (e.g. a new format)."""
        self._rebuild.set()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _sample(self, sink: Any) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        if sample is not None:
            self.last_frame = time.monotonic()
            try:
                self.on_sample(sample)
            except Exception:
                log.exception("source sample handler failed", extra={"source": self.name})
        return Gst.FlowReturn.OK

    def _run(self) -> None:
        while not self._stop.is_set():
            desc = self.describe()
            if desc is None:  # e.g. the webcam is unplugged
                self.ok = False
                self._stop.wait(RETRY_S)
                continue
            pipeline = None
            try:
                if self.on_start:
                    self.on_start()
                pipeline = Gst.parse_launch(desc)
                pipeline.get_by_name("out").connect("new-sample", self._sample)
                self.last_frame = time.monotonic()
                if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
                    raise RuntimeError("could not start")
                bus = pipeline.get_bus()
                if self.on_start:
                    # Again once streaming: a UVC camera may reset controls (the C920 its manual
                    # exposure) when the stream starts.
                    pipeline.get_state(2 * Gst.SECOND)
                    time.sleep(0.5)
                    self.on_start()
                self._rebuild.clear()
                while not self._stop.is_set() and not self._rebuild.is_set():
                    msg = bus.timed_pop_filtered(500 * Gst.MSECOND, Gst.MessageType.ERROR | Gst.MessageType.EOS)
                    if msg is not None:
                        if msg.type == Gst.MessageType.ERROR:
                            err, dbg = msg.parse_error()
                            raise RuntimeError(f"{err.message} ({dbg})")
                        raise RuntimeError("end of stream")
                    stalled = time.monotonic() - self.last_frame > STALL_S
                    self.ok = not stalled
                    if stalled:
                        raise RuntimeError(f"no frame for {STALL_S:g} s")
            except Exception as exc:
                self.ok = False
                self.restarts += 1
                log.warning("camera source failed; retrying", extra={"source": self.name, "error": str(exc)[:300]})
            finally:
                if pipeline is not None:
                    pipeline.set_state(Gst.State.NULL)
            if not self._stop.is_set() and not self._rebuild.is_set():
                self._stop.wait(RETRY_S)


# --- one clip ----------------------------------------------------------------------------------

class ClipWriter:
    """appsrc -> `chain` -> qtmux -> file, for one clip. push() is called from the source thread."""

    def __init__(self, chain: str, path: Path, fps: float = DEFAULT_FPS) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.frame_ns = int(1_000_000_000 // fps)  # a frame without a duration lasts this long
        loc = str(path).replace('"', '\\"')
        self.pipeline = Gst.parse_launch(
            "appsrc name=src is-live=true format=time do-timestamp=false max-bytes=0 "
            f"! queue max-size-buffers=0 max-size-bytes=0 max-size-time=3000000000 ! {chain} "
            f'! {QTMUX} ! filesink location="{loc}"')
        self.src = self.pipeline.get_by_name("src")
        self.frames = 0
        self._base: int | None = None  # source pts of the clip's first frame
        self._last = -1  # last output pts (ns)
        self._last_dur = 0
        self._caps_set = False
        self._lock = threading.Lock()
        self._ended = False

    def start(self) -> None:
        if self.pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            self.pipeline.set_state(Gst.State.NULL)
            raise NodeError("INVALID_STATE", "the recording pipeline did not start")

    def push(self, data: bytes, caps: Gst.Caps, pts: int, duration: int) -> None:
        """One encoded frame with the source's own timestamp, rebased so the clip starts at 0.
        If the source was rebuilt mid-clip its clock restarts: re-anchor so time keeps moving
        forward (the gap is not recorded)."""
        with self._lock:
            if self._ended:
                return
            if not self._caps_set:
                self.src.set_property("caps", caps)
                self._caps_set = True
            if duration == Gst.CLOCK_TIME_NONE or duration <= 0:
                duration = self.frame_ns
            if pts == Gst.CLOCK_TIME_NONE:
                pts = (self._last + duration + (self._base or 0)) if self._last >= 0 else 0
            if self._base is None:
                self._base = pts
            out = pts - self._base
            if out <= self._last:  # source restarted (clock went back) or a duplicate stamp
                self._base = pts - (self._last + duration)
                out = self._last + duration
            buf = Gst.Buffer.new_wrapped(data)
            buf.pts = buf.dts = out
            buf.duration = duration
            self._last = out
            self._last_dur = duration
            self.src.emit("push-buffer", buf)
            self.frames += 1

    @property
    def duration_ns(self) -> int:
        """Clip time recorded so far (end of its last frame)."""
        return self._last + self._last_dur if self._last >= 0 else 0

    @property
    def last_frame_ns(self) -> int:
        return self._last_dur

    def discard(self) -> None:
        """A prepared part that was never used: tear it down and remove its (empty) file."""
        with self._lock:
            self._ended = True
        self.pipeline.set_state(Gst.State.NULL)
        self.path.unlink(missing_ok=True)

    def finish(self) -> bool:
        """End the clip and wait for the file to be finalised (blocking). True if it was clean."""
        with self._lock:
            self._ended = True
            self.src.emit("end-of-stream")
        msg = self.pipeline.get_bus().timed_pop_filtered(
            int(FINALIZE_S * Gst.SECOND), Gst.MessageType.EOS | Gst.MessageType.ERROR)
        ok = msg is not None and msg.type == Gst.MessageType.EOS
        if msg is not None and msg.type == Gst.MessageType.ERROR:
            log.warning("clip finalise error", extra={"path": str(self.path), "error": msg.parse_error()[0].message})
        self.pipeline.set_state(Gst.State.NULL)
        return ok


# --- shared backend logic ------------------------------------------------------------------------

class Backend:
    label: str
    kind: str
    clip_chain: str  # appsrc caps -> encoded stream for qtmux

    def __init__(self) -> None:
        self._clip: ClipWriter | None = None
        self._clip_lock = threading.Lock()
        self._waiting_key = False
        # Splits (Story 4.4): every part_max_s of clip time the recording goes on in the next
        # part, <stem>_p<N>.<ext>, from a keyframe. on_split(old, part, path, at_ns) is called on
        # the streaming thread (under the clip lock, so it must be quick) and then owns `old`
        # (it must finish() it); without one the backend finishes it on a thread itself.
        self.part_max_s = DEFAULT_PART_MAX_S
        self.on_split: Callable[[ClipWriter, int, Path, int], None] | None = None
        self.part = 0  # the part being recorded (1 = the file the hub named), 0 when idle
        self._first_path: Path | None = None
        self._next: ClipWriter | None = None  # the prepared next part
        self._preparing = False
        self._prepare_after_ns = 0  # clip time before which no (new) preparation starts
        self._generation = 0  # bumps on every start/stop and split: a late preparation is dropped
        self._latest_jpeg: bytes | None = None
        self._good_jpeg: bytes | None = None
        self.zoom = 1.0
        self.fps: float = DEFAULT_FPS  # the clip's frame rate
        self.sources: list[Source] = []

    @property
    def recording(self) -> bool:
        return self._clip is not None

    @property
    def healthy(self) -> bool:
        return all(s.ok for s in self.sources)

    def start(self) -> None:
        init_gst()
        for s in self.sources:
            s.start()

    def close(self) -> None:
        for s in self.sources:
            s.stop()

    # Called from the main source's streaming thread for every encoded frame.
    def _feed(self, buf: Gst.Buffer, caps: Gst.Caps, keyframe: bool, data: bytes | None = None) -> None:
        with self._clip_lock:
            clip = self._clip
            if clip is None:
                return
            if self._waiting_key:
                if not keyframe:
                    return
                self._waiting_key = False
            part_max_ns = int(self.part_max_s * 1e9)
            elapsed = clip.duration_ns
            if (self._next is None and not self._preparing and elapsed >= self._prepare_after_ns
                    and elapsed >= part_max_ns - int(min(PREPARE_S, self.part_max_s / 2) * 1e9)):
                self._preparing = True
                threading.Thread(target=self._prepare, args=(self._generation, self.part_path(self.part + 1)),
                                 name=f"part-{self.label}", daemon=True).start()
            # (Half a frame of slack: frame durations are rounded down, e.g. at 30 fps 33333333 ns,
            # so a second of them falls 10 ns short.)
            if keyframe and self._next is not None and elapsed + clip.last_frame_ns // 2 >= part_max_ns:
                # The split: this keyframe is the next part's first frame (nothing lost or doubled).
                old, clip = clip, self._next
                self._clip, self._next = clip, None
                self.part += 1
                self._generation += 1
                self._prepare_after_ns = 0
                at = time.monotonic_ns()
                if self.on_split is not None:
                    self.on_split(old, self.part, clip.path, at)
                else:
                    threading.Thread(target=old.finish, daemon=True).start()
            # Pushed under the lock: a stop or a split never comes between choosing a clip and
            # writing to it (push itself is quick: appsrc queues the buffer).
            clip.push(data if data is not None else _bytes(buf), caps, buf.pts, buf.duration)

    def part_path(self, part: int) -> Path:
        assert self._first_path is not None
        p = self._first_path
        return p if part <= 1 else p.with_name(f"{p.stem}_p{part}{p.suffix}")

    def _prepare(self, generation: int, path: Path) -> None:
        """Thread: build and start the next part's pipeline (`path`, chosen under the clip lock)
        before the split is due."""
        writer: ClipWriter | None = None
        try:
            writer = ClipWriter(self.clip_chain, path, self.fps)
            writer.start()
        except Exception as exc:
            log.warning("next part did not start; the current one goes on",
                        extra={"label": self.label, "file": path.name, "error": str(exc)[:300]})
            if writer is not None:
                writer.discard()
            writer = None
        with self._clip_lock:
            self._preparing = False
            if writer is not None and generation == self._generation and self._clip is not None:
                self._next = writer
                return
            if writer is None and generation == self._generation and self._clip is not None:
                self._prepare_after_ns = self._clip.duration_ns + int(PREPARE_RETRY_S * 1e9)
        if writer is not None:
            writer.discard()  # the recording stopped meanwhile

    async def start_recording(self, path: Path) -> int:
        if self._clip is not None:
            raise NodeError("INVALID_STATE", "already recording")
        if not self.healthy:
            raise NodeError("DEVICE_OFFLINE", f"{self.label}: no picture from the camera")
        clip = ClipWriter(self.clip_chain, path, self.fps)
        await asyncio.to_thread(clip.start)
        with self._clip_lock:
            self._waiting_key = True
            self._clip = clip
            self._first_path = path
            self.part = 1
            self._generation += 1
            self._prepare_after_ns = 0
        return time.monotonic_ns()

    async def stop_recording(self) -> tuple[int, bool, Path | None, int]:
        """Returns (end ns, clean, file of the last part, its part number). No-op if not recording."""
        end = time.monotonic_ns()
        with self._clip_lock:
            clip, self._clip = self._clip, None
            spare, self._next = self._next, None
            part, self.part = self.part, 0
            self._generation += 1
        if spare is not None:
            await asyncio.to_thread(spare.discard)
        if clip is None:
            return end, True, None, 0
        ok = await asyncio.to_thread(clip.finish)
        if clip.frames == 0:
            ok = False
        return end, ok, clip.path, part

    def jpeg(self, max_width: int, quality: float, max_bytes: int) -> bytes | None:
        """The latest frame as a JPEG no wider than max_width (Pillow), or None."""
        src = self._latest_jpeg
        if src is None or not self.healthy:
            return None
        from PIL import Image

        try:
            im = Image.open(io.BytesIO(src))
            im.load()
        except OSError:
            if self._good_jpeg is None:
                return None
            im = Image.open(io.BytesIO(self._good_jpeg))  # the last frame that decoded
        else:
            self._good_jpeg = src
        if im.width > max_width:
            im.draft("RGB", (max_width, max_width * im.height // im.width))  # fast JPEG downscale
            im = im.convert("RGB").resize((max_width, max(1, max_width * im.height // im.width)))
        q = int(min(95, max(10, quality * 100)))
        while True:
            out = io.BytesIO()
            im.convert("RGB").save(out, "JPEG", quality=q)
            if out.tell() <= max_bytes or q <= 20:
                return out.getvalue()
            q -= 15

    def status(self) -> dict[str, Any]:
        return {s.name: {"ok": s.ok, "restarts": s.restarts} for s in self.sources}


# --- USB webcam --------------------------------------------------------------------------------

def find_v4l2(match: str) -> str | None:
    """A /dev/videoN path: `match` as is if it is a path, else the capture node (index 0) whose
    V4L2 name contains `match` (e.g. "C920")."""
    if match.startswith("/dev/"):
        return match if os.path.exists(match) else None
    base = Path("/sys/class/video4linux")
    for node in sorted(base.glob("video*"), key=lambda p: int(p.name[5:] or 0)):
        try:
            name = (node / "name").read_text().strip()
            index = (node / "index").read_text().strip()
        except OSError:
            continue
        if match.lower() in name.lower() and index == "0":
            return f"/dev/{node.name}"
    return None


def webcam_chain(encoder: str, fps: int = DEFAULT_FPS) -> str:
    """MJPEG -> H.264 for a webcam clip at `fps`. The C920 captures at 30 (it has no 25 fps mode)
    and delivers about 28: videorate drops or fills frames from the source timestamps (it repeats
    the previous one), so the file is a constant `fps` and as long as the take really was. No
    jpegparse: it re-stamps the frames from the caps framerate (frame count x 33.3 ms), which hides
    the gaps; appsrc already sends whole JPEG frames."""
    return (f"jpegdec ! videorate ! video/x-raw,framerate={fps}/1 ! videoconvert "
            f"! video/x-raw,format=NV12,framerate={fps}/1 ! {encoder} ! h264parse")


class WebcamBackend(Backend):
    """UVC webcam sending MJPEG (C920: 1080p30). Recorded as H.264 on the GPU (VA-API), at 25 or
    30 fps (captured at 30 either way)."""

    kind = "v4l2"
    FORMATS = [(1920, 1080), (1280, 720)]
    FPS = [25, 30]
    ZOOM_MAX = 5.0  # zoom_absolute 100..500 (digital)

    def __init__(self, label: str, device: str, bitrate_kbps: int = 12000, controls: tuple[str, ...] = ()) -> None:
        super().__init__()
        self.label = label
        self.controls = controls  # from hub.toml, e.g. a fixed exposure
        self.match = device
        self.device: str | None = None
        self.size = self.FORMATS[0]
        self.focus_locked = False
        self.bitrate_kbps = bitrate_kbps
        self._set_fps(DEFAULT_FPS)
        self.sources = [Source(label, self._describe, self._on_sample, self._apply_controls)]

    def _set_fps(self, fps: int) -> None:
        """Record clips at `fps` (a keyframe every second)."""
        self.fps = fps
        self.clip_chain = webcam_chain(
            f"vah264enc bitrate={self.bitrate_kbps} rate-control=vbr key-int-max={fps}", fps)

    def _describe(self) -> str | None:
        self.device = find_v4l2(self.match)
        if self.device is None:
            return None
        w, h = self.size
        return (f"v4l2src device={self.device} ! image/jpeg,width={w},height={h},framerate=30/1 "
                "! appsink name=out emit-signals=true sync=false max-buffers=8 drop=true")

    def _ctl(self, *controls: str) -> None:
        if self.device:
            subprocess.run(["v4l2-ctl", "-d", self.device, *sum((["-c", c] for c in controls), [])],
                           capture_output=True, timeout=5)

    def _apply_controls(self) -> None:
        # Reset on every replug: 50 Hz mains, a fixed 30 fps capture, and our zoom/focus state.
        self.device = find_v4l2(self.match)
        self._ctl("power_line_frequency=1", "exposure_dynamic_framerate=0",
                  f"zoom_absolute={round(self.zoom * 100)}",
                  f"focus_automatic_continuous={0 if self.focus_locked else 1}")
        # One call per control, in order: v4l2-ctl batches a single call in its own order, and an
        # exposure value sent while auto exposure is still on is ignored.
        for control in self.controls:
            self._ctl(control)

    def _on_sample(self, sample: Gst.Sample) -> None:
        buf = sample.get_buffer()
        data = _bytes(buf)
        # UVC webcams now and then deliver a truncated MJPEG frame: only a complete one (ending
        # in the EOI marker, after any zero padding) may answer a snapshot. The clip gets every
        # frame; its decoder conceals a damaged one.
        if data.rstrip(b"\x00").endswith(b"\xff\xd9"):
            self._latest_jpeg = data
        self._feed(buf, sample.get_caps(), True, data)  # every MJPEG frame is a keyframe

    def capabilities(self) -> dict[str, Any]:
        return {
            "model": f"USB webcam ({self.match})",
            "lenses": [{"id": "main", "kind": "wide", "zoom_factor": 1}],
            "zoom": {"min": 1, "max": self.ZOOM_MAX, "stops": [1]},
            "formats": [{"width": w, "height": h, "fps": list(self.FPS), "codecs": ["h264"]}
                        for w, h in self.FORMATS],
            "locks": ["focus"],
            "audio_inputs": [],
            "device_clock": "host_time",
            "timestamp_source": "hub_monotonic",
        }

    async def configure(self, msg: dict[str, Any]) -> dict[str, Any]:
        applied: dict[str, Any] = {}
        if "width" in msg:
            if self.recording:
                raise NodeError("INVALID_STATE", "cannot change the format while recording")
            size = (msg["width"], msg["height"])
            if size not in self.FORMATS or msg["fps"] not in self.FPS or msg["codec"] != "h264":
                raise NodeError("UNSUPPORTED", f"format {size[0]}x{size[1]} {msg['fps']} fps {msg['codec']} is not offered")
            self._set_fps(int(msg["fps"]))
            if size != self.size:
                self.size = size
                self.sources[0].rebuild()
                await asyncio.sleep(1.5)
            applied.update(width=size[0], height=size[1], fps=self.fps, codec="h264")
        if "zoom" in msg:
            target = min(self.ZOOM_MAX, max(1.0, float(msg["zoom"])))
            duration = float(msg.get("zoom_duration_s", 1.0))
            asyncio.get_running_loop().create_task(self._ramp(target, duration))
            applied["zoom"] = round(target, 2)
        if "locks" in msg:
            out = {}
            for k, v in msg["locks"].items():
                if k != "focus":
                    raise NodeError("UNSUPPORTED", f"{k} lock is not supported on {self.label}")
                self.focus_locked = bool(v)
                await asyncio.to_thread(self._ctl, f"focus_automatic_continuous={0 if v else 1}")
                out[k] = bool(v)
            applied["locks"] = out
        return applied

    _ramp_task_id = 0

    async def _ramp(self, target: float, duration: float) -> None:
        self._ramp_task_id += 1
        me = self._ramp_task_id
        start = self.zoom
        steps = max(1, int(duration * 15))
        for i in range(1, steps + 1):
            if me != self._ramp_task_id:
                return  # a newer zoom took over
            z = start * (target / start) ** (i / steps)
            self.zoom = z
            await asyncio.to_thread(self._ctl, f"zoom_absolute={round(z * 100)}")
            if duration > 0:
                await asyncio.sleep(duration / steps)
        self.zoom = target


# --- ONVIF / RTSP IP camera ---------------------------------------------------------------------

class IpCamBackend(Backend):
    """RTSP H.265 main stream recorded as is (no re-encode); the 16:9 sub stream, decoded at 2 fps,
    feeds snapshots and previews. Zoom over ONVIF, timed (the camera reports no position)."""

    kind = "onvif"
    FPS = [25, 30]
    ZOOM_MAX = 12.0     # measured optical range, wide -> tele (the "36x" label includes digital)
    TRAVEL_S = 5.0      # measured wide -> tele at full speed
    HOME_S = TRAVEL_S + 2.0

    def __init__(self, label: str, host: str, user: str, password: str,
                 main_path: str = "stream0", sub_path: str = "stream1") -> None:
        super().__init__()
        self.label = label
        self.host = host
        auth = f"{user}:{password}@" if user else ""
        self.main_url = f"rtsp://{auth}{host}:554/{main_path}"
        self.sub_url = f"rtsp://{auth}{host}:554/{sub_path}"
        self.ptz = OnvifPtz(host)
        self.media = OnvifMedia2(host)
        self._encoder_fps: int | None = None  # what we last set the main encoder to
        self.clip_chain = "h265parse"
        self._zoom_lock = asyncio.Lock()
        self._zoom_task: asyncio.Task[None] | None = None
        self.sources = [
            Source(f"{label}-main", self._describe_main, self._on_main),
            Source(f"{label}-sub", self._describe_sub, self._on_sub),
        ]

    def _describe_main(self) -> str:
        return (f'rtspsrc location="{self.main_url}" protocols=tcp latency=200 ! rtph265depay '
                "! h265parse config-interval=-1 ! video/x-h265,stream-format=byte-stream,alignment=au "
                "! appsink name=out emit-signals=true sync=false max-buffers=120 drop=false")

    def _describe_sub(self) -> str:
        return (f'rtspsrc location="{self.sub_url}" protocols=tcp latency=200 ! rtph265depay ! h265parse '
                "! avdec_h265 ! videorate ! video/x-raw,framerate=2/1 ! videoconvert ! jpegenc quality=85 "
                "! appsink name=out emit-signals=true sync=false max-buffers=1 drop=true")

    def _on_main(self, sample: Gst.Sample) -> None:
        buf = sample.get_buffer()
        key = not buf.has_flags(Gst.BufferFlags.DELTA_UNIT)
        self._feed(buf, sample.get_caps(), key)

    def _on_sub(self, sample: Gst.Sample) -> None:
        self._latest_jpeg = _bytes(sample.get_buffer())

    def capabilities(self) -> dict[str, Any]:
        return {
            "model": f"ONVIF IP camera ({self.host})",
            "lenses": [{"id": "main", "kind": "wide", "zoom_factor": 1}],
            "zoom": {"min": 1, "max": self.ZOOM_MAX, "stops": [1]},
            "formats": [{"width": 2560, "height": 1440, "fps": list(self.FPS), "codecs": ["hevc"]}],
            "locks": [],
            "audio_inputs": [],
            "device_clock": "host_time",
            "timestamp_source": "hub_monotonic",
        }

    async def home(self) -> None:
        """Zoom fully out against the end stop: a known position (1x)."""
        await self._zoom_to(1.0)

    async def configure(self, msg: dict[str, Any]) -> dict[str, Any]:
        applied: dict[str, Any] = {}
        if "width" in msg:
            if self.recording:
                raise NodeError("INVALID_STATE", "cannot change the format while recording")
            if (msg["width"], msg["height"], msg["codec"]) != (2560, 1440, "hevc") or msg["fps"] not in self.FPS:
                raise NodeError("UNSUPPORTED", "only 2560x1440 hevc at 25 or 30 fps is offered")
            fps = int(msg["fps"])
            try:
                await asyncio.to_thread(self.media.set_main_encoder, fps)
            except OnvifError as exc:
                raise NodeError("INVALID_STATE", f"{self.label}: could not set {fps} fps: {exc}") from exc
            self.fps = fps
            if fps != self._encoder_fps:
                # The RTSP stream picks the new rate up on a new session.
                self._encoder_fps = fps
                self.sources[0].rebuild()
                await asyncio.sleep(1.5)
            applied.update(width=2560, height=1440, fps=fps, codec="hevc")
        if "zoom" in msg:
            target = min(self.ZOOM_MAX, max(1.0, float(msg["zoom"])))
            if self._zoom_task and not self._zoom_task.done():
                self._zoom_task.cancel()
                await asyncio.gather(self._zoom_task, return_exceptions=True)
            self._zoom_task = asyncio.get_running_loop().create_task(self._zoom_to(target))
            applied["zoom"] = round(target, 2)
        if "locks" in msg:
            raise NodeError("UNSUPPORTED", f"{self.label} has no focus/exposure/white-balance locks")
        return applied

    def _pos(self, z: float) -> float:
        return math.log(z) / math.log(self.ZOOM_MAX)

    async def _zoom_to(self, target: float) -> None:
        """Timed zoom. The ends (1x, max) are driven into the end stop, which also re-zeroes the
        estimate; in between the move lasts the fraction of TRAVEL_S the log-zoom distance needs."""
        async with self._zoom_lock:
            if target <= 1.0 or target >= self.ZOOM_MAX:
                velocity = -1.0 if target <= 1.0 else 1.0
                seconds = self.HOME_S
            else:
                delta = self._pos(target) - self._pos(self.zoom)
                if abs(delta) * self.TRAVEL_S < 0.05:
                    return
                velocity = 1.0 if delta > 0 else -1.0
                seconds = abs(delta) * self.TRAVEL_S
            began = time.monotonic()
            try:
                await asyncio.to_thread(self.ptz.zoom_move, velocity)
                await asyncio.sleep(seconds)
                self.zoom = target
            except asyncio.CancelledError:
                # Interrupted: estimate where the lens got to.
                moved = (time.monotonic() - began) / self.TRAVEL_S * (1 if velocity > 0 else -1)
                pos = min(1.0, max(0.0, self._pos(self.zoom) + moved))
                self.zoom = self.ZOOM_MAX ** pos
                raise
            except OnvifError as exc:
                log.warning("ipcam zoom failed", extra={"error": str(exc)})
            finally:
                try:
                    await asyncio.to_thread(self.ptz.zoom_stop)
                except OnvifError as exc:
                    log.warning("ipcam zoom stop failed", extra={"error": str(exc)})
