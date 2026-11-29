"""Screen recorder: Mutter ScreenCast D-Bus (no dialog) -> PipeWire -> GStreamer -> splitmuxsink.

Needs the system PyGObject (`gi`), so the hub venv is created with --system-site-packages (see
README.md). Import this module only where screen recording is used; nothing else needs `gi`.

Threads: one GLib main loop thread dispatches D-Bus signals and the pipeline bus. The async
methods run the blocking setup in a worker thread and hop part callbacks back onto the caller's
asyncio loop.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import threading
import time
from collections.abc import Callable

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gio, GLib, Gst  # noqa: E402

from spielberg.core.ports import ScreenPart, ScreenRecorderError  # noqa: E402

from .parts import CONTAINER_EXT, PartBook, location_pattern, part_filename  # noqa: E402

log = logging.getLogger(__name__)

MUTTER = "org.gnome.Mutter.ScreenCast"
MUTTER_PATH = "/org/gnome/Mutter/ScreenCast"
CURSOR_EMBEDDED = 1

_glib_lock = threading.Lock()
_glib_thread: threading.Thread | None = None


def _ensure_glib_loop() -> None:
    """Run the default GLib main context in a daemon thread (once per process)."""
    global _glib_thread
    with _glib_lock:
        if _glib_thread and _glib_thread.is_alive():
            return
        Gst.init(None)
        loop = GLib.MainLoop()
        _glib_thread = threading.Thread(target=loop.run, name="glib-main", daemon=True)
        _glib_thread.start()


class MutterScreenCast:
    """One Mutter ScreenCast session recording a monitor. Blocking calls; GLib loop must run."""

    def __init__(self) -> None:
        self._bus: Gio.DBusConnection | None = None
        self._session: str | None = None
        self._subs: list[int] = []
        self.closed = threading.Event()

    def _call(self, path: str, iface: str, method: str, args: GLib.Variant | None, reply: str | None):
        assert self._bus is not None
        try:
            return self._bus.call_sync(
                MUTTER, path, iface, method, args,
                GLib.VariantType(reply) if reply else None, Gio.DBusCallFlags.NONE, 5000, None,
            )
        except GLib.Error as e:
            raise ScreenRecorderError(f"Mutter ScreenCast {method} failed: {e.message}") from e

    def start(self, connector: str = "", timeout_s: float = 5.0) -> int:
        """CreateSession -> RecordMonitor(connector, "" = primary) -> Start; returns the PipeWire node."""
        try:
            self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error as e:
            raise ScreenRecorderError(f"no session D-Bus: {e.message}") from e
        self._session = self._call(MUTTER_PATH, MUTTER, "CreateSession", GLib.Variant("(a{sv})", ({},)), "(o)").unpack()[0]
        stream = self._call(
            self._session, f"{MUTTER}.Session", "RecordMonitor",
            GLib.Variant("(sa{sv})", (connector, {"cursor-mode": GLib.Variant("u", CURSOR_EMBEDDED)})), "(o)",
        ).unpack()[0]
        node: list[int] = []
        got = threading.Event()

        def on_added(_conn, _sender, _path, _iface, _signal, params):
            node.append(params.unpack()[0])
            got.set()

        def on_closed(*_args):
            log.warning("screen: Mutter closed the screen-cast session")
            self.closed.set()

        self._subs.append(self._bus.signal_subscribe(
            None, f"{MUTTER}.Stream", "PipeWireStreamAdded", stream, None, Gio.DBusSignalFlags.NONE, on_added))
        self._subs.append(self._bus.signal_subscribe(
            None, f"{MUTTER}.Session", "Closed", self._session, None, Gio.DBusSignalFlags.NONE, on_closed))
        self._call(self._session, f"{MUTTER}.Session", "Start", None, None)
        if not got.wait(timeout_s):
            self.stop()
            raise ScreenRecorderError("Mutter never announced the PipeWire stream (PipeWireStreamAdded)")
        return node[0]

    def stop(self) -> None:
        if self._bus:  # unsubscribe first: our own Stop must not log "Mutter closed the session"
            for sub in self._subs:
                self._bus.signal_unsubscribe(sub)
        self._subs.clear()
        if self._bus and self._session and not self.closed.is_set():
            try:
                self._call(self._session, f"{MUTTER}.Session", "Stop", None, None)
            except ScreenRecorderError as e:
                log.warning("screen: %s", e)
        self._session = None


def build_pipeline_description(node_id: int, codec: str, container: str, audio: bool, fps: int, keyframe_s: float,
                               bitrate_kbps: int = 12000) -> str:
    enc, parse = ("vah265enc", "h265parse") if codec == "h265" else ("vah264enc", "h264parse")
    # keepalive-time resends the last frame on a static screen (PipeWire only sends damage), and
    # videorate then emits a constant fps; do-timestamp stamps buffers with the pipeline clock.
    video = (
        f"pipewiresrc path={node_id} do-timestamp=true keepalive-time={max(1, 1000 // fps)} "
        f"! queue max-size-buffers=8 leaky=downstream "
        f"! videorate ! video/x-raw,framerate={fps}/1 "
        f"! vapostproc ! video/x-raw(memory:VAMemory),format=NV12 "
        f"! {enc} key-int-max={int(fps * keyframe_s)} rate-control=vbr bitrate={int(bitrate_kbps)} ! {parse} ! queue ! mux.video"
    )
    if not audio:
        return video + " splitmuxsink name=mux"
    aenc = "avenc_aac" if container == "mp4" else "opusenc"
    # pulsesrc must not provide the clock: the pipeline stays on CLOCK_MONOTONIC.
    audio_branch = (
        " pulsesrc provide-clock=false do-timestamp=true "
        "! audio/x-raw,rate=48000,channels=2 ! queue "
        f"! audioconvert ! audioresample ! {aenc} ! queue ! mux.audio_%u"
    )
    return video + " splitmuxsink name=mux" + audio_branch


class GstScreenRecorder:
    """Implements core.ports.ScreenRecorder (one recording at a time)."""

    def __init__(self, codec: str = "h264", container: str = "mp4", audio: bool = True, fps: int = 25,
                 bitrate_kbps: int = 12000) -> None:
        if codec not in ("h264", "h265") or container not in CONTAINER_EXT:
            raise ValueError(f"unsupported codec/container {codec}/{container}")
        self.codec, self.container, self.audio, self.fps = codec, container, audio, fps
        self.bitrate_kbps = int(bitrate_kbps)
        self._cast: MutterScreenCast | None = None
        self._pipeline: Gst.Pipeline | None = None
        self._book: PartBook | None = None
        self._eos = threading.Event()
        self._error: str | None = None
        self._dir = ""
        self._lock = threading.Lock()

    @property
    def error(self) -> str | None:
        """The pipeline's error message, if it failed while recording."""
        return self._error

    async def start(
        self,
        output_dir: str,
        basename: str,
        part_max_s: float,
        on_part: Callable[[ScreenPart], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> ScreenPart:
        loop = asyncio.get_running_loop()

        def deliver(part: ScreenPart) -> None:
            if on_part:
                loop.call_soon_threadsafe(on_part, part)

        def failed(message: str) -> None:
            if on_error:
                loop.call_soon_threadsafe(on_error, message)

        return await asyncio.to_thread(self._start_sync, output_dir, basename, part_max_s, deliver, failed)

    async def stop(self) -> list[ScreenPart]:
        return await asyncio.to_thread(self._stop_sync)

    # -- blocking implementation -------------------------------------------------------------------

    def _sized(self, part: ScreenPart) -> ScreenPart:
        """The closed part with its file size (None if the file can't be read)."""
        try:
            size = os.path.getsize(os.path.join(self._dir, part.filename))
        except OSError:
            size = None
        return dataclasses.replace(part, bytes=size)

    def _start_sync(self, output_dir: str, basename: str, part_max_s: float, deliver: Callable[[ScreenPart], None],
                    failed: Callable[[str], None]) -> ScreenPart:
        if self._pipeline is not None:
            raise ScreenRecorderError("already recording")
        ext = CONTAINER_EXT[self.container]
        location = location_pattern(output_dir, basename, ext)
        os.makedirs(output_dir, exist_ok=True)
        self._dir = output_dir
        _ensure_glib_loop()
        self._cast = MutterScreenCast()
        node = self._cast.start()
        desc = build_pipeline_description(node, self.codec, self.container, self.audio, self.fps, keyframe_s=2.0,
                                          bitrate_kbps=self.bitrate_kbps)
        try:
            pipeline = Gst.parse_launch(desc)
        except GLib.Error as e:
            self._cast.stop()
            raise ScreenRecorderError(f"bad pipeline: {e.message}") from e
        mux = pipeline.get_by_name("mux")
        mux.set_property("location", location)
        mux.set_property("start-index", 1)
        # Name every fragment ourselves: <basename>.<ext>, then <basename>_p2.<ext>, ... (AD-8-like).
        mux.connect("format-location",
                    lambda _mux, fragment_id: os.path.join(output_dir, part_filename(basename, fragment_id, ext)))
        mux.set_property("max-size-time", int(part_max_s * 1e9))
        if self.container == "mkv":
            mux.set_property("muxer", Gst.ElementFactory.make("matroskamux", None))
        # Pin the pipeline to the system monotonic clock so running time + base time = hub_ns.
        clock = Gst.SystemClock.obtain()
        clock.set_property("clock-type", Gst.ClockType.MONOTONIC)
        pipeline.use_clock(clock)
        # Fix the base time ourselves (start-time NONE stops the pipeline from choosing one), so
        # the part book knows it before the first fragment message arrives.
        base_time = clock.get_time()
        pipeline.set_start_time(Gst.CLOCK_TIME_NONE)
        pipeline.set_base_time(base_time)
        self._book = PartBook(basename, ext, base_time)

        self._eos.clear()
        self._error = None
        opened = threading.Event()
        first: list[ScreenPart] = []

        def on_message(_bus, msg: Gst.Message) -> None:
            if msg.type == Gst.MessageType.ELEMENT and msg.src == mux:
                s = msg.get_structure()
                name = s.get_name()
                if name in ("splitmuxsink-fragment-opened", "splitmuxsink-fragment-closed") and self._book:
                    loc = s.get_string("location")
                    ok, rt = s.get_uint64("running-time")
                    with self._lock:
                        if name.endswith("opened"):
                            part = self._book.opened(loc, rt)
                            log.info("screen: part opened %s", part.filename)
                            if not first:
                                first.append(part)
                                opened.set()
                            else:
                                deliver(part)  # a split: the next part of the same clip
                        else:
                            part = self._sized(self._book.closed(loc, rt))
                            log.info("screen: part closed %s", part.filename)
                            deliver(part)
            elif msg.type == Gst.MessageType.EOS:
                self._eos.set()
            elif msg.type == Gst.MessageType.ERROR:
                err, debug = msg.parse_error()
                self._error = f"{msg.src.get_name()}: {err.message}"
                log.error("screen: pipeline error %s (%s)", self._error, debug)
                self._eos.set()
                if first:  # failed while recording (a start failure raises from start instead)
                    failed(self._error)
                opened.set()

        bus = pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", on_message)
        self._pipeline = pipeline
        if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            self._teardown()
            raise ScreenRecorderError("pipeline refused to start (PLAYING failed)")
        if not opened.wait(10) or self._error or not first:
            err = self._error or "no part file opened within 10 s"
            self._teardown()
            raise ScreenRecorderError(err)
        return first[0]

    def _stop_sync(self) -> list[ScreenPart]:
        pipeline = self._pipeline
        if pipeline is None:
            return []
        pipeline.send_event(Gst.Event.new_eos())
        if not self._eos.wait(15):
            log.warning("screen: no EOS within 15 s; the last part may be truncated")
        return self._teardown()

    def _teardown(self) -> list[ScreenPart]:
        if self._pipeline is not None:
            self._pipeline.set_state(Gst.State.NULL)
            self._pipeline.get_bus().remove_signal_watch()
            self._pipeline = None
        if self._cast:
            self._cast.stop()
            self._cast = None
        with self._lock:
            book, self._book = self._book, None
        if book is None:
            return []
        book.close_open_parts(time.clock_gettime_ns(time.CLOCK_MONOTONIC))
        return [self._sized(p) for p in book.parts]
