"""Auto-scroll and region screenshot capture for remote desktop windows."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
import threading
import time
from typing import Callable

import mss
import numpy as np
from PIL import Image

from stitcher import LongScreenshotStitcher, find_scroll_match, find_scroll_offset


# --- Windows SendInput structures (64-bit safe) ---
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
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


def win_click(x: int, y: int) -> None:
    """Move cursor to physical (x, y) and perform a left click via SendInput."""
    ctypes.windll.user32.SetCursorPos(int(x), int(y))
    time.sleep(0.03)
    down = INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTDOWN)))
    up = INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTUP)))
    _send_input(down, up)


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


def win_scroll_wheel(x: int, y: int, notches: int, stop_event: threading.Event | None = None) -> None:
    """Move cursor to (x, y) and send mouse wheel notches (1 notch = 120 WHEEL_DELTA)."""
    ctypes.windll.user32.SetCursorPos(int(x), int(y))
    time.sleep(0.03)
    step_dir = 1 if notches > 0 else -1
    for _ in range(abs(notches)):
        if stop_event is not None and stop_event.is_set():
            break
        # mouseData is DWORD (unsigned 32-bit); mask signed delta to 32 bits.
        delta = (step_dir * WHEEL_DELTA) & 0xFFFFFFFF
        ev = INPUT(
            type=INPUT_MOUSE,
            union=_INPUT_UNION(mi=MOUSEINPUT(mouseData=delta, dwFlags=MOUSEEVENTF_WHEEL)),
        )
        _send_input(ev)
        time.sleep(0.025)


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
    def center(self) -> tuple[int, int]:
        return (self.left + self.width // 2, self.top + self.height // 2)


@dataclass(frozen=True)
class CaptureConfig:
    """Configuration for auto-scroll screenshot capture."""

    region: Region
    output_dir: Path
    scroll_mode: str = "wheel"  # "wheel", "down", or "pagedown"
    wheel_clicks: int = -6
    down_lines: int = 25
    interval_sec: float = 0.8
    max_pages: int = 300
    unchanged_limit: int = 3
    diff_threshold: float = 1.5
    focus_click: bool = True
    ensure_overlap: bool = True
    stitch_long: bool = True
    max_long_height: int = 8000
    keep_raw_pages: bool = False


def images_similar(img_a: Image.Image, img_b: Image.Image, threshold: float = 1.5) -> bool:
    """Return True when two screenshots are nearly identical (mean abs grayscale diff <= threshold)."""
    if img_a.size != img_b.size:
        return False
    arr_a = np.asarray(img_a.convert("L"), dtype=np.float32)
    arr_b = np.asarray(img_b.convert("L"), dtype=np.float32)
    mean_diff = float(np.mean(np.abs(arr_a - arr_b)))
    return mean_diff <= threshold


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
    stop_reason: str  # "eof" | "max_pages" | "user_stopped" | "no_progress"
    gap_pages: int = 0
    crop_tops: list[int] = field(default_factory=list)
    frames_captured: int = 0
    images_dir: Path | None = None


class ScrollCapturer:
    """Captures a screen region while automatically scrolling until EOF or stopped."""

    def __init__(self, config: CaptureConfig) -> None:
        self.config = config

    def _trigger_scroll(self, stop_event: threading.Event) -> None:
        cx, cy = self.config.region.center
        if self.config.scroll_mode == "wheel":
            win_scroll_wheel(cx, cy, self.config.wheel_clicks, stop_event)
        elif self.config.scroll_mode == "down":
            win_press_arrow("down", self.config.down_lines, stop_event)
        else:
            win_press_pagedown()

    def _scroll_back_half(self, stop_event: threading.Event) -> None:
        cx, cy = self.config.region.center
        if self.config.scroll_mode == "wheel":
            back = max(1, abs(self.config.wheel_clicks) // 2)
            win_scroll_wheel(cx, cy, back, stop_event)
        elif self.config.scroll_mode == "down":
            back = max(1, self.config.down_lines // 2)
            win_press_arrow("up", back, stop_event)
        else:
            win_scroll_wheel(cx, cy, 4, stop_event)

    def run(
        self,
        stop_event: threading.Event,
        on_page: Callable[[int, Path | None, float | None, int], None] | None = None,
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
        crop_tops: list[int] = []
        frames_captured = 0
        prev_img: Image.Image | None = None
        unchanged_count = 0
        gap_pages = 0
        stop_reason = "user_stopped"

        if self.config.focus_click and not stop_event.is_set():
            cx, cy = self.config.region.center
            win_click(cx, cy)
            if stop_event.wait(0.4):
                return CaptureResult(
                    paths=[],
                    stop_reason="user_stopped",
                    crop_tops=[],
                    frames_captured=0,
                    images_dir=long_dir if self.config.stitch_long else screenshots_dir,
                )

        monitor = self.config.region.to_mss_dict()
        with mss.mss() as sct:
            for page_idx in range(1, self.config.max_pages + 1):
                if stop_event.is_set():
                    stop_reason = "user_stopped"
                    break

                raw = sct.grab(monitor)
                curr_img = Image.frombytes("RGB", raw.size, raw.rgb)

                if prev_img is not None and images_similar(prev_img, curr_img, self.config.diff_threshold):
                    unchanged_count += 1
                    if on_status:
                        on_status(f"画面未变化 ({unchanged_count}/{self.config.unchanged_limit})...")
                    if unchanged_count >= self.config.unchanged_limit:
                        stop_reason = "eof"
                        if on_status:
                            on_status("检测到已到达文件末尾，停止截图。")
                        break
                else:
                    overlap_ratio: float | None = None
                    scroll_match: tuple[int, int] | None = None
                    crop_top_px = 0
                    if prev_img is not None and (self.config.ensure_overlap or self.config.stitch_long):
                        scroll_match = find_scroll_match(prev_img, curr_img)
                        retries = 0
                        while (
                            scroll_match is None
                            and self.config.ensure_overlap
                            and retries < 3
                            and not stop_event.is_set()
                        ):
                            retries += 1
                            if on_status:
                                on_status(f"未检测到首尾重叠，自动回滚补截中 ({retries}/3)...")
                            self._scroll_back_half(stop_event)
                            if stop_event.wait(self.config.interval_sec):
                                break
                            raw = sct.grab(monitor)
                            curr_img = Image.frombytes("RGB", raw.size, raw.rgb)
                            if images_similar(prev_img, curr_img, self.config.diff_threshold):
                                break
                            scroll_match = find_scroll_match(prev_img, curr_img)

                        if stop_event.is_set():
                            break
                        if scroll_match is None:
                            if retries and images_similar(prev_img, curr_img, self.config.diff_threshold):
                                # The next full scroll would repeat the same failed round trip.
                                stop_reason = "no_progress"
                                break
                            gap_pages += 1
                        else:
                            scroll_px = scroll_match[0] - scroll_match[1]
                            overlap_px = curr_img.height - scroll_px
                            overlap_ratio = overlap_px / float(curr_img.height)
                            if overlap_px > 180:
                                crop_top_px = overlap_px - 140

                    unchanged_count = 0
                    frames_captured += 1
                    page_path: Path | None = None
                    if save_raw:
                        page_path = screenshots_dir / f"page_{frames_captured:04d}.png"
                        curr_img.save(page_path)
                        saved_paths.append(page_path)
                        crop_tops.append(crop_top_px)

                    if stitcher is not None:
                        stitcher.add_frame(curr_img, known_match=scroll_match)

                    prev_img = curr_img
                    if on_page:
                        on_page(frames_captured, page_path, overlap_ratio, crop_top_px)

                if stop_event.is_set():
                    stop_reason = "user_stopped"
                    break
                if page_idx >= self.config.max_pages:
                    stop_reason = "max_pages"
                    break

                self._trigger_scroll(stop_event)
                if stop_event.wait(self.config.interval_sec):
                    stop_reason = "user_stopped"
                    break

        if stitcher is not None:
            stitched_paths = stitcher.finalize()
            return CaptureResult(
                paths=stitched_paths,
                stop_reason=stop_reason,
                gap_pages=gap_pages,
                crop_tops=[0] * len(stitched_paths),
                frames_captured=frames_captured,
                images_dir=long_dir,
            )

        return CaptureResult(
            paths=saved_paths,
            stop_reason=stop_reason,
            gap_pages=gap_pages,
            crop_tops=crop_tops,
            frames_captured=frames_captured,
            images_dir=screenshots_dir,
        )
