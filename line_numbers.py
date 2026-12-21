"""Self-calibrate the Vim line-number gutter. Never transcribe the text area."""
from __future__ import annotations

from dataclasses import dataclass
import cv2
import numpy as np
from PIL import Image


def _spans(mask):
    return np.flatnonzero(np.diff(np.r_[0, mask, 0])).reshape(-1, 2)


@dataclass
class NumberRows:
    # y is the top of the digit ink, not the top of its terminal cell.
    positions: dict[int, int]
    pitch: int
    height: int
    right: int

    @property
    def first(self):
        return min(self.positions)

    @property
    def last(self):
        return max(self.positions)

    def start(self, number):
        return max(0, self.positions[number] - (self.pitch - self.height)//2)


def _mask(image):
    width = min(image.width, max(100, min(260, image.width//5)))
    a = np.asarray(image.crop((0, 0, width, image.height)).convert("L"))
    bg = int(np.median(a))
    delta = cv2.absdiff(a, bg)
    # Ignore a captured border and static vertical rails.
    delta[(delta > 44).mean(axis=1) > .85] = 0
    delta[:, (delta > 44).mean(axis=0) > .95] = 0
    return delta


def _digits(mask):
    for y, end in _spans(mask.any(axis=1)):
        if end-y < 6 or end-y > 80:
            continue
        band = mask[y:end]
        parts = [(x, r) for x, r in _spans(band.any(axis=0)) if r-x >= 2]
        if not parts or len(parts) > 7:
            continue
        tiles = [cv2.resize(band[:, x:r].astype(np.float32), (14, 20),
                            interpolation=cv2.INTER_AREA) for x, r in parts]
        yield int(y), int(end-y), tiles


def gutter_shift(first, second):
    """When starting mid-file, align unique number shapes without guessing digits."""
    a, b = _mask(first), _mask(second)
    if a.shape != b.shape:
        return None
    for left, right in _spans(np.maximum(a, b).max(axis=0) < 55):
        if left < 8 or right-left < 6:
            continue
        cut = int((left+right)//2)
        def labels(image):
            rows = list(_digits(image[:, :cut] > 65))
            if len(rows) < 3 or len({len(tiles) for _, _, tiles in rows}) > 2:
                return {}
            labels = {}
            for y, _, tiles in rows:
                key = np.packbits(np.stack(tiles) > .5).tobytes()
                labels[key] = None if key in labels else y
            return labels
        older, newer = labels(a), labels(b)
        shifts = [older[k]-newer[k] for k in older.keys() & newer.keys()
                  if older[k] is not None and newer[k] is not None]
        if len(shifts) >= 2 and len(set(shifts)) == 1 and shifts[0] > 2:
            return shifts[0]
    return None


class NumberReader:
    """Learn digits from a consecutive 1..10 at the start of a capture."""

    def __init__(self):
        self.keys = None
        self.discontinuous = False
        self.pitch = self.right = self.height = self.threshold = 0

    def _learn(self, delta):
        # Locate a vertical space between numbers and text. Color intensity
        # excludes dimmer bottom '@' placeholders on a typical Vim screen.
        peak = int(np.percentile(delta[:, :min(90, delta.shape[1])], 99.8))
        for threshold in (max(45, int(peak*.55)), 55):
            mask = delta > threshold
            gaps = _spans((mask.sum(axis=0) <= 1))
            for left, right in gaps:
                if left < 8 or right-left < 5:
                    continue
                cut = int((left+right)//2)
                samples = list(_digits(mask[:, :cut]))
                if len(samples) < 10:
                    continue
                ys, sizes, digits = zip(*samples[:10])
                if [len(k) for k in digits] != [1]*9+[2]:
                    continue
                height = int(np.median(sizes))
                if max(abs(np.array(sizes)-height)) > max(2, height*.15):
                    continue
                keys = np.stack([digits[9][1]] + [k[0] for k in digits[:9]])
                dist = ((keys[:, None]-keys[None])**2).mean(axis=(2, 3))
                if np.min(dist+np.eye(10)) < .025:
                    continue
                if np.mean((keys[1]-digits[9][0])**2) > .09:
                    continue
                steps = np.diff(ys)
                possible = [p for p in range(height+1, int(height*2.3)+1)
                            if np.all(np.abs(steps-np.rint(steps/p)*p) <= 1)]
                if not possible:
                    continue
                self.pitch = min(possible, key=lambda p: (
                    np.abs(steps-np.rint(steps/p)*p).sum(), abs(p-height*1.6)))
                self.height, self.threshold = height, threshold
                self.keys, self.right = keys, cut
                return

    def read(self, image: Image.Image) -> NumberRows | None:
        self.discontinuous = False
        delta = _mask(image)
        if self.keys is None:
            self._learn(delta)
        if self.keys is None:
            return None
        positions = {}
        for y, height, tiles in _digits(delta[:, :self.right] > self.threshold):
            if abs(height-self.height) > max(2, self.height*.15):
                continue
            word = 0
            for tile in tiles:
                errors = ((self.keys-tile)**2).mean(axis=(1, 2))
                first, second = np.argsort(errors)[:2]
                if errors[first] > .145 or errors[second]-errors[first] < .012:
                    return None
                word = word*10 + int(first)
            if not word:
                return None
            if positions and word != next(reversed(positions))+1:
                self.discontinuous = True
                return None
            positions[word] = y
        if len(positions) < 2:
            return None
        return NumberRows(positions, self.pitch, self.height, self.right)
