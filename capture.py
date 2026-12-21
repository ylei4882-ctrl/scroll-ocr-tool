"""Auto-scroll and region screenshot capture for remote desktop windows."""

from __future__ import annotations

import ctypes
import json
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
import threading
import time
from typing import Callable

import cv2
import mss
import numpy as np
from PIL import Image

from line_numbers import NumberReader
from stitcher import LongScreenshotStitcher, find_scroll_match, find_scroll_offset


# --- Windows SendInput structures (64-bit safe) ---
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
MOUSEEVENTF_WHEEL = 0x0800

VK_NEXT = 0x22  # PageDown
VK_UP = 0x26
VK_DOWN = 0x28
WHEEL_DELTA = 120

ULONG_PTR = wintypes.WPARAM


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


def _send_input(*inputs: INPUT) -> int:
    arr = (INPUT * len(inputs))(*inputs)
    sent = ctypes.windll.user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
    if sent != len(inputs):
        raise OSError("Windows 未能发送全部按键或鼠标输入，请检查目标窗口权限。")
    return sent


def win_activate(region: Region) -> bool:
    """Activate the window under the selection without synthesizing a click."""
    user = ctypes.windll.user32
    user.WindowFromPoint.argtypes = [wintypes.POINT]
    user.WindowFromPoint.restype = wintypes.HWND
    user.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user.GetAncestor.restype = wintypes.HWND
    user.GetForegroundWindow.restype = wintypes.HWND
    user.SetForegroundWindow.argtypes = [wintypes.HWND]
    child = user.WindowFromPoint(wintypes.POINT(*region.center))
    target = user.GetAncestor(child, 2) if child else None  # GA_ROOT
    if not target:
        return False
    if user.GetForegroundWindow() != target:
        user.SetForegroundWindow(target)
    return user.GetForegroundWindow() == target


def park_pointer(region: Region) -> None:
    """Use an actual monitor, not a bounding rectangle with inter-monitor gaps."""
    user = ctypes.windll.user32
    user.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
    user.MonitorFromPoint.restype = wintypes.HANDLE
    right, bottom = region.left+region.width, region.top+region.height
    x, y = region.wheel_point
    for px, py in ((right+4, y), (x, bottom+4), (region.left-52, y),
                   (x, region.top-52), (right-1, bottom-1)):
        if user.MonitorFromPoint(wintypes.POINT(px, py), 0) and user.SetCursorPos(px, py):
            return


def _send_extended_key(vk_code: int) -> None:
    scan = ctypes.windll.user32.MapVirtualKeyW(vk_code, 0)
    down = INPUT(
        type=INPUT_KEYBOARD,
        union=_INPUT_UNION(
            ki=KEYBDINPUT(
                wVk=vk_code,
                wScan=scan,
                dwFlags=KEYEVENTF_EXTENDEDKEY,
            )
        ),
    )
    up = INPUT(
        type=INPUT_KEYBOARD,
        union=_INPUT_UNION(
            ki=KEYBDINPUT(
                wVk=vk_code,
                wScan=scan,
                dwFlags=KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP,
            )
        ),
    )
    _send_input(down)
    time.sleep(0.03)
    _send_input(up)


def win_press_pagedown() -> None:
    """Send PageDown with hardware scan code and KEYEVENTF_EXTENDEDKEY for RDP/remote clients."""
    _send_extended_key(VK_NEXT)


def win_press_arrow(direction: str, times: int, stop_event: threading.Event | None = None) -> None:
    """Send Up or Down arrow key N times."""
    vk = VK_UP if direction == "up" else VK_DOWN
    for _ in range(max(1, times)):
        if stop_event is not None and stop_event.is_set():
            break
        _send_extended_key(vk)
        time.sleep(0.015)


def win_scroll_wheel(x: int, y: int, notches: int, stop_event: threading.Event | None = None,
                     region: Region | None = None) -> None:
    """Move cursor to (x, y) and send mouse wheel notches (1 notch = 120 WHEEL_DELTA)."""
    if not ctypes.windll.user32.SetCursorPos(int(x), int(y)):
        raise OSError("无法移动到滚动区域。")
    try:
        time.sleep(0.03)
        delta = (WHEEL_DELTA if notches > 0 else -WHEEL_DELTA) & 0xFFFFFFFF
        for _ in range(abs(notches)):
            if stop_event is not None and stop_event.is_set():
                break
            ev = INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(
                mi=MOUSEINPUT(mouseData=delta, dwFlags=MOUSEEVENTF_WHEEL)))
            _send_input(ev)
            time.sleep(0.025)
    finally:
        if region is not None:
            park_pointer(region)


@dataclass(frozen=True)
class Region:
    """Screen capture region in physical pixels."""

    left: int
    top: int
    width: int
    height: int

    def __post_init__(self) -> None:
        if self.width <= 0 or self.height <= 0:
            raise ValueError(f"Region width and height must be positive, got {self.width}x{self.height}")

    def to_mss_dict(self) -> dict[str, int]:
        return {
            "left": self.left,
            "top": self.top,
            "width": self.width,
            "height": self.height,
        }

    @property
    def wheel_point(self) -> tuple[int, int]:
        return self.left + max(0, self.width-4), self.top + self.height*3//4

    @property
    def center(self) -> tuple[int, int]:
        return (self.left + self.width // 2, self.top + self.height // 2)


@dataclass(frozen=True)
class CaptureConfig:
    """Configuration for auto-scroll screenshot capture."""

    region: Region
    output_dir: Path
    scroll_mode: str = "wheel"  # "wheel", "down", or "pagedown"
    wheel_clicks: int = -3
    down_lines: int = 10
    interval_sec: float = 0.8
    max_pages: int = 600
    unchanged_limit: int = 3
    diff_threshold: float = 1.5
    focus_click: bool = True  # Legacy option name. Activation never clicks.
    ensure_overlap: bool = True
    stitch_long: bool = True
    max_long_height: int = 8000
    keep_raw_pages: bool = True


def images_similar(img_a: Image.Image, img_b: Image.Image, threshold: float = 1.5) -> bool:
    """Allow small compression noise and a single blinking cursor, not a changed gutter."""
    if img_a.size != img_b.size:
        return False
    diff = cv2.absdiff(np.asarray(img_a), np.asarray(img_b))
    if max(cv2.mean(diff)) > threshold:
        return False
    # inRange checks all color channels, including low-contrast colored text.
    mask = cv2.bitwise_not(cv2.inRange(diff, (0, 0, 0, 0), (32, 32, 32, 32)))
    _, _, width, height = cv2.boundingRect(mask)
    return width <= 24 and height <= 42


def _cursor_moved(before: Image.Image, after: Image.Image) -> bool:
    """Down may move only Vim's block cursor before the viewport starts scrolling."""
    if before.size != after.size:
        return False
    diff = cv2.absdiff(np.asarray(before), np.asarray(after))
    changes = cv2.bitwise_not(cv2.inRange(diff, (0, 0, 0), (32, 32, 32)))
    rows = np.flatnonzero(cv2.reduce(changes, 1, cv2.REDUCE_MAX).ravel())
    if len(rows) < 2 or len(rows) > 84:
        return False
    # Only two small, vertically separated marks can count as cursor motion.
    split = int(np.argmax(np.diff(rows))) + 1
    if rows[split] - rows[split-1] < 4:
        return False
    for group in (rows[:split], rows[split:]):
        _, _, w, h = cv2.boundingRect(changes[group[0]:group[-1]+1])
        if w > 24 or h > 42:
            return False
    return True


def compute_visual_overlap(
    prev_img: Image.Image,
    curr_img: Image.Image,
    min_corr: float = 0.78,
) -> float | None:
    """Detect whether prev_img's lower text strip appears higher up in curr_img.

    Returns overlap ratio in (0.0, 1.0) if head-to-tail overlap is confirmed, else None.
    """
    scroll_px = find_scroll_offset(prev_img, curr_img, min_corr=min_corr)
    if scroll_px is None:
        return None
    h = prev_img.height
    return min(1.0, (h - scroll_px) / float(h))


@dataclass(frozen=True)
class CaptureResult:
    """Result of a capture run, including why scrolling stopped."""

    paths: list[Path]
    stop_reason: str
    gap_pages: int = 0
    frames_captured: int = 0
    images_dir: Path | None = None


class ScrollCapturer:
    """Captures a screen region while automatically scrolling until EOF or stopped."""

    def __init__(self, config: CaptureConfig) -> None:
        self.config = config
        self.reader = NumberReader()
        self._step = self._initial_step()

    def _initial_step(self) -> int:
        if self.config.scroll_mode == "wheel":
            return abs(self.config.wheel_clicks)
        return self.config.down_lines if self.config.scroll_mode == "down" else 1

    def _trigger_scroll(self, stop_event: threading.Event) -> None:
        if self.config.scroll_mode == "wheel":
            win_scroll_wheel(*self.config.region.wheel_point, -self._step, stop_event, self.config.region)
        elif self.config.scroll_mode == "down":
            win_press_arrow("down", self._step, stop_event)
        else:
            win_press_pagedown()

    def _scroll_back_half(self, stop_event: threading.Event) -> None:
        # Undo only part of the remaining movement. Keep the smaller step thereafter.
        back = self._step // 2
        if not back:
            return
        self._step -= back
        if self.config.scroll_mode == "wheel":
            win_scroll_wheel(*self.config.region.wheel_point, back, stop_event, self.config.region)
        elif self.config.scroll_mode == "down":
            win_press_arrow("up", back, stop_event)

    def _stable_frame(self, sct, stop_event: threading.Event) -> Image.Image | None:
        anchor = None
        count = 0
        for attempt in range(15):
            if stop_event.is_set() or (attempt and stop_event.wait(.15)):
                return None
            raw = sct.grab(self.config.region.to_mss_dict())
            image = Image.frombytes("RGB", raw.size, raw.rgb)
            if anchor is None or not images_similar(anchor, image, self.config.diff_threshold):
                anchor = image
                count = 1
            else:
                count += 1
                if count == 3:
                    return image
        return None

    def _next_frame(self, sct, stop_event, previous, status):
        """Wait without issuing another forward scroll until this step is resolved."""
        retries = 0
        reread = False
        unchanged = 0
        candidate = None
        cursor_frame = previous
        cursor_steps = 0
        slow_retry = False
        unstable = 0
        while not stop_event.is_set():
            image = self._stable_frame(sct, stop_event)
            if image is None:
                if not stop_event.is_set() and self.reader.keys is not None and unstable < 2:
                    unstable += 1
                    status("远端仍在刷新，保持当前页重截…")
                    if stop_event.wait(.4):
                        break
                    continue
                return candidate, None, "user_stopped" if stop_event.is_set() else "unstable"
            if previous is None:
                return image, None, ""
            if (self.config.scroll_mode == "down" and candidate is None
                    and cursor_steps < 8 and _cursor_moved(cursor_frame, image)):
                # Never feed a stationary viewport into the seam matcher.
                cursor_steps += 1
                cursor_frame = image
                status("方向键只移动了光标，等待正文滚动…")
                if not stop_event.is_set():
                    self._trigger_scroll(stop_event)
                if stop_event.wait(self.config.interval_sec):
                    break
                continue
            if images_similar(cursor_frame, image, self.config.diff_threshold):
                unchanged += 1
                if unchanged >= self.config.unchanged_limit:
                    if (retries and not slow_retry and self.reader.keys is not None
                            and self.config.ensure_overlap and not stop_event.is_set()):
                        # A rollback may have returned to the exact previous screen.
                        # Try one smaller forward step, never repeat the failed step.
                        slow_retry = True
                        self._step = 1
                        unchanged = 0
                        reread = False
                        status("已回到上一屏，改用最小步长自动补截…")
                        self._trigger_scroll(stop_event)
                        if stop_event.wait(self.config.interval_sec):
                            break
                        continue
                    return candidate, None, "no_progress" if candidate is not None else "eof"
                status(f"等待远端画面变化（{unchanged}/{self.config.unchanged_limit}）…")
            else:
                unchanged = 0
                candidate = image
                if not (self.config.ensure_overlap or self.config.stitch_long):
                    return image, None, ""
                match = find_scroll_match(previous, image, reader=self.reader)
                if match is not None:
                    if (self.config.ensure_overlap and self._step > 1
                            and match[0]-match[1] > .55*image.height):
                        self._step = max(1, self._step//2)
                        status("本屏跨度较大，后续自动减小滚动步长。")
                    return image, match, ""
                if not reread:
                    status("接缝不一致，原位等待远端刷新后重截…")
                    reread = True
                elif self.config.ensure_overlap and self._step > 1 and retries < 3:
                    retries += 1
                    status(f"重叠不足或画面错位，缩小步长回滚补截（{retries}/3）…")
                    self._scroll_back_half(stop_event)
                    reread = False
                else:
                    return image, None, "unverified"
            if stop_event.wait(self.config.interval_sec):
                break
        return None, None, "user_stopped"

    def run(
        self,
        stop_event: threading.Event,
        on_page: Callable[[int, float | None], None] | None = None,
        on_status: Callable[[str], None] | None = None,
    ) -> CaptureResult:
        """Execute capture loop and return CaptureResult with saved paths and stop reason."""
        save_raw = (not self.config.stitch_long) or self.config.keep_raw_pages
        screenshots_dir = self.config.output_dir / "screenshots"
        if save_raw:
            screenshots_dir.mkdir(parents=True, exist_ok=True)

        long_dir = self.config.output_dir / "long_images"
        stitcher = (
            LongScreenshotStitcher(output_dir=long_dir, max_height=self.config.max_long_height)
            if self.config.stitch_long
            else None
        )

        saved_paths: list[Path] = []
        frames_captured = 0
        offsets = []
        ranges = {}
        self.reader = NumberReader()
        top = 0
        prev_img: Image.Image | None = None
        self._step = self._initial_step()
        status = on_status or (lambda message: None)
        reason = "user_stopped"
        review = self.config.output_dir / "review"
        if not self.config.focus_click and not stop_event.is_set():
            # Even with automatic activation disabled, clear the first frame.
            cursor = wintypes.POINT()
            if ctypes.windll.user32.GetCursorPos(ctypes.byref(cursor)):
                r = self.config.region
                if r.left <= cursor.x < r.left+r.width and r.top <= cursor.y < r.top+r.height:
                    park_pointer(r)
        if self.config.focus_click and not stop_event.is_set():
            active = win_activate(self.config.region)
            if not active and self.config.scroll_mode != "wheel":
                raise OSError("目标窗口未获得焦点，已阻止向其他窗口发送按键。")
            park_pointer(self.config.region)
            if stop_event.wait(.4):
                return CaptureResult([], reason, images_dir=long_dir if stitcher else screenshots_dir)

        try:
            with mss.mss() as sct:
                for index in range(self.config.max_pages):
                    if stop_event.is_set():
                        break
                    if index:
                        self._trigger_scroll(stop_event)
                        if stop_event.wait(self.config.interval_sec):
                            break
                    image, match, reason = self._next_frame(sct, stop_event, prev_img, status)
                    if stop_event.is_set():
                        reason = "user_stopped"
                        break
                    if reason:
                        if prev_img is not None and reason in ("unverified", "no_progress", "unstable"):
                            review.mkdir(parents=True, exist_ok=True)
                            prev_img.save(review / "last_accepted.png")
                            if image is not None:
                                image.save(review / "rejected.png")
                        break
                    overlap = 1 - (match[0] - match[1]) / image.height if match else None
                    if stitcher:
                        stitcher.add_frame(image, known_match=match)
                        if match:
                            top += match[0] - match[1]
                        offsets.append(top)
                    frames_captured += 1
                    rows = self.reader.read(image)
                    if rows:
                        ranges[f"page_{frames_captured:04d}.png"] = [rows.first, rows.last]
                    if save_raw:
                        path = screenshots_dir / f"page_{frames_captured:04d}.png"
                        image.save(path, compress_level=3)
                        saved_paths.append(path)
                    prev_img = image
                    if on_page:
                        on_page(frames_captured, overlap)
                    reason = "user_stopped" if stop_event.is_set() else "max_pages"
        finally:
            if stitcher:
                saved_paths = stitcher.finalize()

        if frames_captured:
            # Both offsets refer to the same vertical axis, before chunking.
            # A page range is approximate near Vim's clipped bottom row.
            trace = {"stop_reason": reason, "frames_captured": frames_captured}
            if ranges:
                trace["line_ranges"] = ranges
            if stitcher and save_raw:
                stride = stitcher.max_height - stitcher.chunk_overlap_px
                trace["long_top_y"] = {p.name: i*stride for i, p in enumerate(saved_paths)}
                trace["page_top_y"] = {f"page_{i:04d}.png": y for i, y in enumerate(offsets, 1)}
                trace["page_height"] = self.config.region.height
            (self.config.output_dir / "capture.json").write_text(
                json.dumps(trace, indent=2), encoding="utf-8")
        return CaptureResult(saved_paths, reason, frames_captured=frames_captured,
                             images_dir=long_dir if stitcher else screenshots_dir)
