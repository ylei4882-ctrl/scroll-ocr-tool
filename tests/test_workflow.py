"""Smoke-test the single-window workflow with isolated files and no input hooks."""
from pathlib import Path
import sys
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import ScrollOcrApp
from merger import save_results


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        with patch.object(ScrollOcrApp, "_start_esc_listener"), patch("verify_ui.lc.candidates", return_value=[]):
            self.app = ScrollOcrApp(self.root)
        self.app.output_dir_var.set(str(self.folder))
        self.view = self.app.verify_page

    def test_tabs_share_one_window_and_keep_reference(self):
        self.assertEqual(len(self.app.tabs.tabs()), 3)
        for page in (self.app.capture_page, self.view, self.app.guide):
            self.assertIs(page.winfo_toplevel(), self.root)
        self.app._open_verification(1)
        self.view.remote.set("remote sample.txt")
        self.view.put("3 90")
        self.app.show_capture()
        self.app._open_verification(1)
        self.assertEqual(self.view.entry.get("1.0", "end-1c"), "3 90")
        self.assertIn("'remote sample.txt'", self.view.cmd.get("1.0", "end-1c"))
        with patch("verify_ui.messagebox.askyesno", return_value=True):
            self.view.reset_stats()
        self.assertFalse(any(self.view.memory))
        self.assertEqual(self.view.step, 1)

    def test_capture_to_verification_and_rerun(self):
        screenshots = self.folder / "long_images"
        screenshots.mkdir()
        self.app.last_output_dir = self.folder
        self.app._open_verification()
        self.assertEqual(self.view.step, 5)
        self.assertEqual(Path(self.view.images.get()), screenshots)
        self.assertFalse(self.view.local.get())
        self.app.show_capture()
        _, result = save_results(self.folder, [["abc", "xyz"]], ["abc", "xyz"])
        self.assertEqual(result.read_bytes(), b"abc\nxyz\n")
        self.app.last_result_file = result
        self.app._open_verification()
        self.assertEqual(self.view.step, 1)
        self.assertEqual(Path(self.view.local.get()), result)
        self.view.put("2 8")
        self.assertIn("8 字节", self.view.summary.get())

    def test_remote_name_is_never_opened(self):
        _, local = save_results(self.folder, [["abc"]], ["abc"])
        self.app._open_verification(4)
        self.view.choose(str(local))
        self.view.remote.set("remote-only.txt")
        self.view.put("0001 0004 0004 117\n0000 0001 0001 100")
        self.assertEqual(len(self.view.diffs), 1)
        self.assertEqual(self.view.diffs[0].actual.chars, 3)
        self.assertIn("remote-only.txt", self.view.cmd.get("1.0", "end-1c"))


if __name__ == "__main__":
    unittest.main()
