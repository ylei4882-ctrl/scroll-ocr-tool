"""Tkinter GUI for auto-scroll screenshot capture and local offline OCR."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor, as_completed
import ctypes
from datetime import datetime
import math
import os
from pathlib import Path
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Callable

import mss
from pynput import keyboard

from capture import CaptureConfig, Region, ScrollCapturer
from merger import merge_pages, save_results
from ocr_engine import OcrEngine
from verify_ui import Verification
from help_ui import UserGuide


APP_ID = "LocalTools.ScrollOCR.Desktop"
APP_ICON = Path(__file__).resolve().with_name("scroll_ocr.ico")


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


class ScrollOcrApp:
    """Main application window."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("滚动截图 · OCR 与 Linux 校验")
        self.root.geometry(f"{min(1060, root.winfo_screenwidth()-36)}x{min(768, root.winfo_screenheight()-90)}")
        self.root.minsize(885, 620)
        self._capture_minimized = False

        self.region: Region | None = None
        self.stop_event = threading.Event()
        self.worker_thread: threading.Thread | None = None
        self.last_output_dir: Path | None = None
        self.last_result_file: Path | None = None
        self.ocr_engine = OcrEngine()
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
        self.tabs.add(self.capture_page, text="截图与 OCR")
        pad = {"padx": 6, "pady": 5}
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
        opt_frame = ttk.LabelFrame(frame, text="2. 滚动与识别参数", padding=10)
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
        self.step_var = tk.StringVar(value="-6")
        ttk.Entry(opt_frame, textvariable=self.step_var, width=8).grid(row=0, column=3, sticky=tk.W, padx=6, pady=4)

        ttk.Label(opt_frame, text="翻页间隔(秒):").grid(row=1, column=0, sticky=tk.W, pady=4)
        self.interval_var = tk.StringVar(value="0.8")
        ttk.Entry(opt_frame, textvariable=self.interval_var, width=14).grid(row=1, column=1, sticky=tk.W, padx=(6, 18), pady=4)

        ttk.Label(opt_frame, text="最大页数上限:").grid(row=1, column=2, sticky=tk.W, pady=4)
        self.max_pages_var = tk.StringVar(value="300")
        ttk.Entry(opt_frame, textvariable=self.max_pages_var, width=8).grid(row=1, column=3, sticky=tk.W, padx=6, pady=4)

        self.stitch_long_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            opt_frame,
            text="直接滚动拼接为长图（不留大量散图）",
            variable=self.stitch_long_var,
        ).grid(row=2, column=0, columnspan=2, sticky=tk.W, pady=(6, 0))

        ttk.Label(opt_frame, text="单张限高(px,0不限):").grid(row=2, column=2, sticky=tk.W, pady=(6, 0))
        self.max_long_height_var = tk.StringVar(value="8000")
        ttk.Entry(opt_frame, textvariable=self.max_long_height_var, width=8).grid(row=2, column=3, sticky=tk.W, padx=6, pady=(6, 0))

        self.focus_click_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            opt_frame,
            text="开始前自动点击框选区域中心以激活远程桌面窗口",
            variable=self.focus_click_var,
        ).grid(row=3, column=0, columnspan=4, sticky=tk.W, pady=(4, 0))

        self.ensure_overlap_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            opt_frame,
            text="强制校验首尾相接（若跨度过大无重叠，自动回滚补截）",
            variable=self.ensure_overlap_var,
        ).grid(row=4, column=0, columnspan=4, sticky=tk.W, pady=(2, 0))

        self.capture_only_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            opt_frame,
            text="仅自动截图，完成后复制图片目录（取消勾选可识别文字）",
            variable=self.capture_only_var,
        ).grid(row=5, column=0, columnspan=4, sticky=tk.W, pady=(2, 0))

        # Output dir row
        out_frame = ttk.LabelFrame(frame, text="3. 输出目录", padding=10)
        out_frame.pack(fill=tk.X, **pad)
        default_out = str(Path(__file__).resolve().parent / "output")
        self.output_dir_var = tk.StringVar(value=default_out)
        ttk.Entry(out_frame, textvariable=self.output_dir_var, width=35).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        ttk.Button(out_frame, text="浏览...", command=self._choose_output_dir).pack(side=tk.RIGHT)

        # Action buttons
        btn_frame = ttk.Frame(frame)
        btn_frame.pack(fill=tk.X, **pad)
        self.btn_start = ttk.Button(btn_frame, command=self._start_task)
        self.capture_only_var.trace_add("write", self._update_start_label)
        self._update_start_label()
        self.btn_start.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_stop = ttk.Button(btn_frame, text="停止 (Esc)", command=self._stop_task, state=tk.DISABLED)
        self.btn_stop.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_reocr = ttk.Button(btn_frame, text="仅重跑已有截图OCR", command=self._reocr_folder)
        self.btn_reocr.pack(side=tk.RIGHT)

        # Status & progress
        status_frame = ttk.LabelFrame(frame, text="运行状态", padding=10)
        status_frame.pack(fill=tk.BOTH, expand=True, **pad)
        self.status_var = tk.StringVar(value="在远端打开文档并移到顶部，再点击「框选区域」。开始后本窗口会自动最小化，按 Esc 可停止。")
        ttk.Label(status_frame, textvariable=self.status_var, wraplength=490, justify=tk.LEFT).pack(anchor=tk.W)

        self.progress = ttk.Progressbar(status_frame, mode="indeterminate")
        self.progress.pack(fill=tk.X, pady=(10, 8))

        result_btns = ttk.Frame(status_frame)
        result_btns.pack(fill=tk.X)
        self.btn_open_txt = ttk.Button(result_btns, text="打开结果 TXT", command=self._open_result_txt, state=tk.DISABLED)
        self.btn_open_txt.pack(side=tk.LEFT, padx=(0, 8))
        self.btn_open_dir = ttk.Button(result_btns, text="打开输出目录", command=self._open_output_dir, state=tk.DISABLED)
        self.btn_open_dir.pack(side=tk.LEFT)
        ttk.Button(result_btns, text="转到 Linux 校验", command=self._open_verification).pack(side=tk.RIGHT)

        self.verify_page = Verification(self.tabs, self, RegionSelector)
        self.tabs.add(self.verify_page, text="Linux 校验")
        self.guide = UserGuide(self.tabs)
        self.tabs.add(self.guide, text="使用说明")
        self.tabs.bind("<<NotebookTabChanged>>", self._tab_changed)

        side = ttk.Frame(self.capture_page, padding=(14, 6, 4, 6))
        side.pack(side=tk.RIGHT, fill=tk.BOTH)
        ttk.Label(side, text="操作指引", font=("Microsoft YaHei UI", 13, "bold"),
                  foreground="#123b63").pack(anchor="w", pady=(5, 12))
        for title, note, button, step in (
            ("01   准备原稿", "在 Vim 中显示行号并回到开头。直接识别正文时，框选范围请避开行号。", "查看 Vim 命令", 0),
            ("02   核对结果", "选择本地生成的 TXT，在 Linux 终端执行命令，框选统计输出。", "检查文件与分段", 1),
            ("03   定位差异", "比对行号、字符数和字节数。等长错字可用逐行校验码排查。", "逐行比对", 4),
            ("04   整理复核资料", "汇总当前截图路径、校验值与差异行号。仅生成文本，不会上传。", "生成 AI 提示词", 5),
        ):
            ttk.Label(side, text=title, font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w")
            ttk.Label(side, text=note, wraplength=241, justify=tk.LEFT).pack(anchor="w", pady=(3, 7))
            ttk.Button(side, text=button, command=lambda i=step: self._open_verification(i)).pack(
                fill=tk.X, pady=(0, 16))

    def _tab_changed(self, _event=None) -> None:
        if self.tabs.select() == str(self.verify_page):
            self.verify_page.sync_task()

    def _open_verification(self, step=None) -> None:
        self.tabs.select(self.verify_page)
        self.verify_page.sync_task()
        if step is not None:
            self.verify_page.goto(step)

    def show_capture(self) -> None:
        self.tabs.select(self.capture_page)

    def _update_start_label(self, *_args: str) -> None:
        label = "开始自动截图" if self.capture_only_var.get() else "开始自动截图并识别"
        self.btn_start.config(text=label)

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
        self.root.iconify()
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
        self._set_status("区域已框选，点击「开始自动截图」或「开始自动截图并识别」（运行中可按 Esc 随时中止）。")

    def _on_mode_changed(self, _event: object = None) -> None:
        mode = self.scroll_mode_var.get()
        if mode == "wheel":
            self.step_label_var.set("滚轮格数(负数向下):")
            self.step_var.set("-6")
        elif mode == "down":
            self.step_label_var.set("每次下键行数:")
            self.step_var.set("25")
        else:
            self.step_label_var.set("步长(pagedown无效):")

    def _choose_output_dir(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.output_dir_var.get())
        if chosen:
            self.output_dir_var.set(chosen)

    def _set_running(self, running: bool) -> None:
        def apply() -> None:
            self.btn_start.config(state=tk.DISABLED if running else tk.NORMAL)
            self.btn_select.config(state=tk.DISABLED if running else tk.NORMAL)
            self.btn_reocr.config(state=tk.DISABLED if running else tk.NORMAL)
            self.btn_stop.config(state=tk.NORMAL if running else tk.DISABLED)
            if running:
                self.progress.start(12)
            else:
                self.progress.stop()
                if self._capture_minimized:
                    self._capture_minimized = False
                    self.root.deiconify()
                if self.tabs.select() == str(self.verify_page):
                    self.verify_page.sync_task()

        self.root.after(0, apply)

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
                messagebox.showerror("参数错误", "向下拼接需要负数滚轮格数，例如 -6。")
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
            wheel_clicks=step_val if mode == "wheel" else -6,
            down_lines=max(1, abs(step_val)) if mode == "down" else 25,
            interval_sec=interval,
            max_pages=max_pages,
            focus_click=self.focus_click_var.get(),
            ensure_overlap=self.ensure_overlap_var.get(),
            stitch_long=self.stitch_long_var.get(),
            max_long_height=max_long_height,
        )

        self.stop_event.clear()
        self._set_running(True)
        self.root.after(0, lambda: self.btn_open_txt.config(state=tk.DISABLED))
        self.root.after(0, lambda: self.btn_open_dir.config(state=tk.DISABLED))

        self._capture_minimized = True
        self.root.iconify()
        capture_only = self.capture_only_var.get()
        self.worker_thread = threading.Thread(
            target=self._run_capture_and_ocr,
            args=(config, capture_only),
            daemon=True,
        )
        self.worker_thread.start()

    def _stop_task(self) -> None:
        self.stop_event.set()
        self._set_status("正在中止，请稍候...")

    def _copy_to_clipboard(self, text: str) -> None:
        def apply() -> None:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update()

        self.root.after(0, apply)

    def _run_capture_and_ocr(self, config: CaptureConfig, capture_only: bool = False) -> None:
        try:
            if config.stitch_long:
                mode_tip = "1.5 秒后开始自动滚动拼长图..."
            else:
                mode_tip = "1.5 秒后开始仅自动截图..." if capture_only else "1.5 秒后开始自动截图（将边截边并发识别）..."
            self._set_status(mode_tip)
            if self.stop_event.wait(1.5):
                self._set_status("已取消。")
                return

            ocr_futures: list[tuple[int, Future[list[str]]]] = []
            max_workers = min(3, max(1, (os.cpu_count() or 2) // 4))
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                def on_page_captured(idx: int, path: Path | None, overlap: float | None, crop_top_px: int) -> None:
                    if not capture_only and not config.stitch_long and path is not None:
                        ocr_futures.append((idx - 1, pool.submit(self.ocr_engine.recognize_image, path, crop_top_px, self.stop_event)))
                    if config.stitch_long:
                        action_label = "正在滚动拼长图"
                    else:
                        action_label = "正在自动翻页截图" if capture_only else "正在自动翻页截图 & 后台识别"
                    if idx == 1:
                        self._set_status(f"{action_label}：第 1 帧（按 Esc 可随时中止）")
                    elif overlap is not None:
                        pct = int(round(overlap * 100))
                        self._set_status(f"{action_label}：第 {idx} 帧（首尾重叠 {pct}% ✓）")
                    else:
                        self._set_status(f"{action_label}：第 {idx} 帧（⚠ 未检测到重叠）")

                capturer = ScrollCapturer(config)
                capture_res = capturer.run(
                    stop_event=self.stop_event,
                    on_page=on_page_captured,
                    on_status=self._set_status,
                )

                if capture_res.stop_reason == "user_stopped" or self.stop_event.is_set():
                    self.stop_event.set()
                    for _, future in ocr_futures:
                        future.cancel()
                    if capture_res.paths:
                        self.last_output_dir = config.output_dir
                        self.last_result_file = None
                        self.root.after(0, lambda: self.btn_open_dir.config(state=tk.NORMAL))
                        self._set_status(f"已停止，已截画面保留在 {config.output_dir}，可稍后重跑 OCR。")
                    else:
                        self._set_status("已取消，未保存截图。")
                    return

                if not capture_res.paths:
                    self._set_status("未截取到任何有效画面。")
                    return

                reason_map = {
                    "eof": "已自动检测到文件末尾（画面连续无变化）",
                    "max_pages": "注意：已达到最大页数上限（可能尚未截完，建议调大上限后重跑）",
                    "no_progress": "回滚后仍在原页，已停止以免重复截图，请减小步长后重试",
                }
                reason_note = reason_map.get(capture_res.stop_reason, "")
                if capture_res.gap_pages > 0:
                    reason_note += f"；⚠ 有 {capture_res.gap_pages} 处未检测到重叠，建议减小步长"

                if capture_only:
                    out_img_dir = capture_res.images_dir or (config.output_dir / "screenshots")
                    self.last_output_dir = config.output_dir
                    self.last_result_file = None
                    self._copy_to_clipboard(str(out_img_dir))
                    self.root.after(0, lambda: self.btn_open_dir.config(state=tk.NORMAL))
                    prefix = f"{reason_note}；" if reason_note else ""
                    if config.stitch_long:
                        self._set_status(
                            f"滚动长图完成！{prefix}共滚动 {capture_res.frames_captured} 帧，已自动合并为 {len(capture_res.paths)} 张长图，目录已复制：{out_img_dir}。可打开「Linux 校验」生成提示词。"
                        )
                    else:
                        self._set_status(
                            f"截图完成！{prefix}共 {len(capture_res.paths)} 页，截图目录已复制到剪贴板：{out_img_dir}。可打开「Linux 校验」生成提示词。"
                        )
                    return

                if config.stitch_long:
                    self._run_ocr_pipeline(config.output_dir, capture_res.paths, reason_note)
                    return

                total = len(ocr_futures)
                pages_lines: list[list[str]] = [[] for _ in range(total)]
                future_to_idx = {fut: idx for idx, fut in ocr_futures}
                done_count = 0
                for fut in as_completed(future_to_idx):
                    if self.stop_event.is_set():
                        for pending in future_to_idx:
                            pending.cancel()
                        self._set_status("已停止识别，保留截图，未写入文本。")
                        return
                    idx = future_to_idx[fut]
                    pages_lines[idx] = fut.result()
                    done_count += 1
                    self._set_status(f"截图已完成（{total} 页），正在收尾并发识别：{done_count}/{total} 页...")

            self._finish_ocr(config.output_dir, pages_lines, reason_note)
        except Exception as exc:
            self._set_status(f"执行出错：{exc}")
        finally:
            self._set_running(False)

    def _reocr_folder(self) -> None:
        chosen = filedialog.askdirectory(title="选择包含截图的目录（long_images / screenshots 或任务目录）")
        if not chosen:
            return
        folder = Path(chosen)
        if (folder / "long_images").is_dir():
            img_dir = folder / "long_images"
            out_dir = folder
        elif (folder / "screenshots").is_dir():
            img_dir = folder / "screenshots"
            out_dir = folder
        else:
            img_dir = folder
            out_dir = folder.parent if folder.name in {"long_images", "screenshots"} else folder
        image_paths = sorted(img_dir.glob("*.png"))
        if not image_paths:
            messagebox.showwarning("未找到图片", f"在 {img_dir} 中未找到 PNG 截图。")
            return

        self.stop_event.clear()
        self._set_running(True)
        self.worker_thread = threading.Thread(
            target=self._run_ocr_only,
            args=(out_dir, image_paths),
            daemon=True,
        )
        self.worker_thread.start()

    def _run_ocr_only(self, out_dir: Path, image_paths: list[Path]) -> None:
        try:
            self._run_ocr_pipeline(out_dir, image_paths)
        except Exception as exc:
            self._set_status(f"OCR 出错：{exc}")
        finally:
            self._set_running(False)

    def _run_ocr_pipeline(
        self,
        out_dir: Path,
        image_paths: list[Path],
        reason_note: str = "",
    ) -> None:
        self._set_status(f"正在加载本地 OCR 模型并识别（共 {len(image_paths)} 页）...")
        pages_lines = self.ocr_engine.recognize_images(
            image_paths,
            stop_event=self.stop_event,
            on_progress=lambda i, total, _p: self._set_status(f"正在本地 OCR 识别：第 {i}/{total} 页..."),
        )
        self._finish_ocr(out_dir, pages_lines, reason_note)

    def _finish_ocr(self, out_dir: Path, pages_lines: list[list[str]], reason_note: str) -> None:
        if self.stop_event.is_set():
            self._set_status("已停止识别，未写入文本，原结果保留。")
            return
        merged = merge_pages(pages_lines)
        if self.stop_event.is_set():
            self._set_status("已停止合并，未写入文本，原结果保留。")
            return
        if not merged:
            self._set_status("未识别到文字，未写入文本，请检查截图清晰度。")
            return
        _raw_path, result_path = save_results(out_dir, pages_lines, merged)
        self.last_output_dir = out_dir
        self.last_result_file = result_path
        self.root.after(0, lambda: self.btn_open_txt.config(state=tk.NORMAL))
        self.root.after(0, lambda: self.btn_open_dir.config(state=tk.NORMAL))
        prefix = f"{reason_note}；" if reason_note else ""
        self._set_status(f"完成！{prefix}共截取/识别 {len(pages_lines)} 页，合并 {len(merged)} 行，已保存至 {result_path}。可打开「Linux 校验」核对原件。")

    def _open_result_txt(self) -> None:
        if self.last_result_file and self.last_result_file.exists():
            os.startfile(str(self.last_result_file))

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
    ScrollOcrApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
