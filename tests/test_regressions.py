"""Regression tests using synthetic images only. No live desktop input."""

import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import APP_ICON
from capture import CaptureConfig, Region, ScrollCapturer, win_press_arrow
from stitcher import LongScreenshotStitcher, find_scroll_match


class RegressionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.stop = threading.Event()

    def test_icon(self):
        with Image.open(APP_ICON) as ico:
            self.assertTrue({(16, 16), (32, 32), (48, 48), (256, 256)} <= ico.info["sizes"])

    def test_strict_height_limit_and_pixel_continuity(self):
        for limit in (250, 80, 32, 601):
            with self.subTest(limit=limit):
                stitch = LongScreenshotStitcher(self.folder, max_height=limit)
                src = Image.new("RGB", (8, 601))
                src.putdata([(i % 255, i // 255, 137) for i in range(601) for _ in range(8)])
                stitch.add_frame(src)
                data = bytearray()
                for i, path in enumerate(stitch.finalize()):
                    with Image.open(path) as image:
                        self.assertLessEqual(image.height, limit)
                        pixels = image.tobytes()
                        overlap = min(80, limit // 2) * 8 * 3 if i else 0
                        if overlap:
                            self.assertEqual(pixels[:overlap], data[-overlap:])
                        data.extend(pixels[overlap:])
                self.assertEqual(data, src.tobytes())

    @staticmethod
    def pages(numbered=True):
        src = Image.new("RGB", (1600, 48*24), "black")
        draw = ImageDraw.Draw(src)
        for i in range(48):
            if numbered:
                draw.text((4, i*24+2), str(i+1), fill="white", font_size=18)
            draw.text((70, i*24+2), "repeat."*16, fill="white", font_size=18)
        return [src.crop((0, y, 1600, y+480)) for y in (0, 192, 384, 552)]

    def simulate(self, frames, pages=2, step=-3, **options):
        w, h = frames[0].size
        cap = ScrollCapturer(CaptureConfig(
            Region(0, 0, w, h), self.folder, focus_click=False, max_pages=pages,
            wheel_clicks=step, interval_sec=0, **options))
        shots = [Mock(size=img.size, rgb=img.tobytes()) for img in frames]
        self.enterContext(patch("capture.park_pointer"))
        with patch("capture.mss.mss") as screen, patch("capture.win_scroll_wheel") as wheel, \
                patch.object(self.stop, "wait", return_value=False):
            screen.return_value.__enter__.return_value.grab.side_effect = shots
            result = cap.run(self.stop)
        return result, [call.args[2] for call in wheel.call_args_list]

    def test_number_gutter_disambiguates_repeated_text(self):
        a, b, _, distant = self.pages()
        y1, y2 = find_scroll_match(a, b)
        self.assertEqual(y1-y2, 192)
        self.assertIsNone(find_scroll_match(a, distant))
        self.assertIsNone(find_scroll_match(*self.pages(False)[:2]))
        stitch = LongScreenshotStitcher(self.folder)
        stitch.add_frame(a)
        with self.assertRaises(ValueError):
            stitch.add_frame(distant)
        with Image.open(stitch.finalize()[0]) as image:
            self.assertTrue(image.tobytes() == a.tobytes())

    def test_wrapped_vim_bottom_replaced_without_losing_pixels(self):
        a, b, *_ = self.pages()
        hidden = a.copy()
        hidden.paste("black", (0, 408, 1600, 480))
        for y in (408, 432, 456):
            ImageDraw.Draw(hidden).text((2, y), "@", fill="blue", font_size=18)
        result, _ = self.simulate([hidden]*3+[b]*3, max_long_height=520)
        trace = json.loads((self.folder/"capture.json").read_text())
        self.assertEqual(trace["page_top_y"]["page_0002.png"], 192)
        self.assertEqual(trace["long_top_y"]["long_0002.png"], 440)
        self.assertEqual(result.frames_captured, 2)
        expected = a.tobytes()+b.crop((0, 288, 1600, 480)).tobytes()
        with Image.open(result.paths[0]) as p, Image.open(result.paths[1]) as q:
            self.assertTrue(p.tobytes()+q.crop((0, 80, 1600, q.height)).tobytes() == expected)

    def test_partial_refresh_retried_in_place(self):
        a, b, *_ = self.pages()
        torn = b.copy()
        torn.paste("white", (1410, 50, 1590, 110))
        self.assertIsNone(find_scroll_match(a, torn))
        result, inputs = self.simulate([a]*3 + [torn]*3 + [b]*3)
        self.assertEqual(inputs, [-3])
        self.assertEqual(result.frames_captured, 2)
        with Image.open(self.folder/"screenshots"/"page_0002.png") as image:
            self.assertTrue(image.tobytes() == b.tobytes())
        with Image.open(result.paths[0]) as image:
            self.assertEqual(image.height, 672)
            self.assertTrue(image.crop((0, 192, 1600, 672)).tobytes() == b.tobytes())

    def test_down_moves_cursor_before_scrolling(self):
        a, b, *_ = self.pages()
        first = a.copy()
        second = a.copy()
        first.paste("white", (1200, 100, 1212, 120))
        second.paste("white", (1200, 340, 1212, 360))
        with patch("capture.win_press_arrow") as arrow:
            result, _ = self.simulate([first]*3 + [second]*3 + [b]*3, scroll_mode="down")
        self.assertEqual(arrow.call_count, 2)
        self.assertEqual(result.frames_captured, 2)

    def test_no_second_scroll_when_still(self):
        a = self.pages()[0]
        result, inputs = self.simulate([a]*12)
        self.assertEqual(inputs, [-3])
        self.assertEqual(result.stop_reason, "eof")
        self.assertEqual(result.frames_captured, 1)

    def test_disabling_rollback_does_not_allow_unmatched_long_images(self):
        a, _, _, distant = self.pages()
        result, inputs = self.simulate([a]*3+[distant]*6, ensure_overlap=False)
        self.assertEqual(inputs, [-3])
        self.assertEqual(result.stop_reason, "unverified")
        self.assertEqual(result.frames_captured, 1)

    def test_slow_response_does_not_trigger_second_scroll(self):
        a, b, *_ = self.pages()
        result, inputs = self.simulate([a]*6+[b]*3)
        self.assertEqual(inputs, [-3])
        self.assertEqual(result.frames_captured, 2)

    def test_unstable_new_area_never_saved(self):
        a, b, *_ = self.pages()
        partial = b.copy()
        partial.paste("white", (1400, 380, 1490, 450))
        result, _ = self.simulate([a]*3+[partial, b]*23)
        self.assertEqual(result.stop_reason, "unstable")
        self.assertEqual(result.frames_captured, 1)

    def test_late_refresh_below_seam(self):
        a, b, *_ = self.pages()
        partial = b.copy()
        partial.paste("white", (1400, 380, 1490, 450))
        result, inputs = self.simulate([a]*3+[partial]*2+[b]*3)
        self.assertEqual(inputs, [-3])
        with Image.open(result.paths[0]) as image:
            self.assertEqual(image.getpixel((1450, 600)), (0, 0, 0))

    def test_failed_alignment_stops_without_appending(self):
        a, _, _, distant = self.pages()
        result, inputs = self.simulate([a]*3+[distant]*18, step=-3)
        self.assertEqual(inputs, [-3, 1, 1])
        self.assertEqual(result.stop_reason, "unverified")
        self.assertEqual(result.frames_captured, 1)
        self.assertTrue((self.folder/"review"/"rejected.png").is_file())
        with Image.open(result.paths[0]) as image:
            self.assertTrue(image.tobytes() == a.tobytes())

    def test_rollback_keeps_reduced_step(self):
        a, b, c, distant = self.pages()
        result, inputs = self.simulate([a]*3+[distant]*6+[b]*3+[c]*3,
                                       pages=3, step=-6, keep_raw_pages=False)
        self.assertEqual(inputs, [-6, 3, -3])
        self.assertEqual(result.frames_captured, 3)
        self.assertFalse((self.folder/"screenshots").exists())

    def test_return_to_same_frame_does_not_duplicate(self):
        a, _, _, distant = self.pages()
        result, inputs = self.simulate([a]*3+[distant]*6+[a]*18)
        self.assertEqual(inputs, [-3, 1, -1])
        self.assertEqual(result.stop_reason, "no_progress")
        self.assertEqual(result.frames_captured, 1)

    def test_small_step_recovers_after_return_to_previous_screen(self):
        a, b, _, distant = self.pages()
        result, inputs = self.simulate([a]*3+[distant]*6+[a]*9+[b]*3)
        self.assertEqual(inputs, [-3, 1, -1])
        self.assertEqual(result.frames_captured, 2)
        self.assertEqual(result.stop_reason, "max_pages")

    def test_unstable_page_eventually_settles(self):
        a, b, *_ = self.pages()
        result, inputs = self.simulate([a]*3+[a, b]*8+[b]*3)
        self.assertEqual(inputs, [-3])
        self.assertEqual(result.frames_captured, 2)

    def test_adjacent_numbered_pages_and_gap(self):
        from line_numbers import NumberReader
        a = self.pages()[0]
        def numbered(first):
            page = a.copy()
            page.paste("black", (0, 0, 68, 480))
            for i in range(20):
                ImageDraw.Draw(page).text((4, 24*i+2), str(first+i), fill="white", font_size=18)
            return page

        reader = NumberReader()
        self.assertEqual(reader.read(a).last, 20)
        self.assertEqual(reader.pitch, 24)
        self.assertIsNone(find_scroll_match(a, numbered(22), reader=reader))
        broken = numbered(11)
        broken.paste(numbered(12).crop((0, 240, 1600, 480)), (0, 240))
        self.assertIsNone(find_scroll_match(a, broken, reader=reader))
        b = numbered(21)
        self.assertEqual(find_scroll_match(a, b, reader=reader), (480, 0))
        result, inputs = self.simulate([a]*3+[b]*3)
        self.assertEqual(inputs, [-3])
        self.assertEqual(result.frames_captured, 2)
        with Image.open(result.paths[0]) as image:
            self.assertTrue(image.tobytes() == a.tobytes()+b.tobytes())
        trace = json.loads((self.folder/"capture.json").read_text())
        self.assertEqual(trace["line_ranges"]["page_0002.png"], [21, 40])
        # Two matching number shapes suffice even without seeing the first 10 rows.
        match = find_scroll_match(numbered(101), numbered(119))
        self.assertEqual(match[0]-match[1], 432)

    def test_activation_without_click_and_mouse_parking(self):
        from capture import win_activate, win_scroll_wheel
        region = Region(10, 10, 800, 600)
        with patch("capture.ctypes.windll") as win, patch("capture._send_input") as send:
            user = win.user32
            user.GetAncestor.return_value = 33
            user.GetForegroundWindow.side_effect = [44, 33]
            self.assertTrue(win_activate(region))
            user.SetForegroundWindow.assert_called_once_with(33)
            send.assert_not_called()
            user.SetCursorPos.assert_not_called()
            win_scroll_wheel(*region.wheel_point, -1, self.stop, region)
            self.assertNotEqual(user.SetCursorPos.call_args_list[0].args, region.center)
            self.assertGreaterEqual(user.SetCursorPos.call_args.args[0], region.left+region.width)
            send.assert_called_once()

    def test_stop_interrupts_multi_key_input(self):
        with patch("capture._send_extended_key", side_effect=lambda vk: self.stop.set()) as key:
            win_press_arrow("down", 200, self.stop)
        key.assert_called_once()


if __name__ == "__main__":
    unittest.main()
