"""Read the same local Markdown guide used on GitHub, with section navigation."""
from pathlib import Path
import sys
import tkinter as tk
from tkinter import ttk
from tkinter.scrolledtext import ScrolledText


class UserGuide(ttk.Frame):
    def __init__(self, parent):
        super().__init__(parent, padding=12)
        menu = tk.Listbox(self, width=28, borderwidth=0, highlightthickness=0,
                          font=("Microsoft YaHei UI", 10), activestyle="none",
                          selectbackground="#195899", selectforeground="white",
                          bg="#edf3fa", fg="#153b60", exportselection=False)
        menu.pack(side="left", fill="y", padx=(0, 12))
        text = ScrolledText(self, wrap="char", padx=18, pady=12, relief="flat",
                            font=("Microsoft YaHei UI", 10), spacing2=4, spacing3=7)
        text.pack(side="right", fill="both", expand=True)
        text.tag_configure("heading", font=("Microsoft YaHei UI", 13, "bold"),
                           foreground="#164c83", spacing1=10, spacing3=9)
        text.tag_configure("code", font=("Consolas", 11), background="#edf3fa", lmargin1=12)
        positions = []
        base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
        guide = base / "docs" / "使用说明.md"
        try:
            lines = guide.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = ["使用说明未找到。请检查 docs 目录是否完整。"]
        code = False
        for line in lines:
            if line.startswith("```"):
                code = not code
            elif line.startswith("## "):
                menu.insert("end", line[3:])
                positions.append(text.index("end-1c"))
                text.insert("end", line[3:] + "\n", "heading")
            elif line and not line.startswith("# "):
                text.insert("end", line + "\n", "code" if code else "body")
        text.config(state="disabled")

        def navigate(_event):
            if menu.curselection():
                text.yview(positions[menu.curselection()[0]])

        menu.bind("<<ListboxSelect>>", navigate)
