"""Regression tests using synthetic images only. No live desktop input."""

from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import APP_ICON, ScrollOcrApp
from capture import CaptureConfig, CaptureResult, Region, ScrollCapturer, win_press_arrow
from merger import merge_pages
from ocr_engine import OcrEngine
from stitcher import LongScreenshotStitcher
from validate_dump import validate_file


class RegressionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.stop = threading.Event()

    def make_app(self):
        app = ScrollOcrApp.__new__(ScrollOcrApp)
        app.stop_event = self.stop
        app._set_status = Mock()
        app._set_running = Mock()
        app.root = Mock()
        app.ocr_engine = OcrEngine()
        return app

    def test_icon(self):
        with Image.open(APP_ICON) as ico:
            self.assertTrue({(16, 16), (32, 32), (48, 48), (256, 256)} <= ico.info["sizes"])

    def test_keep_consecutive_net_records(self):
        rows = [f"NET,VDD,db:0x1234abcd,(13.5 0.8125),{i}" for i in range(181, 189)]
        self.assertEqual(merge_pages([rows[:4], rows[4:]]), rows)
        self.assertEqual(merge_pages([rows[:5], rows[3:]]), rows)
        self.assertEqual(merge_pages([[rows[0], "marker"], [rows[1], "marker"]]),
                         [rows[0], "marker", rows[1], "marker"])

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

    def test_return_to_same_frame_does_not_duplicate(self):
        def shot(color):
            img = Image.new("RGB", (100, 200), color)
            return Mock(size=img.size, rgb=img.tobytes())

        config = CaptureConfig(Region(0, 0, 100, 200), self.folder,
                               interval_sec=0, max_pages=3, focus_click=False)
        cap = ScrollCapturer(config)
        with patch("capture.mss.mss") as screen, patch.object(cap, "_trigger_scroll"), \
                patch.object(cap, "_scroll_back_half"):
            screen.return_value.__enter__.return_value.grab.side_effect = [
                shot("red"), shot("blue"), shot("red")
            ]
            result = cap.run(self.stop)
        self.assertEqual(result.stop_reason, "no_progress")
        self.assertEqual(result.frames_captured, 1)
        with Image.open(result.paths[0]) as image:
            self.assertEqual(image.height, 200)

    def test_stop_interrupts_multi_key_input(self):
        with patch("capture._send_extended_key", side_effect=lambda vk: self.stop.set()) as key:
            win_press_arrow("down", 200, self.stop)
        key.assert_called_once()

    def test_cancel_does_not_replace_existing_results(self):
        app = self.make_app()
        former = [self.folder / name for name in ("result.txt", "raw_pages.txt")]
        for file in former:
            file.write_bytes(b"old data")
        self.stop.set()
        app._run_ocr_pipeline(self.folder, [self.folder / "not_read.png"])
        self.assertIn("已停止", app._set_status.call_args.args[0])
        self.stop.clear()
        app._finish_ocr(self.folder, [[]], "")
        for file in former:
            self.assertEqual(file.read_bytes(), b"old data")

    def test_stop_after_capture_skips_ocr(self):
        app = self.make_app()
        app._run_ocr_pipeline = Mock()
        with patch.object(self.stop, "wait", return_value=False), patch("app.ScrollCapturer") as cap:
            cap.return_value.run.return_value = CaptureResult([self.folder / "a.png"], "user_stopped")
            app._run_capture_and_ocr(CaptureConfig(Region(0, 0, 100, 200), self.folder))
        app._run_ocr_pipeline.assert_not_called()
        self.assertTrue(self.stop.is_set())
        self.assertFalse((self.folder / "result.txt").exists())

    def test_tiled_ocr_boundary(self):
        path = self.folder / "tall.png"
        image = Image.new("RGB", (64, 4000))
        image.putdata([(0, i // 256, i % 256) for i in range(4000) for _ in range(64)])
        image.save(path)
        positions = [20, 140, 1860, 1900, 1940, 3690, 3750, 3970]

        def detect(tile):
            self.assertLessEqual(tile.height, 2000)
            _, high, low = tile.getpixel((0, 0))
            top = high * 256 + low
            return [([[1, y-top-6], [41, y-top+6]], str(y), 1.0)
                    for y in positions if top <= y < top + tile.height], None

        ocr = OcrEngine()
        ocr._local.engine = detect
        self.assertEqual(ocr.recognize_image(path, 100), [str(y) for y in positions[1:]])

    def test_capture_to_text_in_both_modes(self):
        def make_shot(color):
            image = Image.new("RGB", (100, 200), color)
            return Mock(size=image.size, rgb=image.tobytes())

        for stitch in (True, False):
            with self.subTest(stitch=stitch):
                app = self.make_app()
                out = self.folder / str(stitch)
                cfg = CaptureConfig(Region(0, 0, 100, 200), out, stitch_long=stitch,
                                    interval_sec=0, max_pages=2, focus_click=False, ensure_overlap=False)
                def recognize(path, *args, **kwargs):
                    with Image.open(path) as im:
                        return [str(im.getpixel((0, y))[0]) for y in range(0, im.height, 200)]

                app.ocr_engine.recognize_image = recognize
                with patch("capture.mss.mss") as screen, patch.object(ScrollCapturer, "_trigger_scroll"), \
                        patch.object(self.stop, "wait", return_value=False):
                    screen.return_value.__enter__.return_value.grab.side_effect = [
                        make_shot("red"), make_shot("blue")
                    ]
                    app._run_capture_and_ocr(cfg)
                self.assertEqual((out / "result.txt").read_text(encoding="utf8"), "255\n0\n")
                self.assertTrue((out / "raw_pages.txt").exists())
                self.assertEqual(app.last_result_file, out / "result.txt")

    def test_mid_ocr_stop_prevents_overwrite(self):
        app = self.make_app()
        result = self.folder / "result.txt"
        result.write_bytes(b"previous")
        def cancel(*args, **kwargs):
            self.stop.set()
            return ["partial"]

        app.ocr_engine.recognize_image = cancel
        app._run_ocr_pipeline(self.folder, [self.folder / "first.png", self.folder / "second.png"])
        self.assertEqual(result.read_bytes(), b"previous")
        self.assertFalse((self.folder / "raw_pages.txt").exists())

    def test_choose_custom_folder_writes_inside_it(self):
        app = self.make_app()
        (self.folder / "page.png").touch()
        with patch("app.filedialog.askdirectory", return_value=str(self.folder)), \
                patch("app.threading.Thread") as thread:
            app._reocr_folder()
        self.assertEqual(thread.call_args.kwargs["args"][0], self.folder)

    def test_validate_cli(self):
        path = self.folder / "test.txt"
        data = b"\xef\xbb\xbfNET,VDD,1\r\nNET,VDD,2\r\n"
        path.write_bytes(data)
        self.assertEqual(validate_file(path), [])
        for args, expected in [([], 2), ([path], 0), ([path, "--expected-bytes", str(len(data))], 0),
                               ([path, "--expected-bytes", "12"], 1), ([self.folder / "missing"], 2)]:
            run = subprocess.run([sys.executable, "-B", ROOT / "validate_dump.py", *args],
                                 capture_output=True)
            self.assertEqual(run.returncode, expected, run.stderr)
            self.assertNotIn(b"Traceback", run.stderr)
        path.write_bytes(b"")
        self.assertEqual(validate_file(path)[0][1], "EMPTY_FILE")
        path.write_bytes(b"NET,A,1\nNET,A,3\n")
        self.assertEqual(validate_file(path)[0][1], "NET_SEQ_GAP")


if __name__ == "__main__":
    unittest.main()
