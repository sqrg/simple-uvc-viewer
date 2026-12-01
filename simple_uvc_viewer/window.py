from __future__ import annotations

import time
from dataclasses import dataclass

from gi.repository import Gdk, Gio, GLib, Graphene, Gtk, Pango

from . import audio, latency, scaling
from .app import active_experiments
from .devices import Mode, VideoDevice, list_devices, resolution_label
from .settings import Settings
from .tearing import TearingControl
from .video import Capture, CaptureError
from .view import ScreenshotError, VideoFrame, save_screenshot

VOLUME_STEP = 5
CURSOR_HIDE_MS = 2000
OSD_MS = 1500
WATCHDOG_MS = 500
RETRY_MS = 1000
FIRST_FRAME_TIMEOUT_S = 3.0
STALL_TIMEOUT_S = 2.0

SHORTCUTS_HINT = (
    "F11 / F / double-click: fullscreen  ·  ↑ ↓ / scroll: volume  ·  M: mute  ·  "
    "S: scaling  ·  T: title bar  ·  V: tearing  ·  F12: screenshot  ·  I: stats  ·  "
    "right-click: menu  ·  Backspace: settings"
)


@dataclass
class Session:
    """What the user asked to stream. Survives pipeline restarts (signal loss, unplug)."""
    device_name: str
    mode: Mode
    audio_source: audio.AudioSource | None


def _fps_label(fps: str) -> str:
    try:
        n, d = (int(x) for x in fps.split("/"))
    except ValueError:
        return fps
    return f"{n}" if d == 1 else f"{n / d:.2f}".rstrip("0").rstrip(".")


def _preset_mode_label(p: dict) -> str:
    return f"{p['width']}×{p['height']} · {_fps_label(p['fps'])} fps"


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

        self.session: Session | None = None
        self.capture: Capture | None = None
        self.loopback: audio.Loopback | None = None

        self._updating_volume_widgets = False
        self._osd_timer = 0
        self._cursor_timer = 0
        self._watchdog_timer = 0
        self._retry_timer = 0
        self._stats_timer = 0
        self._inhibit_cookie = 0
        self._signal_lost = False
        self._last_pointer: tuple[float, float] | None = None
        self._stats_prev: tuple[float, float, int] | None = None
        self._saving_screenshot = False
        self.tearing = TearingControl()
        # Latency measurement (while the stats overlay is shown or --latency-log)
        self._paint_handler: tuple[Gdk.FrameClock, int] | None = None
        self._latency_pending: list = []   # frames drawn, waiting for presentation feedback
        self._latency_frames: list[latency.FrameTimes] = []

        self._build_actions()
        self._build_header()
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE,
                               transition_duration=150)
        self.stack.add_named(self._build_setup_page(), "setup")
        self.stack.add_named(self._build_video_page(), "video")
        self.set_child(self.stack)
        self.video_frame.set_mode(settings["scaling"])

        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)
        self.connect("close-request", self._on_close)
        self.connect("notify::fullscreened", self._on_fullscreen_changed)

        self._show_setup()
        self._rebuild_presets()
        self.refresh_devices()

    # ------------------------------------------------------------------ UI --

    def _build_actions(self) -> None:
        scaling_action = Gio.SimpleAction.new_stateful(
            "scaling", GLib.VariantType.new("s"), GLib.Variant("s", self.settings["scaling"]))
        scaling_action.connect("change-state", lambda _a, v: self.set_scaling(v.get_string()))
        self.add_action(scaling_action)

        titlebar_action = Gio.SimpleAction.new_stateful(
            "hide-titlebar", None, GLib.Variant("b", bool(self.settings["hide_titlebar"])))
        titlebar_action.connect("change-state", lambda _a, v: self.set_titlebar_hidden(v.get_boolean()))
        self.add_action(titlebar_action)

        tearing_action = Gio.SimpleAction.new_stateful(
            "tearing", None, GLib.Variant("b", bool(self.settings["tearing"])))
        tearing_action.connect("change-state", lambda _a, v: self.set_tearing(v.get_boolean()))
        self.add_action(tearing_action)

        no_vsync_action = Gio.SimpleAction.new_stateful(
            "no-vsync", None, GLib.Variant("b", bool(self.settings["no_vsync"])))
        no_vsync_action.connect("change-state", lambda _a, v: self.set_no_vsync(v.get_boolean()))
        self.add_action(no_vsync_action)

        screenshot_action = Gio.SimpleAction.new("screenshot", None)
        screenshot_action.connect("activate", lambda *_: self.take_screenshot())
        self.add_action(screenshot_action)

        # Shortcuts are handled in _on_key (single keys, video page only), so
        # they're shown in the labels rather than as accelerators.
        self.view_menu = Gio.Menu()
        scaling_section = Gio.Menu()
        for mode in scaling.MODES:
            scaling_section.append(scaling.LABELS[mode], f"win.scaling::{mode}")
        self.view_menu.append_section("Scaling (S)", scaling_section)
        other = Gio.Menu()
        other.append("Hide Title Bar (T)", "win.hide-titlebar")
        other.append("Allow Tearing, Lower Latency (V)", "win.tearing")
        other.append("Draw Without Waiting for V-Sync (Restart)", "win.no-vsync")
        other.append("Save Screenshot (F12)", "win.screenshot")
        self.view_menu.append_section(None, other)

    def _build_header(self) -> None:
        header = Gtk.HeaderBar()
        self.header = header
        self.back_button = Gtk.Button(icon_name="go-previous-symbolic",
                                      tooltip_text="Back to settings (Backspace)")
        self.back_button.connect("clicked", lambda *_: self.stop_capture())
        header.pack_start(self.back_button)

        self.view_button = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=self.view_menu,
                                          tooltip_text="View", focusable=False)
        header.pack_end(self.view_button)

        self.fullscreen_button = Gtk.Button(icon_name="view-fullscreen-symbolic",
                                            tooltip_text="Fullscreen (F11)")
        self.fullscreen_button.connect("clicked", lambda *_: self.toggle_fullscreen())
        header.pack_end(self.fullscreen_button)

        self.stats_button = Gtk.ToggleButton(icon_name="utilities-system-monitor-symbolic",
                                             tooltip_text="Stats (I)", focusable=False)
        self.stats_button.connect("toggled", lambda b: self.set_stats_visible(b.get_active()))
        header.pack_end(self.stats_button)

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
        # Presets ("quick start")
        presets_header = Gtk.Box(spacing=6)
        presets_header.append(Gtk.Label(label="Presets", xalign=0, hexpand=True,
                                        css_classes=["heading"]))
        self.presets_menu = Gtk.MenuButton(icon_name="document-edit-symbolic",
                                           tooltip_text="Manage presets",
                                           css_classes=["flat"])
        self.presets_popover = Gtk.Popover()
        self.presets_popover.connect("show", lambda *_: self._rebuild_presets_popover())
        self.presets_menu.set_popover(self.presets_popover)
        presets_header.append(self.presets_menu)

        self.presets_flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE,
                                        homogeneous=True, max_children_per_line=3,
                                        min_children_per_line=1,
                                        column_spacing=8, row_spacing=8)
        self.presets_empty = Gtk.Label(
            label="No presets. Pick a mode below and add one with the edit button.",
            wrap=True, css_classes=["dim-label", "caption"], xalign=0)

        # Manual selection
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
        box.set_size_request(460, -1)
        box.append(Gtk.Label(label="Simple UVC Viewer", css_classes=["title-1"]))
        presets = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        presets.append(presets_header)
        presets.append(self.presets_flow)
        presets.append(self.presets_empty)
        box.append(presets)
        box.append(Gtk.Separator())
        box.append(grid)
        box.append(self.error_label)
        box.append(self.start_button)
        box.append(hint)

        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                      propagate_natural_height=True)
        scroller.set_child(box)
        return scroller

    def _build_video_page(self) -> Gtk.Widget:
        self.video_frame = VideoFrame()

        self.osd_label = Gtk.Label(css_classes=["osd-label"])
        self.osd = Gtk.Revealer(child=self.osd_label, can_target=False,
                                transition_type=Gtk.RevealerTransitionType.CROSSFADE,
                                halign=Gtk.Align.CENTER, valign=Gtk.Align.START,
                                margin_top=24)

        self.status_title = Gtk.Label(css_classes=["title-2"])
        self.status_detail = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER,
                                       max_width_chars=60)
        status_hint = Gtk.Label(label="Retrying automatically · Backspace: settings",
                                css_classes=["caption", "dim-label"])
        self.status_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                                  halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER,
                                  css_classes=["status-box"], can_target=False,
                                  visible=False)
        self.status_box.append(self.status_title)
        self.status_box.append(self.status_detail)
        self.status_box.append(status_hint)

        self.stats_label = Gtk.Label(css_classes=["stats-label"], xalign=0,
                                     halign=Gtk.Align.START, valign=Gtk.Align.START,
                                     margin_top=12, margin_start=12,
                                     can_target=False, visible=False)

        self.video_area = Gtk.Overlay(child=self.video_frame, css_classes=["video-area"])
        self.video_area.add_overlay(self.status_box)
        self.video_area.add_overlay(self.stats_label)
        self.video_area.add_overlay(self.osd)

        click = Gtk.GestureClick()
        click.connect("pressed", self._on_video_click)
        self.video_area.add_controller(click)

        # Right-click: same menu as the header button, also usable in
        # fullscreen or with the title bar hidden.
        self.context_menu = Gtk.PopoverMenu.new_from_model(self.view_menu)
        self.context_menu.set_has_arrow(False)
        self.context_menu.set_halign(Gtk.Align.START)
        self.context_menu.set_parent(self.video_area)
        right_click = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
        right_click.connect("pressed", self._on_video_right_click)
        self.video_area.add_controller(right_click)

        # With the title bar hidden, dragging the video moves the window.
        drag = Gtk.GestureDrag(button=Gdk.BUTTON_PRIMARY)
        drag.connect("drag-update", self._on_video_drag)
        self.video_area.add_controller(drag)

        scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL
                                           | Gtk.EventControllerScrollFlags.DISCRETE)
        scroll.connect("scroll", self._on_scroll)
        self.video_area.add_controller(scroll)

        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        self.video_area.add_controller(motion)
        return self.video_area

    # ----------------------------------------------------------- presets ---

    def _rebuild_presets(self) -> None:
        self.presets_flow.remove_all()
        for preset in self.settings["presets"]:
            content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            content.append(Gtk.Label(label=preset["name"], css_classes=["heading"],
                                     ellipsize=Pango.EllipsizeMode.END))
            content.append(Gtk.Label(label=_preset_mode_label(preset),
                                     css_classes=["caption", "dim-label"]))
            button = Gtk.Button(child=content, tooltip_text=f"Start {preset['name']}")
            button.connect("clicked", lambda _b, name=preset["name"]: self.start_preset(name))
            self.presets_flow.append(button)
        has_presets = bool(self.settings["presets"])
        self.presets_flow.set_visible(has_presets)
        self.presets_empty.set_visible(not has_presets)

    def _rebuild_presets_popover(self) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=6, margin_bottom=6, margin_start=6, margin_end=6)
        for preset in self.settings["presets"]:
            row = Gtk.Box(spacing=12)
            text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
            text.append(Gtk.Label(label=preset["name"], xalign=0))
            text.append(Gtk.Label(label=_preset_mode_label(preset), xalign=0,
                                  css_classes=["caption", "dim-label"]))
            row.append(text)
            delete = Gtk.Button(icon_name="user-trash-symbolic", css_classes=["flat"],
                                tooltip_text=f"Delete {preset['name']}",
                                valign=Gtk.Align.CENTER)
            delete.connect("clicked", lambda _b, name=preset["name"]: self._delete_preset(name))
            row.append(delete)
            box.append(row)
        if self.settings["presets"]:
            box.append(Gtk.Separator())

        mode = self._selected_mode()
        box.append(Gtk.Label(
            label=f"Add current mode ({mode.resolution_label.split('  ')[0]} · {mode.fps_label})"
            if mode else "Pick a mode first", xalign=0, css_classes=["caption", "dim-label"]))
        add_row = Gtk.Box(spacing=6)
        entry = Gtk.Entry(placeholder_text="Preset name", hexpand=True, sensitive=mode is not None)
        add = Gtk.Button(label="Add", css_classes=["suggested-action"], sensitive=False)
        entry.connect("changed", lambda e: add.set_sensitive(bool(e.get_text().strip())))
        entry.connect("activate", lambda e: self._add_preset(e.get_text()))
        add.connect("clicked", lambda _b: self._add_preset(entry.get_text()))
        add_row.append(entry)
        add_row.append(add)
        box.append(add_row)
        box.set_size_request(300, -1)
        self.presets_popover.set_child(box)

    def _add_preset(self, name: str) -> None:
        name = name.strip()
        mode = self._selected_mode()
        if not name or mode is None:
            return
        existing = self.settings.find_preset(name)
        preset = {"name": name, "width": mode.width, "height": mode.height, "fps": mode.fps_key}
        if existing is not None:
            self.settings["presets"][self.settings["presets"].index(existing)] = preset
        else:
            self.settings["presets"].append(preset)
        self.settings.save()
        self._rebuild_presets()
        self.presets_popover.popdown()

    def _delete_preset(self, name: str) -> None:
        preset = self.settings.find_preset(name)
        if preset is not None:
            self.settings["presets"].remove(preset)
            self.settings.save()
        self._rebuild_presets()
        self._rebuild_presets_popover()

    def start_preset(self, name: str) -> None:
        preset = self.settings.find_preset(name)
        if preset is None:
            self.stop_capture()
            self._show_error(f"There is no preset called “{name}”.")
            return
        if not self._select_mode(preset["width"], preset["height"], preset["fps"]):
            device = self._selected_device()
            self.stop_capture()
            self._show_error(f"{device.name if device else 'No device'} can't do "
                             f"{_preset_mode_label(preset)} (preset “{preset['name']}”).")
            return
        self.start_capture()

    def _select_mode(self, width: int, height: int, fps: str) -> bool:
        if (width, height) not in self.resolutions:
            return False
        self.resolution_dropdown.set_selected(self.resolutions.index((width, height)))
        keys = [m.fps_key for m in self.modes]
        if fps not in keys:
            return False
        self.fps_dropdown.set_selected(keys.index(fps))
        return True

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
            self._set_strings(self.device_dropdown, ["No capture device found"], 0)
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

    # ---------------------------------------------------------- session ----

    def start_capture(self) -> None:
        """Start streaming with what's selected on the settings page."""
        if self.session is not None:
            self.stop_capture()
        device, mode = self._selected_device(), self._selected_mode()
        if device is None or mode is None:
            self._show_error("No capture device found." if device is None
                             else "Pick a resolution and frame rate.")
            return
        source = self.audio_sources[self.audio_dropdown.get_selected()] if self.audio_sources else None
        self.settings.update(device=device.name, width=mode.width, height=mode.height,
                             fps=mode.fps_key, audio_enabled=source is not None,
                             audio_source=source.name if source else self.settings["audio_source"])
        self.settings.save()
        self.error_label.set_visible(False)

        self.session = Session(device.name, mode, source)
        try:
            self._open_pipeline(device)
        except CaptureError as e:
            self.session = None
            self._show_error(str(e))
            return

        message = f"{mode.resolution_label} · {mode.fps_label}"
        if not self._start_audio():
            message += " · audio failed"

        self.stack.set_visible_child_name("video")
        self.back_button.set_visible(True)
        self.volume_box.set_visible(self.loopback is not None)
        self.fullscreen_button.set_visible(True)
        self.stats_button.set_visible(True)
        self.view_button.set_visible(True)
        self._update_titlebar()
        self._apply_tearing()

        # Controllers don't count as user activity: without this the screen
        # dims/locks mid-game.
        app = self.get_application()
        self._inhibit_cookie = app.inhibit(
            self, Gtk.ApplicationInhibitFlags.IDLE | Gtk.ApplicationInhibitFlags.SUSPEND,
            "Showing live video")
        self._watchdog_timer = GLib.timeout_add(WATCHDOG_MS, self._watchdog)
        self.set_stats_visible(bool(self.settings["show_stats"]))
        self._show_osd(message)
        self._schedule_cursor_hide()

    def _open_pipeline(self, device: VideoDevice) -> None:
        mode = self.session.mode
        capture = Capture(device, mode, self._on_capture_error)
        self.video_frame.set_video(capture.paintable, (mode.width, mode.height))
        try:
            capture.start()
        except CaptureError:
            self.video_frame.set_video(None, None)
            raise
        self.capture = capture
        capture.set_latency_tracking(self._paint_handler is not None)
        self._stats_prev = None

    def _close_pipeline(self) -> None:
        if self.capture is not None:
            self.capture.stop()
            self.capture = None
        self.video_frame.set_video(None, None)

    def _start_audio(self) -> bool:
        source = self.session.audio_source if self.session else None
        if source is None:
            return True
        self.loopback = audio.Loopback()
        try:
            self.loopback.start(source.name, self.volume, self.muted)
        except audio.AudioError:
            self.loopback = None
            return False
        return True

    def stop_capture(self) -> None:
        for attr in ("_watchdog_timer", "_retry_timer", "_stats_timer"):
            timer = getattr(self, attr)
            if timer:
                GLib.source_remove(timer)
                setattr(self, attr, 0)
        self._set_latency_tracking(False)
        self._close_pipeline()
        if self.loopback is not None:
            self.loopback.stop()
            self.loopback = None
        if self._inhibit_cookie:
            self.get_application().uninhibit(self._inhibit_cookie)
            self._inhibit_cookie = 0
        was_streaming = self.session is not None
        self.session = None
        self._apply_tearing()
        self._signal_lost = False
        self.status_box.set_visible(False)
        if was_streaming:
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
        self.stats_button.set_visible(False)
        self.view_button.set_visible(False)
        self._update_titlebar()

    def _show_error(self, message: str) -> None:
        self.error_label.set_label(message)
        self.error_label.set_visible(True)

    def _on_close(self, *_args) -> bool:
        self.stop_capture()
        return False

    # ------------------------------------------------- signal loss / retry --

    def _on_capture_error(self, message: str) -> None:
        # Called from the bus watch. Defer so the pipeline isn't torn down from
        # inside its own message handler.
        def handle() -> bool:
            self._lose_signal("No signal", message)
            return GLib.SOURCE_REMOVE
        GLib.idle_add(handle)

    def _lose_signal(self, title: str, detail: str) -> None:
        if self.session is None:
            return
        self._close_pipeline()
        self._signal_lost = True
        self._show_status(title, detail)
        if not self._retry_timer:
            self._retry_timer = GLib.timeout_add(RETRY_MS, self._retry)

    def _retry(self) -> bool:
        self._retry_timer = 0
        if self.session is None or self.capture is not None:
            return GLib.SOURCE_REMOVE
        session = self.session
        # Re-scan: after a replug the device may have a new /dev/video* node.
        device = next((d for d in list_devices() if d.name == session.device_name), None)
        if device is None:
            self._lose_signal("Device disconnected", f"Waiting for {session.device_name}…")
        elif session.mode not in device.modes:
            self._lose_signal("Mode unavailable",
                              f"{session.device_name} doesn't offer "
                              f"{session.mode.resolution_label} · {session.mode.fps_label} right now.")
        else:
            try:
                self._open_pipeline(device)
            except CaptureError as e:
                self._lose_signal("No signal", str(e))
        return GLib.SOURCE_REMOVE

    def _watchdog(self) -> bool:
        capture = self.capture
        if capture is None:
            return GLib.SOURCE_CONTINUE
        now = time.monotonic()
        if capture.last_frame_at is None:
            if now - capture.started_at > FIRST_FRAME_TIMEOUT_S:
                self._lose_signal("No signal", "The device isn't sending any frames.")
            return GLib.SOURCE_CONTINUE

        if self._signal_lost:
            self._signal_lost = False
            self.status_box.set_visible(False)
            # The sound server may have dropped the loopback if the device
            # went away.
            if self.loopback is not None and not self.loopback.is_alive():
                self.loopback.stop()
                self.loopback = None
                self._start_audio()
                self.volume_box.set_visible(self.loopback is not None)

        timeout = max(STALL_TIMEOUT_S, 3 / capture.mode.fps)
        if now - capture.last_frame_at > timeout:
            self._lose_signal("No signal", "The device stopped sending frames.")
        return GLib.SOURCE_CONTINUE

    def _show_status(self, title: str, detail: str) -> None:
        self.status_title.set_label(title)
        self.status_detail.set_label(detail)
        self.status_box.set_visible(True)

    # ------------------------------------------------------------ stats ----

    def set_stats_visible(self, visible: bool) -> None:
        if self.stats_button.get_active() != visible:
            self.stats_button.set_active(visible)  # re-enters via "toggled"
            return
        self.settings["show_stats"] = visible
        self.stats_label.set_visible(visible)
        self._sync_stats()

    def _sync_stats(self) -> None:
        """Run the 1 s stats timer, and measure latency, while the overlay or the log needs it."""
        if self._stats_timer:
            GLib.source_remove(self._stats_timer)
            self._stats_timer = 0
        needed = self.session is not None and (
            self.stats_label.get_visible() or self.get_application().latency_log)
        self._set_latency_tracking(needed)
        if needed:
            self._stats_prev = None
            self._update_stats()
            self._stats_timer = GLib.timeout_add(1000, self._update_stats)

    def _set_latency_tracking(self, enabled: bool) -> None:
        if self.capture is not None:
            self.capture.set_latency_tracking(enabled)
        if enabled and self._paint_handler is None:
            clock = self.get_frame_clock()
            if clock is not None:
                self._paint_handler = (clock, clock.connect("after-paint", self._on_after_paint))
        elif not enabled and self._paint_handler is not None:
            clock, handler = self._paint_handler
            clock.disconnect(handler)
            self._paint_handler = None
        self._latency_pending = []
        self._latency_frames = []

    def _on_after_paint(self, clock: Gdk.FrameClock) -> None:
        # Main thread, once per window redraw: GTK has just committed it.
        capture = self.capture
        shown = capture.take_shown_frame() if capture is not None else None
        if shown is not None:
            self._latency_pending.append((clock.get_frame_counter(), shown, time.monotonic_ns()))
        waiting = []
        for entry in self._latency_pending:
            counter, (start, dequeued, handed), painted = entry
            timings = clock.get_timings(counter)
            if timings is None:
                continue  # fell out of GTK's short history
            if not timings.get_complete():
                waiting.append(entry)
                continue
            presented = timings.get_presentation_time() * 1000  # CLOCK_MONOTONIC; 0 = not reported
            if presented < painted:
                # Not reported, or (with tearing) the previous vblank's time.
                presented = None
            self._latency_frames.append(
                latency.FrameTimes(start, dequeued, handed, painted, presented))
        self._latency_pending = waiting

    def _update_stats(self) -> bool:
        session, capture = self.session, self.capture
        if session is None:
            self._stats_timer = 0
            return GLib.SOURCE_REMOVE
        now, cpu = time.monotonic(), time.process_time()
        frames = capture.frames if capture else 0
        prev, self._stats_prev = self._stats_prev, (now, cpu, frames)

        mode = session.mode
        lines = [("Mode", f"{mode.width}×{mode.height} @ {mode.fps_label} ({mode.format})")]
        if prev is None:
            lines.append(("Capture", "…"))
        else:
            dt = now - prev[0]
            lines.append(("Capture", f"{(frames - prev[2]) / dt:.1f} fps"))
        clock = self.get_frame_clock()
        if clock is not None:
            lines.append(("Display", f"{clock.get_fps():.1f} fps"))
        lines.append(("Dropped", str(capture.dropped) if capture else "–"))
        if prev is not None:
            lines.append(("CPU", f"{(cpu - prev[1]) / (now - prev[0]) * 100:.1f}%"))
        lines.append(("Scaling", self.video_frame.describe()))
        lines.append(("Present", self._present_label()))
        summary = latency.summarize(self._latency_frames)
        self._latency_frames = []
        if summary is not None:
            total, breakdown = latency.describe(summary)
            lines += [("Latency", total), ("", breakdown)]
            if not summary.to_screen:
                lines.append(("", "compositor: not measurable with tearing"
                                  if self.tearing.active else "compositor: not reported"))
        elif capture is not None:
            lines.append(("Latency", "measuring…"))
        experiments = active_experiments()
        if experiments:
            lines.append(("Experiments", ", ".join(experiments)))
        if capture is not None:
            lines.append(("Render", "GPU (GL)" if capture.uses_gl else "CPU conversion"))
        else:
            lines.append(("Signal", self.status_title.get_label() or "–"))
        if self.loopback is not None:
            lines.append(("Audio", f"loopback {audio.LATENCY_MSEC} ms · "
                                   f"{'muted' if self.muted else f'{self.volume}%'}"))
        else:
            lines.append(("Audio", "off"))
        width = max(len(k) for k, _ in lines)
        if self.stats_label.get_visible():
            self.stats_label.set_label("\n".join(f"{k.ljust(width)}  {v}" for k, v in lines))
        if summary is not None and self.get_application().latency_log:
            screen = "fullscreen" if self.is_fullscreen() else "windowed"
            print(f"latency {total} | {breakdown} | {self._present_label()} | {screen} | "
                  f"{mode.width}x{mode.height}@{mode.fps_label}"
                  + (f" | {', '.join(experiments)}" if experiments else ""), flush=True)
        return GLib.SOURCE_CONTINUE

    def _present_label(self) -> str:
        if not self.settings["tearing"]:
            return "v-sync"
        if self.tearing.active:
            return "tearing allowed" + ("" if self.is_fullscreen() else " (only in fullscreen)")
        return f"v-sync · tearing: {self.tearing.error or 'not applied'}"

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

    # ------------------------------------------------------------- view ----

    def set_scaling(self, mode: str) -> None:
        if mode not in scaling.MODES:
            return
        self.lookup_action("scaling").set_state(GLib.Variant("s", mode))
        self.settings["scaling"] = mode
        self.settings.save()
        self.video_frame.set_mode(mode)
        self._show_osd(self.video_frame.describe())

    def cycle_scaling(self) -> None:
        modes = scaling.MODES
        self.set_scaling(modes[(modes.index(self.video_frame.mode) + 1) % len(modes)])

    def set_titlebar_hidden(self, hidden: bool) -> None:
        self.lookup_action("hide-titlebar").set_state(GLib.Variant("b", hidden))
        self.settings["hide_titlebar"] = hidden
        self.settings.save()
        self._update_titlebar()
        if self.stack.get_visible_child_name() == "video" and not self.is_fullscreen():
            self._show_osd("Title bar hidden · T to show" if hidden else "Title bar shown")

    def set_tearing(self, allow: bool) -> None:
        self.lookup_action("tearing").set_state(GLib.Variant("b", allow))
        self.settings["tearing"] = allow
        self.settings.save()
        applied = self._apply_tearing()
        if self.session is None:
            return
        if not allow:
            self._show_osd("V-sync on")
        elif applied:
            self._show_osd("Tearing allowed" + ("" if self.is_fullscreen()
                                                else " · takes effect in fullscreen"))
        else:
            self._show_osd(f"Can't allow tearing: {self.tearing.error}")

    def set_no_vsync(self, enabled: bool) -> None:
        """GTK reads this at startup, so it's saved for the next launch."""
        self.lookup_action("no-vsync").set_state(GLib.Variant("b", enabled))
        self.settings["no_vsync"] = enabled
        self.settings.save()
        if enabled == ("gtk-no-vsync" in active_experiments()):
            self._show_osd("Drawing without waiting for v-sync" if enabled
                           else "Drawing in step with v-sync")
        else:
            self._show_osd("Restart the app to apply")

    def _apply_tearing(self) -> bool:
        """Tearing only while streaming; the settings page keeps v-sync."""
        applied = self.tearing.set(self, bool(self.settings["tearing"]) and self.session is not None)
        # Frame callbacks come back immediately with tearing, so GTK animations
        # would redraw thousands of times a second: show the OSD without one.
        self.osd.set_transition_type(Gtk.RevealerTransitionType.NONE if self.tearing.active
                                     else Gtk.RevealerTransitionType.CROSSFADE)
        return applied

    def _update_titlebar(self) -> None:
        streaming = self.stack.get_visible_child_name() == "video"
        self.header.set_visible(not (streaming and self.settings["hide_titlebar"]))

    def take_screenshot(self) -> None:
        capture = self.capture
        if capture is None or capture.last_frame_at is None:
            self._show_osd("No picture to save")
            return
        if self._saving_screenshot:
            return
        try:
            save_screenshot(self, capture.paintable, (capture.mode.width, capture.mode.height),
                            self._on_screenshot_saved)
        except (ScreenshotError, GLib.Error) as e:
            self._show_osd(f"Screenshot failed: {e}")
            return
        self._saving_screenshot = True

    def _on_screenshot_saved(self, path: str | None, error: str | None) -> None:
        self._saving_screenshot = False
        if path is None:
            self._show_osd(f"Screenshot failed: {error}")
            return
        home = GLib.get_home_dir()
        shown = "~" + path[len(home):] if path.startswith(home + "/") else path
        self._show_osd(f"Saved {shown}")

    def _on_video_right_click(self, gesture: Gtk.GestureClick, _n: int, x: float, y: float) -> None:
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        self.context_menu.set_pointing_to(rect)
        self.context_menu.popup()

    def _on_video_drag(self, gesture: Gtk.GestureDrag, dx: float, dy: float) -> None:
        if self.header.get_visible() or self.is_fullscreen() or self.is_maximized():
            return
        threshold = Gtk.Settings.get_default().get_property("gtk-dnd-drag-threshold")
        if dx * dx + dy * dy < threshold * threshold:
            return
        _ok, x, y = gesture.get_start_point()
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        ok, point = self.video_area.compute_point(self, Graphene.Point().init(x, y))
        sx, sy = self.get_surface_transform()
        if ok:
            self.get_surface().begin_move(gesture.get_device(), gesture.get_current_button(),
                                          point.x + sx, point.y + sy,
                                          gesture.get_current_event_time())
        gesture.reset()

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
        elif keyval in (Gdk.KEY_i, Gdk.KEY_I, Gdk.KEY_F3):
            self.set_stats_visible(not self.stats_label.get_visible())
        elif keyval in (Gdk.KEY_s, Gdk.KEY_S):
            self.cycle_scaling()
        elif keyval in (Gdk.KEY_t, Gdk.KEY_T):
            self.set_titlebar_hidden(not self.settings["hide_titlebar"])
        elif keyval in (Gdk.KEY_v, Gdk.KEY_V):
            self.set_tearing(not self.settings["tearing"])
        elif keyval == Gdk.KEY_F12:
            self.take_screenshot()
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
