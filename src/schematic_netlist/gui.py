"""Desktop GUI: drop a schematic PDF, click one button, get the analysis files.

Each scan runs in its own process (appshell.JobProcess) and reports back through a queue drained on
the Tk main thread (widgets must only be touched there), so the window never competes with the scan
for Python's interpreter lock. Drag-and-drop needs the optional `tkinterdnd2`
package; without it the Browse button still works.
"""
from __future__ import annotations

import contextlib
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from typing import Optional

import tkinter as tk
from tkinter import filedialog, ttk
from tkinter import font as tkfont

import pdfplumber
from PIL import Image, ImageDraw, ImageTk

from . import __version__, appshell
from .analyze import OUTPUTS, analyze_pdf, bad_file_name
from .netlist import ExtractionCancelled

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD

    _DND_AVAILABLE = True
except ImportError:
    _DND_AVAILABLE = False

_BaseTk = TkinterDnD.Tk if _DND_AVAILABLE else tk.Tk

APP_NAME = "SchematicNetlist"
APP_ID = "SchematicNetlist.App"
ICON = Path(__file__).resolve().parent / "assets" / "icon.ico"  # drawn by src/make_assets.py
APP_INFO = appshell.AppInfo(
    name=APP_NAME, version=__version__, author="sphrd",
    description="Turns a schematic PDF into components, nets, an HSPICE deck and an Excel report.",
    licence="Free and open source (MIT licence).", repo="sphrd/SchematicNetlist", asset="SchematicNetlist.exe",
    icon_png=ICON.with_suffix(".png"),
)
RUN_TEXT = "Analyze schematic"
# The log box does not wrap: a wrapped long line slows Tk steeply (10,000 characters ~0.1 s per update,
# 50,000 ~1 s). Unwrapped, scrolling sideways still costs ~0.3 s at 20,000 characters and ~5 s at 100,000
# (21 ms at 5,000), so lines longer than LOG_LINE_MAX are cut; the engine log file keeps the full text.
LOG_LINE_MAX = 5000
LOG_MAX_LINES = 5000


def _log_display(text: str) -> str:
    return "\n".join(
        line if len(line) <= LOG_LINE_MAX
        else f"{line[:LOG_LINE_MAX]} ... [{len(line) - LOG_LINE_MAX:,} more characters in the engine log file]"
        for line in text.split("\n")
    )
OUTPUT_LABELS = {
    "excel": "Excel analysis report (<name>_analysis.xlsx)",
    "spice": "HSPICE netlist (<name>.sp)",
    "netlist": "Flat netlist (<name>_netlist.txt / .json)",
}

# Dark theme, used by every widget.
BG = "#222831"
SURFACE = "#2d333d"
BORDER = "#3a414c"
FG = "#ffffff"
MUTED = "#aab4c0"
LOG_FG = "#d8dee9"
DISABLED_FG = "#6b7480"
ACCENT = "#4da3ff"
ACCENT_ACTIVE = "#7bbcff"
WARN = "#e0a030"
WARN_BG = "#3d3522"
WARN_FG = "#ffd27a"
PILL = "#5c6470"
PILL_HOVER = "#7a828e"
FONT = ("Segoe UI", 10)

LABEL = {"bg": BG, "fg": FG, "font": FONT}
FIELD = {
    "bg": SURFACE, "fg": FG, "insertbackground": FG, "relief": "flat", "bd": 0, "highlightthickness": 0,
    "font": FONT,
}

_CORNERS: dict = {}


def _corner_images(r: int, fill: str, outline: Optional[str], bg: str) -> list:
    """Anti-aliased corner tiles (nw, ne, sw, se) of a rounded rectangle, cached per style."""
    key = (r, fill, outline, bg)
    if key not in _CORNERS:
        s, d = 4, 2 * r + 2
        img = Image.new("RGB", (d * s, d * s), bg)
        ImageDraw.Draw(img).rounded_rectangle(
            (0, 0, d * s - 1, d * s - 1), radius=r * s, fill=fill, outline=outline, width=s
        )
        img = img.resize((d, d), Image.LANCZOS)
        c = r + 1
        _CORNERS[key] = [
            ImageTk.PhotoImage(img.crop(box)) for box in ((0, 0, c, c), (c, 0, d, c), (0, c, c, d), (c, c, d, d))
        ]
    return _CORNERS[key]


def _paint_round_rect(canvas: tk.Canvas, w: int, h: int, r: int, fill: str, outline: Optional[str]) -> None:
    canvas.delete("shape")
    r = max(1, min(r, w // 2 - 1, h // 2 - 1))
    c = r + 1
    canvas.create_rectangle(c, 0, w - c, h, fill=fill, width=0, tags="shape")
    canvas.create_rectangle(0, c, w, h - c, fill=fill, width=0, tags="shape")
    if outline:
        for box in ((c, 0, w - c, 1), (c, h - 1, w - c, h), (0, c, 1, h - c), (w - 1, c, w, h - c)):
            canvas.create_rectangle(*box, fill=outline, width=0, tags="shape")
    nw, ne, sw, se = _corner_images(r, fill, outline, canvas.cget("bg"))
    for img, x, y, anchor in ((nw, 0, 0, "nw"), (ne, w, 0, "ne"), (sw, 0, h, "sw"), (se, w, h, "se")):
        canvas.create_image(x, y, image=img, anchor=anchor, tags="shape")
    canvas.tag_lower("shape")


def _pill_image(color: str, width: int = 10, thickness: int = 6, height: int = 20,
                horizontal: bool = False) -> ImageTk.PhotoImage:
    s = 4
    img = Image.new("RGBA", (width * s, height * s), (0, 0, 0, 0))
    x0 = (width - thickness) * s // 2
    ImageDraw.Draw(img).rounded_rectangle(
        (x0, 0, x0 + thickness * s - 1, height * s - 1), radius=thickness * s // 2, fill=color
    )
    img = img.resize((width, height), Image.LANCZOS)
    return ImageTk.PhotoImage(img.transpose(Image.Transpose.ROTATE_90) if horizontal else img)


class _RoundedBox(tk.Canvas):
    """Rounded panel; put children in `.inner` (packed into the canvas so its size follows them)."""

    def __init__(
        self, parent: tk.Misc, fill: str, outline: Optional[str] = BORDER, radius: int = 12, pad: int = 8
    ) -> None:
        super().__init__(parent, bg=parent.cget("bg"), highlightthickness=0, bd=0)
        self._fill, self._outline, self._radius = fill, outline, radius
        self.inner = tk.Frame(self, bg=fill)
        self.inner.pack(fill="both", expand=True, padx=pad, pady=pad)
        self.bind("<Configure>", lambda _e: self._repaint(), add="+")

    def set_outline(self, color: Optional[str]) -> None:
        self._outline = color
        self._repaint()

    def _repaint(self) -> None:
        _paint_round_rect(self, self.winfo_width(), self.winfo_height(), self._radius, self._fill, self._outline)


class _RoundButton(tk.Canvas):
    """Rounded, hover-highlighted button; `config(text=..., state=...)` works like tk.Button."""

    _KINDS = {
        "primary": (ACCENT, ACCENT_ACTIVE, BG),
        "warn": (WARN, WARN_FG, BG),
        "secondary": (BORDER, "#4a525e", FG),
    }

    def __init__(
        self, parent: tk.Misc, text: str, command, kind: str = "secondary", font=FONT,
        width: Optional[int] = None, height: int = 1, state: str = "normal",
    ) -> None:
        self._text, self._state, self._command, self._hover = text, state, command, False
        self._fill, self._hover_fill, self._fg = self._KINDS[kind]
        self._font = tkfont.Font(font=font)
        w = (self._font.measure("0") * width if width else self._font.measure(text)) + 32
        h = self._font.metrics("linespace") * height + 12
        super().__init__(parent, bg=parent.cget("bg"), width=w, height=h, highlightthickness=0, bd=0)
        self.bind("<Configure>", lambda _e: self._draw())
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self.bind("<ButtonRelease-1>", self._on_release)

    def configure(self, cnf=None, **kw):
        kw = {**(cnf or {}), **kw}
        changed = False
        for key in ("text", "state"):
            if key in kw:
                setattr(self, f"_{key}", kw.pop(key))
                changed = True
        result = super().configure(**kw) if kw else None
        if changed:
            self._draw()
        return result

    config = configure

    def _set_hover(self, hover: bool) -> None:
        self._hover = hover
        self._draw()

    def _on_release(self, event) -> None:
        inside = 0 <= event.x < self.winfo_width() and 0 <= event.y < self.winfo_height()
        if inside and self._state != "disabled":
            self._command()

    def _draw(self) -> None:
        w = self.winfo_width() if self.winfo_width() > 1 else int(self.cget("width"))
        h = self.winfo_height() if self.winfo_height() > 1 else int(self.cget("height"))
        enabled = self._state != "disabled"
        fill = (self._hover_fill if self._hover else self._fill) if enabled else "#333a45"
        super().configure(cursor="hand2" if enabled else "arrow")
        _paint_round_rect(self, w, h, 8, fill, None)
        self.delete("label")
        self.create_text(
            w / 2, appshell.text_top(self, self._font, h), anchor="n", text=self._text,
            fill=self._fg if enabled else DISABLED_FG, font=self._font, tags="label",
        )


class _Check(tk.Frame):
    """Themed check box (tk.Checkbutton draws a native grey square)."""

    def __init__(self, parent: tk.Misc, text: str, variable: tk.BooleanVar) -> None:
        super().__init__(parent, bg=parent.cget("bg"))
        self._var = variable
        self._box = tk.Canvas(self, width=18, height=18, bg=parent.cget("bg"), highlightthickness=0, cursor="hand2")
        self._box.pack(side="left")
        label = tk.Label(self, text=text, bg=parent.cget("bg"), fg=FG, font=FONT, cursor="hand2")
        label.pack(side="left", padx=(6, 0))
        for w in (self, self._box, label):
            w.bind("<Button-1>", lambda _e: self._var.set(not self._var.get()))
        self._var.trace_add("write", lambda *_a: self._draw())
        self._draw()

    def _draw(self) -> None:
        on = self._var.get()
        _paint_round_rect(self._box, 18, 18, 4, ACCENT if on else SURFACE, None if on else BORDER)
        self._box.delete("tick")
        if on:
            self._box.create_line(4, 9, 8, 13, 14, 5, fill=BG, width=2, capstyle="round", joinstyle="round", tags="tick")


def _boxed(parent: tk.Misc, widget_cls, **kw) -> tuple[_RoundedBox, tk.Widget]:
    """Input widget inside a rounded box whose outline turns accent-blue on focus."""
    box = _RoundedBox(parent, SURFACE, radius=8, pad=5)
    widget = widget_cls(box.inner, **kw)
    widget.pack(side="left", fill="x", expand=True)
    widget.bind("<FocusIn>", lambda _e: box.set_outline(ACCENT), add="+")
    widget.bind("<FocusOut>", lambda _e: box.set_outline(BORDER), add="+")
    if widget_cls is tk.Entry:
        widget.bind("<Return>", lambda _e: widget.winfo_toplevel().focus_set(), add="+")  # Enter ends editing
    return box, widget


def _notify(heading: str, body: str) -> None:
    """Themed modal notice in the app's dialog frame."""
    app = tk._default_root
    appshell.message(app, APP_INFO, sys.modules[__name__], heading, body)


def _folder_writable(folder: Path) -> bool:
    # os.access ignores Windows ACLs and read-only shares, so actually try to create a file
    try:
        with tempfile.TemporaryFile(dir=folder):
            return True
    except OSError:
        return False


def _warn_read_only(path: Path) -> None:
    _notify(
        "Read-only folder",
        f"This file is in a folder that can't be written to:\n\n{path.parent}\n\n"
        "The results are saved next to the file, so move it to a folder you can write to "
        "(for example Documents or Desktop) and select it again.",
    )


def _analyze_job(send, cancelled, pdf_path: Path, name: str, outputs: list[str], out_dir: Path):
    """Runs in the scan process (appshell.JobProcess): only small messages go back to the window."""
    try:
        send("log", f"Extracting the circuit from {pdf_path.name} ...")
        res = analyze_pdf(
            pdf_path, name, out_dir, outputs,
            progress=lambda current, total: send("progress", f"Analyzing page {current}/{total}..."),
            cancel_check=cancelled,
            activity=lambda page, state, text: send("activity", (page, state, text)),
        )
        for line in res.log:  # the engine log file's lines, all of them
            send("log", line)
        c = res.circuit
        return "done", {"parts": len(c.parts), "nets": len(c.nets), "pages": len(c.pages),
                        "files": [f.name for f in res.files]}
    except ExtractionCancelled:
        return "cancelled", None
    except Exception as e:  # noqa: BLE001 -- top-level job: surface every failure to the UI
        return "error", f"{e}\n\n{traceback.format_exc()}"


class _SpinnerOverlay(tk.Frame):
    """Full-window run view: spinner, live status text, a scrollable list of everything the engine read
    and found this run, and a Cancel button. When the run succeeds it stays up: the spinner becomes a
    big tick, the result is shown and **Open output folder** / **Close** replace Cancel."""

    def __init__(self, parent: tk.Misc, on_cancel, on_open_folder, on_close) -> None:
        super().__init__(parent, bg=BG)
        # top-down: spinner and status at the top, the buttons at the bottom, the log takes the height
        # between them (it grows with the window)
        center = tk.Frame(self, bg=BG)
        center.pack(fill="y", expand=True, pady=(28, 22))
        self.finished = False

        self.spinner = appshell.CometSpinner(center, 64, BG)
        self.spinner.pack(pady=(0, 14))
        self._tick = ImageTk.PhotoImage(appshell.check_image(64, BG))

        # the current step, and under it the page count, which stays while the later steps run
        self.status_var = tk.StringVar(value="Analyzing...")
        self._status = tk.Label(
            center, textvariable=self.status_var, fg=FG, bg=BG, font=("Segoe UI", 11), wraplength=420,
            justify="center", height=2,
        )
        self._status.pack()
        self.workers_var = tk.StringVar(value="")
        self._workers = tk.Label(center, textvariable=self.workers_var, fg=appshell.TOKENS["disabled_fg"], bg=BG,
                                 font=("Segoe UI", 8))
        self._workers.pack()
        self._detail = tk.Label(center, text="", fg=MUTED, bg=BG, font=FONT, wraplength=460, justify="center")

        buttons = tk.Frame(center, bg=BG)
        buttons.pack(side="bottom", pady=(16, 0))

        self.activity = appshell.ActivityLog(center, BG, rows=12)
        self.activity.pack(pady=(14, 0), fill="y", expand=True)
        self.cancel_button = _RoundButton(buttons, "Cancel", on_cancel, width=10)
        self._close_button = _RoundButton(buttons, "Close", on_close, width=10)
        self._open_button = _RoundButton(buttons, "Open output folder", on_open_folder, kind="primary")
        self.bind("<Return>", lambda _e: self.finished and on_open_folder())
        self.bind("<Escape>", lambda _e: self.finished and on_close())

    @property
    def busy(self) -> bool:
        return bool(self.winfo_ismapped()) and not self.finished

    def show(self) -> None:
        # below the title bar, so the window can still be moved, minimised and closed while busy
        self.finished = False
        self._status.configure(font=("Segoe UI", 11), height=2)
        self.workers_var.set("")
        self._detail.pack_forget()
        self._open_button.pack_forget()
        self._close_button.pack_forget()
        self.cancel_button.pack()
        self.activity.clear()
        self.cancel_button.config(state="normal")
        self.place(x=0, y=appshell.TITLE_H, relwidth=1, relheight=1, height=-appshell.TITLE_H)
        self.lift()
        self.spinner.start()

    def finish(self, summary: str) -> None:
        """Success: keep the run's activity on screen and offer the output folder."""
        self.finished = True
        self.spinner.stop()
        self.spinner.configure(image=self._tick)
        self.activity.finish()
        self.status_var.set("Scan done")
        self._status.configure(font=("Segoe UI", 13, "bold"), height=1)
        self._detail.configure(text=summary)
        self.workers_var.set("")
        self._detail.pack(after=self._workers, pady=(4, 0))
        self.cancel_button.pack_forget()
        self._close_button.pack(side="left")
        self._open_button.pack(side="left", padx=(10, 0))
        self.focus_set()

    def hide(self) -> None:
        self.finished = False
        self.spinner.stop()
        self.activity.clear()
        self.place_forget()

    def set_status(self, text: str) -> None:
        self.status_var.set(text)

    def set_workers(self, text: str) -> None:
        self.workers_var.set(text)


# "2 pages at a time (2 reader processes on 4 CPU cores)" / "one page at a time (1 reader process, 4 CPU cores)"
_WORKERS_RE = re.compile(r",?\s*(\d+|one) pages? at a time\b.*?(\d+) CPU cores?\)?", re.I)


def _split_workers(step: str) -> tuple[str, Optional[str]]:
    """(the step without its parallel-reader detail, "(running M parallel workers on N CPU cores)")."""
    m = _WORKERS_RE.search(step)
    if m is None:
        return step, None
    n = 1 if m.group(1).lower() == "one" else int(m.group(1))
    what = f"{n} parallel workers" if n > 1 else "1 worker"
    return step[:m.start()].rstrip(" ,("), f"(running {what} on {m.group(2)} CPU cores)"


class App(_BaseTk):
    def __init__(self) -> None:
        super().__init__()
        self.title(APP_NAME)
        self.geometry("640x640")
        self.minsize(640, 600)
        self._set_icon()  # before the window is first shown: the taskbar reads the icon only once
        self._apply_theme()

        self.pdf_path: Optional[Path] = None
        self._out_dir: Optional[Path] = None
        self._job: Optional[appshell.JobProcess] = None
        self._cancel_dialog: appshell.AppDialog | None = None
        self._queue: "queue.Queue[tuple[str, object]]" = queue.Queue()
        self._log_pending: list[str] = []
        self._reading = False  # pages are being read: the status shows the page count
        appshell.install(self, APP_INFO, sys.modules[__name__], can_restart=lambda: not self._overlay.busy,
                         busy_text="Wait until the current analysis has finished, then restart.")
        self._build_ui()
        self._overlay = _SpinnerOverlay(
            self, on_cancel=self._on_cancel, on_open_folder=self._on_open_folder, on_close=self._overlay_close,
        )
        self.protocol("WM_DELETE_WINDOW", self.destroy)  # Alt+F4 / taskbar close also stops a running scan
        self.after(100, self._drain_queue)

    def _apply_theme(self) -> None:
        self.configure(bg=BG)
        style = ttk.Style(self)
        style.theme_use("clam")  # the native Windows theme ignores ttk colours
        # Thin grey rounded thumb, no arrows, trough blends into the background.
        self._pill_images = (_pill_image(PILL), _pill_image(PILL_HOVER))
        style.element_create(
            "pill.thumb", "image", self._pill_images[0],
            ("pressed", self._pill_images[1]), ("active", self._pill_images[1]), border=5, sticky="ns",
        )
        style.layout(
            "Vertical.TScrollbar",
            [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [("pill.thumb", {"expand": "1", "sticky": "ns"})]})],
        )
        self._hpill_images = (_pill_image(PILL, horizontal=True), _pill_image(PILL_HOVER, horizontal=True))
        style.element_create(
            "hpill.thumb", "image", self._hpill_images[0],
            ("pressed", self._hpill_images[1]), ("active", self._hpill_images[1]), border=5, sticky="ew",
        )
        style.layout(
            "Horizontal.TScrollbar",
            [("Horizontal.Scrollbar.trough", {"sticky": "ew", "children": [("hpill.thumb", {"expand": "1", "sticky": "ew"})]})],
        )
        for name, trough in (("Vertical.TScrollbar", BG), ("Log.Vertical.TScrollbar", SURFACE),
                             ("Log.Horizontal.TScrollbar", SURFACE)):
            style.configure(name, troughcolor=trough, bordercolor=trough, lightcolor=trough, darkcolor=trough)
        if sys.platform == "win32":
            import ctypes

            self.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(self.winfo_id())
            dark = ctypes.c_int(1)
            # DWMWA_USE_IMMERSIVE_DARK_MODE; ignored on Windows versions without it.
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark), ctypes.sizeof(dark))

    def _set_icon(self) -> None:
        if sys.platform == "win32":
            import ctypes

            # own taskbar identity: without it a source run is grouped under (and shows) python.exe's icon
            with contextlib.suppress(OSError, AttributeError):
                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
        if ICON.exists():
            with contextlib.suppress(tk.TclError):
                self.iconbitmap(default=str(ICON))  # title bar + taskbar, inherited by dialogs

    def _build_ui(self) -> None:
        pad = {"padx": 15, "pady": 5}

        self._canvas = tk.Canvas(self, bg=BG, highlightthickness=0, yscrollincrement=1)
        page_scroll = ttk.Scrollbar(self, orient="vertical", command=self._canvas.yview)
        self._canvas.configure(yscrollcommand=page_scroll.set)
        page_scroll.pack(side="right", fill="y")
        self._canvas.pack(side="left", fill="both", expand=True)
        body = tk.Frame(self._canvas, bg=BG)
        self._body = body
        self._body_item = self._canvas.create_window(0, 0, window=body, anchor="nw")
        self._canvas.bind("<Configure>", lambda _e: self._fit_body())
        self.bind_all("<MouseWheel>", self._on_mousewheel)
        with contextlib.suppress(tk.TclError):  # <TouchpadScroll> (two-finger trackpad) exists from Tk 9
            self.bind_all("<TouchpadScroll>", self._on_touchpad)

        # Everything above the log keeps the width it has in the smallest (= initial) window; only the
        # log widens with the window (`_fit_body`).
        top = tk.Frame(body, bg=BG)
        top.pack(fill="x")
        self._top, self._top_pad = top, 0

        self.drop_zone = _RoundedBox(top, SURFACE, pad=10)
        self.drop_zone.pack(fill="x", padx=15, pady=(15, 10))
        drop = self.drop_zone.inner
        hint = tk.Label(
            drop,
            text="Drag & drop a schematic PDF here, or" if _DND_AVAILABLE else "Choose a schematic PDF",
            bg=SURFACE,
            fg=FG,
            font=("Segoe UI", 11),
        )
        hint.pack(pady=(20, 2))
        browse_button = _RoundButton(drop, "Browse...", self._on_browse, width=12)
        browse_button.pack(pady=10)
        self.preview_label = tk.Label(drop, bg=SURFACE)
        self.preview_label.pack(pady=4)
        self.file_label = tk.Label(drop, text="No file selected.", bg=SURFACE, fg=MUTED, font=FONT)
        self.file_label.pack(pady=(0, 8))
        if _DND_AVAILABLE:
            # Drops land on the innermost widget, so every child must be a target too.
            for widget in (self.drop_zone, drop, hint, browse_button, self.preview_label, self.file_label):
                widget.drop_target_register(DND_FILES)
                widget.dnd_bind("<<Drop>>", self._on_drop)

        form = tk.Frame(top, bg=BG)
        form.pack(fill="x", **pad)
        form.columnconfigure(1, weight=1)

        tk.Label(form, text="Project name:", **LABEL).grid(row=0, column=0, sticky="w")
        self.name_var = tk.StringVar()
        name_box, self.name_entry = _boxed(form, tk.Entry, textvariable=self.name_var, **FIELD)
        name_box.grid(row=0, column=1, sticky="ew", padx=(6, 0))
        self.out_path_label = tk.Label(
            form, text="", bg=BG, fg=MUTED, font=("Segoe UI", 8), anchor="w", justify="left", wraplength=520,
        )
        self.out_path_label.grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=(2, 0))
        self.name_var.trace_add("write", lambda *_: self._show_out_path())
        self._show_out_path()

        tk.Label(form, text="Outputs:", **LABEL).grid(row=2, column=0, sticky="nw", pady=(8, 0))
        checks = tk.Frame(form, bg=BG)
        checks.grid(row=2, column=1, sticky="w", padx=(6, 0), pady=(8, 0))
        self.output_vars = {k: tk.BooleanVar(value=True) for k in OUTPUTS}
        for k in OUTPUTS:
            _Check(checks, OUTPUT_LABELS[k], self.output_vars[k]).pack(anchor="w", pady=1)

        self.run_button = _RoundButton(
            top, RUN_TEXT, self._on_run, kind="primary",
            font=("Segoe UI", 11, "bold"), height=2,
        )
        self.run_button.pack(fill="x", **pad)

        result_row = tk.Frame(top, bg=BG)
        result_row.pack(fill="x", **pad)
        self.open_folder_button = _RoundButton(
            result_row, "Open output folder", self._on_open_folder, state="disabled"
        )
        self.open_folder_button.pack(side="left")
        tk.Label(
            result_row, text="Results go to a folder named after the project, next to the PDF.", bg=BG, fg=MUTED,
            font=("Segoe UI", 9),
        ).pack(side="left", padx=10)

        self.log_frame = _RoundedBox(body, SURFACE)
        self.log_frame.pack(fill="both", expand=True, padx=15, pady=(10, 15))
        # Content above changed size (preview) -> refit the scroll area.
        self.log_frame.bind("<Configure>", lambda _e: self._fit_body(), add="+")
        self.log_box = tk.Text(
            self.log_frame.inner, height=12, state="disabled", font=("Consolas", 9), bg=SURFACE, fg=LOG_FG, wrap="none",
            insertbackground=FG, selectbackground=ACCENT, selectforeground=BG, relief="flat", bd=0,
            highlightthickness=0, padx=6, pady=4,
        )
        log_scroll = ttk.Scrollbar(
            self.log_frame.inner, orient="vertical", command=self.log_box.yview, style="Log.Vertical.TScrollbar"
        )
        log_xscroll = ttk.Scrollbar(
            self.log_frame.inner, orient="horizontal", command=self.log_box.xview, style="Log.Horizontal.TScrollbar"
        )

        def xscroll(first: str, last: str) -> None:
            # shown only while a line is wider than the box
            if float(first) <= 0.0 and float(last) >= 1.0:
                log_xscroll.pack_forget()
            elif not log_xscroll.winfo_manager():
                log_xscroll.pack(side="bottom", fill="x", before=self.log_box)
            log_xscroll.set(first, last)

        self.log_box.configure(yscrollcommand=log_scroll.set, xscrollcommand=xscroll)
        log_scroll.pack(side="right", fill="y")
        self.log_box.pack(side="left", fill="both", expand=True)

    def _show_out_path(self) -> None:
        """The folder the run will write, under the name field; flags a name that is taken."""
        name = self.name_var.get().strip()
        if self.pdf_path is None:
            text = "Output folder: choose a PDF first."
        elif not name:
            text = "Output folder: enter a project name."
        elif bad_file_name(name):
            text = f"Not a valid folder name: {bad_file_name(name)}"
        else:
            folder = self.pdf_path.parent / name
            text = f"Output folder: {folder}"
            if appshell.folder_in_use(folder):
                text += "  (already exists -- you'll be asked before it is overwritten)"
        self.out_path_label.config(text=text)

    def _fit_body(self) -> None:
        """Body fills the window when it fits (log takes the slack), otherwise scrolls. The part above
        the log keeps its minimum-window width and is centred, however wide the window is."""
        width = self._canvas.winfo_width()
        fixed = self.minsize()[0] - (self.winfo_width() - width)
        top_pad = max(0, width - fixed)
        if top_pad != self._top_pad:
            self._top_pad = top_pad
            self._top.pack_configure(padx=(top_pad // 2, top_pad - top_pad // 2))
        height = max(self._body.winfo_reqheight(), self._canvas.winfo_height())
        self._canvas.itemconfigure(self._body_item, width=width, height=height)
        self._canvas.configure(scrollregion=(0, 0, width, height))

    def _page_scrolls(self, widget) -> bool:
        """Scroll the page unless the pointer is over something that scrolls itself."""
        if not isinstance(widget, tk.Misc) or isinstance(widget, tk.Listbox) or self._overlay.winfo_ismapped():
            return False
        if isinstance(widget, tk.Text) and widget.yview() != (0.0, 1.0):
            return False
        return self._body.winfo_reqheight() > self._canvas.winfo_height()

    def _on_mousewheel(self, event) -> None:
        if self._page_scrolls(event.widget):
            self._canvas.yview_scroll(int(-event.delta / 3), "units")

    def _on_touchpad(self, event) -> None:
        if self._page_scrolls(event.widget):
            _dx, dy = self.tk.splitlist(self.tk.call("tk::PreciseScrollDeltas", event.delta))
            self._canvas.yview_scroll(-int(dy), "units")

    # -- file selection -----------------------------------------------------

    def _on_drop(self, event) -> None:
        paths = self.tk.splitlist(event.data)
        pdfs = [p for p in paths if p.lower().endswith(".pdf")]
        if not pdfs:
            _notify("Not a PDF", "Please drop a .pdf file.")
            return
        self._set_pdf(Path(pdfs[0]))

    def _on_browse(self) -> None:
        chosen = filedialog.askopenfilename(title="Choose a schematic PDF", filetypes=[("PDF files", "*.pdf")])
        if chosen:
            self._set_pdf(Path(chosen))

    def _set_pdf(self, path: Path) -> None:
        if not _folder_writable(path.parent):
            _warn_read_only(path)
            return
        self.pdf_path = path
        self.file_label.config(text=path.name)
        self.name_var.set(path.stem)
        self._show_out_path()
        self._load_preview(path)

    def _load_preview(self, path: Path) -> None:
        def work() -> None:
            try:
                with pdfplumber.open(str(path)) as pdf:
                    img = pdf.pages[0].to_image(resolution=40).original
                img.thumbnail((420, 110))
                self._queue.put(("preview", img))
            except Exception as exc:
                self._queue.put(("log", f"Preview unavailable: {exc}"))

        threading.Thread(target=work, daemon=True).start()

    # -- run ------------------------------------------------------------

    def _log(self, message: str) -> None:
        self._queue.put(("log", message))

    def _reset_buttons(self, keep_overlay: bool = False) -> None:
        self._job = None
        self._reading = False
        if self._cancel_dialog is not None and self._cancel_dialog.winfo_exists():
            self._cancel_dialog.destroy()
        self._cancel_dialog = None
        self.run_button.config(state="normal", text=RUN_TEXT)
        if not keep_overlay:
            self._overlay.hide()

    def _overlay_close(self) -> None:
        self._overlay.hide()

    def _on_run(self) -> None:
        if self.pdf_path is None:
            _notify("No PDF", "Choose or drop a schematic PDF first.")
            return
        name = self.name_var.get().strip()
        if not name:
            _notify("Missing name", "Enter a project name first.")
            return
        bad = bad_file_name(name)
        if bad:
            _notify("Invalid name", f"The project name names the output folder and files: {bad}")
            return
        outputs = [k for k in OUTPUTS if self.output_vars[k].get()]
        if not outputs:
            _notify("No outputs", "Tick at least one output.")
            return

        out_dir = self.pdf_path.parent / name
        if appshell.folder_in_use(out_dir) and not appshell.ask_overwrite(self, APP_INFO, sys.modules[__name__], out_dir):
            self.name_entry.focus_set()
            self.name_entry.select_range(0, "end")
            return
        self._out_dir = out_dir
        self.run_button.config(state="disabled", text="Working...")
        self.open_folder_button.config(state="disabled")
        self._set_log("")
        self._overlay.set_status("Starting...")
        self._overlay.show()
        self._job = appshell.JobProcess(_analyze_job, (self.pdf_path, name, outputs, self._out_dir), self._queue)

    def _on_cancel(self) -> None:
        job = self._job
        if job is None or job.cancelled():
            return
        if self._cancel_dialog is not None and self._cancel_dialog.winfo_exists():
            return

        def cancel() -> None:
            if self._job is job:
                job.cancel()
                self._overlay.cancel_button.config(state="disabled")
                self._overlay.set_status("Cancelling...")

        self._cancel_dialog = appshell.confirm_cancel(self, APP_INFO, sys.modules[__name__], cancel)

    def destroy(self) -> None:
        job = getattr(self, "_job", None)
        if job is not None:
            self._job = None
            job.stop()
        super().destroy()

    def _drain_queue(self) -> None:
        activity_changed = False
        delay = 16
        progress = step = step_workers = None
        deadline = time.monotonic() + 0.008
        try:
            # Yield to Tk timers and redraws even when scan workers keep the queue full.
            for _ in range(64):
                kind, payload = self._queue.get_nowait()
                if kind == "log":
                    self._append_log(str(payload))
                elif kind == "progress":
                    progress = str(payload)
                if kind not in ("log", "progress", "activity"):
                    self._flush_log()  # the log is complete before a dialog opens
                if kind == "activity":
                    self._overlay.activity.event(*payload)
                    activity_changed = True
                    page, state, text = payload
                    if page is None and state != "done":  # the current document-wide step
                        text, workers = _split_workers(text)
                        step_workers = workers or ""
                        step = f"{text[:1].upper()}{text[1:]}..."
                elif kind == "preview":
                    # Keep a reference or Tk shows a blank image.
                    self._preview_img = ImageTk.PhotoImage(payload)
                    self.preview_label.config(image=self._preview_img)
                elif kind == "done":
                    progress = step = None
                    self._append_log("\nWrote: " + ", ".join(payload["files"]))
                    self._reset_buttons(keep_overlay=True)
                    self.open_folder_button.config(state="normal")
                    self._flush_log()
                    self._overlay.finish(
                        f"{payload['parts']} parts and {payload['nets']} nets found on {payload['pages']} page(s).\n"
                        + "Wrote " + ", ".join(payload["files"])
                    )
                elif kind == "cancelled":
                    progress = step = None
                    self._append_log("\nCancelled by user.")
                    self._reset_buttons()
                elif kind == "error":
                    progress = step = None
                    self._append_log(f"\nERROR: {payload}")
                    self._reset_buttons()
                    self._flush_log()
                    _notify("Failed", str(payload).splitlines()[0])
                if time.monotonic() >= deadline:
                    break
        except queue.Empty:
            if not self._overlay.busy:
                delay = 100
        if not (self._job and self._job.cancelled()):
            # "Analyzing page x/Y..." while pages are read; the later document steps after that
            if progress is not None:
                m = re.search(r"(\d+)/(\d+)", progress)
                self._reading = bool(m) and int(m.group(1)) < int(m.group(2))
                self._overlay.set_status(progress)
            if step_workers:
                self._overlay.set_workers(step_workers)
            if step is not None and not self._reading:
                self._overlay.set_status(step)
                if not step_workers:
                    self._overlay.set_workers("")
        self._flush_log()
        if activity_changed:
            self._overlay.activity.refresh()
        self.after(delay, self._drain_queue)

    def _on_open_folder(self) -> None:
        if self._out_dir is None:
            return
        if sys.platform == "win32":
            os.startfile(self._out_dir)  # noqa: S606 -- user-initiated, opening a folder they chose
        else:
            subprocess.run(["xdg-open" if sys.platform.startswith("linux") else "open", str(self._out_dir)])

    def _set_log(self, text: str) -> None:
        self._log_pending = []
        self.log_box.config(state="normal")
        self.log_box.delete("1.0", tk.END)
        self.log_box.insert(tk.END, text)
        self.log_box.config(state="disabled")

    def _append_log(self, line: str) -> None:
        """Queue a line for the log box; `_flush_log` writes all queued lines in one update."""
        self._log_pending.append(_log_display(line))

    def _flush_log(self) -> None:
        if not self._log_pending:
            return
        text, self._log_pending = "\n".join(self._log_pending) + "\n", []
        self.log_box.config(state="normal")
        self.log_box.insert(tk.END, text)
        # keep the box short: Tk re-lays out the text on every update
        lines = int(self.log_box.index("end-1c").split(".")[0])
        if lines > LOG_MAX_LINES:
            self.log_box.delete("1.0", f"{lines - LOG_MAX_LINES + 1}.0")
        self.log_box.see(tk.END)
        self.log_box.config(state="disabled")


def main() -> None:
    appshell.cleanup_leftovers()
    appshell.splash_step("Building the main window")
    app = App()
    appshell.splash_step("Opening the window")
    app.update_idletasks()
    app.after(0, lambda: appshell.close_splash(app))  # the splash stays until the window is on screen
    app.mainloop()


if __name__ == "__main__":
    main()
