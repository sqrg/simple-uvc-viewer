from __future__ import annotations

from gi.repository import Gdk, GLib, Gtk

from . import audio
from .devices import Mode, VideoDevice, list_devices, resolution_label
from .settings import Settings
from .video import Capture, CaptureError

VOLUME_STEP = 5
CURSOR_HIDE_MS = 2000
OSD_MS = 1500

SHORTCUTS_HINT = (
    "F11 / F / double-click: fullscreen  ·  ↑ ↓ / scroll: volume  ·  "
    "M: mute  ·  Backspace: settings"
)


class MainWindow(Gtk.ApplicationWindow):
    def __init__(self, app: Gtk.Application, settings: Settings) -> None:
        super().__init__(application=app, title="Simple UVC Viewer")
        self.set_default_size(1280, 760)
        self.settings = settings
        self.volume: int = int(settings["volume"])
        self.muted: bool = bool(settings["muted"])

        self.devices: list[VideoDevice] = []
        self.resolutions: list[tuple[int, int]] = []
        self.modes: list[Mode] = []
        self.audio_sources: list[audio.AudioSource | None] = []

        self.capture: Capture | None = None
        self.loopback: audio.Loopback | None = None

        self._updating_volume_widgets = False
        self._osd_timer = 0
        self._cursor_timer = 0
        self._last_pointer: tuple[float, float] | None = None

        self._build_header()
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE,
                               transition_duration=150)
        self.stack.add_named(self._build_setup_page(), "setup")
        self.stack.add_named(self._build_video_page(), "video")
        self.set_child(self.stack)

        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)
        self.connect("close-request", self._on_close)
        self.connect("notify::fullscreened", self._on_fullscreen_changed)

        self._show_setup()
        self.refresh_devices()

    # ------------------------------------------------------------------ UI --

    def _build_header(self) -> None:
        header = Gtk.HeaderBar()
        self.back_button = Gtk.Button(icon_name="go-previous-symbolic",
                                      tooltip_text="Back to settings (Backspace)")
        self.back_button.connect("clicked", lambda *_: self.stop_capture())
        header.pack_start(self.back_button)

        self.fullscreen_button = Gtk.Button(icon_name="view-fullscreen-symbolic",
                                            tooltip_text="Fullscreen (F11)")
        self.fullscreen_button.connect("clicked", lambda *_: self.toggle_fullscreen())
        header.pack_end(self.fullscreen_button)

        self.volume_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        self.volume_scale.set_draw_value(False)
        self.volume_scale.set_size_request(140, -1)
        self.volume_scale.set_focusable(False)
        self.volume_scale.connect("value-changed", self._on_scale_changed)
        self.mute_button = Gtk.Button(tooltip_text="Mute (M)", focusable=False)
        self.mute_button.connect("clicked", lambda *_: self.toggle_mute())
        self.volume_box = Gtk.Box(spacing=2)
        self.volume_box.append(self.mute_button)
        self.volume_box.append(self.volume_scale)
        header.pack_end(self.volume_box)

        self.set_titlebar(header)
        self._sync_volume_widgets()

    def _build_setup_page(self) -> Gtk.Widget:
        grid = Gtk.Grid(row_spacing=12, column_spacing=12)

        def row(index: int, label: str, widget: Gtk.Widget) -> None:
            grid.attach(Gtk.Label(label=label, xalign=1, css_classes=["dim-label"]), 0, index, 1, 1)
            widget.set_hexpand(True)
            grid.attach(widget, 1, index, 1, 1)

        self.device_dropdown = Gtk.DropDown()
        self.device_dropdown.connect("notify::selected", lambda *_: self._on_device_changed())
        refresh = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Rescan devices")
        refresh.connect("clicked", lambda *_: self.refresh_devices())
        device_box = Gtk.Box(spacing=6)
        self.device_dropdown.set_hexpand(True)
        device_box.append(self.device_dropdown)
        device_box.append(refresh)
        row(0, "Device", device_box)

        self.resolution_dropdown = Gtk.DropDown()
        self.resolution_dropdown.connect("notify::selected", lambda *_: self._on_resolution_changed())
        row(1, "Resolution", self.resolution_dropdown)

        self.fps_dropdown = Gtk.DropDown()
        row(2, "Frame rate", self.fps_dropdown)

        self.audio_dropdown = Gtk.DropDown()
        row(3, "Audio", self.audio_dropdown)

        self.start_button = Gtk.Button(label="Start", css_classes=["suggested-action"])
        self.start_button.set_size_request(-1, 40)
        self.start_button.connect("clicked", lambda *_: self.start_capture())

        self.error_label = Gtk.Label(wrap=True, css_classes=["error"], visible=False,
                                     justify=Gtk.Justification.CENTER)
        hint = Gtk.Label(label=SHORTCUTS_HINT, wrap=True, css_classes=["dim-label", "caption"],
                         justify=Gtk.Justification.CENTER)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                      halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER,
                      margin_top=24, margin_bottom=24, margin_start=24, margin_end=24)
        box.set_size_request(440, -1)
        box.append(Gtk.Label(label="Simple UVC Viewer", css_classes=["title-1"]))
        box.append(grid)
        box.append(self.error_label)
        box.append(self.start_button)
        box.append(hint)
        return box

    def _build_video_page(self) -> Gtk.Widget:
        self.picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN,
                                   hexpand=True, vexpand=True)
        offload = Gtk.GraphicsOffload(child=self.picture)
        offload.set_black_background(True)

        self.osd_label = Gtk.Label(css_classes=["osd-label"])
        self.osd = Gtk.Revealer(child=self.osd_label, can_target=False,
                                transition_type=Gtk.RevealerTransitionType.CROSSFADE,
                                halign=Gtk.Align.CENTER, valign=Gtk.Align.START,
                                margin_top=24)

        self.video_area = Gtk.Overlay(child=offload, css_classes=["video-area"])
        self.video_area.add_overlay(self.osd)

        click = Gtk.GestureClick()
        click.connect("pressed", self._on_video_click)
        self.video_area.add_controller(click)

        scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL
                                           | Gtk.EventControllerScrollFlags.DISCRETE)
        scroll.connect("scroll", self._on_scroll)
        self.video_area.add_controller(scroll)

        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        self.video_area.add_controller(motion)
        return self.video_area

    # ------------------------------------------------------ device choices --

    @staticmethod
    def _set_strings(dropdown: Gtk.DropDown, strings: list[str], selected: int) -> None:
        dropdown.set_model(Gtk.StringList.new(strings))
        if strings:
            dropdown.set_selected(max(0, selected))
        dropdown.set_sensitive(bool(strings))

    def refresh_devices(self) -> None:
        self.devices = list_devices()
        names = [d.name for d in self.devices]
        selected = names.index(self.settings["device"]) if self.settings["device"] in names else 0
        if not names:
            names_shown = ["No capture device found"]
            self._set_strings(self.device_dropdown, names_shown, 0)
            self.device_dropdown.set_sensitive(False)
        else:
            self._set_strings(self.device_dropdown, names, selected)
        self._refresh_audio_sources()
        self._on_device_changed()

    def _refresh_audio_sources(self) -> None:
        sources: list[audio.AudioSource | None] = [None]
        sources += audio.list_sources()
        self.audio_sources = sources
        labels = ["No audio"] + [s.description for s in sources[1:]]

        wanted = self.settings["audio_source"]
        names = [s.name if s else None for s in sources]
        if not self.settings["audio_enabled"]:
            selected = 0
        elif wanted is not None and wanted in names:
            selected = names.index(wanted)
        else:
            selected = self._guess_audio_index()
        self._set_strings(self.audio_dropdown, labels, selected)
        if not audio.available():
            self.audio_dropdown.set_sensitive(False)

    def _guess_audio_index(self) -> int:
        """Pick the audio source that belongs to the capture device."""
        device = self._selected_device()
        if device is None:
            return 0
        word = device.name.split()[0].lower()
        for i, s in enumerate(self.audio_sources):
            if s and (word in s.name.lower() or word in s.description.lower()):
                return i
        return 0

    def _selected_device(self) -> VideoDevice | None:
        i = self.device_dropdown.get_selected()
        return self.devices[i] if 0 <= i < len(self.devices) else None

    def _selected_mode(self) -> Mode | None:
        i = self.fps_dropdown.get_selected()
        return self.modes[i] if 0 <= i < len(self.modes) else None

    def _on_device_changed(self) -> None:
        device = self._selected_device()
        self.resolutions = device.resolutions() if device else []
        wanted = (self.settings["width"], self.settings["height"])
        if wanted in self.resolutions:
            selected = self.resolutions.index(wanted)
        elif (1920, 1080) in self.resolutions:
            selected = self.resolutions.index((1920, 1080))
        else:
            selected = 0
        self._set_strings(self.resolution_dropdown,
                          [resolution_label(w, h) for w, h in self.resolutions], selected)
        self._on_resolution_changed()

    def _on_resolution_changed(self) -> None:
        device = self._selected_device()
        i = self.resolution_dropdown.get_selected()
        previous = self._selected_mode()
        if device and 0 <= i < len(self.resolutions):
            self.modes = device.modes_for(*self.resolutions[i])
        else:
            self.modes = []
        keys = [m.fps_key for m in self.modes]
        selected = 0
        for wanted in (previous.fps_key if previous else None, self.settings["fps"], "60/1"):
            if wanted in keys:
                selected = keys.index(wanted)
                break
        self._set_strings(self.fps_dropdown, [m.fps_label for m in self.modes], selected)
        self.start_button.set_sensitive(bool(self.modes))

    # ---------------------------------------------------------- capture ----

    def start_capture(self) -> None:
        device, mode = self._selected_device(), self._selected_mode()
        if device is None or mode is None:
            return
        source = self.audio_sources[self.audio_dropdown.get_selected()] if self.audio_sources else None
        self.settings.update(device=device.name, width=mode.width, height=mode.height,
                             fps=mode.fps_key, audio_enabled=source is not None,
                             audio_source=source.name if source else self.settings["audio_source"])
        self.settings.save()
        self.error_label.set_visible(False)

        try:
            capture = Capture(device, mode, self._on_capture_error)
            self.picture.set_paintable(capture.paintable)
            capture.start()
        except CaptureError as e:
            self.picture.set_paintable(None)
            self._show_error(str(e))
            return
        self.capture = capture

        message = f"{mode.resolution_label} · {mode.fps_label}"
        if source is not None:
            self.loopback = audio.Loopback()
            try:
                self.loopback.start(source.name, self.volume, self.muted)
            except audio.AudioError as e:
                self.loopback = None
                message += f" · audio failed: {e}"

        self.stack.set_visible_child_name("video")
        self.back_button.set_visible(True)
        self.volume_box.set_visible(self.loopback is not None)
        self.fullscreen_button.set_visible(True)
        self._show_osd(message)
        self._schedule_cursor_hide()

    def stop_capture(self) -> None:
        if self.capture is not None:
            self.capture.stop()
            self.capture = None
        self.picture.set_paintable(None)
        if self.loopback is not None:
            self.loopback.stop()
            self.loopback = None
        self.settings.update(volume=self.volume, muted=self.muted)
        self.settings.save()
        if self.is_fullscreen():
            self.unfullscreen()
        self._show_setup()

    def _show_setup(self) -> None:
        self._cancel_cursor_hide()
        self.video_area.set_cursor(None)
        self.stack.set_visible_child_name("setup")
        self.back_button.set_visible(False)
        self.volume_box.set_visible(False)
        self.fullscreen_button.set_visible(False)

    def _on_capture_error(self, message: str) -> None:
        # Called from the bus watch (main thread). Defer so we don't tear the
        # pipeline down from inside its own message handler.
        def handle() -> bool:
            if self.capture is not None:
                self.stop_capture()
                self._show_error(message)
            return GLib.SOURCE_REMOVE
        GLib.idle_add(handle)

    def _show_error(self, message: str) -> None:
        self.error_label.set_label(message)
        self.error_label.set_visible(True)

    def _on_close(self, *_args) -> bool:
        self.stop_capture()
        return False

    # ----------------------------------------------------------- volume ----

    def set_volume(self, value: int) -> None:
        self.volume = max(0, min(100, int(value)))
        self.muted = False
        self._apply_volume()

    def toggle_mute(self) -> None:
        self.muted = not self.muted
        self._apply_volume()

    def _apply_volume(self) -> None:
        if self.loopback is not None:
            self.loopback.set_volume(self.volume, self.muted)
        self._sync_volume_widgets()
        self._show_osd("Muted" if self.muted else f"Volume {self.volume}%")

    def _sync_volume_widgets(self) -> None:
        self._updating_volume_widgets = True
        self.volume_scale.set_value(self.volume)
        self._updating_volume_widgets = False
        if self.muted or self.volume == 0:
            icon = "audio-volume-muted-symbolic"
        elif self.volume < 34:
            icon = "audio-volume-low-symbolic"
        elif self.volume < 67:
            icon = "audio-volume-medium-symbolic"
        else:
            icon = "audio-volume-high-symbolic"
        self.mute_button.set_icon_name(icon)
        self.volume_scale.set_opacity(0.4 if self.muted else 1.0)

    def _on_scale_changed(self, scale: Gtk.Scale) -> None:
        if not self._updating_volume_widgets:
            self.set_volume(round(scale.get_value()))

    # ------------------------------------------------------------ input ----

    def toggle_fullscreen(self) -> None:
        if self.is_fullscreen():
            self.unfullscreen()
        else:
            self.fullscreen()

    def _on_fullscreen_changed(self, *_args) -> None:
        full = self.is_fullscreen()
        self.fullscreen_button.set_icon_name(
            "view-restore-symbolic" if full else "view-fullscreen-symbolic")

    def _on_key(self, _ctrl, keyval: int, _keycode: int, state: Gdk.ModifierType) -> bool:
        if self.stack.get_visible_child_name() != "video":
            return False
        if state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK
                    | Gdk.ModifierType.SUPER_MASK):
            return False
        if keyval in (Gdk.KEY_F11, Gdk.KEY_f, Gdk.KEY_F):
            self.toggle_fullscreen()
        elif keyval == Gdk.KEY_Escape:
            if not self.is_fullscreen():
                return False
            self.unfullscreen()
        elif keyval in (Gdk.KEY_Up, Gdk.KEY_plus, Gdk.KEY_equal, Gdk.KEY_KP_Add):
            self.set_volume(self.volume + VOLUME_STEP)
        elif keyval in (Gdk.KEY_Down, Gdk.KEY_minus, Gdk.KEY_KP_Subtract):
            self.set_volume(self.volume - VOLUME_STEP)
        elif keyval in (Gdk.KEY_m, Gdk.KEY_M):
            self.toggle_mute()
        elif keyval == Gdk.KEY_BackSpace:
            self.stop_capture()
        else:
            return False
        return True

    def _on_video_click(self, _gesture, n_press: int, _x: float, _y: float) -> None:
        if n_press == 2:
            self.toggle_fullscreen()

    def _on_scroll(self, _ctrl, _dx: float, dy: float) -> bool:
        if self.loopback is None:
            return False
        self.set_volume(self.volume - VOLUME_STEP * round(dy))
        return True

    # ------------------------------------------------------- OSD & cursor --

    def _show_osd(self, text: str) -> None:
        self.osd_label.set_label(text)
        self.osd.set_reveal_child(True)
        if self._osd_timer:
            GLib.source_remove(self._osd_timer)
        self._osd_timer = GLib.timeout_add(OSD_MS, self._hide_osd)

    def _hide_osd(self) -> bool:
        self.osd.set_reveal_child(False)
        self._osd_timer = 0
        return GLib.SOURCE_REMOVE

    def _on_motion(self, _ctrl, x: float, y: float) -> None:
        # Compositors may send synthetic motion events when the cursor changes;
        # only real movement should bring the cursor back.
        if self._last_pointer is not None and abs(x - self._last_pointer[0]) < 1 \
                and abs(y - self._last_pointer[1]) < 1:
            return
        self._last_pointer = (x, y)
        self.video_area.set_cursor(None)
        self._schedule_cursor_hide()

    def _schedule_cursor_hide(self) -> None:
        self._cancel_cursor_hide()
        self._cursor_timer = GLib.timeout_add(CURSOR_HIDE_MS, self._hide_cursor)

    def _cancel_cursor_hide(self) -> None:
        if self._cursor_timer:
            GLib.source_remove(self._cursor_timer)
            self._cursor_timer = 0

    def _hide_cursor(self) -> bool:
        self.video_area.set_cursor_from_name("none")
        self._cursor_timer = 0
        return GLib.SOURCE_REMOVE
