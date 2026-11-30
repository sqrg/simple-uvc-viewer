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

## Features

- **Presets**: one-click start for the modes you use (ships with *Switch* 1080p60 and
  *Steam Deck* 720p60). Add or remove them with the edit button.
- **Start from the launcher**: right-click the app icon for *Start with Last Settings* or
  a preset, or use the command line:
  ```sh
  flatpak run io.github.sqrg.SimpleUvcViewer --preset=steam-deck
  flatpak run io.github.sqrg.SimpleUvcViewer --last
  ```
  If the app is already open, the running window switches to that mode.
- **Survives signal loss**: when the console sleeps, the cable is unplugged or the device
  errors out, the video stays open showing *No signal* and reconnects on its own.
- **Keeps the screen awake** while streaming: controllers don't count as activity, so
  without this the screen would dim or lock mid-game.
- **Pixel-perfect scaling** (S): besides *Fit* and *Stretch*, scale by whole multiples
  only, with sharp pixels. 720p on a 1440p screen becomes an exact 2×; when only 1×
  fits, the picture is shown at its real size with black borders.
- **Screenshots** (F12): saves the current frame at the capture resolution to
  `~/Pictures/Screenshots`, without the overlays.
- **Hide the title bar** (T) in windowed mode; drag the video to move the window.
  Everything is also in the right-click menu.
- **Stats overlay** (I): capture fps, display fps, dropped frames, CPU, scaling, render path, audio.
- The last device, mode, audio source, volume and view options are remembered.

## Shortcuts (while streaming)

| Key | Action |
|---|---|
| F11 / F / double-click | Toggle fullscreen |
| Esc | Leave fullscreen |
| ↑ ↓ / + − / mouse wheel | Volume ±5% |
| M | Mute |
| S | Scaling: Fit → Pixel-perfect → Stretch |
| T | Hide / show the title bar |
| F12 | Screenshot |
| Right-click | Menu |
| I / F3 | Stats overlay |
| Backspace | Stop, back to settings |
| Ctrl+Q | Quit |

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

Run the tests (no capture device needed):

```sh
python3 -m unittest
```

## Releasing

Releases are built by GitHub Actions ([release.yml](.github/workflows/release.yml)):

1. Bump `__version__` in `simple_uvc_viewer/__init__.py` and add a `<release>` entry
   (with a `<description>`) to `data/io.github.sqrg.SimpleUvcViewer.metainfo.xml`.
2. Commit, then tag and push:
   ```sh
   git tag v1.2.0
   git push origin main v1.2.0
   ```

The workflow runs the tests, checks that both version numbers match the tag, builds the Flatpak bundle,
and publishes a release with `simple-uvc-viewer.flatpak` attached and notes taken from
the metainfo entry. Running it by hand from the Actions tab builds without releasing,
or rebuilds an existing release's bundle if you give it the tag.

## Layout

- `simple_uvc_viewer/devices.py` – device & mode discovery (GStreamer device providers)
- `simple_uvc_viewer/video.py` – the video pipeline
- `simple_uvc_viewer/audio.py` – audio loopback + volume (`pactl`)
- `simple_uvc_viewer/view.py` – video widget (scaling) and screenshots
- `simple_uvc_viewer/scaling.py` – where the video goes in the window
- `simple_uvc_viewer/window.py` – UI
- `io.github.sqrg.SimpleUvcViewer.yml` – Flatpak manifest

## Porting to macOS / Windows

GTK 4, GStreamer and PyGObject all run there. `devices.py` already picks the right
provider (`avfdeviceprovider` / `mfdeviceprovider`). The only Linux-specific piece is
`audio.py`, which would become a GStreamer `autoaudiosrc ! volume ! autoaudiosink`
pipeline with a small buffer.

## License

[MIT](LICENSE)
