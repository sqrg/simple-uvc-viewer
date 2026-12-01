"""The low-latency video pipeline.

    <device source> ! video/x-raw,format=NV12,... ! queue (1 buffer, leaky) ! glsinkbin(gtk4paintablesink sync=false)

No clock sync, at most one frame queued, old frames dropped. Frames are
uploaded to the GPU (colour conversion happens in a shader) and handed to GTK
as a texture, so they render inside our own window.

While latency is being measured, pad probes note when each frame was received
and dequeued; the window adds when GTK drew it and when it reached the screen.
"""

from __future__ import annotations

import threading
import time
from typing import Callable

from gi.repository import Gst

from .devices import Mode, VideoDevice


class CaptureError(Exception):
    pass


def _make_sink() -> tuple[Gst.Element, Gst.Element, object, bool]:
    """(element to link, the gtk4paintablesink inside it, its paintable, uses GL)"""
    paintable_sink = Gst.ElementFactory.make("gtk4paintablesink", None)
    if paintable_sink is None:
        raise CaptureError(
            "The GStreamer GTK 4 video sink (gtk4paintablesink) is not installed."
        )
    paintable_sink.set_property("sync", False)
    paintable = paintable_sink.get_property("paintable")

    has_gl = (
        paintable.find_property("gl-context") is not None
        and paintable.get_property("gl-context") is not None
    )
    glsinkbin = Gst.ElementFactory.make("glsinkbin", None) if has_gl else None
    if glsinkbin is not None:
        glsinkbin.set_property("sink", paintable_sink)
        return glsinkbin, paintable_sink, paintable, True

    # No GL: convert on the CPU. Works, but costs CPU at high resolutions.
    bin_ = Gst.Bin.new("cpu-sink")
    convert = Gst.ElementFactory.make("videoconvert", None)
    bin_.add(convert)
    bin_.add(paintable_sink)
    convert.link(paintable_sink)
    bin_.add_pad(Gst.GhostPad.new("sink", convert.get_static_pad("sink")))
    return bin_, paintable_sink, paintable, False


class Capture:
    """One run of the pipeline. Also keeps the counters used for stats and stall detection."""

    def __init__(self, device: VideoDevice, mode: Mode, on_error: Callable[[str], None]):
        self._on_error = on_error
        self.mode = mode
        self.frames = 0          # frames handed to GTK
        self.dropped = 0         # frames dropped by the leaky queue (sink too slow)
        self.started_at = time.monotonic()
        self.last_frame_at: float | None = None
        self.pipeline = Gst.Pipeline.new("capture")
        # Latency measurement (off unless asked for): see set_latency_tracking.
        self._probes: list[tuple[Gst.Pad, int]] = []
        self._lock = threading.Lock()
        self._dequeued: dict[int, tuple[int | None, int]] = {}  # pts -> (start, dequeued)
        self._converted: tuple[int | None, int] | None = None   # last frame given to the sink
        self._shown: tuple[int | None, int, int] | None = None  # + when GTK got it

        source = device.create_source()
        if source is None:
            raise CaptureError(f"Could not open {device.name}.")
        capsfilter = Gst.ElementFactory.make("capsfilter", None)
        capsfilter.set_property("caps", Gst.Caps.from_string(mode.caps_string()))
        queue = Gst.ElementFactory.make("queue", None)
        queue.set_property("max-size-buffers", 1)
        queue.set_property("max-size-bytes", 0)
        queue.set_property("max-size-time", 0)
        Gst.util_set_object_arg(queue, "leaky", "downstream")
        # Emitted (from the streaming thread) right before a frame is dropped.
        queue.connect("overrun", self._on_overrun)
        sink, self._paintable_sink, self.paintable, self.uses_gl = _make_sink()
        self._source = source
        self._frame_handler = self.paintable.connect("invalidate-contents", self._on_frame)

        for element in (source, capsfilter, queue, sink):
            self.pipeline.add(element)
        if not (source.link(capsfilter) and capsfilter.link(queue) and queue.link(sink)):
            raise CaptureError("Could not build the video pipeline.")

        self._bus = self.pipeline.get_bus()
        self._bus.add_signal_watch()
        self._bus_handler = self._bus.connect("message", self._on_message)

    def start(self) -> None:
        if self.pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            msg = self._bus.pop_filtered(Gst.MessageType.ERROR)
            detail = msg.parse_error()[0].message if msg else "unknown error"
            self.stop()
            raise CaptureError(f"Could not start capture: {detail}")

    def stop(self) -> None:
        if self.pipeline is None:
            return
        self.set_latency_tracking(False)
        self.pipeline.set_state(Gst.State.NULL)
        self._bus.disconnect(self._bus_handler)
        self._bus.remove_signal_watch()
        self.paintable.disconnect(self._frame_handler)
        self.pipeline = None

    def _on_frame(self, _paintable) -> None:
        # Main thread, once per new frame: keep it trivial.
        self.frames += 1
        self.last_frame_at = time.monotonic()
        if self._probes and (converted := self._converted) is not None:
            self._shown = (*converted, time.monotonic_ns())

    # -------------------------------------------------------- latency ----

    @property
    def latency_tracking(self) -> bool:
        return bool(self._probes)

    def set_latency_tracking(self, enabled: bool) -> None:
        """Timestamp frames as they leave the device and reach the sink (two pad probes)."""
        if enabled == bool(self._probes):
            return
        if not enabled:
            for pad, probe_id in self._probes:
                pad.remove_probe(probe_id)
            self._probes = []
            with self._lock:
                self._dequeued.clear()
            self._converted = self._shown = None
            return
        src_pad = self._source.get_static_pad("src")
        sink_pad = self._paintable_sink.get_static_pad("sink")
        if src_pad is None or sink_pad is None:
            return
        self._probes = [
            (src_pad, src_pad.add_probe(Gst.PadProbeType.BUFFER, self._on_dequeued)),
            (sink_pad, sink_pad.add_probe(Gst.PadProbeType.BUFFER, self._on_converted)),
        ]

    def take_shown_frame(self) -> tuple[int | None, int, int] | None:
        """(start, dequeued, handed to GTK) of the newest frame GTK got since the last call."""
        shown, self._shown = self._shown, None
        return shown

    def _on_dequeued(self, _pad, info: Gst.PadProbeInfo) -> Gst.PadProbeReturn:
        # Source streaming thread. v4l2src turns the driver's timestamp (when
        # the host started receiving the frame) into a PTS on the pipeline's
        # monotonic clock, so PTS + base time recovers it.
        now = time.monotonic_ns()
        pts = info.get_buffer().pts
        start = None
        if pts != Gst.CLOCK_TIME_NONE:
            start = pts + self._source.get_base_time()
            if not 0 <= now - start < 1_000_000_000:
                start = None
        with self._lock:
            self._dequeued[pts] = (start, now)
            if len(self._dequeued) > 16:
                del self._dequeued[next(iter(self._dequeued))]
        return Gst.PadProbeReturn.OK

    def _on_converted(self, _pad, info: Gst.PadProbeInfo) -> Gst.PadProbeReturn:
        # Sink streaming thread: the frame is on the GPU and about to go to GTK.
        with self._lock:
            times = self._dequeued.pop(info.get_buffer().pts, None)
        if times is not None:
            self._converted = times
        return Gst.PadProbeReturn.OK

    def _on_overrun(self, _queue) -> None:
        self.dropped += 1

    def _on_message(self, _bus, message: Gst.Message) -> None:
        if message.type == Gst.MessageType.ERROR:
            err, _debug = message.parse_error()
            self._on_error(err.message)
        elif message.type == Gst.MessageType.EOS:
            self._on_error("The video stream ended.")
