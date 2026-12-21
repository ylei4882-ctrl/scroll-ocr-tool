"""Local offline OCR engine and line reconstruction using RapidOCR."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
import os
from pathlib import Path
import statistics
import threading
from typing import Any, Callable, Sequence

from PIL import Image


@dataclass(frozen=True)
class TextBox:
    """Normalized OCR bounding box and recognized text."""

    x_left: float
    x_right: float
    y_center: float
    height: float
    text: str


def _parse_ocr_items(raw_items: Sequence[Any] | None) -> list[TextBox]:
    if not raw_items:
        return []
    boxes: list[TextBox] = []
    for item in raw_items:
        if not item or len(item) < 2:
            continue
        pts, text = item[0], str(item[1])
        if not text:
            continue
        xs = [float(p[0]) for p in pts]
        ys = [float(p[1]) for p in pts]
        x_left = min(xs)
        x_right = max(xs)
        y_top = min(ys)
        y_bottom = max(ys)
        height = max(1.0, y_bottom - y_top)
        y_center = (y_top + y_bottom) / 2.0
        boxes.append(TextBox(x_left=x_left, x_right=x_right, y_center=y_center, height=height, text=text))
    return boxes


def _estimate_char_width(boxes: list[TextBox]) -> float:
    widths = [
        (b.x_right - b.x_left) / len(b.text)
        for b in boxes
        if len(b.text) > 0 and b.x_right > b.x_left
    ]
    if not widths:
        return 8.0
    return max(4.0, statistics.median(widths))


def reconstruct_lines(raw_items: Sequence[Any] | None, line_tol_ratio: float = 0.55) -> list[str]:
    """Group OCR boxes into ordered text lines, preserving approximate spacing."""
    return _lines_from_boxes(_parse_ocr_items(raw_items), line_tol_ratio)


def _lines_from_boxes(boxes: list[TextBox], line_tol_ratio: float = 0.55) -> list[str]:
    if not boxes:
        return []

    median_height = statistics.median(b.height for b in boxes)
    y_tol = max(4.0, median_height * line_tol_ratio)
    char_width = _estimate_char_width(boxes)
    min_left = min(b.x_left for b in boxes)

    boxes_sorted = sorted(boxes, key=lambda b: b.y_center)
    groups: list[list[TextBox]] = []
    current_group: list[TextBox] = [boxes_sorted[0]]
    current_y = boxes_sorted[0].y_center

    for box in boxes_sorted[1:]:
        if abs(box.y_center - current_y) <= y_tol:
            current_group.append(box)
            current_y = sum(b.y_center for b in current_group) / len(current_group)
        else:
            groups.append(current_group)
            current_group = [box]
            current_y = box.y_center
    groups.append(current_group)

    lines: list[str] = []
    for group in groups:
        group.sort(key=lambda b: b.x_left)
        parts: list[str] = []
        leading_spaces = int(round(max(0.0, group[0].x_left - min_left) / char_width))
        if leading_spaces >= 2:
            parts.append(" " * leading_spaces)

        prev_right: float | None = None
        for box in group:
            if prev_right is not None:
                gap = box.x_left - prev_right
                spaces = max(1, int(round(gap / char_width))) if gap > char_width * 0.4 else 0
                if spaces > 0:
                    parts.append(" " * spaces)
            parts.append(box.text)
            prev_right = box.x_right

        line_text = "".join(parts).rstrip()
        if line_text:
            lines.append(line_text)
    return lines


class OcrEngine:
    """Lazy-loaded, thread-safe local RapidOCR wrapper (angle classifier disabled for speed)."""

    def __init__(self) -> None:
        self._local = threading.local()

    def _get_engine(self) -> Any:
        engine = getattr(self._local, "engine", None)
        if engine is None:
            from rapidocr_onnxruntime import RapidOCR

            # Each worker owns a session. Avoid creating an all-core thread pool per model.
            engine = RapidOCR(use_cls=False, intra_op_num_threads=min(4, os.cpu_count() or 1),
                              inter_op_num_threads=1)
            self._local.engine = engine
        return engine

    def recognize_image(
        self,
        image_path: Path,
        crop_top_px: int = 0,
        stop_event: threading.Event | None = None,
    ) -> list[str]:
        """Recognize overlapping tiles before RapidOCR can downscale an entire long image."""
        if stop_event is not None and stop_event.is_set():
            return []
        engine = self._get_engine()
        with Image.open(image_path) as img:
            w, h = img.size
            start = crop_top_px if 0 < crop_top_px < h - 40 else 0
            # Keep short images intact. For tall inputs each band owns its center,
            # with extra context above and below for the text detector.
            band_height = 1800 if h - start > 2000 else h - start
            boxes: list[TextBox] = []
            for y in range(start, h, band_height):
                if stop_event is not None and stop_event.is_set():
                    return []
                end = min(h, y + band_height)
                top = max(start, y - 96)
                bottom = min(h, end + 96)
                with img.crop((0, top, w, bottom)) as tile:
                    items, _ = engine(tile)
                for box in _parse_ocr_items(items):
                    center = top + box.y_center
                    if y <= center < end:
                        boxes.append(replace(box, y_center=center))
        return _lines_from_boxes(boxes)

    def recognize_images(
        self,
        image_paths: Sequence[Path],
        stop_event: threading.Event | None = None,
        on_progress: Callable[[int, int, Path], None] | None = None,
        crop_tops: Sequence[int] | None = None,
        max_workers: int | None = None,
    ) -> list[list[str]]:
        """Run OCR on multiple images concurrently while preserving page order."""
        total = len(image_paths)
        if total == 0:
            return []

        workers = max_workers or min(3, max(1, (os.cpu_count() or 2) // 4))
        tops = list(crop_tops) if crop_tops is not None else [0] * total
        results: list[list[str]] = [[] for _ in range(total)]
        completed = 0

        def worker(idx: int, path: Path, top_px: int) -> tuple[int, list[str]]:
            if stop_event is not None and stop_event.is_set():
                return idx, []
            return idx, self.recognize_image(path, crop_top_px=top_px, stop_event=stop_event)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(worker, i, path, tops[i])
                for i, path in enumerate(image_paths)
            ]
            for fut in as_completed(futures):
                if stop_event is not None and stop_event.is_set():
                    for pending in futures:
                        pending.cancel()
                    return []
                idx, lines = fut.result()
                results[idx] = lines
                completed += 1
                if on_progress:
                    on_progress(completed, total, image_paths[idx])
        return results
