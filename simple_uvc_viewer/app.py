from __future__ import annotations

import os
import signal
import sys

# GTK >= 4.16 defaults to its Vulkan renderer, which has to import every GL
# video frame from the sink: at 1440p120 that costs ~70% of a core and drops
# frames. The GL renderer draws the sink's GL textures directly (~14%).
if sys.platform.startswith("linux"):
    os.environ.setdefault("GSK_RENDERER", "gl")

# Latency options that GTK reads when it starts, so changing them needs a
# restart. They only apply when this process becomes the running instance.
EXPERIMENTS = {
    # Draw as soon as a frame arrives instead of pacing redraws to the display.
    # Also a menu toggle (the "no_vsync" setting).
    "gtk-no-vsync": ("GDK_DEBUG", "no-vsync"),
    # Composite the video in GTK instead of handing it to the compositor as a subsurface.
    "no-offload": ("GDK_DISABLE", "offload"),
}


def _startup_experiments() -> set[str]:
    flags = {flag for flag in EXPERIMENTS if f"--{flag}" in sys.argv[1:]}
    from .settings import Settings
    if Settings()["no_vsync"]:
        flags.add("gtk-no-vsync")
    return flags


for _flag in _startup_experiments():
    _var, _value = EXPERIMENTS[_flag]
    if _value not in os.environ.get(_var, "").split(","):
        os.environ[_var] = ",".join(filter(None, (os.environ.get(_var), _value)))


def active_experiments() -> list[str]:
    """Experiments in effect, also when set through the environment directly."""
    return [flag for flag, (var, value) in EXPERIMENTS.items()
            if value in os.environ.get(var, "").split(",")]

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Graphene", "1.0")
gi.require_version("Gsk", "4.0")
gi.require_version("Gst", "1.0")
gi.require_version("Gtk", "4.0")

from gi.repository import Gdk, Gio, GLib, Gst, Gtk  # noqa: E402

from . import APP_ID, audio  # noqa: E402
from .settings import Settings  # noqa: E402

CSS = """
.video-area { background-color: black; }
.osd-label {
  background-color: rgba(0, 0, 0, 0.7);
  color: white;
  padding: 8px 18px;
  border-radius: 999px;
  font-weight: bold;
}
.status-box {
  background-color: rgba(0, 0, 0, 0.7);
  color: white;
  padding: 24px 36px;
  border-radius: 18px;
}
.stats-label {
  background-color: rgba(0, 0, 0, 0.7);
  color: white;
  padding: 8px 12px;
  border-radius: 8px;
  font-family: monospace;
  font-size: 0.9em;
}
"""


class Application(Gtk.Application):
    def __init__(self) -> None:
        # HANDLES_COMMAND_LINE: `simple-uvc-viewer --preset X` while the app is
        # already open is forwarded to the running window.
        super().__init__(application_id=APP_ID,
                         flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.window = None
        self.latency_log = False
        self.add_main_option("latency-log", 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
                             "Measure latency and print it once a second", None)
        self.add_main_option("gtk-no-vsync", 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
                             "Experiment: GTK draws frames without waiting for the display", None)
        self.add_main_option("no-offload", 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
                             "Experiment: disable graphics offload (GDK_DISABLE=offload)", None)
        self.add_main_option("preset", ord("p"), GLib.OptionFlags.NONE, GLib.OptionArg.STRING,
                             "Start streaming with a preset (e.g. switch, steam-deck)", "NAME")
        self.add_main_option("last", ord("l"), GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
                             "Start streaming with the last used settings", None)

    def do_command_line(self, command_line: Gio.ApplicationCommandLine) -> int:
        options = command_line.get_options_dict().end().unpack()
        if options.get("latency-log"):
            self.latency_log = True
        self.activate()
        if "preset" in options:
            self.window.start_preset(options["preset"])
        elif options.get("last"):
            self.window.start_capture()
        return 0

    def do_startup(self) -> None:
        Gtk.Application.do_startup(self)
        provider = Gtk.CssProvider()
        provider.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: self.quit())
        self.add_action(quit_action)
        self.set_accels_for_action("app.quit", ["<Control>q"])

        audio.cleanup_stale()

    def do_activate(self) -> None:
        if self.window is None:
            from .window import MainWindow
            self.window = MainWindow(self, Settings())
        self.window.present()

    def do_shutdown(self) -> None:
        if self.window is not None:
            self.window.stop_capture()
        Gtk.Application.do_shutdown(self)


def main() -> int:
    Gst.init(None)
    app = Application()

    def on_signal() -> bool:
        app.quit()
        return GLib.SOURCE_REMOVE

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, on_signal)
    return app.run(sys.argv)
