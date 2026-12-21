"""Single-window handoff tests. No desktop hooks or real screen input."""
from pathlib import Path
import sys
import tempfile
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from PIL import Image
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import ScrollCaptureApp
from handoff import LEGACY, DETAIL, QUICK
from capture import CaptureConfig, CaptureResult, Region
from test_report import rows, screenshot, shot


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        with patch.object(ScrollCaptureApp, "_start_esc_listener"):
            self.app = ScrollCaptureApp(self.root)
        self.ui = self.app.handoff
        self.body = self.folder / "long_images" / "long_0001.png"
        self.body.parent.mkdir()
        Image.new("RGB", (120, 300), "white").save(self.body)

    def test_no_local_text_pipeline(self):
        self.assertEqual(len(self.app.tabs.tabs()), 3)
        self.assertIn("wc -lc", self.ui.command.get("1.0", "end"))
        self.assertNotIn("perl", self.ui.current_command())
        self.assertFalse(hasattr(self.app, "ocr_engine"))
        config = CaptureConfig(Region(0, 0, 120, 300), self.folder)
        self.app._captured(config, CaptureResult([self.body], "eof"))
        self.assertEqual(self.app.tabs.select(), str(self.ui))
        self.assertEqual(Path(self.ui.folder.get()), self.body.parent)
        self.assertFalse(list(self.folder.rglob("*.txt")))

    def test_quick_and_detailed_screenshots(self):
        self.ui.set_folder(self.folder)
        top = "0123456789abcdef\n2 8\n" + "aa123456"*4 + "  -"
        self.ui.add_images([shot(top)])
        self.assertIn("简短模式", self.ui.prompt)
        self.assertIn("aa123456"*4, self.ui.prompt)
        self.assertNotIn("总字符数  8", self.ui.prompt)
        self.ui.mode.set(DETAIL)
        self.assertFalse(self.ui.prompt)
        self.ui.add_images([shot(top)])
        self.assertFalse(self.ui.prompt)
        self.ui.add_images([shot("0123456789 2 6 8 0 0 0")])
        self.assertIn("1–2 行    6 字符", self.ui.prompt)
        self.ui.mode.set(QUICK)
        self.ui.check.set("cksum")
        self.assertFalse(self.ui.prompt)
        self.ui.add_images([shot("0123456789abcdef\n2 8\n123456 8")])
        self.assertIn("cksum (CRC)  123456", self.ui.prompt)
        self.assertNotIn("MD5  123456", self.ui.prompt)
        self.ui.check.set("sha256sum")
        self.assertFalse(self.ui.rows)
        self.assertIn("sha256sum", self.ui.current_command())

    def test_only_image_input(self):
        self.ui.mode.set(LEGACY)
        self.ui.name.set("dir/example.txt")
        self.ui.set_folder(self.folder)
        with patch("handoff_ui.ImageGrab.grabclipboard", return_value=screenshot(rows())):
            self.ui.paste()
        self.assertTrue(self.ui.copy_btn.instate(["!disabled"]))
        with patch.object(self.ui, "copy") as copy:
            self.ui.copy_prompt()
            text = copy.call_args.args[0]
        for value in (self.ui.report.md5, "example.txt", "1–2 行", "6 字符", "8 字节",
                      str(self.body.parent), "重新读取", "未验证"):
            self.assertIn(value, text)
        self.assertNotIn("待提供", text)
        self.ui.name.set("different.txt")
        self.assertFalse(self.ui.prompt)
        self.assertTrue(self.ui.copy_btn.instate(["disabled"]))

    def test_incomplete_capture_preserves_warning_and_raw_path(self):
        self.ui.mode.set(LEGACY)
        raw = self.folder / "screenshots"
        raw.mkdir()
        (raw / "page_0001.png").write_bytes(self.body.read_bytes())
        cfg = CaptureConfig(Region(0, 0, 120, 300), self.folder)
        self.app._captured(cfg, CaptureResult([self.body], "unverified", frames_captured=1))
        self.assertNotEqual(self.app.tabs.select(), str(self.ui))
        self.ui.add_images([screenshot(rows())])
        self.assertIn("截图不完整", self.ui.prompt)
        self.assertIn(str(raw), self.ui.prompt)
        (self.folder / "capture.json").write_text('{"stop_reason":"unverified"}')
        self.ui.set_folder(self.folder)
        self.assertIn("提前停止", self.ui.prompt)

    def test_can_supplement_missing_rows(self):
        self.ui.mode.set(LEGACY)
        self.ui.set_folder(self.folder)
        self.ui.add_images([screenshot(rows()[:-1])])
        self.assertFalse(self.ui.prompt)
        self.ui.add_images([screenshot(rows()[-2:])])
        self.assertTrue(self.ui.prompt)
        self.ui.reset()
        self.assertFalse(self.ui.rows)
        self.assertFalse(self.ui.prompt)

    def test_start_never_minimizes_the_app(self):
        with patch("app.threading.Thread"), patch.object(self.root, "iconify") as minimize, \
                patch.object(self.root, "lower") as lower:
            self.app.region = Region(4000, 3000, 800, 600)
            self.app._start_task()
            lower.assert_not_called()
            self.app.region = Region(-10, -10, 3200, 2400)
            self.app._start_task()
            lower.assert_called_once()
            minimize.assert_not_called()
        self.app._set_running(False)

    def test_preserve_old_text_and_capture_only(self):
        previous = self.folder / "result.txt"
        previous.write_bytes(b"keep")
        cfg = CaptureConfig(Region(0, 0, 100, 100), self.folder/"fresh", focus_click=False, max_pages=1)
        img = Image.new("RGB", (100, 100))
        self.enterContext(patch("capture.park_pointer"))
        with patch("capture.mss.mss") as screen, patch.object(self.app.stop_event, "wait", return_value=False):
            screen.return_value.__enter__.return_value.grab.return_value = Mock(size=img.size, rgb=img.tobytes())
            self.app._capture(cfg)
            self.root.update()
        self.assertTrue((cfg.output_dir / "long_images" / "long_0001.png").exists())
        self.assertFalse(list(cfg.output_dir.rglob("*.txt")))
        self.assertEqual(previous.read_bytes(), b"keep")


if __name__ == "__main__":
    unittest.main()
