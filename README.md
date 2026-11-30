# Simple UVC Viewer

Low-latency viewer for HDMI capture cards on Linux. Pick a resolution and frame rate, press **Start**, play.

Built for playing consoles and handhelds (Nintendo Switch, Steam Deck, …) through an
Elgato 4K X, but it works with any UVC capture device.

![Settings screen](docs/screenshot.png)

## Install

Download `simple-uvc-viewer.flatpak` from the [latest release](../../releases/latest) and run:

```sh
flatpak install --user simple-uvc-viewer.flatpak
```

The GNOME runtime is pulled from Flathub automatically if you don't have it.

## Shortcuts (while streaming)

| Key | Action |
|---|---|
| F11 / F / double-click | Toggle fullscreen |
| Esc | Leave fullscreen |
| ↑ ↓ / + − / mouse wheel | Volume ±5% |
| M | Mute |
| Backspace | Stop, back to settings |
| Ctrl+Q | Quit |

The last device, mode, audio source and volume are remembered.

## How it stays fast

```
v4l2src ! video/x-raw,format=NV12,… ! queue max-size-buffers=1 leaky=downstream ! glsinkbin(gtk4paintablesink sync=false)
```

- No clock sync, at most one frame in flight, late frames dropped.
- Raw NV12 only: compressed modes (MJPEG) are ignored because decoding adds latency.
- NV12 → RGB happens on the GPU; GTK draws the GL texture directly.
- GTK is forced onto its **GL renderer** (`GSK_RENDERER=gl`). The default Vulkan renderer
  costs ~70% of a core and drops frames at 1440p120; GL uses ~11%.
- Audio never goes through the app: a PipeWire/PulseAudio `module-loopback` with
  `latency_msec=5` plays the capture card's input straight to your output.
  Volume is set on that loopback stream. Leftover loopbacks from a crashed run are
  removed on next start.

Measured on an Elgato 4K X (RX 6700 XT, KDE Plasma Wayland): 1080p60 → 60 fps @ 8% CPU,
1440p120 → 120 fps @ 11% CPU.

## Build from source

One-time:

```sh
flatpak install --user flathub org.flatpak.Builder org.gnome.Sdk//51
```

Then:

```sh
./build-flatpak.sh            # build + install for this user
./build-flatpak.sh --bundle   # also produce simple-uvc-viewer.flatpak
flatpak run io.github.sqrg.SimpleUvcViewer
```

Or run directly on the host (needs `python3-gobject`, GTK 4 and `gstreamer1-plugin-gtk4`):

```sh
./bin/simple-uvc-viewer
```

## Layout

- `simple_uvc_viewer/devices.py` – device & mode discovery (GStreamer device providers)
- `simple_uvc_viewer/video.py` – the video pipeline
- `simple_uvc_viewer/audio.py` – audio loopback + volume (`pactl`)
- `simple_uvc_viewer/window.py` – UI
- `io.github.sqrg.SimpleUvcViewer.yml` – Flatpak manifest

## Porting to macOS / Windows

GTK 4, GStreamer and PyGObject all run there. `devices.py` already picks the right
provider (`avfdeviceprovider` / `mfdeviceprovider`). The only Linux-specific piece is
`audio.py`, which would become a GStreamer `autoaudiosrc ! volume ! autoaudiosink`
pipeline with a small buffer.

## License

[MIT](LICENSE)
