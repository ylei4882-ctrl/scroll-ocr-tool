"""Pixel-accurate scrolling screenshot stitcher using OpenCV template matching."""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

import cv2
import numpy as np
from PIL import Image


def find_scroll_match(
    prev_img: Image.Image,
    curr_img: Image.Image,
    min_corr: float = 0.78,
) -> tuple[int, int] | None:
    """Return (prev_y, curr_y) where prev_img[prev_y:] aligns with curr_img[curr_y:].

    The downward scroll distance is `scroll_px = prev_y - curr_y` (with `2 < scroll_px < height`).
    Checks strips around 76% and 66% first (safely above vim's bottom '@' wrap markers),
    then falls back to 84% (for large scroll steps up to ~85% of viewport) and 52%.
    """
    if prev_img.size != curr_img.size:
        return None
    w, h = prev_img.size
    if h < 80 or w < 40:
        return None

    prev_gray = np.asarray(prev_img.convert("L"), dtype=np.uint8)
    curr_gray = np.asarray(curr_img.convert("L"), dtype=np.uint8)

    # Trim 3% horizontal margins to avoid scrollbar/window-border artifacts.
    x0 = max(0, int(w * 0.03))
    x1 = min(w, int(w * 0.97))
    strip_h = max(24, int(h * 0.10))
    search_region = curr_gray[:, x0:x1]

    for ratio in (0.76, 0.66, 0.84, 0.52):
        y0 = int(h * ratio)
        y1 = min(int(h * 0.96), y0 + strip_h)
        if y1 - y0 < 20:
            continue
        tpl = prev_gray[y0:y1, x0:x1]
        if float(np.std(tpl)) < 5.0:
            continue

        res = cv2.matchTemplate(search_region, tpl, cv2.TM_CCOEFF_NORMED)
        _min_val, max_val, _min_loc, max_loc = cv2.minMaxLoc(res)
        if max_val < min_corr:
            continue

        match_y = int(max_loc[1])
        scroll_px = y0 - match_y
        if 2 < scroll_px < h:
            return (y0, match_y)

    return None


def find_scroll_offset(
    prev_img: Image.Image,
    curr_img: Image.Image,
    min_corr: float = 0.78,
) -> int | None:
    """Return downward scroll distance in pixels (0 < scroll_px < height), or None if no overlap."""
    match = find_scroll_match(prev_img, curr_img, min_corr=min_corr)
    if match is None:
        return None
    prev_y, curr_y = match
    return prev_y - curr_y


class LongScreenshotStitcher:
    """Incrementally stitches scrolling frames into seamless long PNG(s) with optional height limit.

    Uses a pending-frame seam strategy: each frame's bottom margin (which in vim/editors may hold
    '@' placeholders or clipped lines) is replaced by the cleaner upper portion of the next frame.
    """

    def __init__(
        self,
        output_dir: Path,
        max_height: int = 8000,
        chunk_overlap_px: int = 80,
    ) -> None:
        self.output_dir = output_dir
        self.max_height = max(0, int(max_height))
        self.chunk_overlap_px = max(0, int(chunk_overlap_px))
        if self.max_height:
            self.chunk_overlap_px = min(self.chunk_overlap_px, self.max_height // 2)

        self._pending_img: Image.Image | None = None
        self._pending_start_y = 0
        self._strips: list[Image.Image] = []
        self._current_height = 0
        self._saved_paths: list[Path] = []
        self._width = 0

    @property
    def saved_paths(self) -> list[Path]:
        return list(self._saved_paths)

    def _flush_chunk(self) -> Image.Image | None:
        """Save buffered strips as long_XXXX.png and return a small tail strip for seam continuity."""
        if not self._strips:
            return None
        self.output_dir.mkdir(parents=True, exist_ok=True)
        canvas = Image.new("RGB", (self._width, self._current_height))
        y = 0
        for strip in self._strips:
            canvas.paste(strip, (0, y))
            y += strip.height

        out_path = self.output_dir / f"long_{len(self._saved_paths) + 1:04d}.png"
        canvas.save(out_path)
        self._saved_paths.append(out_path)

        tail: Image.Image | None = None
        if self.chunk_overlap_px > 0 and canvas.height > self.chunk_overlap_px:
            tail = canvas.crop((0, canvas.height - self.chunk_overlap_px, canvas.width, canvas.height))

        self._strips = []
        self._current_height = 0
        return tail

    def _append_strip(self, strip: Image.Image) -> None:
        offset = 0
        while offset < strip.height:
            if self.max_height and self._current_height == self.max_height:
                tail = self._flush_chunk()
                if tail is not None:
                    self._strips.append(tail)
                    self._current_height = tail.height

            end = strip.height
            if self.max_height:
                end = min(end, offset + self.max_height - self._current_height)
            self._strips.append(strip.crop((0, offset, strip.width, end)))
            self._current_height += end - offset
            offset = end

    def add_frame(
        self,
        curr_img: Image.Image,
        known_match: tuple[int, int] | None = None,
    ) -> tuple[float | None, int]:
        """Add a captured frame; returns (overlap_ratio_or_None, scroll_pixels)."""
        w, h = curr_img.size
        if self._pending_img is None:
            self._width = w
            self._pending_img = curr_img.copy()
            self._pending_start_y = 0
            return None, h

        match = known_match if known_match is not None else find_scroll_match(self._pending_img, curr_img)
        if match is not None:
            prev_y, curr_y = match
            scroll_px = prev_y - curr_y
            if 0 < scroll_px < h:
                # Commit the clean middle of pending_img up to prev_y (discarding bottom '@' or clipped rows).
                if prev_y > self._pending_start_y:
                    self._append_strip(self._pending_img.crop((0, self._pending_start_y, w, prev_y)))
                    self._pending_start_y = curr_y
                else:
                    # Extremely small scroll where seam falls above pending_start_y: advance start_y proportionally.
                    self._pending_start_y = max(0, self._pending_start_y - scroll_px)
                self._pending_img = curr_img.copy()
                overlap_ratio = (h - scroll_px) / float(h)
                return overlap_ratio, scroll_px

        # No overlap detected: commit entire pending_img and start fresh on curr_img.
        self._append_strip(self._pending_img.crop((0, self._pending_start_y, w, h)))
        self._pending_img = curr_img.copy()
        self._pending_start_y = 0
        return None, h

    def finalize(self) -> list[Path]:
        """Commit the final pending frame, flush remaining strips, and return all saved paths."""
        if self._pending_img is not None:
            w, h = self._pending_img.size
            if self._pending_start_y < h:
                self._append_strip(self._pending_img.crop((0, self._pending_start_y, w, h)))
            self._pending_img = None
            self._pending_start_y = 0
        self._flush_chunk()
        return list(self._saved_paths)


def stitch_existing_images(
    image_paths: Sequence[Path],
    output_dir: Path,
    max_height: int = 8000,
) -> list[Path]:
    """Stitch an existing ordered list of screenshot files into long PNG(s)."""
    stitcher = LongScreenshotStitcher(output_dir=output_dir, max_height=max_height)
    for path in image_paths:
        with Image.open(path) as img:
            stitcher.add_frame(img.convert("RGB"))
    return stitcher.finalize()
