"""Scroll capture and AI transcription handoff."""
from __future__ import annotations

import ctypes
from datetime import datetime
import math
import os
from pathlib import Path
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Callable

import mss
from pynput import keyboard

from capture import CaptureConfig, Region, ScrollCapturer
from handoff_ui import Handoff
from help_ui import UserGuide


APP_ID = "LocalTools.ScrollOCR.Desktop"


def resource_dir() -> Path:
    """Return directory containing bundled read-only assets (source or PyInstaller)."""
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


def app_dir() -> Path:
    """Return writable directory next to the script or frozen executable."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


APP_ICON = resource_dir() / "scroll_ocr.ico"


def set_taskbar_identity() -> None:
    """Give this Python-hosted app its own taskbar group before creating windows."""
    if os.name == "nt":
        try:
            set_id = ctypes.OleDLL("shell32").SetCurrentProcessExplicitAppUserModelID
            set_id.argtypes = [ctypes.c_wchar_p]
            set_id(APP_ID)
        except (OSError, AttributeError):
            pass  # The window icon still works without explicit grouping.


def enable_dpi_awareness() -> None:
    """Enable per-monitor DPI awareness on Windows so Tkinter and mss share physical pixels."""
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


class RegionSelector(tk.Toplevel):
    """Translucent virtual-desktop overlay for drag-selecting a screen region."""

    def __init__(self, master: tk.Tk, on_selected: Callable[[Region], None],
                 on_closed: Callable[[], None] | None = None) -> None:
        super().__init__(master)
        self.on_selected = on_selected
        self.on_closed = on_closed
        self._start_x = 0
        self._start_y = 0
        self._rect_id: int | None = None

        with mss.mss() as sct:
            virt = sct.monitors[0]
            self._v_left = int(virt["left"])
            self._v_top = int(virt["top"])
            v_width = int(virt["width"])
            v_height = int(virt["height"])

        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.attributes("-alpha", 0.28)
        self.configure(bg="black")
        self.geometry(f"{v_width}x{v_height}+{self._v_left}+{self._v_top}")

        self.canvas = tk.Canvas(self, bg="black", highlightthickness=0, cursor="crosshair")
        self.canvas.pack(fill=tk.BOTH, expand=True)

        self.canvas.create_text(
            v_width // 2,
            40,
            text="按住鼠标左键拖拽框选远程桌面文本区域（按 Esc 取消）",
            fill="white",
            font=("Microsoft YaHei UI", 14, "bold"),
        )

        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Escape>", lambda _e: self.destroy())
        self.bind("<Destroy>", self._restore_main)
        self.focus_force()

    def _restore_main(self, event: tk.Event) -> None:
        if event.widget is self:
            if self.on_closed:
                self.on_closed()
            else:
                self.master.deiconify()
                self.master.lift()

    def _on_press(self, event: tk.Event) -> None:
        self._start_x = event.x
        self._start_y = event.y
        if self._rect_id is not None:
            self.canvas.delete(self._rect_id)
        self._rect_id = self.canvas.create_rectangle(
            self._start_x,
            self._start_y,
            self._start_x,
            self._start_y,
            outline="#00ff88",
            width=2,
        )

    def _on_drag(self, event: tk.Event) -> None:
        if self._rect_id is not None:
            self.canvas.coords(self._rect_id, self._start_x, self._start_y, event.x, event.y)

    def _on_release(self, event: tk.Event) -> None:
        x1 = min(self._start_x, event.x)
        y1 = min(self._start_y, event.y)
        x2 = max(self._start_x, event.x)
        y2 = max(self._start_y, event.y)
        width = x2 - x1
        height = y2 - y1
        self.destroy()
        if width >= 20 and height >= 20:
            self.on_selected(
                Region(
                    left=self._v_left + x1,
                    top=self._v_top + y1,
                    width=width,
                    height=height,
                )
            )


class ScrollCaptureApp:
    """Main application window."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("滚动截图 · AI 转录助手")
        self.root.geometry(f"{min(1060, root.winfo_screenwidth()-36)}x{min(768, root.winfo_screenheight()-90)}")
        self.root.minsize(885, 620)
        self.region: Region | None = None
        self.stop_event = threading.Event()
        self.worker_thread: threading.Thread | None = None
        self.last_output_dir: Path | None = None
        self._key_listener: keyboard.Listener | None = None

        self._build_ui()
        self._start_esc_listener()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self) -> None:
        style = ttk.Style(self.root)
        style.configure("Workflow.TNotebook.Tab", padding=(22, 9), font=("Microsoft YaHei UI", 10))
        self.tabs = ttk.Notebook(self.root, style="Workflow.TNotebook")
        self.tabs.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        self.capture_page = ttk.Frame(self.tabs, padding=12)
        self.tabs.add(self.capture_page, text="1   滚动截图")
        pad = {"padx": 6, "pady": 3}
        frame = ttk.Frame(self.capture_page)
        frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        # Region row
        reg_frame = ttk.LabelFrame(frame, text="1. 截图区域", padding=10)
        reg_frame.pack(fill=tk.X, **pad)
        self.region_var = tk.StringVar(value="尚未框选区域")
        ttk.Label(reg_frame, textvariable=self.region_var, width=42).pack(side=tk.LEFT, padx=(0, 8))
        self.btn_select = ttk.Button(reg_frame, text="框选区域", command=self._open_selector)
        self.btn_select.pack(side=tk.RIGHT)

        # Options row
        opt_frame = ttk.LabelFrame(frame, text="2. 滚动参数", padding=10)
        opt_frame.pack(fill=tk.X, **pad)

        ttk.Label(opt_frame, text="翻页方式:").grid(row=0, column=0, sticky=tk.W, pady=4)
        self.scroll_mode_var = tk.StringVar(value="wheel")
        mode_box = ttk.Combobox(
            opt_frame,
            textvariable=self.scroll_mode_var,
            values=["wheel", "down", "pagedown"],
            state="readonly",
            width=12,
        )
        mode_box.grid(row=0, column=1, sticky=tk.W, padx=(6, 18), pady=4)
        mode_box.bind("<<ComboboxSelected>>", self._on_mode_changed)

        self.step_label_var = tk.StringVar(value="滚轮格数(负数向下):")
        ttk.Label(opt_frame, textvariable=self.step_label_var).grid(row=0, column=2, sticky=tk.W, pady=4)
        self.step_var = tk.StringVar(value="-3")
        ttk.Entry(opt_frame, textvariable=self.step_var, width=8).grid(row=0, column=3, sticky=tk.W, padx=6, pady=4)

        ttk.Label(opt_frame, text="翻页间隔(秒):").grid(row=1, column=0, sticky=tk.W, pady=4)
        self.interval_var = tk.StringVar(value="0.8")
        ttk.Entry(opt_frame, textvariable=self.interval_var, width=14).grid(row=1, column=1, sticky=tk.W, padx=(6, 18), pady=4)

        ttk.Label(opt_frame, text="最大页数上限:").grid(row=1, column=2, sticky=tk.W, pady=4)
        self.max_pages_var = tk.StringVar(value="600")
        ttk.Entry(opt_frame, textvariable=self.max_pages_var, width=8).grid(row=1, column=3, sticky=tk.W, padx=6, pady=4)

        self.stitch_long_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            opt_frame,
            text="拼接长图（优先按行号对齐）",
            variable=self.stitch_long_var,
        ).grid(row=2, column=0, columnspan=2, sticky=tk.W, pady=(6, 0))

        ttk.Label(opt_frame, text="单张限高(px,0不限):").grid(row=2, column=2, sticky=tk.W, pady=(6, 0))
        self.max_long_height_var = tk.StringVar(value="8000")
        ttk.Entry(opt_frame, textvariable=self.max_long_height_var, width=8).grid(row=2, column=3, sticky=tk.W, padx=6, pady=(6, 0))

        self.focus_click_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            opt_frame,
            text="自动激活目标窗口（不点击正文，鼠标自动避开截图）",
            variable=self.focus_click_var,
        ).grid(row=3, column=0, columnspan=4, sticky=tk.W, pady=(4, 0))

        self.ensure_overlap_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            opt_frame,
            text="重叠不足时自动减小步长并回滚补截（滚轮、方向键）",
            variable=self.ensure_overlap_var,
        ).grid(row=4, column=0, columnspan=4, sticky=tk.W, pady=(2, 0))

        self.keep_raw_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            opt_frame, text="拼接时保留原始分屏，方便 AI 复核接缝（占用更多空间）",
            variable=self.keep_raw_var,
        ).grid(row=5, column=0, columnspan=4, sticky=tk.W, pady=(2, 0))

        # Output dir row
        out_frame = ttk.LabelFrame(frame, text="3. 输出目录", padding=10)
        out_frame.pack(fill=tk.X, **pad)
        default_out = str(app_dir() / "output")
        self.output_dir_var = tk.StringVar(value=default_out)
        ttk.Entry(out_frame, textvariable=self.output_dir_var, width=35).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        ttk.Button(out_frame, text="浏览...", command=self._choose_output_dir).pack(side=tk.RIGHT)

        # Action buttons
        btn_frame = ttk.Frame(frame)
        btn_frame.pack(fill=tk.X, **pad)
        self.btn_start = ttk.Button(btn_frame, text="开始滚动截图", command=self._start_task)
        self.btn_start.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_stop = ttk.Button(btn_frame, text="停止 (Esc)", command=self._stop_task, state=tk.DISABLED)
        self.btn_stop.pack(side=tk.LEFT, padx=(0, 8))

        ttk.Button(btn_frame, text="使用已有截图", command=self._existing).pack(side=tk.RIGHT)

        # Status & progress
        status_frame = ttk.LabelFrame(frame, text="运行状态", padding=10)
        status_frame.pack(fill=tk.BOTH, expand=True, **pad)
        self.status_var = tk.StringVar(value="在远端打开文档并移到顶部，再点击「框选区域」。开始后窗口不最小化，遮挡截图时自动退到后台。按 Esc 可停止。")
        ttk.Label(status_frame, textvariable=self.status_var, wraplength=490, justify=tk.LEFT).pack(anchor=tk.W)

        self.progress = ttk.Progressbar(status_frame, mode="indeterminate")
        self.progress.pack(fill=tk.X, pady=(10, 8))

        result_btns = ttk.Frame(status_frame)
        result_btns.pack(fill=tk.X)
        self.btn_open_dir = ttk.Button(result_btns, text="打开输出目录", command=self._open_output_dir, state=tk.DISABLED)
        self.btn_open_dir.pack(side=tk.LEFT)
        self.handoff = Handoff(self.tabs, self, RegionSelector)
        self.tabs.add(self.handoff, text="2   生成 AI 提示词")
        self.tabs.add(UserGuide(self.tabs), text="使用说明")
        ttk.Button(result_btns, text="生成 AI 提示词", command=self._show_handoff).pack(side=tk.RIGHT)

        side = ttk.Frame(self.capture_page, padding=(22, 10, 10, 6))
        side.pack(side=tk.RIGHT, fill=tk.Y)
        ttk.Label(side, text="从截图到交付", font=("Microsoft YaHei UI", 14, "bold"),
                  foreground="#123b63").pack(anchor="w", pady=(6, 16))
        for title, note in (
            ("01   准备原稿", "在 Vim 按 Esc，依次执行下列设置，再按 gg 回到开头。\n\n:set number norelativenumber\n:set mouse=a wrap nofoldenable"),
            ("02   保存正文截图", "框选完整行号和行尾，避开工具栏和状态栏。优先用滚轮。遇到接缝异常会重截，仍不连续时停止并保留现场。"),
            ("03   截取命令结果", "在原件目录执行简短命令，截取返回的 3 行。需要字符数和分段时选「完整」。"),
            ("04   交给 AI", "复制自动填好的提示词，连同正文图片交给 AI。AI 负责转录、修正，并重新计算成品的统计值和所选校验值。"),
        ):
            ttk.Label(side, text=title, font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w")
            ttk.Label(side, text=note, wraplength=250, justify=tk.LEFT).pack(anchor="w", pady=(5, 19))

    def _show_handoff(self):
        self.tabs.select(self.handoff)

    def _existing(self):
        self.handoff.browse()
        if self.handoff.folder.get():
            self._show_handoff()

    def _start_esc_listener(self) -> None:
        def on_press(key: keyboard.Key | keyboard.KeyCode | None) -> None:
            if key == keyboard.Key.esc and self.worker_thread and self.worker_thread.is_alive():
                self.stop_event.set()
                self._set_status("收到 Esc 热键，正在停止...")

        self._key_listener = keyboard.Listener(on_press=on_press)
        self._key_listener.daemon = True
        self._key_listener.start()

    def _on_close(self) -> None:
        self.stop_event.set()
        if self._key_listener is not None:
            self._key_listener.stop()
        self.root.destroy()

    def _set_status(self, text: str) -> None:
        self.root.after(0, lambda: self.status_var.set(text))

    def _open_selector(self) -> None:
        self.root.lower()
        self.root.after(200, self._show_selector)

    def _show_selector(self) -> None:
        try:
            RegionSelector(self.root, self._on_region_selected)
        except Exception as exc:
            self.root.deiconify()
            self._set_status(f"无法框选区域：{exc}")

    def _on_region_selected(self, region: Region) -> None:
        self.region = region
        self.region_var.set(f"X={region.left}, Y={region.top}, W={region.width}, H={region.height}")
        self._set_status("区域已框选，点击「开始滚动截图」。按 Esc 可以中止。")

    def _on_mode_changed(self, _event: object = None) -> None:
        mode = self.scroll_mode_var.get()
        if mode == "wheel":
            self.step_label_var.set("滚轮格数(负数向下):")
            self.step_var.set("-3")
        elif mode == "down":
            self.step_label_var.set("每次下键行数:")
            self.step_var.set("10")
        else:
            self.step_label_var.set("步长(pagedown无效):")

    def _choose_output_dir(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.output_dir_var.get())
        if chosen:
            self.output_dir_var.set(chosen)

    def _set_running(self, running: bool) -> None:
        for button in (self.btn_start, self.btn_select):
            button.configure(state=tk.DISABLED if running else tk.NORMAL)
        self.btn_stop.configure(state=tk.NORMAL if running else tk.DISABLED)
        if running:
            self.progress.start(12)
        else:
            self.progress.stop()
            self.root.lift()

    def _start_task(self) -> None:
        if self.region is None:
            messagebox.showwarning("提示", "请先点击「框选区域」选择远程桌面文本区域。")
            return
        mode = self.scroll_mode_var.get()
        try:
            interval = float(self.interval_var.get())
            if not math.isfinite(interval) or not 0.2 <= interval <= threading.TIMEOUT_MAX:
                messagebox.showerror("参数错误", "翻页间隔至少为 0.2 秒，请输入有效的有限数值。")
                return
            max_pages = max(1, int(self.max_pages_var.get()))
            step_val = 0 if mode == "pagedown" else int(self.step_var.get())
            if mode == "wheel" and step_val >= 0:
                messagebox.showerror("参数错误", "向下拼接需要负数滚轮格数，例如 -3。")
                return
            max_long_height = max(0, int(self.max_long_height_var.get()))
        except ValueError:
            messagebox.showerror("参数错误", "翻页间隔、最大页数、步长或单张限高必须是有效数字。")
            return

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        run_dir = Path(self.output_dir_var.get()) / timestamp
        config = CaptureConfig(
            region=self.region,
            output_dir=run_dir,
            scroll_mode=mode,
            wheel_clicks=step_val if mode == "wheel" else -3,
            down_lines=max(1, abs(step_val)) if mode == "down" else 10,
            interval_sec=interval,
            max_pages=max_pages,
            focus_click=self.focus_click_var.get(),
            ensure_overlap=self.ensure_overlap_var.get(),
            stitch_long=self.stitch_long_var.get(),
            keep_raw_pages=self.keep_raw_var.get(),
            max_long_height=max_long_height,
        )

        self.stop_event.clear()
        self._set_running(True)
        # Keep the controls visible on another monitor or beside the selection.
        # Lower only an overlapping window. Never minimize or hide it.
        left, top = self.root.winfo_x(), self.root.winfo_y()
        right = self.root.winfo_rootx()+self.root.winfo_width()+10
        bottom = self.root.winfo_rooty()+self.root.winfo_height()+10
        if (left < self.region.left+self.region.width and right > self.region.left
                and top < self.region.top+self.region.height and bottom > self.region.top):
            self.root.lower()
        self.worker_thread = threading.Thread(target=self._capture, args=(config,), daemon=True)
        self.worker_thread.start()

    def _stop_task(self) -> None:
        self.stop_event.set()
        self._set_status("正在中止，请稍候...")

    def _capture(self, config: CaptureConfig):
        def progress(index, overlap):
            note = "" if index == 1 or overlap is None else f"，重叠 {overlap:.0%}"
            self._set_status(f"正在截图，第 {index} 帧{note}。按 Esc 停止。")

        try:
            self._set_status("1.5 秒后开始滚动截图…")
            if self.stop_event.wait(1.5):
                self._set_status("已取消。")
                return
            config.output_dir.mkdir(parents=True, exist_ok=False)
            result = ScrollCapturer(config).run(self.stop_event, progress, self._set_status)
            if not result.paths:
                self._set_status("画面持续变化，未保存首屏。请排除动态区域并增加间隔。"
                                 if result.stop_reason == "unstable" else "没有截取到有效画面。")
                return
            self.root.after(0, lambda: self._captured(config, result))
        except Exception as exc:
            self._set_status(f"截图失败。{exc}")
        finally:
            self.root.after(0, lambda: self._set_running(False))

    def _captured(self, config, result):
        self.last_output_dir = config.output_dir
        self.btn_open_dir.configure(state=tk.NORMAL)
        note = {
            "eof": "画面连续无变化，请检查首尾。",
            "max_pages": "达到最大页数，可能尚未截完。",
            "no_progress": "回滚并用最小步长补截后仍在原页，已保留现场。",
            "unstable": "远端画面持续变化，已停止。请排除动态区域并增加间隔。",
            "unverified": "重截后仍无法确认两屏连续，已停止并保留现场。",
            "user_stopped": "已手动中止，图片可能不完整。",
        }.get(result.stop_reason, "")
        if result.stop_reason in ("unverified", "no_progress", "unstable"):
            note += f" 截图不完整，最后确认到第 {result.frames_captured} 屏。"
        if result.gap_pages:
            note += f"有 {result.gap_pages} 处未检测到重叠，请重点检查。"
        folder = result.paths[0].parent
        self.status_var.set(f"已保留 {len(result.paths)} 张图片。{note}\n{folder}")
        self.handoff.set_folder(folder, note)
        if result.stop_reason == "eof" and not result.gap_pages:
            self._show_handoff()

    def _open_output_dir(self) -> None:
        if self.last_output_dir and self.last_output_dir.exists():
            os.startfile(str(self.last_output_dir))


def main() -> None:
    set_taskbar_identity()
    enable_dpi_awareness()
    root = tk.Tk()
    if os.name == "nt" and APP_ICON.is_file():
        try:
            root.iconbitmap(default=str(APP_ICON))
            root.iconbitmap(str(APP_ICON))
        except tk.TclError:
            pass  # Allow startup even if the icon file is damaged.
    ScrollCaptureApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
