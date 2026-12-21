"""Unit tests for overlap deduplication, line reconstruction, and image similarity."""

from pathlib import Path
import sys
import unittest

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from capture import Region, compute_visual_overlap, images_similar
from merger import find_overlap_count, merge_pages, save_results
from ocr_engine import reconstruct_lines
from stitcher import LongScreenshotStitcher, find_scroll_offset


class TestMerger(unittest.TestCase):
    def test_exact_overlap(self) -> None:
        pages = [
            ["line 1", "line 2", "line 3", "line 4"],
            ["line 3", "line 4", "line 5", "line 6"],
            ["line 5", "line 6", "line 7"],
        ]
        self.assertEqual(
            merge_pages(pages),
            ["line 1", "line 2", "line 3", "line 4", "line 5", "line 6", "line 7"],
        )

    def test_fuzzy_overlap(self) -> None:
        pages = [
            ["def foo(bar):", "    return bar + 1", "    # end of foo"],
            ["    return bar + l", "    # end of foo", "print(foo(2))"],
        ]
        self.assertEqual(find_overlap_count(pages[0], pages[1]), 2)
        self.assertEqual(
            merge_pages(pages),
            ["def foo(bar):", "    return bar + 1", "    # end of foo", "print(foo(2))"],
        )

    def test_no_overlap(self) -> None:
        pages = [["alpha", "beta"], ["gamma", "delta"]]
        self.assertEqual(merge_pages(pages), ["alpha", "beta", "gamma", "delta"])

    def test_save_results(self) -> None:
        out_dir = Path(__file__).resolve().parent / "_tmp_out"
        try:
            raw_path, result_path = save_results(out_dir, [["a", "b"], ["b", "c"]], ["a", "b", "c"])
            self.assertTrue(raw_path.exists())
            self.assertTrue(result_path.exists())
            self.assertEqual(result_path.read_text(encoding="utf-8"), "a\nb\nc\n")
        finally:
            for p in (out_dir / "raw_pages.txt", out_dir / "result.txt"):
                if p.exists():
                    p.unlink()
            if out_dir.exists():
                out_dir.rmdir()


class TestOcrLineReconstruction(unittest.TestCase):
    def test_reconstruct_lines_orders_and_indents(self) -> None:
        raw_items = [
            [[[10, 10], [90, 10], [90, 26], [10, 26]], "def hello():", 0.99],
            [[[42, 34], [122, 34], [122, 50], [42, 50]], "return 42", 0.98],
            [[[138, 34], [190, 34], [190, 50], [138, 50]], "# ok", 0.97],
        ]
        lines = reconstruct_lines(raw_items)
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], "def hello():")
        self.assertTrue(lines[1].startswith("    return 42"))
        self.assertIn("# ok", lines[1])


class TestCaptureHelpers(unittest.TestCase):
    def test_images_similar(self) -> None:
        img1 = Image.new("RGB", (64, 64), color=(10, 20, 30))
        img2 = Image.new("RGB", (64, 64), color=(10, 20, 30))
        img3 = Image.new("RGB", (64, 64), color=(200, 200, 200))
        self.assertTrue(images_similar(img1, img2))
        self.assertFalse(images_similar(img1, img3))

    def test_region_validation(self) -> None:
        with self.assertRaises(ValueError):
            Region(0, 0, 0, 100)

    def test_compute_visual_overlap(self) -> None:
        # Build a tall synthetic text image and take two overlapping 200px crops (100px overlap = 50%).
        tall = Image.new("RGB", (300, 350), "white")
        draw = ImageDraw.Draw(tall)
        for i in range(15):
            y = 10 + i * 22
            draw.text((20, y), f"row_{i:02d} = some_value_{i * 3}", fill="black")

        prev_img = tall.crop((0, 0, 300, 200))
        curr_overlap = tall.crop((0, 100, 300, 300))
        curr_disjoint = tall.crop((0, 210, 300, 350)).resize((300, 200))

        ratio = compute_visual_overlap(prev_img, curr_overlap)
        self.assertIsNotNone(ratio)
        self.assertAlmostEqual(ratio, 0.5, delta=0.05)
        self.assertIsNone(compute_visual_overlap(prev_img, curr_disjoint))


class TestStitcher(unittest.TestCase):
    def test_stitch_single_and_chunked(self) -> None:
        tall = Image.new("RGB", (320, 460), "white")
        draw = ImageDraw.Draw(tall)
        for i in range(20):
            draw.text((20, 10 + i * 22), f"line_{i:02d}: val={i * 7 + 1}", fill="black")

        f1 = tall.crop((0, 0, 320, 200))
        f2 = tall.crop((0, 120, 320, 320))  # 120px scroll, 80px overlap
        f3 = tall.crop((0, 260, 320, 460))  # 140px scroll, 60px overlap

        self.assertEqual(find_scroll_offset(f1, f2), 120)
        self.assertEqual(find_scroll_offset(f2, f3), 140)

        out_dir = Path(__file__).resolve().parent / "_tmp_stitch"
        try:
            # 1. Unlimited height -> 1 image of exact height 460
            s1 = LongScreenshotStitcher(out_dir, max_height=0)
            s1.add_frame(f1)
            s1.add_frame(f2)
            s1.add_frame(f3)
            paths = s1.finalize()
            self.assertEqual(len(paths), 1)
            with Image.open(paths[0]) as stitched:
                self.assertEqual(stitched.size, (320, 460))
            paths[0].unlink()

            # 2. Chunked max_height=340 -> 2 images with seam overlap
            s2 = LongScreenshotStitcher(out_dir, max_height=340, chunk_overlap_px=40)
            s2.add_frame(f1)
            s2.add_frame(f2)
            s2.add_frame(f3)
            paths2 = s2.finalize()
            self.assertEqual(len(paths2), 2)
            with Image.open(paths2[0]) as p0, Image.open(paths2[1]) as p1:
                self.assertLessEqual(p0.height, 340)
                self.assertLessEqual(p1.height, 340)
                self.assertEqual(p0.height + p1.height - 40, 460)
        finally:
            if out_dir.exists():
                for p in out_dir.glob("*"):
                    p.unlink()
                out_dir.rmdir()


if __name__ == "__main__":
    unittest.main()
