"""The video widget (fit / pixel-perfect / stretch) and screenshots."""

from __future__ import annotations

import datetime
import os
import threading
from typing import Callable

from gi.repository import Gdk, GLib, Graphene, Gsk, Gtk

from . import scaling


class VideoFrame(Gtk.Widget):
    """Places the video according to the scaling mode.

    Only does work when the window is resized or the mode changes; frames are
    drawn by GTK exactly as before.
    """

    __gtype_name__ = "SimpleUvcViewerVideoFrame"

    def __init__(self) -> None:
        super().__init__(hexpand=True, vexpand=True)
        self.picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN)
        self._offload = Gtk.GraphicsOffload(child=self.picture)
        self._offload.set_black_background(True)
        self._offload.set_parent(self)
        self.mode = "fit"
        self.video_size: tuple[int, int] | None = None
        self._sharp: bool | None = None

    def do_dispose(self) -> None:
        if self._offload is not None:
            self._offload.unparent()
            self._offload = None
        Gtk.Widget.do_dispose(self)

    def set_video(self, paintable: Gdk.Paintable | None, size: tuple[int, int] | None) -> None:
        self.picture.set_paintable(paintable)
        self.video_size = size
        self._sharp = None  # new paintable: filter not applied yet
        self.queue_allocate()

    def set_mode(self, mode: str) -> None:
        self.mode = mode
        self.picture.set_content_fit(
            Gtk.ContentFit.FILL if mode == "stretch" else Gtk.ContentFit.CONTAIN)
        self.queue_allocate()

    def current_layout(self, width: int | None = None, height: int | None = None) -> scaling.Layout:
        w, h = self.video_size or (0, 0)
        return scaling.layout(self.mode,
                              self.get_width() if width is None else width,
                              self.get_height() if height is None else height,
                              w, h, self._device_scale())

    def describe(self) -> str:
        return scaling.describe(self.mode, self.current_layout())

    def _device_scale(self) -> float:
        native = self.get_native()
        surface = native.get_surface() if native is not None else None
        return surface.get_scale() if surface is not None else float(self.get_scale_factor())

    def do_measure(self, orientation: Gtk.Orientation, for_size: int):
        _minimum, natural, _mb, _nb = self._offload.measure(orientation, for_size)
        return 0, natural, -1, -1

    def do_size_allocate(self, width: int, height: int, _baseline: int) -> None:
        result = self.current_layout(width, height)
        transform = Gsk.Transform.new().translate(Graphene.Point().init(result.x, result.y))
        self._offload.allocate(result.width, result.height, -1, transform)
        self._set_sharp(result.sharp)

    def _set_sharp(self, sharp: bool) -> None:
        if sharp == self._sharp:
            return
        self._sharp = sharp
        paintable = self.picture.get_paintable()
        # gtk4paintablesink's paintable can pick the texture filter itself.
        if paintable is not None and paintable.find_property("use-scaling-filter") is not None:
            paintable.set_property("scaling-filter", Gsk.ScalingFilter.NEAREST)
            paintable.set_property("use-scaling-filter", sharp)


# -------------------------------------------------------------- screenshots --

class ScreenshotError(Exception):
    pass


def screenshot_dir() -> str:
    pictures = (GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_PICTURES)
                or os.path.join(GLib.get_home_dir(), "Pictures"))
    return os.path.join(pictures, "Screenshots")


def _new_path(directory: str) -> str:
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H-%M-%S")
    path = os.path.join(directory, f"Simple UVC Viewer {stamp}.png")
    n = 2
    while os.path.exists(path):
        path = os.path.join(directory, f"Simple UVC Viewer {stamp} ({n}).png")
        n += 1
    return path


def save_screenshot(native: Gtk.Native, paintable: Gdk.Paintable, size: tuple[int, int],
                    on_done: Callable[[str | None, str | None], None]) -> None:
    """Save the current frame as a PNG at the video's own resolution.

    The frame is rendered and read back on the GPU here (a few ms); PNG
    encoding happens on a thread so the video keeps playing. ``on_done(path,
    error)`` is called on the main thread.
    """
    width, height = size
    snapshot = Gtk.Snapshot()
    paintable.snapshot(snapshot, width, height)
    node = snapshot.to_node()
    if node is None:
        raise ScreenshotError("There's no picture to save yet.")
    texture = native.get_renderer().render_texture(node, Graphene.Rect().init(0, 0, width, height))
    downloader = Gdk.TextureDownloader.new(texture)
    downloader.set_format(Gdk.MemoryFormat.R8G8B8)
    data, stride = downloader.download_bytes()
    frame = Gdk.MemoryTexture.new(width, height, Gdk.MemoryFormat.R8G8B8, data, stride)
    directory = screenshot_dir()

    def work() -> None:
        path, error = None, None
        try:
            os.makedirs(directory, exist_ok=True)
            path = _new_path(directory)
            if not frame.save_to_png(path):
                path, error = None, f"Couldn't write to {directory}"
        except OSError as e:
            path, error = None, e.strerror or str(e)
        GLib.idle_add(lambda: on_done(path, error) and False)

    threading.Thread(target=work, name="screenshot").start()
