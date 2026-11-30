"""Video capture device discovery.

Uses GStreamer device providers, so the same code works with V4L2 on Linux,
AVFoundation on macOS and Media Foundation on Windows.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field

from gi.repository import Gst

# Raw formats we accept, best first. NV12 is what the capture card produces
# natively and what the GPU uploads most cheaply. Compressed formats (MJPEG)
# are deliberately ignored: decoding them adds latency.
PREFERRED_FORMATS = ("NV12", "YUY2", "I420", "UYVY")

# Device providers that talk to the hardware directly. We avoid the PipeWire
# camera provider on Linux because it adds an extra hop.
_PLATFORM_PROVIDERS = {
    "linux": "v4l2deviceprovider",
    "darwin": "avfdeviceprovider",
    "win32": "mfdeviceprovider",
}

# Names that suggest an HDMI capture device; those are listed first.
_CAPTURE_HINTS = ("elgato", "capture", "hdmi", "cam link", "usb video")

# Used to expand framerate *ranges* (rare, some non-V4L2 backends).
_COMMON_RATES = ((240, 1), (144, 1), (120, 1), (60, 1), (50, 1), (30, 1))

_FPS_RE = re.compile(r"framerate=\(fraction\)(\{[^}]*\}|\[[^\]]*\]|\d+/\d+)")
_FMT_RE = re.compile(r"format=\(string\)(\{[^}]*\}|[^,;\s]+)")

_RES_NAMES = {2160: "4K", 1440: "1440p", 1080: "1080p", 720: "720p", 480: "480p"}


@dataclass(frozen=True)
class Mode:
    width: int
    height: int
    fps_n: int
    fps_d: int
    format: str

    @property
    def fps(self) -> float:
        return self.fps_n / self.fps_d

    @property
    def fps_key(self) -> str:
        return f"{self.fps_n}/{self.fps_d}"

    @property
    def fps_label(self) -> str:
        if self.fps_d == 1:
            return f"{self.fps_n} fps"
        return f"{self.fps:.2f}".rstrip("0").rstrip(".") + " fps"

    @property
    def resolution_label(self) -> str:
        return resolution_label(self.width, self.height)

    def caps_string(self) -> str:
        return (
            f"video/x-raw,format={self.format},width={self.width},"
            f"height={self.height},framerate={self.fps_n}/{self.fps_d}"
        )


def resolution_label(width: int, height: int) -> str:
    label = f"{width} × {height}"
    name = _RES_NAMES.get(height)
    if name and width * 9 == height * 16:
        label += f"  ({name})"
    return label


@dataclass
class VideoDevice:
    name: str
    device: Gst.Device
    modes: list[Mode] = field(default_factory=list)

    def resolutions(self) -> list[tuple[int, int]]:
        res = {(m.width, m.height) for m in self.modes}
        return sorted(res, key=lambda r: (r[0] * r[1], r[0]), reverse=True)

    def modes_for(self, width: int, height: int) -> list[Mode]:
        modes = [m for m in self.modes if m.width == width and m.height == height]
        return sorted(modes, key=lambda m: m.fps, reverse=True)

    def create_source(self) -> Gst.Element:
        return self.device.create_element(None)


def _split_list(value: str) -> list[str]:
    value = value.strip()
    if value.startswith("{"):
        return [v.strip() for v in value.strip("{} ").split(",") if v.strip()]
    return [value]


def _parse_rates(text: str) -> list[tuple[int, int]]:
    match = _FPS_RE.search(text)
    if not match:
        return []
    value = match.group(1)
    if value.startswith("["):  # range
        lo_s, hi_s = (v.strip() for v in value.strip("[] ").split(","))
        lo = _frac(lo_s)
        hi = _frac(hi_s)
        if not lo or not hi:
            return []
        lo_f, hi_f = lo[0] / lo[1], hi[0] / hi[1]
        return [r for r in _COMMON_RATES if lo_f <= r[0] / r[1] <= hi_f]
    rates = [_frac(v) for v in _split_list(value)]
    return [r for r in rates if r and r[0] > 0]


def _frac(text: str) -> tuple[int, int] | None:
    try:
        n, d = text.split("/")
        return int(n), int(d)
    except ValueError:
        return None


def parse_modes(caps: Gst.Caps | None) -> list[Mode]:
    if caps is None:
        return []
    best: dict[tuple[int, int, int, int], str] = {}
    for i in range(caps.get_size()):
        struct = caps.get_structure(i)
        if struct.get_name() != "video/x-raw":
            continue
        features = caps.get_features(i)
        if features is not None and not features.contains("memory:SystemMemory"):
            continue  # DMA-BUF etc.; plain system memory is the proven path
        text = struct.to_string()
        fmt_match = _FMT_RE.search(text)
        if not fmt_match:
            continue
        formats = [f for f in _split_list(fmt_match.group(1)) if f in PREFERRED_FORMATS]
        if not formats:
            continue
        fmt = min(formats, key=PREFERRED_FORMATS.index)
        widths = _parse_sizes(text, "width")
        heights = _parse_sizes(text, "height")
        if not (widths and heights):
            continue  # size ranges: not a real capture card mode
        rates = _parse_rates(text)
        for width in widths:
            for height in heights:
                for n, d in rates:
                    key = (width, height, n, d)
                    current = best.get(key)
                    if current is None or PREFERRED_FORMATS.index(fmt) < PREFERRED_FORMATS.index(current):
                        best[key] = fmt
    return [Mode(w, h, n, d, fmt) for (w, h, n, d), fmt in best.items()]


def _parse_sizes(text: str, name: str) -> list[int]:
    """A fixed size or a list of them (e.g. "width=(int){ 720, 640 }"); ranges give []."""
    match = re.search(rf"\b{name}=\(int\)(\{{[^}}]*\}}|\d+)", text)
    if not match:
        return []
    try:
        return [int(v) for v in _split_list(match.group(1))]
    except ValueError:
        return []


def _clean_name(name: str) -> str:
    # V4L2 cards are often reported as "Elgato 4K X: Elgato 4K X".
    left, sep, right = name.partition(": ")
    if sep and left.strip() == right.strip():
        return left.strip()
    return name


def _raw_devices() -> list[Gst.Device]:
    platform = "linux" if sys.platform.startswith("linux") else sys.platform
    provider_name = _PLATFORM_PROVIDERS.get(platform)
    provider = Gst.DeviceProviderFactory.get_by_name(provider_name) if provider_name else None
    if provider is not None:
        return list(provider.get_devices())
    monitor = Gst.DeviceMonitor.new()
    monitor.add_filter("Video/Source", None)
    if not monitor.start():
        return []
    try:
        return list(monitor.get_devices())
    finally:
        monitor.stop()


def list_devices() -> list[VideoDevice]:
    devices = []
    for dev in _raw_devices():
        if not dev.has_classes("Video/Source"):
            continue
        modes = parse_modes(dev.get_caps())
        if modes:
            devices.append(VideoDevice(_clean_name(dev.get_display_name()), dev, modes))

    def is_capture(d: VideoDevice) -> bool:
        return any(h in d.name.lower() for h in _CAPTURE_HINTS)

    devices.sort(key=lambda d: not is_capture(d))  # stable: keeps provider order
    return devices
