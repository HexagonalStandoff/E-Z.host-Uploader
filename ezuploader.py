"""
EZ Screenshot Uploader
----------------------
Watches the Windows clipboard. When you take a screenshot (Win+Shift+S or
PrintScreen) it uploads the image to e-z.host and puts the resulting URL on
your clipboard, ready to paste.

Files can also be uploaded by dropping them on the window, or by right-clicking
them in Explorer and choosing "Upload to e-z".

Build:  see build.bat
"""
import sys
import os
import io
import json
import time
import queue
import ctypes
import datetime
import threading
import mimetypes
import webbrowser
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

import requests
import pyperclip
import pystray
from PIL import Image, ImageGrab, ImageDraw, ImageTk

try:
    import keyring
except Exception:  # keyring is optional, we fall back to the config file
    keyring = None

try:
    import winreg
except ImportError:  # not on Windows
    winreg = None

try:
    from tkinterdnd2 import TkinterDnD, DND_FILES
except ImportError:  # drag and drop is unavailable without it
    TkinterDnD = DND_FILES = None

APP_NAME = "EZ Screenshot Uploader"
APP_ID = "EZScreenshotUploader"
UPLOAD_URL = "https://api.e-z.host/files"          # uploadURL
PREMIUM_LIMIT_MB = 100                             # upload limit for premium members
FREE_LIMIT_MB = 25                                 # upload limit for everyone else
CONFIG_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), APP_ID)
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
KEYRING_SERVICE = APP_ID
QUEUE_DIR = os.path.join(CONFIG_DIR, "queue")      # right-click upload requests
QUEUE_MAX_AGE = 120                                # seconds before a request is stale

DEFAULTS = {
    "enabled": True,
    "start_with_windows": False,
    "start_in_tray": False,
    "close_to_tray": True,
    "notifications": True,
    "open_in_browser": False,
    "context_menu": True,
    "dark_theme": True,
    "premium": False,
    "api_key_fallback": "",   # only used if Windows Credential Manager fails
}

user32 = ctypes.windll.user32 if os.name == "nt" else None


# --------------------------------------------------------------------------
# Config + API key storage
# --------------------------------------------------------------------------
class Config:
    def __init__(self):
        self.data = dict(DEFAULTS)
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                self.data.update(json.load(f))
        except Exception:
            pass

    def save(self):
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=2)

    def __getitem__(self, k):
        return self.data[k]

    def __setitem__(self, k, v):
        self.data[k] = v

    # The key lives in Windows Credential Manager, not in plain text on disk.
    def get_key(self):
        if keyring:
            try:
                k = keyring.get_password(KEYRING_SERVICE, "api_key")
                if k:
                    return k
            except Exception:
                pass
        return self.data.get("api_key_fallback", "")

    def set_key(self, key):
        if keyring:
            try:
                if key:
                    keyring.set_password(KEYRING_SERVICE, "api_key", key)
                else:
                    try:
                        keyring.delete_password(KEYRING_SERVICE, "api_key")
                    except Exception:
                        pass
                self.data["api_key_fallback"] = ""
                self.save()
                return
            except Exception:
                pass
        self.data["api_key_fallback"] = key
        self.save()


# --------------------------------------------------------------------------
# Start with Windows
# --------------------------------------------------------------------------
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def _launch_command():
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    pyw = sys.executable.replace("python.exe", "pythonw.exe")
    return f'"{pyw}" "{os.path.abspath(__file__)}"'


def set_startup(enabled):
    if not winreg:
        return
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if enabled:
            winreg.SetValueEx(k, APP_ID, 0, winreg.REG_SZ, _launch_command())
        else:
            try:
                winreg.DeleteValue(k, APP_ID)
            except FileNotFoundError:
                pass


# --------------------------------------------------------------------------
# Explorer right-click menu
# --------------------------------------------------------------------------
MENU_KEY = r"Software\Classes\*\shell" + "\\" + APP_ID


def set_context_menu(enabled):
    """Add or remove "Upload to e-z" for all files (current user only)."""
    if not winreg:
        return
    if enabled:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, MENU_KEY) as k:
            winreg.SetValueEx(k, None, 0, winreg.REG_SZ, "Upload to e-z")
            # without this, Explorer hides the entry when over 15 files are selected
            winreg.SetValueEx(k, "MultiSelectModel", 0, winreg.REG_SZ, "Player")
            if getattr(sys, "frozen", False):
                winreg.SetValueEx(k, "Icon", 0, winreg.REG_SZ, sys.executable)
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, MENU_KEY + r"\command") as k:
            winreg.SetValueEx(k, None, 0, winreg.REG_SZ,
                              f'{_launch_command()} --upload "%1"')
    else:
        for key in (MENU_KEY + r"\command", MENU_KEY):
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
            except FileNotFoundError:
                pass


# Each right-clicked file starts a new process, which leaves a request here for
# the running app to pick up.
def queue_request(path):
    os.makedirs(QUEUE_DIR, exist_ok=True)
    base = os.path.join(QUEUE_DIR, f"{time.time_ns()}_{os.getpid()}")
    with open(base + ".tmp", "w", encoding="utf-8") as f:
        f.write(os.path.abspath(path))
    os.replace(base + ".tmp", base + ".req")


def take_requests():
    try:
        names = sorted(n for n in os.listdir(QUEUE_DIR) if n.endswith(".req"))
    except OSError:
        return []
    paths = []
    for name in names:
        request = os.path.join(QUEUE_DIR, name)
        try:
            fresh = time.time() - os.path.getmtime(request) < QUEUE_MAX_AGE
            with open(request, "r", encoding="utf-8") as f:
                path = f.read()
            os.remove(request)
        except OSError:
            continue
        if fresh and path:
            paths.append(path)
    return paths


# --------------------------------------------------------------------------
# Theme
# --------------------------------------------------------------------------
DARK = {"bg": "#1e1f24", "field": "#2a2c33", "button": "#34363f", "border": "#43454f",
        "fg": "#e6e6ea", "hint": "#9a9ca6", "accent": "#6366f1",
        "ok": "#4ade80", "warn": "#fbbf24", "err": "#f87171", "info": "#e6e6ea"}
LIGHT = {"hint": "#777", "ok": "#15803d", "warn": "#b45309", "err": "#b91c1c", "info": "#333"}


def apply_dark_style(style):
    c = DARK
    style.theme_use("clam")
    style.configure(".", background=c["bg"], foreground=c["fg"],
                    fieldbackground=c["field"], bordercolor=c["border"],
                    lightcolor=c["bg"], darkcolor=c["bg"], troughcolor=c["field"],
                    focuscolor=c["accent"], insertcolor=c["fg"],
                    selectbackground=c["accent"], selectforeground="#fff")
    style.configure("TButton", background=c["button"], lightcolor=c["button"],
                    darkcolor=c["button"])
    style.map("TButton", background=[("pressed", c["accent"]), ("active", c["border"])])
    style.configure("TCheckbutton", indicatorbackground=c["field"],
                    indicatorforeground="#fff")
    style.configure("Horizontal.TProgressbar", background=c["accent"],
                    lightcolor=c["accent"], darkcolor=c["accent"])
    style.map("TCheckbutton",
              background=[("active", c["bg"])],
              indicatorbackground=[("selected", c["accent"]), ("!selected", c["field"])])


def set_dark_title_bar(window, dark):
    if not user32:
        return
    try:
        window.update_idletasks()
        hwnd = user32.GetParent(window.winfo_id())
        value = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (new, old)
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, attr, ctypes.byref(value), ctypes.sizeof(value)) == 0:
                break
    except Exception:
        pass


# --------------------------------------------------------------------------
# Icon
# --------------------------------------------------------------------------
def make_icon(size=64, paused=False):
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    bg = (110, 110, 120, 255) if paused else (99, 102, 241, 255)
    d.rounded_rectangle((2, 2, size - 3, size - 3), radius=size // 4, fill=bg)
    s = size
    d.polygon([(s * .5, s * .2), (s * .24, s * .5), (s * .4, s * .5),
               (s * .4, s * .78), (s * .6, s * .78), (s * .6, s * .5),
               (s * .76, s * .5)], fill=(255, 255, 255, 255))
    return img


# --------------------------------------------------------------------------
# Clipboard
# --------------------------------------------------------------------------
HISTORY_DELAY = 1.0  # seconds Windows gets to record the image in clipboard history


def put_image_on_clipboard(img):
    """Make img the current clipboard item. Returns False if that isn't possible."""
    if not user32:
        return False
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="BMP")
    dib = buf.getvalue()[14:]  # CF_DIB is a BMP without its 14 byte file header

    # private DLL handles, so these argument types don't affect other libraries
    u = ctypes.WinDLL("user32")
    k = ctypes.WinDLL("kernel32")
    handle = ctypes.c_void_p
    u.CreateWindowExW.restype = handle
    u.CreateWindowExW.argtypes = [ctypes.c_uint32, ctypes.c_wchar_p, ctypes.c_wchar_p,
                                  ctypes.c_uint32] + [ctypes.c_int] * 4 + [handle] * 4
    u.DestroyWindow.argtypes = [handle]
    u.OpenClipboard.argtypes = [handle]
    u.SetClipboardData.restype = handle
    u.SetClipboardData.argtypes = [ctypes.c_uint, handle]
    k.GlobalAlloc.restype = handle
    k.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    k.GlobalLock.restype = handle
    k.GlobalLock.argtypes = [handle]
    k.GlobalUnlock.argtypes = [handle]
    k.GlobalFree.argtypes = [handle]

    # the clipboard only accepts data from a caller that owns a window
    hwnd = u.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, None, None, None, None)
    if not hwnd:
        return False
    try:
        for _ in range(8):  # another program may have the clipboard open
            if u.OpenClipboard(hwnd):
                break
            time.sleep(0.1)
        else:
            return False
        try:
            mem = k.GlobalAlloc(0x0002, len(dib))  # GMEM_MOVEABLE
            if not mem:
                return False
            ptr = k.GlobalLock(mem)
            if not ptr:
                k.GlobalFree(mem)
                return False
            ctypes.memmove(ptr, dib, len(dib))
            k.GlobalUnlock(mem)
            u.EmptyClipboard()
            if not u.SetClipboardData(8, mem):  # CF_DIB
                k.GlobalFree(mem)
                return False
            return True
        finally:
            u.CloseClipboard()
    finally:
        u.DestroyWindow(hwnd)


# --------------------------------------------------------------------------
# Upload progress
# --------------------------------------------------------------------------
class ProgressBody(io.BytesIO):
    """A request body that reports how much of it has been read for sending."""

    def __init__(self, data, on_read):
        super().__init__(data)
        self.on_read = on_read

    def read(self, size=-1):
        chunk = super().read(size)
        self.on_read(self.tell())
        return chunk


# --------------------------------------------------------------------------
# The app
# --------------------------------------------------------------------------
class App:
    def __init__(self, hidden=False):
        self.cfg = Config()
        self.api_key = self.cfg.get_key()
        self.events = queue.Queue()
        self.stop = threading.Event()
        self.history = []  # (time, ok, text)
        self.uploads = queue.Queue()  # file paths waiting to be uploaded
        self.status_kind = "info"
        self.active = {}  # uploads in flight: id -> (bytes sent, total bytes)
        self._tray_percent = None
        self._ignore_seq = None
        self._restoring = False  # True while we re-copy a screenshot ourselves

        self.dnd = False
        self.root = None
        if TkinterDnD:
            try:
                self.root = TkinterDnD.Tk()
                self.dnd = True
            except Exception:
                pass
        if self.root is None:
            self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.resizable(False, False)
        self._icon_photo = ImageTk.PhotoImage(make_icon(64))
        self.root.iconphoto(True, self._icon_photo)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        self.build_ui()
        self.apply_theme()
        self.enable_drop(self.root)
        self.build_tray()
        try:
            # re-registered on every launch so it follows the EXE if it moves
            set_context_menu(self.cfg["context_menu"])
        except OSError:
            pass

        threading.Thread(target=self.watch_clipboard, daemon=True).start()
        threading.Thread(target=self.upload_worker, daemon=True).start()
        self.root.after(200, self.pump_events)

        if not self.api_key:
            self.set_status("Enter your e-z.host upload key to get started.", "warn")
        else:
            self.set_status("Ready. Take a screenshot with Win+Shift+S or PrintScreen.", "ok")

        if (hidden or self.cfg["start_in_tray"]) and self.api_key:
            self.root.withdraw()

    # ---------------- UI ----------------
    def build_ui(self):
        pad = {"padx": 14, "pady": 6}
        main = ttk.Frame(self.root, padding=6)
        main.grid()

        # --- Key section
        key_box = ttk.LabelFrame(main, text="Upload key", padding=10)
        key_box.grid(row=0, column=0, sticky="ew", **pad)
        self.key_var = tk.StringVar(value=self.api_key)
        self.key_entry = ttk.Entry(key_box, textvariable=self.key_var, show="•", width=44)
        self.key_entry.grid(row=0, column=0, columnspan=2, sticky="ew")
        self.key_entry.bind("<Return>", lambda e: self.save_key())
        self.show_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(key_box, text="Show key", variable=self.show_var,
                        command=lambda: self.key_entry.config(
                            show="" if self.show_var.get() else "•")
                        ).grid(row=1, column=0, sticky="w", pady=(6, 0))
        btns = ttk.Frame(key_box)
        btns.grid(row=1, column=1, sticky="e", pady=(6, 0))
        ttk.Button(btns, text="Paste", width=7, command=self.paste_key).pack(side="left", padx=2)
        ttk.Button(btns, text="Save", width=7, command=self.save_key).pack(side="left", padx=2)
        ttk.Label(key_box, text="Stored securely in Windows Credential Manager.",
                  style="Hint.TLabel").grid(row=2, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self.premium_var = tk.BooleanVar(value=self.cfg["premium"])
        ttk.Checkbutton(key_box, variable=self.premium_var, command=self.premium_changed,
                        text=f"Premium member ({PREMIUM_LIMIT_MB} MB uploads instead of "
                             f"{FREE_LIMIT_MB} MB)"
                        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))
        key_box.columnconfigure(0, weight=1)

        # --- Options
        opt = ttk.LabelFrame(main, text="Options", padding=10)
        opt.grid(row=1, column=0, sticky="ew", **pad)
        self.vars = {}
        options = [
            ("enabled", "Auto-upload screenshots"),
            ("start_with_windows", "Start with Windows"),
            ("start_in_tray", "Start minimized to tray"),
            ("close_to_tray", "Closing the window keeps it running in the tray"),
            ("notifications", "Show a notification when the link is copied"),
            ("open_in_browser", "Also open the link in my browser"),
            ("context_menu", "Show \u201cUpload to e-z\u201d when right-clicking files"),
            ("dark_theme", "Dark theme"),
        ]
        for i, (key, label) in enumerate(options):
            v = tk.BooleanVar(value=self.cfg[key])
            self.vars[key] = v
            ttk.Checkbutton(opt, text=label, variable=v,
                            command=self.options_changed).grid(row=i, column=0, sticky="w", pady=1)

        # --- Status + history
        st = ttk.LabelFrame(main, text="Status", padding=10)
        st.grid(row=2, column=0, sticky="ew", **pad)
        self.status_lbl = ttk.Label(st, text="", wraplength=380, justify="left")
        self.status_lbl.grid(row=0, column=0, sticky="w")

        bar_row = ttk.Frame(st)
        bar_row.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        bar_row.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(bar_row, maximum=100)
        self.progress.grid(row=0, column=0, sticky="ew")
        self.progress_lbl = ttk.Label(bar_row, text="", style="Hint.TLabel")
        self.progress_lbl.grid(row=1, column=0, sticky="w")

        self.listbox = tk.Listbox(st, height=6, activestyle="none", width=58)
        self.listbox.grid(row=2, column=0, pady=(8, 4), sticky="ew")
        self.listbox.bind("<Double-Button-1>", lambda e: self.copy_selected())
        row = ttk.Frame(st)
        row.grid(row=3, column=0, sticky="ew")
        ttk.Button(row, text="Copy selected link", command=self.copy_selected).pack(side="left")
        ttk.Button(row, text="Upload clipboard now",
                   command=lambda: threading.Thread(
                       target=self.upload_clipboard_now, daemon=True).start()
                   ).pack(side="left", padx=6)
        ttk.Button(row, text="Hide to tray", command=self.root.withdraw).pack(side="right")
        row2 = ttk.Frame(st)
        row2.grid(row=4, column=0, sticky="ew", pady=(6, 0))
        self.browse_btn = ttk.Button(row2, command=self.browse_files)
        self.browse_btn.pack(fill="x")
        self.update_browse_label()
        if self.dnd:
            ttk.Label(st, text="Or drag files anywhere onto this window.",
                      style="Hint.TLabel").grid(row=5, column=0, pady=(6, 0))

    def apply_theme(self):
        dark = self.cfg["dark_theme"]
        colors = DARK if dark else LIGHT
        style = ttk.Style(self.root)
        if dark:
            apply_dark_style(style)
            self.root.configure(background=DARK["bg"])
            self.listbox.config(bg=DARK["field"], fg=DARK["fg"],
                                selectbackground=DARK["accent"], selectforeground="#fff",
                                highlightbackground=DARK["border"],
                                highlightcolor=DARK["accent"], relief="flat")
        else:
            try:
                style.theme_use("vista")
            except tk.TclError:
                style.theme_use("default")
            self.root.configure(background=style.lookup("TFrame", "background"))
            # put the listbox back to its stock colors
            for opt in ("bg", "fg", "selectbackground", "selectforeground",
                        "highlightbackground", "highlightcolor", "relief"):
                self.listbox.config({opt: self.listbox.configure(opt)[3]})
        style.configure("Hint.TLabel", foreground=colors["hint"])
        self.status_lbl.config(foreground=colors[self.status_kind])
        set_dark_title_bar(self.root, dark)

    def limit_mb(self):
        return PREMIUM_LIMIT_MB if self.cfg["premium"] else FREE_LIMIT_MB

    def update_browse_label(self):
        self.browse_btn.config(
            text=f"📁  Browse files to upload…  (max {self.limit_mb()} MB each)")

    def premium_changed(self):
        self.cfg["premium"] = bool(self.premium_var.get())
        self.cfg.save()
        self.update_browse_label()

    # ---------------- Drag and drop ----------------
    def enable_drop(self, widget):
        """Make this widget and everything inside it accept dropped files."""
        if not self.dnd:
            return
        widget.drop_target_register(DND_FILES)
        widget.dnd_bind("<<Drop>>", self.on_drop)
        for child in widget.winfo_children():
            self.enable_drop(child)

    def on_drop(self, event):
        self.enqueue_files(self.root.tk.splitlist(event.data))
        return "copy"  # never let the source treat this as a move

    def paste_key(self):
        try:
            self.key_var.set(self.root.clipboard_get().strip())
        except tk.TclError:
            pass

    def save_key(self):
        key = self.key_var.get().strip()
        self.api_key = key
        self.cfg.set_key(key)
        if key:
            self.set_status("Key saved. You're good to go!", "ok")
        else:
            self.set_status("Key cleared.", "warn")

    def options_changed(self):
        for k, v in self.vars.items():
            self.cfg[k] = bool(v.get())
        self.cfg.save()
        try:
            set_startup(self.cfg["start_with_windows"])
            set_context_menu(self.cfg["context_menu"])
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Couldn't update Windows settings:\n{e}")
        self.apply_theme()
        self.refresh_tray()

    def set_status(self, text, kind="info"):
        self.status_kind = kind
        colors = DARK if self.cfg["dark_theme"] else LIGHT
        self.status_lbl.config(text=text, foreground=colors[kind])

    def add_history(self, ok, text):
        stamp = datetime.datetime.now().strftime("%H:%M:%S")
        self.history.insert(0, (stamp, ok, text))
        self.history = self.history[:25]
        self.listbox.delete(0, "end")
        for stamp, ok, text in self.history:
            self.listbox.insert("end", f"{stamp}  {'✔' if ok else '✘'}  {text}")

    def copy_selected(self):
        sel = self.listbox.curselection()
        idx = sel[0] if sel else 0
        if idx < len(self.history) and self.history[idx][1]:
            pyperclip.copy(self.history[idx][2])
            self.set_status("Link copied to clipboard.", "ok")
            # don't let the watcher treat our own copy as a screenshot
            self.swallow_clipboard_change()

    # ---------------- Tray ----------------
    def build_tray(self):
        self.tray = pystray.Icon(
            APP_ID, make_icon(64), APP_NAME,
            menu=pystray.Menu(
                pystray.MenuItem("Open", lambda i, it: self.root.after(0, self.show_window), default=True),
                pystray.MenuItem("Auto-upload screenshots",
                                 lambda i, it: self.root.after(0, self.toggle_enabled),
                                 checked=lambda it: self.cfg["enabled"]),
                pystray.MenuItem("Upload files…",
                                 lambda i, it: self.root.after(0, self.browse_files)),
                pystray.MenuItem("Upload clipboard now",
                                 lambda i, it: threading.Thread(
                                     target=self.upload_clipboard_now, daemon=True).start()),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Quit", lambda i, it: self.root.after(0, self.quit)),
            ))
        self.tray.run_detached()

    def refresh_tray(self):
        try:
            self.tray.icon = make_icon(64, paused=not self.cfg["enabled"])
            self.tray.title = APP_NAME + ("" if self.cfg["enabled"] else " (paused)")
            self.tray.update_menu()
        except Exception:
            pass

    def toggle_enabled(self):
        self.vars["enabled"].set(not self.cfg["enabled"])
        self.options_changed()
        self.set_status("Auto-upload is " + ("ON." if self.cfg["enabled"] else "paused."),
                        "ok" if self.cfg["enabled"] else "warn")

    def show_window(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def on_close(self):
        if self.cfg["close_to_tray"]:
            self.root.withdraw()
        else:
            self.quit()

    def quit(self):
        self.stop.set()
        try:
            self.tray.stop()
        except Exception:
            pass
        self.root.destroy()

    def notify(self, msg):
        if self.cfg["notifications"]:
            try:
                self.tray.notify(msg, APP_NAME)
            except Exception:
                pass

    # ---------------- Event pump (thread -> UI) ----------------
    def pump_events(self):
        try:
            while True:
                kind, ok, text = self.events.get_nowait()
                if kind == "status":
                    self.set_status(text, "ok" if ok else "err")
                elif kind == "history":
                    self.add_history(ok, text)
        except queue.Empty:
            pass
        requested = take_requests()
        if requested:
            self.enqueue_files(requested)
        self.show_progress()
        if not self.stop.is_set():
            self.root.after(200, self.pump_events)

    def show_progress(self):
        uploads = list(self.active.values())
        percent = None
        text = ""
        if uploads:
            sent = sum(u[0] for u in uploads)
            total = sum(u[1] for u in uploads)
            percent = int(sent * 100 / total)
            text = (f"{percent}%  ({sent / 1048576:.1f} of {total / 1048576:.1f} MB)"
                    if sent < total else "Sent. Waiting for e-z.host…")
        self.progress.config(value=percent or 0)
        self.progress_lbl.config(text=text)
        # the tray tooltip shows progress while the window is hidden
        if percent != self._tray_percent:
            self._tray_percent = percent
            if percent is None:
                self.refresh_tray()
            else:
                try:
                    self.tray.title = f"{APP_NAME}: uploading {percent}%"
                except Exception:
                    pass

    # ---------------- Clipboard watching ----------------
    def clip_seq(self):
        return user32.GetClipboardSequenceNumber() if user32 else 0

    def swallow_clipboard_change(self):
        self._ignore_seq = self.clip_seq()

    def read_clipboard_image(self):
        for _ in range(8):  # the clipboard can be briefly locked by the snipping tool
            try:
                data = ImageGrab.grabclipboard()
                if isinstance(data, Image.Image):
                    return data
                return None
            except Exception:
                time.sleep(0.1)
        return None

    def watch_clipboard(self):
        last = self.clip_seq()
        while not self.stop.is_set():
            time.sleep(0.25)
            seq = self.clip_seq()
            if seq == last:
                continue
            last = seq
            if self._restoring or not self.cfg["enabled"] or seq == self._ignore_seq:
                continue
            time.sleep(0.15)  # let the snipping tool finish writing
            img = self.read_clipboard_image()
            if img is not None:
                self.upload_image(img)
                last = self.clip_seq()  # skip the change caused by our own copy

    def upload_clipboard_now(self):
        img = self.read_clipboard_image()
        if img is None:
            self.events.put(("status", False, "There's no image on the clipboard."))
            return
        self.upload_image(img)

    # ---------------- Upload ----------------
    def require_key(self):
        if self.api_key:
            return True
        self.show_window()
        messagebox.showwarning(APP_NAME, "Add your upload key first.")
        return False

    def browse_files(self):
        if not self.require_key():
            return
        self.show_window()
        paths = filedialog.askopenfilenames(
            parent=self.root,
            title="Choose files to upload",
            filetypes=[
                ("All files", "*.*"),
                ("Images", "*.png *.jpg *.jpeg *.gif *.webp *.bmp"),
                ("Videos", "*.mp4 *.webm *.mov *.mkv *.avi"),
            ],
        )
        if paths:
            self.enqueue_files(paths)

    def enqueue_files(self, paths):
        """Queue files from the file picker, drag and drop, or right-click."""
        if not self.require_key():
            return
        for path in paths:
            self.uploads.put(path)

    def upload_worker(self):
        # One worker, so files that arrive together end up in one clipboard copy.
        while not self.stop.is_set():
            path = self.uploads.get()
            urls = []
            while path is not None:
                waiting = self.uploads.qsize()
                url = self.upload_path(path, f"({waiting} more queued) " if waiting else "")
                if url:
                    urls.append(url)
                try:
                    path = self.uploads.get(timeout=1.5)
                except queue.Empty:
                    path = None
            if urls:
                self.copy_links(urls)

    def copy_links(self, urls):
        pyperclip.copy("\n".join(urls))
        self._ignore_seq = self.clip_seq()
        msg = ("Link copied to clipboard." if len(urls) == 1
               else f"{len(urls)} links copied to clipboard.")
        self.events.put(("status", True, "Done! " + msg))
        self.notify(msg)
        if self.cfg["open_in_browser"]:
            for u in urls:
                webbrowser.open(u)

    def too_big(self, name, size):
        limit = self.limit_mb()
        if size <= limit * 1024 * 1024:
            return False
        self._fail(f"{name}: {size / 1048576:.1f} MB is over the {limit} MB limit.")
        return True

    def upload_path(self, path, label=""):
        name = os.path.basename(path)
        if os.path.isdir(path):
            self._fail(f"{name}: folders can't be uploaded, only files.")
            return None
        try:
            size = os.path.getsize(path)
        except OSError as e:
            self._fail(f"{name}: can't read file ({e})")
            return None
        if self.too_big(name, size):
            return None
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        try:
            with open(path, "rb") as f:
                return self.send(name, f, mime, timeout=900,
                                 label=f"{label}Uploading {name} ({size / 1048576:.1f} MB)…")
        except OSError as e:
            self._fail(f"{name}: can't read file ({e})")
            return None

    def upload_image(self, img):
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        name = datetime.datetime.now().strftime("screenshot_%Y%m%d_%H%M%S.png")
        if self.too_big(name, buf.getbuffer().nbytes):
            return
        url = self.send(name, buf, "image/png", timeout=60, label="Uploading screenshot…")
        if url:
            self.copy_screenshot_link(img, url)
            self.events.put(("status", True, "Uploaded! Link copied to clipboard."))
            self.notify("Link copied to clipboard.")
            if self.cfg["open_in_browser"]:
                webbrowser.open(url)

    def copy_screenshot_link(self, img, url):
        """Leave the screenshot and then the link in clipboard history."""
        self._restoring = True
        try:
            try:
                if put_image_on_clipboard(img):
                    time.sleep(HISTORY_DELAY)
            except Exception:
                pass  # copying the link matters more
            pyperclip.copy(url)
            self._ignore_seq = self.clip_seq()
        finally:
            self._restoring = False

    def send(self, name, fileobj, mime, timeout, label="Uploading…"):
        """POST one file to e-z.host. Returns the URL, or None on failure."""
        if not self.api_key:
            self._fail("No upload key set. Open the app and add it.")
            return None
        self.events.put(("status", True, label))
        upload_id = object()
        try:
            # POST to uploadURL, header key: API_Key, body = the file
            # build the multipart body first so the bytes sent can be counted
            form = requests.Request(
                "POST", UPLOAD_URL,
                headers={"key": self.api_key},
                files={"file": (name, fileobj, mime)},
            ).prepare()
            total = len(form.body)
            self.active[upload_id] = (0, total)

            def on_read(sent):
                self.active[upload_id] = (sent, total)

            resp = requests.post(
                UPLOAD_URL,
                headers=dict(form.headers),
                data=ProgressBody(form.body, on_read),
                timeout=timeout,
            )
            if resp.status_code in (401, 403):
                raise RuntimeError("Upload key was rejected (check it's correct).")
            if resp.status_code == 413:
                raise RuntimeError("File too large for the server.")
            resp.raise_for_status()
            payload = resp.json()

            # get value for imageURL in contents of URL
            url = (payload.get("imageUrl") or payload.get("imageURL")
                   or payload.get("url") or payload.get("rawUrl"))
            if not url:
                raise RuntimeError(f"No URL in response: {str(payload)[:150]}")
            self.events.put(("history", True, url))
            return url
        except requests.exceptions.ConnectionError:
            self._fail("Couldn't reach e-z.host. Check your internet connection.")
        except requests.exceptions.Timeout:
            self._fail("Upload timed out.")
        except Exception as e:
            self._fail(f"{name}: {e}")
        finally:
            self.active.pop(upload_id, None)
        return None

    def _fail(self, msg):
        self.events.put(("history", False, msg))
        self.events.put(("status", False, msg))
        self.notify("Upload failed: " + msg)

    def run(self):
        self.root.mainloop()


# --------------------------------------------------------------------------
# Single instance
# --------------------------------------------------------------------------
def ensure_single_instance():
    if os.name != "nt":
        return True
    ctypes.windll.kernel32.CreateMutexW(None, False, f"Local\\{APP_ID}Mutex")
    return ctypes.windll.kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS


if __name__ == "__main__":
    # "--upload <file>" is how the right-click menu calls us
    upload = sys.argv[2:] if sys.argv[1:2] == ["--upload"] else []
    for path in upload:
        queue_request(path)
    if not ensure_single_instance():
        if not upload:  # the running app will pick the request up on its own
            r = tk.Tk()
            r.withdraw()
            messagebox.showinfo(APP_NAME, "Already running. Look for it in the system tray.")
        sys.exit(0)
    App(hidden=bool(upload)).run()
