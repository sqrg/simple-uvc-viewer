"""The low-latency video pipeline.

    <device source> ! video/x-raw,format=NV12,... ! queue (1 buffer, leaky) ! glsinkbin(gtk4paintablesink sync=false)

No clock sync, at most one frame queued, old frames dropped. Frames are
uploaded to the GPU (colour conversion happens in a shader) and handed to GTK
as a texture, so they render inside our own window.
"""

from __future__ import annotations

import time
from typing import Callable

from gi.repository import Gst

from .devices import Mode, VideoDevice


class CaptureError(Exception):
    pass


def _make_sink() -> tuple[Gst.Element, object, bool]:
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
        return glsinkbin, paintable, True

    # No GL: convert on the CPU. Works, but costs CPU at high resolutions.
    bin_ = Gst.Bin.new("cpu-sink")
    convert = Gst.ElementFactory.make("videoconvert", None)
    bin_.add(convert)
    bin_.add(paintable_sink)
    convert.link(paintable_sink)
    bin_.add_pad(Gst.GhostPad.new("sink", convert.get_static_pad("sink")))
    return bin_, paintable, False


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
        sink, self.paintable, self.uses_gl = _make_sink()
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
        self.pipeline.set_state(Gst.State.NULL)
        self._bus.disconnect(self._bus_handler)
        self._bus.remove_signal_watch()
        self.paintable.disconnect(self._frame_handler)
        self.pipeline = None

    def _on_frame(self, _paintable) -> None:
        # Main thread, once per new frame: keep it trivial.
        self.frames += 1
        self.last_frame_at = time.monotonic()

    def _on_overrun(self, _queue) -> None:
        self.dropped += 1

    def _on_message(self, _bus, message: Gst.Message) -> None:
        if message.type == Gst.MessageType.ERROR:
            err, _debug = message.parse_error()
            self._on_error(err.message)
        elif message.type == Gst.MessageType.EOS:
            self._on_error("The video stream ended.")
