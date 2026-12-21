"""Interactive Linux verification. All inputs stay local, source files are read-only."""
from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

import mss
from PIL import Image, ImageGrab

import line_compare as lc
import verify_flow as flow
from validate_dump import validate_file

STEPS = ("① Vim 准备", "② 整文件", "③ 每 400 行", "④ 每 50 行", "⑤ 逐行比对", "⑥ AI 提示词")
HINTS = (
    "在 Vim 普通模式依次执行，前两行按回车，最后按 gg。建议 Ctrl + 加号放大 1～2 档，保留左侧行号。",
    "另开 Linux 终端，进入原文件目录（不要在 Vim 正文输入）。执行下方命令，框选 wc 与 MD5 两行或手填。",
    "在 Linux 原文件目录二选一。第一条统计所有段，第二条 sed 只查指定区间。框选输出，双击异常段细分。",
    "在 Linux 原文件目录二选一。第一条每 50 行统计，第二条只查所填区间。框选输出，双击异常段查具体行。",
    "Linux 终端输出行号、字符数、UTF-8 字节数、校验数。只框数字区含末尾 0000 行。保留空格，不计换行。q 退出。",
    "复制前请核对截图目录与 Linux 校验值。提示词只在本机生成，不会发送文件或执行远程命令。",
)


def set_text(widget, value, readonly=False):
    widget.configure(state="normal")
    widget.delete("1.0", "end")
    widget.insert("1.0", value)
    if readonly:
        widget.configure(state="disabled")


class Verification(ttk.Frame):
    def __init__(self, parent, app, selector):
        super().__init__(parent, padding=(0, 4))
        self.app, self.selector = app, selector
        self.last_result = app.last_result_file
        self.columnconfigure(0, weight=1)
        self.rowconfigure(6, weight=1)
        self.step = 0
        self.memory = [""] * len(STEPS)
        self.ranges = {2: ("1", "400"), 3: ("1", "400"), 4: ("1", "")}
        self.use_crc = tk.BooleanVar(value=False)
        self.pending = None
        self.busy = False
        self.last_task = app.last_output_dir
        self.outputs = Path(app.output_dir_var.get())
        choices = lc.candidates(self.outputs)
        chosen = app.last_result_file
        self.local = tk.StringVar(value=str(chosen or ""))
        self.remote = tk.StringVar(value="schematic.txt")
        self.first = tk.StringVar(value="1")
        self.last = tk.StringVar(value="400")
        folder = app.last_output_dir or (chosen.parent if chosen else self.outputs)
        folder = next((folder / s for s in ("long_images", "screenshots") if (folder / s).is_dir()), folder)
        self.images = tk.StringVar(value=str(folder))
        self.help = tk.StringVar()
        self.summary = tk.StringVar()
        self.state_msg = tk.StringVar()
        self.steps = []
        self.details = {}
        self.diffs = []
        top = self.bar(0)
        ttk.Label(top, text="本地 TXT").pack(side="left")
        box = ttk.Combobox(top, textvariable=self.local, values=list(map(str, choices)), width=42)
        box.pack(side="left", fill="x", expand=True, padx=5)
        box.bind("<<ComboboxSelected>>", lambda e: self.choose(self.local.get()))
        box.bind("<Return>", lambda e: self.choose(self.local.get()))
        self.box = box
        ttk.Button(top, text="浏览", width=6, command=self.browse).pack(side="left")
        ttk.Label(top, text="  Linux 文件").pack(side="left")
        ttk.Entry(top, textvariable=self.remote, width=23).pack(side="left", padx=4)
        ttk.Button(top, text="刷新", width=6, command=self.refresh).pack(side="left")
        ttk.Button(top, text="换原稿", width=8, command=self.reset_stats).pack(side="left", padx=(3, 0))
        buttons = self.bar(1)
        for i, label in enumerate(STEPS):
            btn = ttk.Button(buttons, text=label, command=lambda i=i: self.goto(i))
            btn.pack(side="left", fill="x", expand=True, padx=2)
            self.steps.append(btn)
        cmd = self.bar(2)
        ttk.Label(cmd, textvariable=self.help, wraplength=880).pack(anchor="w")
        self.cmd = ScrolledText(cmd, height=4, wrap="char", font=("Consolas", 10), bg="#eef5fc", relief="flat")
        self.cmd.pack(fill="x", pady=3)
        self.cmd.bind("<Control-a>", self.select_command)
        ops = self.bar(3)
        self.copy_btn = ttk.Button(ops, text="复制命令", command=self.copy_command)
        self.copy_btn.pack(side="left")
        self.range_bar = ttk.Frame(ops)
        for label, var in (("起行", self.first), ("止行", self.last)):
            ttk.Label(self.range_bar, text=label).pack(side="left", padx=3)
            ttk.Entry(self.range_bar, width=6, textvariable=var).pack(side="left")
        self.extra = ttk.Frame(ops)
        self.extra.pack(side="right")
        self.entry = ScrolledText(self, height=4, wrap="char", font=("Consolas", 10), undo=True)
        self.entry.grid(row=4, column=0, sticky="ew", padx=12, pady=3)
        self.entry.bind("<<Modified>>", self.modified)
        stats = self.bar(5)
        ttk.Label(stats, textvariable=self.summary, foreground="#104877", wraplength=895).pack(anchor="w")
        self.note = ttk.Label(stats, textvariable=self.state_msg, foreground="#874406", wraplength=895)
        self.note.pack(anchor="w")
        area = self.bar(6)
        self.tree = ttk.Treeview(area, show="headings", selectmode="browse", height=6)
        scroll = ttk.Scrollbar(area, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(fill="both", expand=True)
        self.tree.tag_configure("warn", foreground="#a43c17", background="#fff3e8")
        self.tree.bind("<Double-1>", self.drill)
        self.tree.bind("<Return>", self.drill)
        self.preview = ScrolledText(self, height=3, wrap="char", font=("Consolas", 10))
        self.preview.grid(row=7, column=0, padx=12, pady=(2, 8), sticky="ew")
        self.tree.bind("<<TreeviewSelect>>", self.show_detail)
        for var in (self.first, self.last, self.remote, self.images, self.use_crc):
            var.trace_add("write", self.schedule)
        self.goto(1 if app.last_output_dir else 0)

    def select_command(self, event):
        self.cmd.tag_add("sel", "1.0", "end-1c")
        return "break"

    def bar(self, row):
        frame = ttk.Frame(self)
        frame.grid(row=row, column=0, padx=12, pady=4, sticky="nsew")
        return frame

    def reset_stats(self):
        """Start a new reference without touching any files."""
        if self.busy:
            return
        if any(self.memory) or self.entry.get("1.0", "end-1c").strip():
            if not messagebox.askyesno("切换原稿", "清空本次录入的 Linux 统计和区间？本地文件会保留。",
                                       parent=self.winfo_toplevel()):
                return
        self.memory = [""] * len(STEPS)
        set_text(self.entry, "")
        self.ranges = {2: ("1", "400"), 3: ("1", "400"), 4: ("1", "")}
        self.step = 0
        self.use_crc.set(False)
        self.goto(1)

    def sync_task(self):
        """Share capture and OCR results, including a re-run in the same folder."""
        if self.busy:
            return
        self.outputs = Path(self.app.output_dir_var.get())
        self.box.configure(values=list(map(str, lc.candidates(self.outputs))))
        folder = self.app.last_output_dir
        result = self.app.last_result_file
        if folder and (folder != self.last_task or result != self.last_result):
            old_folder = self.last_task
            self.last_task, self.last_result = folder, result
            img = next((folder/s for s in ("long_images", "screenshots") if (folder/s).is_dir()), folder)
            self.images.set(str(img))
            self.local.set(str(result or ""))
            self.goto(1 if result else 5)
            if old_folder and old_folder != folder and any(self.memory):
                self.state_msg.set("已切换任务。若 Linux 原稿也变了，请点「换原稿」清空原统计。")
        else:
            self.refresh()

    def copy_command(self):
        if self.pending:
            self.refresh()
        cmd = self.cmd.get("1.0", "end-1c")
        if cmd:
            self.copy(cmd.splitlines()[0] if self.step in (2, 3) else cmd)

    def copy_sed(self):
        try:
            self.copy(flow.sed_command(self.remote.get(), *self.span()))
        except ValueError as exc:
            self.state_msg.set(str(exc))

    def copy(self, value):
        self.clipboard_clear()
        self.clipboard_append(value)
        self.state_msg.set("已复制到本机剪贴板。远端禁用粘贴时，请按上方命令手动输入。")

    def choose(self, value):
        if not value:
            return
        self.local.set(value)
        parent = Path(value).parent
        for sub in ("long_images", "screenshots"):
            if (parent / sub).is_dir():
                self.images.set(str(parent / sub))
                break
        self.refresh()

    def browse(self):
        self.choose(filedialog.askopenfilename(parent=self.winfo_toplevel(), initialdir=self.outputs, title="选择本地生成文件"))

    def modified(self, _event):
        if self.entry.edit_modified():
            self.entry.edit_modified(False)
            self.schedule()

    def schedule(self, *_args):
        if self.pending:
            self.after_cancel(self.pending)
        self.pending = self.after(300, self.refresh)

    def goto(self, step):
        if self.busy:
            return
        self.memory[self.step] = self.entry.get("1.0", "end-1c")
        if self.step in self.ranges:
            self.ranges[self.step] = self.first.get(), self.last.get()
        self.step = step
        self.help.set(HINTS[step])
        for i, button in enumerate(self.steps):
            button.state(["disabled" if i == step else "!disabled"])
        self.range_bar.pack_forget()
        if step in self.ranges:
            x, y = self.ranges[step]
            self.first.set(x)
            self.last.set(y)
            self.range_bar.pack(side="left", padx=3)
        self.copy_btn.config(text="复制提示词" if step == 5 else "复制分段" if step in (2, 3) else "复制命令")
        for child in self.extra.winfo_children():
            child.destroy()
        def action(label, callback):
            ttk.Button(self.extra, text=label, command=callback).pack(side="left", padx=2)
        if step in (0, 5):
            self.entry.grid_remove()
            if step == 0:
                action("去截图", self.app.show_capture)
                action("校验文件", lambda: self.goto(1))
            else:
                ttk.Entry(self.extra, textvariable=self.images, width=45).pack(side="left")
                action("选截图目录", self.folder)
                self.cmd.configure(height=11)
        else:
            self.entry.grid()
            self.cmd.configure(height=4)
            if step in (2, 3):
                action("复制 sed", self.copy_sed)
            action("框选统计", self.snip)
            action("粘贴", self.paste)
            action("导入", self.load)
            action("清空", lambda: self.put(""))
            if step == 1:
                action("格式检查", self.validate)
            if step == 4:
                ttk.Checkbutton(self.extra, text="查等长错字", variable=self.use_crc).pack(side="left")
                action("导出", self.export)
        if step != 5:
            self.cmd.configure(height=4)
        set_text(self.entry, self.memory[step])
        self.entry.edit_reset()
        self.refresh()

    def folder(self):
        folder = filedialog.askdirectory(parent=self.winfo_toplevel(), initialdir=self.images.get())
        if folder:
            self.images.set(folder)

    def put(self, text, append=False):
        if append and self.entry.get("1.0", "end-1c").strip():
            self.entry.insert("end-1c", "\n" + text)
        else:
            set_text(self.entry, text)
        self.refresh()

    def table(self, headers, rows):
        self.tree.delete(*self.tree.get_children())
        self.tree.configure(columns=list(range(len(headers))))
        for i, header in enumerate(headers):
            self.tree.heading(i, text=header)
            self.tree.column(i, width=90 if len(headers) > 6 else 130, minwidth=50, anchor="center")
        for values, warn in rows:
            self.tree.insert("", "end", values=values, tags=("warn",) if warn else ())

    def span(self):
        a = int(self.first.get())
        b = int(self.last.get()) if self.last.get().strip() else None
        if a < 1 or (b is None and self.step != 4) or (b is not None and b < a):
            raise ValueError("请填写有效的起止行。逐行比对的止行可留空，表示到文件末尾。")
        return a, b

    def refresh(self):
        if self.pending:
            self.after_cancel(self.pending)
            self.pending = None
        self.details.clear()
        self.diffs = []
        self.summary.set("")
        self.state_msg.set("")
        self.table(("步骤", "使用提示"), [])
        set_text(self.preview, "", True)
        set_text(self.cmd, "", True)
        try:
            self.render()
        except (OSError, ValueError, UnicodeError) as exc:
            self.state_msg.set(str(exc))

    def render(self):
        step, name = self.step, self.remote.get()
        path = Path(self.local.get())
        data = self.entry.get("1.0", "end-1c")
        if step in self.ranges:
            a, b = self.span()
        if step == 0:
            cmd = ":set number\n:set mouse=a\ngg"
        elif step == 1:
            cmd = flow.basic_command(name)
        elif step in (2, 3):
            cmd = flow.block_command(name, 400) if step == 2 else flow.block_command(name, 50, a, b)
            cmd += "\n" + flow.sed_command(name, a, b)
        elif step == 4:
            if self.use_crc.get():
                self.help.set("Linux 需 Perl 和 Compress::Zlib。只框五列数字，第四列为 CRC32。码不同请回看对应行截图。按 q 退出。")
                cmd = lc.checksum_command(name, a, b)
            else:
                self.help.set(HINTS[4])
                cmd = lc.command(name, a, b)
        else:
            segments = []
            for page in (2, 3):
                raw = self.memory[page].strip()
                if raw.isdigit():
                    x, y = self.ranges[page]
                    raw = f"{x}-{y}: {raw}"
                if raw:
                    segments.append(raw)
            cmd = flow.template(self.images.get(), name, flow.parse_basic(self.memory[1]),
                                "\n".join(segments))
            if self.memory[4].strip() and path.is_file():
                ref = lc.parse_stats(self.memory[4])
                diffs = lc.compare(ref, lc.from_file(path))
                cmd += f"\n\n本地待核对文件 {path.name}，只可通过 Linux 命令输出和截图核对原件，不直接访问原件。"
                cmd += f"\n有效统计 {len(ref.rows)} 行，包含 CRC32 的有 {len(ref.checks)} 行。以下仅列当前已比对的差异。"
                if ref.warnings:
                    cmd += "\n统计未完全确认，请核对缺号、截图和校验提示。"
                for kind in sorted({d.kind for d in diffs}):
                    nums = [str(d.remote or d.local) for d in diffs if d.kind == kind]
                    cmd += f"\n{kind}（{len(nums)} 行）  " + "、".join(nums)
        set_text(self.cmd, cmd, True)
        if step in (0, 5):
            self.summary.set("使用顺序    准备截图 → 核对总量 → 缩小差异范围 → 逐行复核 → 生成提示词")
            self.table(("阶段", "何时使用", "操作"), [
                (("整文件", "已有 TXT 或准备转录", "填入 wc 和 MD5"), False),
                (("分段统计", "总字节或 MD5 不同", "双击分段向下细查"), False),
                (("逐行比对", "定位漏行、长度变化", "框选数字表，按需查等长错字"), False),
                (("提示词", "需人工或 AI 复核", "选择截图目录后复制"), False)])
            set_text(self.preview, "本机只读取你选择的文件，不会覆盖原文。请确认顶部的文件对应同一份 Linux 原稿。", True)
            return
        if not path.is_file():
            self.state_msg.set("请在上方选择已生成的本地 TXT。可先录入远端数据，再选文件。")
            return
        info = flow.inspect_file(path)
        self.summary.set(f"本地 {len(info.lengths)} 个逻辑行  ·  wc -l {info.newlines}  ·  {info.size} 字节  ·  {info.eol}  ·  MD5 {info.md5}")
        if step == 1:
            expected = flow.parse_basic(data)
            got = (info.newlines, info.size, info.md5)
            self.table(("项目", "Linux 参照", "本地值", "结果"), [
                ((key, x if x is not None else "待输入", y, "待输入" if x is None else "一致" if x == y else "不同"),
                 x is not None and x != y)
                for key, x, y in zip(("wc -l", "字节", "MD5"), expected, got)])
            for col, width in enumerate([95, 305, 305, 95]):
                self.tree.column(col, width=width)
            if expected == got:
                self.state_msg.set("三项一致。请确认文件名和录入的 MD5 无误。")
            elif any(x is not None and x != y for x, y in zip(expected, got)):
                self.state_msg.set("有差异。请检查换行和 BOM，然后进入「每 400 行」定位。")
            else:
                self.state_msg.set("待核对。可手填两行，首行输入换行数和字节数（空格分隔），第二行输入 32 位 MD5。")
            set_text(self.preview, "格式检查仅适用于 Cadence dump。分段长度一致也可能存在等长错字。", True)
        elif step in (2, 3):
            blocks = flow.parse_blocks(data, a, b)
            if not blocks:
                lo, hi, width = (1, len(info.lengths), 400) if step == 2 else (a, min(b, len(info.lengths)), 50)
                blocks = [(i, min(i+width-1, hi), None) for i in range(lo, hi+1, width)]
            out = []
            for x, y, n in blocks:
                actual = info.block(x, y)
                missing = y > len(info.lengths) and n is not None and len(data.strip().splitlines()) > 1
                flag = n is not None and (actual != n or missing)
                label = "待输入" if n is None else "本地行不足" if missing else "不同" if flag else "字节相同"
                out.append(((x, y, n if n is not None else "", actual, actual-n if n is not None else "", label), flag))
            self.table(("起行", "止行", "Linux 字节", "本地字节", "本地 − Linux", "状态"), out)
            self.state_msg.set(f"已输入 {sum(n is not None for _, _, n in blocks)} 段，异常 {sum(flag for _, flag in out)} 段。双击任意段继续定位。")
            if step == 2 and data.strip() and blocks:
                wc, total, _ = flow.parse_basic(self.memory[1])
                covered = blocks[0][0] == 1 and all(left[1]+1 == right[0] for left, right in zip(blocks, blocks[1:]))
                if not covered or (wc is not None and blocks[-1][1] < wc):
                    self.state_msg.set("只覆盖部分行或分段不连续。请检查漏识别的区间，双击已列区间可细查。")
                elif total is not None and sum(n for _, _, n in blocks) != total:
                    self.state_msg.set("分段合计和 Linux 总字节不一致。请先核对统计截图是否漏段或读错数字。")
            set_text(self.preview, "只比较已输入区间。相同字节数不能证明内容相同。若 MD5 仍不同，请在逐行比对中勾选「查等长错字」。", True)
        else:
            self.lines(path, data, a, b)

    def lines(self, path, data, a, b):
        local = lc.from_file(path)
        if not data.strip():
            self.state_msg.set("请框选 Linux 数字表或导入统计 TXT / 图片。勾选「查等长错字」可比较行校验码。")
            return
        ref = lc.parse_stats(data, a, b)
        total = ref.total if ref.total is not None else "未知"
        tip = f"有效 {len(ref.rows)} 行，原件共 {total} 行，含校验码 {len(ref.checks)} 行。"
        if ref.warnings:
            tip = f"统计待复核 {len(ref.warnings)} 项。{ref.warnings[0]}。仅比较有效行。"
        elif self.use_crc.get() and len(ref.checks) < len(ref.rows):
            tip += " 部分行缺校验码，需导入五列统计。"
        if not ref.warnings and not ref.checks:
            tip += " 长度相同仍可能有错字。"
        self.diffs = lc.compare(ref, local)
        self.table(lc.HEADERS[:-1], [(d.values()[:-1], True) for d in self.diffs])
        if ref.complete and ref.total != local.total:
            tip += " 行数不同，已尝试对齐，漏行位置需复核。"
        self.state_msg.set(f"差异 {len(self.diffs)} 行（本地 − 参照）。{tip}")
        self.details = dict(zip(self.tree.get_children(), self.diffs))
        self.pair = ref, local
        set_text(self.preview, "\n".join(ref.warnings) if ref.warnings else "单击查看本地内容，双击获取远端查看该行的命令。校验码只能定位到行，仍需查看原始截图。", True)

    def show_detail(self, _event):
        sel = self.tree.selection()
        if not sel or sel[0] not in self.details:
            return
        item = self.details[sel[0]]
        ref, local = self.pair
        parts = []
        for label, doc, n in (("参照", ref, item.remote), ("本地", local, item.local)):
            if n and doc.text is not None:
                text = doc.text[n-1]
                start = max(0, (item.column or 1)-41)
                parts.append(f"{label} {n} 行（从第 {start+1} 列）  {text[start:]}")
        set_text(self.preview, "\n".join(parts), True)

    def drill(self, _event):
        sel = self.tree.selection()
        if not sel:
            return
        values = self.tree.item(sel[0], "values")
        if self.step in (2, 3):
            if tuple(self.ranges[self.step+1]) != tuple(values[:2]):
                self.memory[self.step+1] = ""
            self.ranges[self.step+1] = values[:2]
            self.goto(self.step+1)
        elif self.step == 4 and sel[0] in self.details:
            d = self.details[sel[0]]
            if d.remote:
                set_text(self.cmd, f"sed -n '{d.remote}p' {flow.quote(self.remote.get())}", True)
                self.state_msg.set("上方命令可在 Linux 查看该行。点击刷新恢复统计命令。")

    def validate(self):
        try:
            issues = validate_file(Path(self.local.get()))
            self.table(("行号", "类型", "复核内容"), [(row, True) for row in issues])
            self.state_msg.set(f"格式检查发现 {len(issues)} 项。字段数按同类多数值提示，需回看原稿。点击刷新返回整文件比对。")
        except (OSError, ValueError) as exc:
            self.state_msg.set(str(exc))

    def export(self):
        self.refresh()
        if not self.diffs:
            self.state_msg.set("没有可导出的差异行。")
            return
        filename = filedialog.asksaveasfilename(parent=self.winfo_toplevel(), defaultextension=".csv",
                                                initialfile="差异行.csv", title="另存差异清单（请选择新文件名）")
        if filename:
            try:
                lc.export_csv(Path(filename), self.diffs)
                self.state_msg.set(f"已另存 {filename}")
            except OSError as exc:
                self.state_msg.set(f"未写入，请选择新文件名。{exc}")

    def paste(self):
        try:
            image = ImageGrab.grabclipboard()
            if isinstance(image, Image.Image):
                self.recognize([image])
            else:
                self.put(self.clipboard_get(), append=self.step == 4)
        except (tk.TclError, OSError, ValueError) as exc:
            self.state_msg.set(f"未读到图片或文本。{exc}")

    def load(self):
        files = filedialog.askopenfilenames(parent=self.winfo_toplevel(), title="导入 Linux 统计结果，可多选图片",
                filetypes=[("统计文件", "*.png *.jpg *.jpeg *.bmp *.txt *.tsv *.log"), ("全部文件", "*.*")])
        if files:
            paths = list(map(Path, files))
            try:
                if all(p.suffix.lower() in (".txt", ".log", ".tsv") for p in paths):
                    self.put("\n".join(p.read_text("utf-8-sig") for p in paths))
                else:
                    self.recognize(paths)
            except (OSError, ValueError) as exc:
                self.state_msg.set(str(exc))

    def snip(self):
        if self.busy:
            return
        if self.app.worker_thread and self.app.worker_thread.is_alive():
            self.state_msg.set("请等截图或识别完成后再框选。")
            return
        self.app.root.withdraw()
        def open_selector():
            try:
                self.selector(self.app.root, self.grab_region, on_closed=lambda: self.after(350, self.restore))
            except Exception as exc:
                self.restore()
                self.state_msg.set(str(exc))
        self.after(250, open_selector)

    def restore(self):
        self.app.root.deiconify()
        self.app.root.lift()

    def grab_region(self, region):
        self.after(120, lambda: self._capture_region(region))

    def _capture_region(self, region):
        try:
            with mss.mss() as sct:
                shot = sct.grab(region.to_mss_dict())
                img = Image.frombytes("RGB", shot.size, shot.rgb)
            self.recognize([img])
        except Exception as exc:
            self.state_msg.set(f"框选识别失败。{exc}")

    def recognize(self, sources):
        if self.busy:
            return
        self.busy = True
        self.state_msg.set("正在本地识别统计表，请稍候…")
        initial = self.entry.get("1.0", "end-1c")
        results = []
        def worker():
            try:
                lines = []
                with tempfile.TemporaryDirectory(prefix="scroll-stats-") as tmp:
                    for src in sources:
                        if isinstance(src, Image.Image):
                            path = Path(tmp) / "snip.png"
                            src.save(path)
                        else:
                            path = src
                        lines.extend(self.app.ocr_engine.recognize_image(path))
                results.append(("\n".join(lines), None))
            except Exception as exc:
                results.append(("", str(exc)))
        def poll():
            if not results:
                self.after(100, poll)
                return
            self.busy = False
            text, error = results[0]
            if not text:
                self.state_msg.set(error or "未识别到数字，请放大终端字体并只框选统计区域。")
            else:
                self.put(text, append=bool(initial.strip()) or self.entry.get("1.0", "end-1c") != initial)
        threading.Thread(target=worker, daemon=True).start()
        self.after(100, poll)
