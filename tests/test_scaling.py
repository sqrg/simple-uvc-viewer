"""Tests for video placement (simple_uvc_viewer.scaling)."""

import unittest

from simple_uvc_viewer.scaling import Layout, describe, layout


class FitTest(unittest.TestCase):
    def test_fills_area_and_reports_factor(self):
        result = layout("fit", 2560, 1440, 1920, 1080)
        self.assertEqual((result.x, result.y, result.width, result.height), (0, 0, 2560, 1440))
        self.assertAlmostEqual(result.factor, 4 / 3)
        self.assertFalse(result.sharp)

    def test_letterboxed_factor_uses_smaller_side(self):
        # 16:9 video in a 4:3 area: limited by width.
        self.assertAlmostEqual(layout("fit", 1600, 1200, 1920, 1080).factor, 1600 / 1920)


class IntegerTest(unittest.TestCase):
    def test_exact_double(self):
        # 720p on a 1440p screen: 2×, fills it exactly.
        self.assertEqual(layout("integer", 2560, 1440, 1280, 720),
                         Layout(0, 0, 2560, 1440, 2.0, True))

    def test_rounds_down_and_centres(self):
        # 1080p on 1440p: only 1× fits.
        self.assertEqual(layout("integer", 2560, 1440, 1920, 1080),
                         Layout(320, 180, 1920, 1080, 1.0, True))

    def test_limited_by_smaller_side(self):
        # Tall window: width allows 3×, height only 2×.
        self.assertEqual(layout("integer", 3840, 1500, 1280, 720),
                         Layout(640, 30, 2560, 1440, 2.0, True))

    def test_window_smaller_than_video_falls_back_to_fit(self):
        result = layout("integer", 1280, 760, 1920, 1080)
        self.assertEqual((result.x, result.y, result.width, result.height), (0, 0, 1280, 760))
        self.assertFalse(result.sharp)
        self.assertAlmostEqual(result.factor, 1280 / 1920)

    def test_hidpi_counts_physical_pixels(self):
        # Scale 2: a 1280×720 logical window is 2560×1440 physical → 2× of 720p,
        # which is 1280×720 logical.
        self.assertEqual(layout("integer", 1280, 720, 1280, 720, scale=2.0),
                         Layout(0, 0, 1280, 720, 2.0, True))
        # Scale 2 with 1080p: 1× is 960×540 logical.
        self.assertEqual(layout("integer", 1280, 720, 1920, 1080, scale=2.0),
                         Layout(160, 90, 960, 540, 1.0, True))

    def test_exact_fit_survives_float_error(self):
        self.assertEqual(layout("integer", 1920, 1080, 1920, 1080, scale=1.0).factor, 1.0)
        self.assertEqual(layout("integer", 1536, 864, 1920, 1080, scale=1.25).factor, 1.0)


class StretchTest(unittest.TestCase):
    def test_fills_area_without_factor(self):
        self.assertEqual(layout("stretch", 1000, 1000, 1920, 1080),
                         Layout(0, 0, 1000, 1000, None, False))


class EdgeCasesTest(unittest.TestCase):
    def test_no_video_or_empty_area(self):
        for args in [(2560, 1440, 0, 0), (0, 0, 1920, 1080)]:
            for mode in ("fit", "integer", "stretch"):
                with self.subTest(mode=mode, args=args):
                    result = layout(mode, *args)
                    self.assertIsNone(result.factor)
                    self.assertFalse(result.sharp)


class DescribeTest(unittest.TestCase):
    def test_labels(self):
        self.assertEqual(describe("integer", layout("integer", 2560, 1440, 1280, 720)), "Pixel-perfect 2×")
        self.assertEqual(describe("fit", layout("fit", 2560, 1440, 1920, 1080)), "Fit 1.33×")
        self.assertEqual(describe("fit", layout("fit", 1920, 1080, 1920, 1080)), "Fit 1×")
        self.assertEqual(describe("stretch", layout("stretch", 100, 100, 1920, 1080)), "Stretch")
        self.assertEqual(describe("integer", layout("integer", 1280, 720, 1920, 1080)),
                         "Pixel-perfect (window too small, fitting)")


if __name__ == "__main__":
    unittest.main()
