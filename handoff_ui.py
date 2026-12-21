"""One Linux command, one or more screenshots of its output, one filled prompt."""
from __future__ import annotations

import os
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, ttk
from tkinter.scrolledtext import ScrolledText

import mss
from PIL import Image, ImageGrab

from handoff import (CHECKS, DETAIL, LEGACY, QUICK, linux_command, make_prompt,
                     parse_rows, parse_simple, valid_row)
from stat_reader import read_image, read_simple


def put(widget, text):
    widget.configure(state="normal")
    widget.delete("1.0", "end")
    widget.insert("1.0", text)
    widget.configure(state="disabled")


class Handoff(ttk.Frame):
    def __init__(self, parent, app, selector):
        super().__init__(parent, padding=(16, 10))
        self.app = app
        self.selector = selector
        self.columnconfigure(0, weight=1)
        self.rowconfigure(3, weight=1)
        self.folder = tk.StringVar()
        self.name = tk.StringVar(value="schematic.txt")
        self.status = tk.StringVar()
        self.mode = tk.StringVar(value=QUICK)
        self.check = tk.StringVar(value="md5sum")
        self.hint = tk.StringVar()
        self.rows = {}
        self.report = None
        self.note = ""
        self.prompt = ""

        target = ttk.Frame(self)
        target.grid(row=0, column=0, sticky="ew", pady=(0, 7))
        ttk.Label(target, text="正文截图").pack(side="left")
        ttk.Entry(target, textvariable=self.folder, state="readonly").pack(side="left", padx=8, fill="x", expand=True)
        ttk.Button(target, text="选择已有截图目录", command=self.browse).pack(side="right")

        cmd = self.box(1, "1   在 Linux 终端执行命令    ·    Bash / csh / tcsh")
        top = ttk.Frame(cmd)
        top.pack(fill="x")
        ttk.Label(top, text="Linux 文件").pack(side="left")
        ttk.Entry(top, textvariable=self.name, width=30).pack(side="left", padx=8, fill="x", expand=True)
        ttk.Button(top, text="复制命令", command=self.copy_command).pack(side="right")
        opts = ttk.Frame(cmd)
        opts.pack(fill="x", pady=(5, 0))
        ttk.Label(opts, text="统计模式").pack(side="left")
        ttk.Combobox(opts, textvariable=self.mode, state="readonly", width=18,
                     values=(QUICK, DETAIL, LEGACY)).pack(side="left", padx=(8, 15))
        ttk.Label(opts, text="校验命令").pack(side="left")
        self.check_box = ttk.Combobox(opts, textvariable=self.check, state="readonly",
                                      width=11, values=tuple(CHECKS))
        self.check_box.pack(side="left", padx=8)
        ttk.Label(opts, text="缺少 md5sum 时可选 sha256sum 或 cksum。", foreground="#47576e").pack(side="left")
        self.command = ScrolledText(cmd, height=2, font=("Consolas", 12), relief="flat",
                                    bg="#edf4fb", wrap="char", padx=6, pady=4)
        self.command.pack(fill="x", pady=(6, 0))

        inputs = self.box(2, "2   截取命令返回结果")
        actions = ttk.Frame(inputs)
        actions.pack(fill="x")
        for label, callback in (("框选返回结果", self.snip), ("粘贴截图  Ctrl+V", self.paste),
                                ("导入图片（可多选）", self.load), ("清空统计", self.reset)):
            ttk.Button(actions, text=label, command=callback).pack(side="left", padx=(0, 7))
        ttk.Label(inputs, textvariable=self.hint, wraplength=805,
                  foreground="#47576e").pack(anchor="w", pady=(6, 2))
        ttk.Label(inputs, textvariable=self.status, foreground="#135487", wraplength=815).pack(anchor="w")

        result = self.box(3, "3   将完整提示词和正文截图交给 AI")
        bottom = ttk.Frame(result)
        bottom.pack(fill="x", side="bottom", pady=(6, 0))
        self.copy_btn = ttk.Button(bottom, text="复制完整提示词", command=self.copy_prompt)
        self.copy_btn.pack(side="left")
        ttk.Button(bottom, text="打开正文目录", command=self.open_folder).pack(side="left", padx=8)
        ttk.Label(bottom, text="本工具不发送图片，不生成正文。").pack(side="right")
        self.preview = ScrolledText(result, wrap="char", height=7, font=("Microsoft YaHei UI", 10),
                                    relief="flat", padx=8, pady=5, spacing2=3)
        self.preview.pack(fill="both", expand=True)

        self.mode.trace_add("write", self.name_changed)
        self.check.trace_add("write", self.name_changed)
        self.name.trace_add("write", self.name_changed)
        self.app.root.bind("<Control-v>", self.paste_shortcut, add="+")
        self.name_changed()

    def box(self, row, text):
        frame = ttk.LabelFrame(self, text=text, padding=(10, 7))
        frame.grid(row=row, column=0, sticky="nsew", pady=(0, 7))
        return frame

    def current_command(self):
        return linux_command(self.name.get(), self.mode.get(), self.check.get())

    def name_changed(self, *_args):
        mode = self.mode.get()
        self.check_box.configure(state="disabled" if mode == LEGACY else "readonly")
        if mode == LEGACY and self.check.get() != "md5sum":
            self.check.set("md5sum")
        self.command.configure(height={QUICK: 2, DETAIL: 4, LEGACY: 5}[mode],
                               font=("Consolas", 12 if mode == QUICK else 10))
        self.hint.set({
            QUICK: "只截返回的 3 行，从 0123456789abcdef 到校验值。无需 Perl、awk 或 Shell 函数。需要字符数和分段时选「完整」。",
            DETAIL: "先截前 3 行汇总和下方分段。可单独补截分段行，保留左侧 0123456789。缺少 awk 时用「简短」。",
            LEGACY: "需要 Perl 和 Digest::MD5。只框数字行，保留每行开头的 0123456789 和最后一列。"
        }[mode])
        self.reset()
        try:
            put(self.command, self.current_command())
        except ValueError as exc:
            put(self.command, str(exc))

    def set_folder(self, folder, note=""):
        folder = Path(folder).resolve()
        for child in ("long_images", "screenshots"):
            if (folder/child).is_dir():
                folder = folder/child
                break
        if self.folder.get() and str(folder) != self.folder.get():
            self.reset()
        self.folder.set(str(folder))
        self.note = note
        self.render()

    def browse(self):
        root = Path(self.app.output_dir_var.get())
        chosen = filedialog.askdirectory(parent=self.app.root, title="选择正文截图目录",
                                         initialdir=root if root.is_dir() else root.parent)
        if chosen:
            self.set_folder(chosen)

    def open_folder(self):
        if self.folder.get() and Path(self.folder.get()).is_dir():
            os.startfile(self.folder.get())
        else:
            self.browse()

    def copy(self, text):
        self.clipboard_clear()
        self.clipboard_append(text)

    def copy_command(self):
        try:
            self.copy(self.current_command())
            self.status.set("已复制。请在 Linux 原件所在目录执行，再截取返回结果。")
        except ValueError as exc:
            self.status.set(str(exc))

    def reset(self):
        self.rows = {}
        self.report = None
        self.render()

    def render(self):
        self.prompt = ""
        self.copy_btn.configure(state="disabled")
        if self.report is None:
            self.status.set("等待统计截图。请确认上方文件名与 Linux 原件一致。")
            verification = "MD5" if self.mode.get() == LEGACY else CHECKS[self.check.get()]
            if self.mode.get() == QUICK:
                put(self.preview, f"收到截图后自动填写换行数、总字节数和 {verification}，要求 AI 复算并核对成品。"
                    "末行没有换行时，逻辑行数比 wc -l 多 1。要核对逻辑行、字符数、换行格式和每 400 行统计，请选「完整」。")
            else:
                put(self.preview, f"收到完整截图后自动填写逻辑行数、字符数、字节数、{verification} 和每 400 行统计，并要求 AI 复核成品。")
            return
        summary = self.report.summary()
        try:
            if not self.folder.get():
                raise ValueError("请先完成滚动截图或选择已有的正文截图目录。")
            self.prompt = make_prompt(self.name.get().strip(), Path(self.folder.get()), self.report, self.note)
        except (ValueError, OSError) as exc:
            self.status.set(summary)
            put(self.preview, str(exc))
            return
        self.status.set(summary)
        put(self.preview, self.prompt)
        self.copy_btn.configure(state="normal")

    def copy_prompt(self):
        self.render()
        if self.prompt:
            self.copy(self.prompt)
            self.status.set("已复制完整提示词。请将它与正文截图一起交给 AI，无需再填写数字。")

    def add_images(self, images):
        try:
            self.current_command()
            mode, check = self.mode.get(), self.check.get()
            def read(img):
                if mode == LEGACY:
                    return [(row[0], row) for row in read_image(img)]
                return read_simple(img, check, mode == DETAIL)

            incoming = []
            for source in images:
                if isinstance(source, Image.Image):
                    incoming.extend(read(source))
                else:
                    with Image.open(source) as img:
                        incoming.extend(read(img))
            invalid = []
            for key, row in incoming:
                if mode == LEGACY and not valid_row(row):
                    invalid.append(key)
                    continue
                if key in self.rows and self.rows[key] != row:
                    self.rows.clear()
                    raise ValueError("同一项有不同数值。已清空统计，请重新框选同一文件的结果。")
                self.rows[key] = row
            if invalid:
                raise ValueError(f"编号 {invalid[0]:04} 不清晰，请补截该行。")
            self.report = (parse_rows(list(self.rows.values())) if mode == LEGACY
                           else parse_simple(self.rows, check, mode == DETAIL))
            self.render()
        except (OSError, ValueError, RuntimeError) as exc:
            self.report = None
            self.render()
            self.status.set(f"已收 {len(self.rows)} 组。{exc}")

    def load(self):
        paths = filedialog.askopenfilenames(parent=self.app.root, title="选择命令返回的结果截图",
            filetypes=[("截图", "*.png *.bmp *.jpg *.jpeg *.webp")])
        if paths:
            self.add_images(paths)

    def paste_shortcut(self, event):
        if self.app.tabs.select() == str(self):
            if isinstance(event.widget, ttk.Entry):
                try:
                    if not isinstance(ImageGrab.grabclipboard(), Image.Image):
                        return
                except OSError:
                    return
            self.paste()
            return "break"

    def paste(self):
        try:
            data = ImageGrab.grabclipboard()
            if isinstance(data, Image.Image):
                self.add_images([data])
            elif isinstance(data, list) and data:
                self.add_images(data)
            else:
                self.status.set("剪贴板中没有图片，请先复制返回结果截图。")
        except OSError as exc:
            self.status.set(str(exc))

    def snip(self):
        if self.app.worker_thread and self.app.worker_thread.is_alive():
            self.status.set("请等滚动截图结束后再框选。")
            return
        self.app.root.withdraw()
        self.after(220, self._select)

    def _select(self):
        self.pending_region = None
        try:
            self.selector(self.app.root, lambda r: setattr(self, "pending_region", r),
                          on_closed=lambda: self.after(150, self._grab))
        except Exception as exc:
            self.app.root.deiconify()
            self.status.set(f"框选失败。{exc}")

    def _grab(self):
        try:
            if self.pending_region:
                with mss.mss() as sct:
                    shot = sct.grab(self.pending_region.to_mss_dict())
                    image = Image.frombytes("RGB", shot.size, shot.rgb)
                self.after(10, lambda: self.add_images([image]))
        except Exception as exc:
            self.status.set(f"截图失败。{exc}")
        finally:
            self.app.root.deiconify()
            self.app.root.lift()
