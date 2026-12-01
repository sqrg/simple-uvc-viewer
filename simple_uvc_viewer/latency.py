"""Where the time goes between a frame arriving and it being on screen.

Pure math, no GTK, so it can be tested. All times are CLOCK_MONOTONIC
nanoseconds: what GStreamer's system clock, time.monotonic_ns() and GTK's
frame timings (presentation times from the compositor) all use.

What this can't see: the time the capture card holds a frame before it starts
sending it, and the monitors' own input lag. Filming both screens measures
those too. With tearing allowed, KWin reports the previous vblank as the
presentation time, so the compositor stage can't be measured then.
"""

from __future__ import annotations

from dataclasses import dataclass

# Anything slower than this is a broken timestamp, not latency.
_MAX_NS = 1_000_000_000

# (key, label) in pipeline order.
STAGES = (
    ("usb", "USB"),               # first byte of the frame received → whole frame dequeued
    ("app", "app"),               # dequeued → GPU upload, colour conversion, hand-off to GTK
    ("gtk", "GTK"),               # GTK has the frame → GTK drew the window and committed it
    ("compositor", "compositor"),  # committed → the compositor put it on screen
)


@dataclass(frozen=True)
class FrameTimes:
    start: int | None   # driver timestamp: the host started receiving the frame (None if unusable)
    dequeued: int       # the whole frame was handed to GStreamer
    handed: int         # GTK's main thread got it (already on the GPU, colour-converted)
    painted: int        # GTK drew the window with it and committed it to the compositor
    presented: int | None  # the compositor reports it reached the screen (None: unusable)

    def stages(self) -> dict[str, float] | None:
        """Milliseconds per stage, or None if the timestamps don't make sense."""
        points = [self.dequeued, self.handed, self.painted]
        if self.start is not None:
            points.insert(0, self.start)
        if self.presented is not None:
            points.append(self.presented)
        if any(b < a for a, b in zip(points, points[1:])) or points[-1] - points[0] > _MAX_NS:
            return None
        stages = {
            "app": (self.handed - self.dequeued) / 1e6,
            "gtk": (self.painted - self.handed) / 1e6,
        }
        if self.start is not None:
            stages["usb"] = (self.dequeued - self.start) / 1e6
        if self.presented is not None:
            stages["compositor"] = (self.presented - self.painted) / 1e6
        return stages


@dataclass(frozen=True)
class Summary:
    frames: int
    total_avg: float
    total_min: float
    total_max: float
    stages: dict[str, float]   # average ms per stage
    from_start: bool           # totals include the USB transfer (driver timestamps usable)
    to_screen: bool            # totals include the compositor (presentation times usable)


def summarize(frames: list[FrameTimes]) -> Summary | None:
    rows = [(f, s) for f in frames if (s := f.stages()) is not None]
    if not rows:
        return None
    from_start = all(f.start is not None for f, _ in rows)
    to_screen = all(f.presented is not None for f, _ in rows)
    keys = [k for k, _ in STAGES
            if (from_start or k != "usb") and (to_screen or k != "compositor")]
    totals = [sum(s[k] for k in keys) for _, s in rows]
    return Summary(
        frames=len(rows),
        total_avg=sum(totals) / len(totals),
        total_min=min(totals),
        total_max=max(totals),
        stages={k: sum(s[k] for _, s in rows) / len(rows) for k in keys},
        from_start=from_start,
        to_screen=to_screen,
    )


def describe(summary: Summary) -> tuple[str, str]:
    """Two lines for the stats overlay: total, and the breakdown."""
    total = (f"{summary.total_avg:.1f} ms avg · {summary.total_min:.1f}–{summary.total_max:.1f}"
             f" · {summary.frames} frames")
    if not summary.from_start:
        total += " (from dequeue)"
    if not summary.to_screen:
        total += " (to commit only)"
    breakdown = " · ".join(f"{label} {summary.stages[key]:.1f}"
                           for key, label in STAGES if key in summary.stages)
    return total, breakdown
