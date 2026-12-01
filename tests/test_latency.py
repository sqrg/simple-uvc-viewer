"""Tests for the latency breakdown (simple_uvc_viewer.latency)."""

import unittest

from simple_uvc_viewer.latency import FrameTimes, describe, summarize

MS = 1_000_000


def frame(base_ms, usb=4, app=1, gtk=6, compositor=20, start=True):
    t = base_ms * MS
    start_ns = t if start else None
    dequeued = t + usb * MS
    handed = dequeued + app * MS
    painted = handed + gtk * MS
    return FrameTimes(start_ns, dequeued, handed, painted, painted + compositor * MS)


class StagesTest(unittest.TestCase):
    def test_splits_into_stages(self):
        self.assertEqual(frame(100).stages(),
                         {"usb": 4.0, "app": 1.0, "gtk": 6.0, "compositor": 20.0})

    def test_without_driver_timestamp_has_no_usb_stage(self):
        self.assertNotIn("usb", frame(100, start=False).stages())

    def test_out_of_order_times_are_rejected(self):
        f = frame(100)
        bad = FrameTimes(f.start, f.dequeued, f.handed, f.painted, f.painted - MS)
        self.assertIsNone(bad.stages())

    def test_absurdly_long_is_rejected(self):
        self.assertIsNone(frame(100, compositor=2000).stages())


class SummaryTest(unittest.TestCase):
    def test_averages_and_range(self):
        s = summarize([frame(0, compositor=10), frame(20, compositor=30)])
        self.assertEqual(s.frames, 2)
        self.assertAlmostEqual(s.total_avg, 31.0)
        self.assertAlmostEqual(s.total_min, 21.0)
        self.assertAlmostEqual(s.total_max, 41.0)
        self.assertAlmostEqual(s.stages["compositor"], 20.0)
        self.assertTrue(s.from_start)

    def test_any_frame_without_driver_timestamp_measures_from_dequeue(self):
        s = summarize([frame(0), frame(20, start=False)])
        self.assertFalse(s.from_start)
        self.assertNotIn("usb", s.stages)
        self.assertAlmostEqual(s.total_avg, 27.0)

    def test_without_presentation_time_stops_at_commit(self):
        f = frame(0)
        s = summarize([FrameTimes(f.start, f.dequeued, f.handed, f.painted, None)])
        self.assertFalse(s.to_screen)
        self.assertNotIn("compositor", s.stages)
        self.assertAlmostEqual(s.total_avg, 11.0)
        self.assertTrue(describe(s)[0].endswith("(to commit only)"))

    def test_nothing_usable(self):
        self.assertIsNone(summarize([]))

    def test_describe(self):
        total, breakdown = describe(summarize([frame(0)]))
        self.assertEqual(total, "31.0 ms avg · 31.0–31.0 · 1 frames")
        self.assertEqual(breakdown, "USB 4.0 · app 1.0 · GTK 6.0 · compositor 20.0")


if __name__ == "__main__":
    unittest.main()
