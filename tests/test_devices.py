"""Tests for capture mode parsing (simple_uvc_viewer.devices).

Run with:  python3 -m unittest
"""

import unittest
from pathlib import Path

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

from simple_uvc_viewer.devices import (  # noqa: E402
    Mode,
    VideoDevice,
    _clean_name,
    parse_modes,
    resolution_label,
)

DATA = Path(__file__).parent / "data"


def setUpModule():
    Gst.init(None)


def modes(caps: str) -> list[Mode]:
    return parse_modes(Gst.Caps.from_string(caps))


def keys(result: list[Mode]) -> set[tuple]:
    return {(m.width, m.height, m.fps_n, m.fps_d, m.format) for m in result}


class ElgatoCapsTest(unittest.TestCase):
    """Real caps reported by an Elgato 4K X through v4l2src."""

    @classmethod
    def setUpClass(cls):
        cls.modes = modes((DATA / "elgato-4k-x.caps").read_text())
        cls.by_key = {(m.width, m.height, m.fps_n, m.fps_d): m for m in cls.modes}

    def test_mode_count(self):
        self.assertEqual(len(self.modes), 35)

    def test_no_duplicates(self):
        self.assertEqual(len(self.by_key), len(self.modes))

    def test_everything_is_nv12(self):
        # Every mode is offered as NV12 somewhere, so YUY2 never wins.
        self.assertEqual({m.format for m in self.modes}, {"NV12"})

    def test_console_modes(self):
        for key in [(1920, 1080, 60, 1), (1280, 720, 60, 1), (2560, 1440, 120, 1)]:
            self.assertIn(key, self.by_key)

    def test_ntsc_rates_kept_exact(self):
        self.assertIn((1920, 1080, 7013, 117), self.by_key)
        self.assertIn((1920, 1080, 2997, 100), self.by_key)

    def test_nv12_preferred_over_earlier_yuy2(self):
        # 3840x2160@50 is listed as YUY2 first and NV12 later in the caps.
        self.assertEqual(self.by_key[(3840, 2160, 50, 1)].format, "NV12")

    def test_rates_merged_across_structures(self):
        # 1440p 144 fps only appears in the second 2560x1440 structure.
        rates = {(m.fps_n, m.fps_d) for m in self.modes if (m.width, m.height) == (2560, 1440)}
        self.assertEqual(rates, {(144, 1), (120, 1), (60, 1), (7013, 117), (50, 1), (30, 1), (2997, 100)})

    def test_width_list(self):
        # "width=(int){ 720, 640 }, height=(int)480"
        self.assertIn((720, 480, 60, 1), self.by_key)
        self.assertIn((640, 480, 30, 1), self.by_key)

    def test_mjpeg_only_rates_ignored(self):
        # 3840x2160@144 is only offered as image/jpeg.
        self.assertNotIn((3840, 2160, 144, 1), self.by_key)


class ParseModesTest(unittest.TestCase):
    def test_none_and_empty(self):
        self.assertEqual(parse_modes(None), [])
        self.assertEqual(parse_modes(Gst.Caps.new_empty()), [])

    def test_single_mode(self):
        result = modes("video/x-raw, format=NV12, width=1920, height=1080, framerate=60/1")
        self.assertEqual(result, [Mode(1920, 1080, 60, 1, "NV12")])

    def test_rate_list(self):
        result = modes("video/x-raw, format=NV12, width=1280, height=720, framerate={ 120/1, 60/1, 50/1 }")
        self.assertEqual({(m.fps_n, m.fps_d) for m in result}, {(120, 1), (60, 1), (50, 1)})

    def test_best_format_from_list(self):
        result = modes("video/x-raw, format={ YUY2, I420, NV12 }, width=1920, height=1080, framerate=60/1")
        self.assertEqual(result[0].format, "NV12")

    def test_format_preference_order(self):
        for formats, expected in [("{ UYVY, YUY2 }", "YUY2"), ("{ UYVY, I420 }", "I420"), ("UYVY", "UYVY")]:
            with self.subTest(formats=formats):
                result = modes(f"video/x-raw, format={formats}, width=640, height=480, framerate=30/1")
                self.assertEqual(result[0].format, expected)

    def test_better_format_wins_regardless_of_order(self):
        nv12 = "video/x-raw, format=NV12, width=1920, height=1080, framerate=60/1"
        yuy2 = "video/x-raw, format=YUY2, width=1920, height=1080, framerate=60/1"
        for caps in (f"{nv12}; {yuy2}", f"{yuy2}; {nv12}"):
            with self.subTest(caps=caps):
                self.assertEqual(modes(caps), [Mode(1920, 1080, 60, 1, "NV12")])

    def test_unsupported_formats_skipped(self):
        self.assertEqual(modes("video/x-raw, format={ BGR, P010_10LE }, width=1920, height=1080, framerate=60/1"), [])

    def test_missing_format_skipped(self):
        self.assertEqual(modes("video/x-raw, width=1920, height=1080, framerate=60/1"), [])

    def test_compressed_skipped(self):
        self.assertEqual(modes("image/jpeg, width=1920, height=1080, framerate=60/1"), [])

    def test_dmabuf_skipped(self):
        caps = "video/x-raw(memory:DMABuf), format=DMA_DRM, drm-format=NV12, width=1920, height=1080, framerate=60/1"
        self.assertEqual(modes(caps), [])

    def test_explicit_system_memory_accepted(self):
        caps = "video/x-raw(memory:SystemMemory), format=NV12, width=1920, height=1080, framerate=60/1"
        self.assertEqual(len(modes(caps)), 1)

    def test_size_ranges_skipped(self):
        caps = "video/x-raw, format=NV12, width=[ 2, 8192 ], height=[ 1, 8192 ], framerate=30/1"
        self.assertEqual(modes(caps), [])

    def test_size_lists_expanded(self):
        result = modes("video/x-raw, format=NV12, width={ 720, 640 }, height={ 480, 360 }, framerate=30/1")
        self.assertEqual(
            {(m.width, m.height) for m in result},
            {(720, 480), (720, 360), (640, 480), (640, 360)},
        )

    def test_variable_framerate_dropped(self):
        self.assertEqual(modes("video/x-raw, format=NV12, width=1920, height=1080, framerate=0/1"), [])

    def test_missing_framerate_skipped(self):
        self.assertEqual(modes("video/x-raw, format=NV12, width=1920, height=1080"), [])

    def test_framerate_range_expanded_to_common_rates(self):
        result = modes("video/x-raw, format=NV12, width=1920, height=1080, framerate=[ 30/1, 60/1 ]")
        self.assertEqual({(m.fps_n, m.fps_d) for m in result}, {(60, 1), (50, 1), (30, 1)})

    def test_open_framerate_range(self):
        result = modes("video/x-raw, format=NV12, width=1920, height=1080, framerate=[ 0/1, 1000/1 ]")
        self.assertEqual(
            {(m.fps_n, m.fps_d) for m in result},
            {(240, 1), (144, 1), (120, 1), (60, 1), (50, 1), (30, 1)},
        )

    def test_mixed_caps(self):
        caps = (
            "image/jpeg, width=1920, height=1080, framerate=120/1; "
            "video/x-raw(memory:DMABuf), format=DMA_DRM, drm-format=NV12, width=1920, height=1080, framerate=60/1; "
            "video/x-raw, format=YUY2, width=1280, height=720, framerate=60/1; "
            "video/x-raw, format=NV12, width=1920, height=1080, framerate={ 60/1, 30/1 }"
        )
        self.assertEqual(
            keys(modes(caps)),
            {(1280, 720, 60, 1, "YUY2"), (1920, 1080, 60, 1, "NV12"), (1920, 1080, 30, 1, "NV12")},
        )


class ModeTest(unittest.TestCase):
    def test_fps_labels(self):
        for n, d, label in [
            (60, 1, "60 fps"),
            (7013, 117, "59.94 fps"),
            (2997, 100, "29.97 fps"),
            (5000000, 20833, "240 fps"),
            (15, 2, "7.5 fps"),
        ]:
            with self.subTest(fps=f"{n}/{d}"):
                self.assertEqual(Mode(1920, 1080, n, d, "NV12").fps_label, label)

    def test_fps_key(self):
        self.assertEqual(Mode(1920, 1080, 7013, 117, "NV12").fps_key, "7013/117")

    def test_caps_string_round_trips(self):
        mode = Mode(2560, 1440, 7013, 117, "NV12")
        self.assertEqual(modes(mode.caps_string()), [mode])

    def test_resolution_labels(self):
        self.assertEqual(resolution_label(1920, 1080), "1920 × 1080  (1080p)")
        self.assertEqual(resolution_label(3840, 2160), "3840 × 2160  (4K)")
        # Not 16:9, so no short name even though the height matches.
        self.assertEqual(resolution_label(3440, 1440), "3440 × 1440")
        self.assertEqual(resolution_label(640, 480), "640 × 480")


class VideoDeviceTest(unittest.TestCase):
    def setUp(self):
        self.device = VideoDevice("Test", None, [
            Mode(1280, 720, 60, 1, "NV12"),
            Mode(1920, 1080, 30, 1, "NV12"),
            Mode(1920, 1080, 120, 1, "NV12"),
            Mode(1920, 1080, 7013, 117, "NV12"),
            Mode(2560, 1080, 60, 1, "NV12"),
        ])

    def test_resolutions_largest_first(self):
        self.assertEqual(self.device.resolutions(), [(2560, 1080), (1920, 1080), (1280, 720)])

    def test_modes_for_fastest_first(self):
        rates = [m.fps_key for m in self.device.modes_for(1920, 1080)]
        self.assertEqual(rates, ["120/1", "7013/117", "30/1"])

    def test_modes_for_unknown_resolution(self):
        self.assertEqual(self.device.modes_for(3840, 2160), [])


class CleanNameTest(unittest.TestCase):
    def test_repeated_name_collapsed(self):
        self.assertEqual(_clean_name("Elgato 4K X: Elgato 4K X"), "Elgato 4K X")

    def test_other_names_untouched(self):
        self.assertEqual(_clean_name("Logitech Webcam C930e"), "Logitech Webcam C930e")
        self.assertEqual(_clean_name("Cam Link 4K: USB Video"), "Cam Link 4K: USB Video")


if __name__ == "__main__":
    unittest.main()
