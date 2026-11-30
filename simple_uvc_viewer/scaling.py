"""Where the video goes inside the window. Pure math, no GTK, so it can be tested."""

from __future__ import annotations

from dataclasses import dataclass

MODES = ("fit", "integer", "stretch")
LABELS = {"fit": "Fit", "integer": "Pixel-perfect", "stretch": "Stretch"}


@dataclass(frozen=True)
class Layout:
    x: int
    y: int
    width: int
    height: int
    factor: float | None  # video pixel → screen pixel; None when stretched
    sharp: bool           # use nearest-neighbour filtering


def layout(mode: str, area_w: int, area_h: int, video_w: int, video_h: int,
           scale: float = 1.0) -> Layout:
    """Rectangle (in logical pixels) for the video inside an area.

    ``scale`` is the monitor's scale factor: pixel-perfect means whole
    multiples of *physical* pixels.

    - fit: the whole area; the picture letterboxes itself to keep the aspect ratio.
    - integer: the largest whole multiple of the video size that fits, centred.
      Falls back to fit when the area is smaller than the video.
    - stretch: the whole area, aspect ratio ignored.
    """
    full = Layout(0, 0, area_w, area_h, None, False)
    if min(area_w, area_h, video_w, video_h) <= 0 or mode == "stretch":
        return full
    fit = min(area_w * scale / video_w, area_h * scale / video_h)
    if mode == "integer":
        k = int(fit + 1e-9)
        if k >= 1:
            w = round(video_w * k / scale)
            h = round(video_h * k / scale)
            return Layout((area_w - w) // 2, (area_h - h) // 2, w, h, float(k), True)
    return Layout(0, 0, area_w, area_h, fit, False)


def describe(mode: str, result: Layout) -> str:
    label = LABELS.get(mode, mode)
    if result.factor is None:
        return label
    if mode == "integer" and not result.sharp:
        return f"{label} (window too small, fitting)"
    return f"{label} {round(result.factor, 2):g}×"
