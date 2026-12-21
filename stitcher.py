"""Pixel-accurate scrolling screenshot stitcher using OpenCV template matching."""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

import cv2
import numpy as np
from PIL import Image

from line_numbers import NumberReader, gutter_shift


def _strips(gray: np.ndarray) -> np.ndarray:
    # Preserve every scan line and the number gutter. Shrink only horizontally.
    h, w = gray.shape
    return cv2.resize(gray, (min(w, 560), h), interpolation=cv2.INTER_AREA)


def _verified_seam(before, after, shift, *, labels=False):
    """Check the full common text, including both margins, before choosing a cut."""
    h, w = before.shape
    overlap = h - shift
    # Vim can substitute '@' for an entire wrapped last line. Exclude a limited
    # bottom band, but never omit most of the overlap on small test viewports.
    start = max(1, h // 100)
    end = overlap - min(round(h * .16), overlap // 3)
    if end - start < (22 if labels else max(30, h // 6)):
        return None
    old = before[start+shift:end+shift]
    new = after[start:end]
    # Quick rejection for repeated template strips with unrelated surroundings.
    if np.mean(cv2.absdiff(old[::3, ::3].copy(), new[::3, ::3].copy())) > 3.0:
        return None
    delta = cv2.absdiff(old, new)
    changed = cv2.threshold(delta, 48, 255, cv2.THRESH_BINARY)[1]
    if cv2.countNonZero(changed) > .006 * delta.size:
        return None
    # A wrong offset may differ only in the line numbers. A torn rectangle can
    # also be almost invisible in the whole-screen mean on a wide display.
    gutter = changed[:, :max(8, w//40)]
    if cv2.countNonZero(gutter) > max(12, .004 * gutter.size):
        return None
    cells = cv2.resize(changed, (max(1, w//64), max(1, len(delta)//40)),
                       interpolation=cv2.INTER_AREA)
    if np.count_nonzero(cells > 15) > 1 or cells.max() > 62:
        return None
    # Favor a blank line inside the verified overlap over a fixed cut through text.
    lo = len(new) // 4
    hi = len(new) - lo
    area = new[lo-1:hi+1]
    ink = cv2.reduce(cv2.absdiff(area, int(np.median(area[::8, ::8]))),
                     1, cv2.REDUCE_AVG, dtype=cv2.CV_32F).ravel()
    scores = ink[1:-1] + ink[:-2] + ink[2:]
    scores += np.abs(np.arange(len(scores))-len(scores)/2) / len(scores)
    y = start + lo + int(np.argmin(scores))
    return y + shift, y


def _number_seam(before, after, old, new):
    """Resolve wrapped rows by their logical numbers and measured screen positions."""
    if new.first > old.last+1 or new.first < old.first or new.last < old.last:
        return None
    h, w = before.shape
    pitch = old.pitch
    if new.first == old.last+1:
        # Adjacent screens, no duplicate number. Require complete terminal cells
        # at both edges, no continuation above the first new number, and a
        # clean old bottom. Remove Vim's trailing @ filler, never a wrapped row.
        end = old.start(old.last)
        start = new.start(new.first)
        if start > pitch//2 or len(old.positions) < 3 or len(new.positions) < 3:
            return None
        bg = int(np.median(before[::12, ::12]))
        body = before[:, old.right:max(old.right+1, w-w//50)]
        def ink(a):
            return cv2.countNonZero(cv2.threshold(cv2.absdiff(a, bg), 45, 255, cv2.THRESH_BINARY)[1])
        if ink(after[start:start+1, old.right:w-w//50]) > w//6:
            return None
        if h-end < pitch-2:
            return None
        end = min(h, end+pitch)
        while end+pitch <= h+2:
            bottom = min(h, end+pitch)
            if not ink(body[end:bottom]):
                break
            end = bottom
        if end < h and ink(body[end:]) > 10:
            return None
        if end == h and start <= 2 and h % pitch == 0:
            # Exactly framed cells can have descenders touching the last row.
            start = 0
        elif end == h and ink(body[-1:]) > w//100:
            return None
        return end, start

    shared = sorted(old.positions.keys() & new.positions.keys())
    if not shared:
        return None
    shifts = [old.positions[k]-new.positions[k] for k in shared]
    shift = int(np.median(shifts))
    if shift <= 2 or any(abs(s-shift) > 1 for s in shifts):
        return None
    # Compare text as well as labels. Ignore the top window border and the
    # placeholder zone below the last shared record, not either side margin.
    lo = max(new.start(shared[0]), 1)
    hi = min(h-shift, new.start(shared[-1])+pitch)
    if hi-lo < pitch*.8:
        return None
    delta = cv2.absdiff(before[shift+lo:shift+hi], after[lo:hi])
    mask = cv2.threshold(delta, 48, 255, cv2.THRESH_BINARY)[1]
    # A moving block cursor can change one cell in each frame. Reject wider
    # stale rectangles, including damage confined to the right of the screen.
    if cv2.countNonZero(mask) > .006*mask.size + 2*pitch*pitch:
        return None
    dense = cv2.resize(mask, (max(1, w//pitch), max(1, len(mask)//pitch)),
                       interpolation=cv2.INTER_AREA)
    if np.count_nonzero(dense > 30) > 4 or dense.max() > 210:
        return None
    if not np.any(before[shift+lo:shift+hi, old.right:] != np.median(before[::16, ::16])) and len(shared) < 2:
        return None
    y = new.start(shared[len(shared)//2])
    return y+shift, y


def find_scroll_match(
    prev_img: Image.Image,
    curr_img: Image.Image,
    min_corr: float = 0.78,
    reader: NumberReader | None = None,
) -> tuple[int, int] | None:
    """Accept only one downward displacement supported by multiple text strips."""
    if prev_img.size != curr_img.size:
        return None
    w, h = prev_img.size
    if h < 80 or w < 40:
        return None
    before = np.asarray(prev_img.convert("L"))
    after = np.asarray(curr_img.convert("L"))
    reader = reader or NumberReader()
    old = reader.read(prev_img)
    new = reader.read(curr_img)
    if old and reader.discontinuous:
        return None
    if old and new:
        return _number_seam(before, after, old, new)
    shift = gutter_shift(prev_img, curr_img)
    if shift is not None:
        seam = _verified_seam(before, after, shift, labels=True)
        if seam is not None:
            return seam
    a, b = _strips(before), _strips(after)
    # Two or more strips from the new top must agree. Retain secondary peaks:
    # choosing the first maximum alone loses rows when adjacent records repeat.
    limit = int(.70*h)
    strip_h = max(12, h//14)
    votes = np.zeros(limit+1, np.int32)
    scores = np.zeros(limit+1, np.float64)
    for start in (max(1, h//100), max(1, h//100)+strip_h, max(1, h//100)+2*strip_h):
        tpl = b[start:start+strip_h]
        if np.std(tpl) < 4:
            continue
        corr = cv2.matchTemplate(a[start:start+limit+strip_h], tpl, cv2.TM_CCOEFF_NORMED).ravel()
        votes += corr >= min_corr
        scores += corr
    peaks = np.flatnonzero(votes >= 2)
    peaks = peaks[np.argsort(-scores[peaks])]
    match = None
    if len(peaks) > 64:
        return None  # Insufficient unique visual information.
    for offset in peaks:
        shift = int(offset)
        seam = _verified_seam(before, after, shift)
        if seam is None:
            continue
        if shift <= 2 or match is not None:
            return None  # stationary or ambiguous, never guess a larger scroll
        match = seam
    return match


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
        self._reader = NumberReader()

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

        match = known_match if known_match is not None else find_scroll_match(
            self._pending_img, curr_img, reader=self._reader)
        if (match is None or curr_img.size != self._pending_img.size
                or not 0 <= match[1] < match[0] <= h):
            raise ValueError("无法确认两屏的连续性，已拒绝拼接。")
        prev_y, curr_y = match
        scroll_px = prev_y - curr_y
        if prev_y > self._pending_start_y:
            self._append_strip(self._pending_img.crop((0, self._pending_start_y, w, prev_y)))
            self._pending_start_y = curr_y
        else:
            # This seam falls above data already written to the previous chunk.
            self._pending_start_y -= scroll_px
        self._pending_img = curr_img.copy()
        return (h - scroll_px) / h, scroll_px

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
