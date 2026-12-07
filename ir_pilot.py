"""
IR Pilot - a friendly SSH console for Cisco IR1101 routers.

  * Live WAN Ethernet dashboard (rates, errors, CRC, drops, live graph)
  * Cellular signal (RSRP / RSRQ / SINR / RSSI), CPU, memory, temperature
  * Easy buttons: reload, scheduled reload + cancel, save config, bounce WAN,
    clear counters, DHCP renew, ping, traceroute, modem reset, config backup
  * Built-in terminal with command history and config mode
  * Demo router so every button can be tried without hardware

Run:  python ir_pilot.py
"""

import json
import os
import queue
import re
import sys
import threading
import time
import tkinter as tk
from collections import deque
from datetime import datetime
from pathlib import Path
from tkinter import filedialog

import customtkinter as ctk

import cisco

APP_NAME = "IR Pilot"
APP_VERSION = "1.0"
CONFIG_DIR = Path.home() / ".irpilot"
DEVICES_FILE = CONFIG_DIR / "devices.json"

# ---------------------------------------------------------------- palette
BG = "#0d1117"
SIDEBAR = "#10161e"
CARD = "#161d27"
CARD_2 = "#1c2532"
BORDER = "#263241"
TEXT = "#e6edf3"
MUTED = "#8b98a8"
FAINT = "#5c6878"
ACCENT = "#1ba0d8"       # Cisco-ish blue
ACCENT_HOVER = "#1584b3"
GOOD = "#2ecc71"
WARN = "#f5a524"
BAD = "#f0524f"
RX_COLOR = "#38bdf8"
RX_FILL = "#10324a"
TX_COLOR = "#f5a524"

if sys.platform.startswith("win"):
    MONO = "Consolas"
elif sys.platform == "darwin":
    MONO = "Menlo"
else:
    MONO = "DejaVu Sans Mono"
CANVAS_FONT = "Roboto"


def F(size=13, weight="normal"):
    return ctk.CTkFont(size=size, weight=weight)


def MF(size=12):
    return ctk.CTkFont(family=MONO, size=size)


# ---------------------------------------------------------------- helpers
def fmt_bps(v):
    if v is None:
        return "—"
    for unit, div in (("Gbps", 1e9), ("Mbps", 1e6), ("Kbps", 1e3)):
        if v >= div:
            x = v / div
            return f"{x:.0f} {unit}" if x >= 100 else f"{x:.1f} {unit}"
    return f"{v:.0f} bps"


def fmt_int(v):
    return "—" if v is None else f"{v:,}"


def fmt_big(v):
    if v is None:
        return "—"
    for unit, div in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if v >= div:
            return f"{v / div:.1f}{unit}"
    return str(v)


def short_uptime(s):
    if not s:
        return "—"
    parts = []
    for word, tag in (("year", "y"), ("week", "w"), ("day", "d"), ("hour", "h"), ("minute", "m")):
        m = re.search(r"(\d+) " + word, s)
        if m:
            parts.append(m.group(1) + tag)
    return " ".join(parts[:3]) or s


def load_devices():
    try:
        return json.loads(DEVICES_FILE.read_text())
    except Exception:
        return []


def save_devices(devs):
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        DEVICES_FILE.write_text(json.dumps(devs, indent=2))
    except Exception:
        pass


def safe_name(s):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s or "router")


# ---------------------------------------------------------------- widgets
class Card(ctk.CTkFrame):
    def __init__(self, master, title=None, **kw):
        super().__init__(master, fg_color=CARD, corner_radius=14, border_width=1,
                         border_color=BORDER, **kw)
        self.header = None
        if title:
            self.header = ctk.CTkFrame(self, fg_color="transparent")
            self.header.pack(fill="x", padx=18, pady=(14, 6))
            ctk.CTkLabel(self.header, text=title.upper(), font=F(11, "bold"),
                         text_color=MUTED).pack(side="left")


class Pill(ctk.CTkLabel):
    def __init__(self, master, text="—", color=FAINT, **kw):
        super().__init__(master, text=text, font=F(11, "bold"), corner_radius=10,
                         fg_color=color, text_color="#0b0f14", height=22, padx=10, **kw)

    def set(self, text, color):
        self.configure(text=text, fg_color=color)


class StatTile(ctk.CTkFrame):
    def __init__(self, master, label, big=False, **kw):
        super().__init__(master, fg_color=CARD_2, corner_radius=10, **kw)
        ctk.CTkLabel(self, text=label, font=F(11), text_color=MUTED, anchor="w").pack(
            fill="x", padx=12, pady=(9, 0))
        self.value = ctk.CTkLabel(self, text="—", font=F(22 if big else 18, "bold"),
                                  text_color=TEXT, anchor="w")
        self.value.pack(fill="x", padx=12)
        self.sub = ctk.CTkLabel(self, text="", font=F(11), text_color=FAINT, anchor="w")
        self.sub.pack(fill="x", padx=12, pady=(0, 8))

    def set(self, value, sub=None, color=TEXT):
        self.value.configure(text=value, text_color=color)
        if sub is not None:
            self.sub.configure(text=sub)


class SignalBars(tk.Canvas):
    def __init__(self, master, **kw):
        super().__init__(master, width=64, height=48, bg=CARD, highlightthickness=0, **kw)
        self.set(0, FAINT)

    def set(self, bars, color):
        self.delete("all")
        for i in range(4):
            h = 12 + i * 11
            x = 4 + i * 15
            fill = color if i < bars else "#2a3442"
            self.create_rectangle(x, 46 - h, x + 10, 46, fill=fill, outline="")


class ThroughputGraph(tk.Canvas):
    def __init__(self, master, samples=90, **kw):
        super().__init__(master, bg=CARD, highlightthickness=0, height=190, **kw)
        self.data = deque(maxlen=samples)
        self.samples = samples
        self.bind("<Configure>", lambda e: self.draw())

    def clear(self):
        self.data.clear()
        self.draw()

    def push(self, rx, tx):
        self.data.append((max(0, rx or 0), max(0, tx or 0)))
        self.draw()

    @staticmethod
    def _nice(v):
        if v <= 0:
            return 1000
        exp = 10 ** int(len(str(int(v))) - 1)
        for m in (1, 2, 2.5, 5, 10):
            if v <= m * exp:
                return m * exp
        return 10 * exp

    def draw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        if w < 50 or h < 50:
            return
        L, R, T, B = 64, 10, 10, 20
        pw, ph = w - L - R, h - T - B
        peak = max([max(a, b) for a, b in self.data] or [0])
        top = self._nice(peak * 1.15 if peak else 1_000_000)
        for i in range(5):
            y = T + ph * i / 4
            self.create_line(L, y, w - R, y, fill="#222c39")
            self.create_text(L - 8, y, text=fmt_bps(top * (4 - i) / 4), anchor="e",
                             fill=FAINT, font=(CANVAS_FONT, 9))
        self.create_text(L, h - 6, text=f"last {self.samples} samples", anchor="w",
                         fill=FAINT, font=(CANVAS_FONT, 9))
        self.create_text(w - R, h - 6, text="now", anchor="e", fill=FAINT, font=(CANVAS_FONT, 9))
        if len(self.data) < 2:
            self.create_text(L + pw / 2, T + ph / 2, text="Collecting samples…",
                             fill=MUTED, font=(CANVAS_FONT, 11))
            return
        step = pw / (self.samples - 1)
        x0 = L + pw - step * (len(self.data) - 1)

        def pts(idx):
            out = []
            for i, s in enumerate(self.data):
                out += [x0 + i * step, T + ph - ph * min(s[idx], top) / top]
            return out

        rx = pts(0)
        self.create_polygon([x0, T + ph] + rx + [L + pw, T + ph], fill=RX_FILL, outline="")
        self.create_line(*rx, fill=RX_COLOR, width=2, smooth=True)
        self.create_line(*pts(1), fill=TX_COLOR, width=2, smooth=True)
        # latest points
        for idx, col in ((0, RX_COLOR), (1, TX_COLOR)):
            x, y = x0 + (len(self.data) - 1) * step, T + ph - ph * min(self.data[-1][idx], top) / top
            self.create_oval(x - 3.5, y - 3.5, x + 3.5, y + 3.5, fill=col, outline=CARD, width=2)


class Dialog(ctk.CTkToplevel):
    """Modal confirm / input dialog."""

    def __init__(self, master, title, message, confirm="OK", danger=False,
                 checkbox=None, check_default=True, entry=None, entry_default=""):
        super().__init__(master)
        self.title(title)
        self.configure(fg_color=CARD)
        self.resizable(False, False)
        self.result = None
        self.transient(master)

        color = BAD if danger else ACCENT
        bar = ctk.CTkFrame(self, fg_color=color, height=4, corner_radius=0)
        bar.pack(fill="x")
        ctk.CTkLabel(self, text=title, font=F(18, "bold"), text_color=TEXT, anchor="w").pack(
            fill="x", padx=24, pady=(18, 6))
        ctk.CTkLabel(self, text=message, font=F(13), text_color=MUTED, justify="left",
                     anchor="w", wraplength=420).pack(fill="x", padx=24)

        self.check_var = tk.BooleanVar(value=check_default)
        if checkbox:
            ctk.CTkCheckBox(self, text=checkbox, variable=self.check_var, font=F(13),
                            fg_color=ACCENT, hover_color=ACCENT_HOVER).pack(anchor="w", padx=24, pady=(14, 0))
        self.entry = None
        if entry:
            ctk.CTkLabel(self, text=entry, font=F(12), text_color=MUTED, anchor="w").pack(
                fill="x", padx=24, pady=(14, 2))
            self.entry = ctk.CTkEntry(self, height=36, font=F(14), fg_color=CARD_2, border_color=BORDER)
            self.entry.insert(0, entry_default)
            self.entry.pack(fill="x", padx=24)
            self.entry.bind("<Return>", lambda e: self._ok())

        row = ctk.CTkFrame(self, fg_color="transparent")
        row.pack(fill="x", padx=24, pady=22)
        ctk.CTkButton(row, text=confirm, height=38, font=F(13, "bold"), fg_color=color,
                      hover_color="#c63e3b" if danger else ACCENT_HOVER,
                      command=self._ok).pack(side="right")
        ctk.CTkButton(row, text="Cancel", height=38, width=96, font=F(13), fg_color="transparent",
                      border_width=1, border_color=BORDER, hover_color=CARD_2,
                      command=self.destroy).pack(side="right", padx=(0, 10))
        self.bind("<Escape>", lambda e: self.destroy())

        self.update_idletasks()
        w, h = max(480, self.winfo_reqwidth()), self.winfo_reqheight()
        mx = master.winfo_rootx() + (master.winfo_width() - w) // 2
        my = master.winfo_rooty() + (master.winfo_height() - h) // 3
        self.geometry(f"{w}x{h}+{max(0, mx)}+{max(0, my)}")
        self.after(120, self._grab)

    def _grab(self):
        try:
            self.grab_set()
            self.focus_force()
            if self.entry:
                self.entry.focus_set()
        except tk.TclError:
            pass

    def _ok(self):
        self.result = {"check": self.check_var.get(),
                       "entry": self.entry.get().strip() if self.entry else ""}
        self.destroy()


def ask(master, **kw):
    d = Dialog(master, **kw)
    master.wait_window(d)
    return d.result


# ---------------------------------------------------------------- the app
class App(ctk.CTk):
    def __init__(self):
        ctk.set_appearance_mode("dark")
        super().__init__(fg_color=BG)
        self.title(f"{APP_NAME} — Cisco IR1101 Console")
        self.geometry("1380x880")
        self.minsize(1180, 760)

        self.q = queue.Queue()
        self.session = None
        self.conn_params = None
        self.devices = load_devices()
        self.poll_job = None
        self.poll_n = 0
        self.polling = False
        self.prev = None
        self.last_rates = (0, 0)
        self.peak = [0, 0]
        self.hostname = ""
        self.cell_slot = "0/1/0"
        self.term_history = []
        self.term_hist_i = 0
        self.term_pending = False

        self.wan_var = tk.StringVar(value="GigabitEthernet0/0/0")
        self.auto_var = tk.BooleanVar(value=True)
        self.interval_var = tk.StringVar(value="5 s")

        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self._build_sidebar()
        self.main = ctk.CTkFrame(self, fg_color=BG, corner_radius=0)
        self.main.grid(row=0, column=1, sticky="nsew")
        self.main.grid_columnconfigure(0, weight=1)
        self.main.grid_rowconfigure(0, weight=1)
        self._build_connect()
        self._build_session()
        self._build_statusbar()
        self.show_connect()
        self.after(40, self._pump)
        self.protocol("WM_DELETE_WINDOW", self._quit)

    # ------------------------------------------------ threading plumbing
    def bg(self, fn, done=None, err=None):
        def work():
            try:
                self.q.put((done, fn(), None, err))
            except Exception as e:  # noqa
                self.q.put((done, None, e, err))
        threading.Thread(target=work, daemon=True).start()

    def _pump(self):
        try:
            while True:
                done, result, exc, err = self.q.get_nowait()
                try:
                    if exc is not None:
                        (err or self._generic_err)(exc)
                    elif done:
                        done(result)
                except Exception as e:  # keep the UI alive no matter what
                    self.log(f"UI error: {e}", "bad")
        except queue.Empty:
            pass
        self.after(40, self._pump)

    def _generic_err(self, e):
        self.log(f"{type(e).__name__}: {e}", "bad")
        self.status(f"Error: {e}", BAD)

    # ------------------------------------------------ sidebar
    def _build_sidebar(self):
        sb = ctk.CTkFrame(self, fg_color=SIDEBAR, corner_radius=0, width=270)
        sb.grid(row=0, column=0, sticky="nsw")
        sb.grid_propagate(False)
        sb.grid_rowconfigure(3, weight=1)
        sb.grid_columnconfigure(0, weight=1)

        brand = ctk.CTkFrame(sb, fg_color="transparent")
        brand.grid(row=0, column=0, sticky="ew", padx=22, pady=(26, 4))
        logo = tk.Canvas(brand, width=38, height=38, bg=SIDEBAR, highlightthickness=0)
        logo.pack(side="left")
        logo.create_oval(2, 2, 36, 36, fill=ACCENT, outline="")
        for i, x in enumerate((11, 17, 23, 29)):  # little "signal" bars
            hgt = 5 + i * 4
            logo.create_rectangle(x - 2, 27 - hgt, x + 2, 27, fill="#ffffff", outline="")
        tbox = ctk.CTkFrame(brand, fg_color="transparent")
        tbox.pack(side="left", padx=12)
        ctk.CTkLabel(tbox, text=APP_NAME, font=F(20, "bold"), text_color=TEXT).pack(anchor="w")
        ctk.CTkLabel(tbox, text="Cisco IR1101 Console", font=F(12), text_color=MUTED).pack(anchor="w")

        ctk.CTkLabel(sb, text="SAVED ROUTERS", font=F(11, "bold"), text_color=FAINT,
                     anchor="w").grid(row=2, column=0, sticky="ew", padx=24, pady=(28, 6))
        self.dev_list = ctk.CTkScrollableFrame(sb, fg_color="transparent")
        self.dev_list.grid(row=3, column=0, sticky="nsew", padx=10)

        bottom = ctk.CTkFrame(sb, fg_color="transparent")
        bottom.grid(row=4, column=0, sticky="ew", padx=18, pady=18)
        ctk.CTkButton(bottom, text="+  New router", height=38, font=F(13, "bold"),
                      fg_color=CARD_2, hover_color=BORDER, border_width=1, border_color=BORDER,
                      command=self.new_router).pack(fill="x")
        ctk.CTkButton(bottom, text="Try the demo router", height=34, font=F(12),
                      fg_color="transparent", hover_color=CARD_2, text_color=MUTED,
                      command=self.connect_demo).pack(fill="x", pady=(8, 0))
        ctk.CTkLabel(bottom, text=f"v{APP_VERSION} · SSH via Netmiko", font=F(10),
                     text_color=FAINT).pack(pady=(10, 0))
        self.refresh_device_list()

    def refresh_device_list(self):
        for w in self.dev_list.winfo_children():
            w.destroy()
        if not self.devices:
            ctk.CTkLabel(self.dev_list, text="No saved routers yet.\nConnect once with\n“Remember this router”.",
                         font=F(12), text_color=FAINT, justify="left").pack(anchor="w", padx=12, pady=8)
            return
        for d in self.devices:
            row = ctk.CTkFrame(self.dev_list, fg_color="transparent", corner_radius=10)
            row.pack(fill="x", pady=2)
            btn = ctk.CTkButton(row, text=f"{d.get('name') or d['host']}\n{d['username']}@{d['host']}",
                                anchor="w", height=50, font=F(12), fg_color="transparent",
                                hover_color=CARD_2, text_color=TEXT,
                                command=lambda d=d: self.pick_device(d))
            btn.pack(side="left", fill="x", expand=True)
            ctk.CTkButton(row, text="✕", width=28, height=28, font=F(12), fg_color="transparent",
                          hover_color="#3a1f22", text_color=FAINT,
                          command=lambda d=d: self.forget_device(d)).pack(side="right", padx=4)

    def pick_device(self, d):
        if self.session:
            self.status("Disconnect first to switch routers.", WARN)
            return
        self.new_router()
        self.f_name.insert(0, d.get("name", ""))
        self.f_host.insert(0, d["host"])
        self.f_port.delete(0, "end")
        self.f_port.insert(0, str(d.get("port", 22)))
        self.f_user.insert(0, d["username"])
        self.f_pass.focus_set()
        self.status(f"Loaded {d.get('name') or d['host']} — enter the password and connect.")

    def forget_device(self, d):
        r = ask(self, title="Forget router?", message=f"Remove “{d.get('name') or d['host']}” from the saved list?",
                confirm="Forget", danger=True)
        if r:
            self.devices = [x for x in self.devices if x is not d]
            save_devices(self.devices)
            self.refresh_device_list()

    def new_router(self):
        if self.session:
            return
        for e in (self.f_name, self.f_host, self.f_user, self.f_pass, self.f_secret):
            e.delete(0, "end")
        self.f_port.delete(0, "end")
        self.f_port.insert(0, "22")
        self.connect_msg.configure(text="")
        self.f_host.focus_set()

    # ------------------------------------------------ connect screen
    def _build_connect(self):
        self.connect_view = ctk.CTkFrame(self.main, fg_color=BG)
        wrap = ctk.CTkFrame(self.connect_view, fg_color="transparent")
        wrap.place(relx=0.5, rely=0.47, anchor="center")

        ctk.CTkLabel(wrap, text="Connect to a router", font=F(28, "bold"), text_color=TEXT).pack(anchor="w")
        ctk.CTkLabel(wrap, text="SSH into a Cisco IR1101 running IOS-XE. Credentials stay on this computer.",
                     font=F(13), text_color=MUTED).pack(anchor="w", pady=(2, 18))

        card = Card(wrap)
        card.pack(fill="x")
        body = ctk.CTkFrame(card, fg_color="transparent")
        body.pack(fill="x", padx=26, pady=24)
        body.grid_columnconfigure((0, 1), weight=1)

        def field(r, c, label, span=1, **kw):
            ctk.CTkLabel(body, text=label, font=F(12), text_color=MUTED, anchor="w").grid(
                row=r * 2, column=c, columnspan=span, sticky="ew", padx=6, pady=(8, 2))
            e = ctk.CTkEntry(body, height=40, font=F(14), fg_color=CARD_2, border_color=BORDER, **kw)
            e.grid(row=r * 2 + 1, column=c, columnspan=span, sticky="ew", padx=6)
            e.bind("<Return>", lambda ev: self.connect())
            return e

        self.f_name = field(0, 0, "Nickname", placeholder_text="Substation 14 IR1101")
        self.f_host = field(0, 1, "Host / IP address", placeholder_text="10.0.0.1")
        self.f_user = field(1, 0, "Username", placeholder_text="admin")
        self.f_port = field(1, 1, "SSH port")
        self.f_port.insert(0, "22")
        self.f_pass = field(2, 0, "Password", show="•")
        self.f_secret = field(2, 1, "Enable secret (optional)", show="•", placeholder_text="if needed")

        self.remember_var = tk.BooleanVar(value=True)
        ctk.CTkCheckBox(body, text="Remember this router (passwords are never saved)",
                        variable=self.remember_var, font=F(12), text_color=MUTED,
                        fg_color=ACCENT, hover_color=ACCENT_HOVER).grid(
            row=6, column=0, columnspan=2, sticky="w", padx=6, pady=(18, 0))

        self.connect_btn = ctk.CTkButton(body, text="Connect", height=46, font=F(15, "bold"),
                                         fg_color=ACCENT, hover_color=ACCENT_HOVER, command=self.connect)
        self.connect_btn.grid(row=7, column=0, columnspan=2, sticky="ew", padx=6, pady=(18, 4))
        self.connect_msg = ctk.CTkLabel(body, text="", font=F(12), text_color=MUTED, wraplength=520)
        self.connect_msg.grid(row=8, column=0, columnspan=2, sticky="ew", padx=6, pady=(6, 0))

        tips = ctk.CTkLabel(wrap, text="Tip: no router handy? Click “Try the demo router” on the left to explore every button safely.",
                            font=F(12), text_color=FAINT)
        tips.pack(anchor="w", pady=(16, 0))
        for e in (self.f_name, self.f_host, self.f_user, self.f_port, self.f_pass, self.f_secret):
            e.configure(width=270)

    def show_connect(self):
        self.session_view.grid_forget()
        self.connect_view.grid(row=0, column=0, sticky="nsew")
        self.after(50, self.f_host.focus_set)

    def connect(self):
        if self.session:
            return
        host = self.f_host.get().strip()
        user = self.f_user.get().strip()
        pw = self.f_pass.get()
        if not host or not user:
            self.connect_msg.configure(text="Enter a host and a username.", text_color=WARN)
            return
        try:
            port = int(self.f_port.get().strip() or 22)
        except ValueError:
            self.connect_msg.configure(text="SSH port must be a number.", text_color=WARN)
            return
        self.conn_params = dict(host=host, username=user, password=pw, port=port,
                                secret=self.f_secret.get(), name=self.f_name.get().strip())
        if self.remember_var.get():
            entry = {"name": self.conn_params["name"], "host": host, "port": port, "username": user}
            self.devices = [d for d in self.devices if not (d["host"] == host and d["username"] == user)]
            self.devices.insert(0, entry)
            save_devices(self.devices)
            self.refresh_device_list()
        self._start_session(cisco.DeviceSession(host, user, pw, port, self.conn_params["secret"]))

    def connect_demo(self):
        if self.session:
            self.status("Disconnect first to open the demo router.", WARN)
            return
        self.conn_params = {"demo": True, "host": "demo-ir1101", "name": "Demo IR1101"}
        self._start_session(cisco.DemoSession())

    def _start_session(self, sess):
        self.connect_btn.configure(state="disabled", text="Connecting…")
        self.connect_msg.configure(text=f"Opening SSH to {sess.host} …", text_color=MUTED)
        self.status(f"Connecting to {sess.host} …")
        self.log(f"Connecting to {sess.host}")

        def ok(prompt):
            self.session = sess
            self.connect_btn.configure(state="normal", text="Connect")
            self.connect_msg.configure(text="")
            self.f_pass.delete(0, "end")
            self.hostname = prompt.strip("#> ")
            self.log(f"Connected — prompt {prompt}", "good")
            self.status(f"Connected to {sess.host}", GOOD)
            self.show_session()

        def fail(e):
            self.connect_btn.configure(state="normal", text="Connect")
            msg = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
            low = msg.lower()
            if "authentication" in low:
                msg = "Login failed — check the username and password."
            elif "timed" in low or "timeout" in low:
                msg = f"Couldn't reach {sess.host}:{getattr(sess, 'port', 22)} — check the IP, VPN and that SSH is enabled."
            self.connect_msg.configure(text=msg, text_color=BAD)
            self.log(f"Connect failed: {e}", "bad")
            self.status("Connection failed", BAD)

        self.bg(sess.connect, ok, fail)

    # ------------------------------------------------ session screen
    def _build_session(self):
        v = self.session_view = ctk.CTkFrame(self.main, fg_color=BG)
        v.grid_columnconfigure(0, weight=1)
        v.grid_rowconfigure(1, weight=1)

        # header
        hd = ctk.CTkFrame(v, fg_color="transparent")
        hd.grid(row=0, column=0, sticky="ew", padx=26, pady=(20, 4))
        left = ctk.CTkFrame(hd, fg_color="transparent")
        left.pack(side="left")
        top = ctk.CTkFrame(left, fg_color="transparent")
        top.pack(anchor="w")
        self.h_title = ctk.CTkLabel(top, text="Router", font=F(26, "bold"), text_color=TEXT)
        self.h_title.pack(side="left")
        self.h_pill = Pill(top, "Connected", GOOD)
        self.h_pill.pack(side="left", padx=12, pady=(4, 0))
        self.h_sub = ctk.CTkLabel(left, text="", font=F(12), text_color=MUTED)
        self.h_sub.pack(anchor="w")

        right = ctk.CTkFrame(hd, fg_color="transparent")
        right.pack(side="right")
        ctk.CTkButton(right, text="Disconnect", width=110, height=36, font=F(13),
                      fg_color="transparent", border_width=1, border_color=BORDER,
                      hover_color="#3a1f22", command=self.disconnect).pack(side="right")
        self.reconnect_btn = ctk.CTkButton(right, text="Reconnect", width=110, height=36, font=F(13, "bold"),
                                           fg_color=WARN, hover_color="#d08a17", text_color="#111",
                                           command=self.reconnect)
        self.refresh_btn = ctk.CTkButton(right, text="Refresh now", width=120, height=36, font=F(13, "bold"),
                                         fg_color=ACCENT, hover_color=ACCENT_HOVER,
                                         command=lambda: self.poll(full=True))
        self.refresh_btn.pack(side="right", padx=10)
        ctk.CTkOptionMenu(right, values=["3 s", "5 s", "10 s", "30 s", "60 s"], variable=self.interval_var,
                          width=78, height=36, font=F(12), fg_color=CARD_2, button_color=CARD_2,
                          button_hover_color=BORDER, command=lambda _: self.schedule_poll()).pack(side="right")
        ctk.CTkSwitch(right, text="Live", variable=self.auto_var, font=F(13), progress_color=ACCENT,
                      command=self.schedule_poll).pack(side="right", padx=10)

        # tabs
        self.tabs = ctk.CTkTabview(v, fg_color=BG, segmented_button_fg_color=CARD,
                                   segmented_button_selected_color=ACCENT,
                                   segmented_button_selected_hover_color=ACCENT_HOVER,
                                   segmented_button_unselected_color=CARD,
                                   segmented_button_unselected_hover_color=CARD_2,
                                   anchor="w", corner_radius=12)
        self.tabs.grid(row=1, column=0, sticky="nsew", padx=18, pady=(0, 6))
        self.tabs._segmented_button.configure(font=F(13, "bold"), height=34)
        for name in ("Dashboard", "Easy Buttons", "Terminal", "Activity"):
            self.tabs.add(name)
        self._build_dashboard(self.tabs.tab("Dashboard"))
        self._build_actions(self.tabs.tab("Easy Buttons"))
        self._build_terminal(self.tabs.tab("Terminal"))
        self._build_activity(self.tabs.tab("Activity"))

    def show_session(self):
        self.connect_view.grid_forget()
        self.session_view.grid(row=0, column=0, sticky="nsew")
        demo = getattr(self.session, "demo", False)
        name = (self.conn_params or {}).get("name") or self.hostname or self.session.host
        self.h_title.configure(text=name)
        self.h_sub.configure(text=f"{self.session.username}@{self.session.host}"
                                  + ("   ·   DEMO MODE — nothing here touches a real router" if demo else ""))
        self.h_pill.set("Demo" if demo else "Connected", WARN if demo else GOOD)
        self.reconnect_btn.pack_forget()
        self.term_prompt.configure(text=self.hostname + "#")
        self.graph.clear()
        self.prev = None
        self.peak = [0, 0]
        self.poll_n = 0
        self.tabs.set("Dashboard")
        self.poll(full=True)

    def disconnect(self):
        if self.poll_job:
            self.after_cancel(self.poll_job)
            self.poll_job = None
        s, self.session = self.session, None
        if s:
            threading.Thread(target=s.disconnect, daemon=True).start()
            self.log(f"Disconnected from {s.host}")
        self.status("Disconnected")
        self.show_connect()

    def reconnect(self):
        p = self.conn_params or {}
        if p.get("demo"):
            sess = cisco.DemoSession()
        elif p.get("password") is not None:
            sess = cisco.DeviceSession(p["host"], p["username"], p["password"], p["port"], p.get("secret", ""))
        else:
            return
        self.h_pill.set("Reconnecting…", WARN)
        self.log(f"Reconnecting to {sess.host} …")

        def ok(prompt):
            self.session = sess
            self.hostname = prompt.strip("#> ")
            self.reconnect_btn.pack_forget()
            self.h_pill.set("Demo" if sess.demo else "Connected", WARN if sess.demo else GOOD)
            self.log("Reconnected", "good")
            self.status(f"Reconnected to {sess.host}", GOOD)
            self.prev = None
            self.poll(full=True)

        def fail(e):
            self.h_pill.set("Offline", BAD)
            self.log(f"Reconnect failed: {e}", "bad")
            self.status("Router not reachable yet — try again in a minute.", WARN)

        self.bg(sess.connect, ok, fail)

    def _lost(self, why):
        if self.poll_job:
            self.after_cancel(self.poll_job)
            self.poll_job = None
        self.session = None
        self.h_pill.set("Offline", BAD)
        self.reconnect_btn.pack(side="right", padx=(10, 0), before=self.refresh_btn)
        self.log(f"Connection lost: {why}", "bad")
        self.status("Connection lost — click Reconnect.", BAD)

    # ------------------------------------------------ dashboard
    def _build_dashboard(self, tab):
        tab.grid_columnconfigure(0, weight=3)
        tab.grid_columnconfigure(1, weight=2)
        tab.grid_rowconfigure(1, weight=1)

        tiles = ctk.CTkFrame(tab, fg_color="transparent")
        tiles.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(4, 12))
        self.t_router = StatTile(tiles, "Router")
        self.t_sw = StatTile(tiles, "IOS-XE")
        self.t_up = StatTile(tiles, "Uptime")
        self.t_cpu = StatTile(tiles, "CPU")
        self.t_mem = StatTile(tiles, "Memory")
        self.t_temp = StatTile(tiles, "Temperature")
        for i, t in enumerate((self.t_router, self.t_sw, self.t_up, self.t_cpu, self.t_mem, self.t_temp)):
            tiles.grid_columnconfigure(i, weight=1, uniform="tile")
            t.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 6, 0))

        # --- WAN card
        wan = Card(tab, "WAN Ethernet")
        wan.grid(row=1, column=0, sticky="nsew", padx=(0, 12))
        self.wan_menu = ctk.CTkOptionMenu(wan.header, values=["GigabitEthernet0/0/0"], variable=self.wan_var,
                                          width=210, height=28, font=F(12), fg_color=CARD_2,
                                          button_color=CARD_2, button_hover_color=BORDER,
                                          command=self._wan_changed)
        self.wan_menu.pack(side="left", padx=12)
        self.wan_pill = Pill(wan.header, "—", FAINT)
        self.wan_pill.pack(side="left")
        ctk.CTkButton(wan.header, text="Clear counters", width=120, height=28, font=F(12),
                      fg_color="transparent", border_width=1, border_color=BORDER, hover_color=CARD_2,
                      command=self.act_clear_counters).pack(side="right")

        self.wan_info = ctk.CTkLabel(wan, text="", font=F(13), text_color=MUTED, anchor="w", justify="left")
        self.wan_info.pack(fill="x", padx=18)

        grid = ctk.CTkFrame(wan, fg_color="transparent")
        grid.pack(fill="x", padx=18, pady=(10, 4))
        names = [("rx", "Download (RX)"), ("tx", "Upload (TX)"), ("pin", "Packets in"), ("pout", "Packets out"),
                 ("ierr", "Input errors"), ("crc", "CRC errors"), ("oerr", "Output errors"), ("drops", "Drops (in / out)")]
        self.w = {}
        for i, (k, label) in enumerate(names):
            r, c = divmod(i, 4)
            grid.grid_columnconfigure(c, weight=1, uniform="w")
            t = StatTile(grid, label)
            t.grid(row=r, column=c, sticky="nsew", padx=(0 if c == 0 else 6, 0), pady=(0 if r == 0 else 6, 0))
            self.w[k] = t

        gh = ctk.CTkFrame(wan, fg_color="transparent")
        gh.pack(fill="x", padx=18, pady=(10, 0))
        ctk.CTkLabel(gh, text="Live throughput", font=F(13, "bold"), text_color=TEXT).pack(side="left")
        ctk.CTkLabel(gh, text="●  RX", font=F(12, "bold"), text_color=RX_COLOR).pack(side="left", padx=(14, 0))
        ctk.CTkLabel(gh, text="●  TX", font=F(12, "bold"), text_color=TX_COLOR).pack(side="left", padx=(10, 0))
        self.peak_lbl = ctk.CTkLabel(gh, text="", font=F(12), text_color=FAINT)
        self.peak_lbl.pack(side="right")
        self.graph = ThroughputGraph(wan)
        self.graph.pack(fill="both", expand=True, padx=12, pady=(4, 4))
        self.wan_foot = ctk.CTkLabel(wan, text="", font=F(11), text_color=FAINT, anchor="w")
        self.wan_foot.pack(fill="x", padx=18, pady=(0, 12))

        # --- right column
        right = ctk.CTkFrame(tab, fg_color="transparent")
        right.grid(row=1, column=1, sticky="nsew")
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(1, weight=1)

        cell = Card(right, "Cellular")
        cell.grid(row=0, column=0, sticky="ew")
        self.cell_pill = Pill(cell.header, "—", FAINT)
        self.cell_pill.pack(side="right")
        row = ctk.CTkFrame(cell, fg_color="transparent")
        row.pack(fill="x", padx=18, pady=(2, 6))
        self.bars = SignalBars(row)
        self.bars.pack(side="left")
        txt = ctk.CTkFrame(row, fg_color="transparent")
        txt.pack(side="left", padx=14)
        self.cell_grade = ctk.CTkLabel(txt, text="—", font=F(20, "bold"), text_color=TEXT, anchor="w")
        self.cell_grade.pack(anchor="w")
        self.cell_sub = ctk.CTkLabel(txt, text="", font=F(12), text_color=MUTED, anchor="w")
        self.cell_sub.pack(anchor="w")
        cg = ctk.CTkFrame(cell, fg_color="transparent")
        cg.pack(fill="x", padx=18, pady=(4, 16))
        self.c = {}
        for i, (k, label) in enumerate((("rsrp", "RSRP"), ("rsrq", "RSRQ"), ("snr", "SINR"), ("rssi", "RSSI"))):
            cg.grid_columnconfigure(i, weight=1, uniform="c")
            t = StatTile(cg, label)
            t.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 6, 0))
            self.c[k] = t

        ifc = Card(right, "Interfaces")
        ifc.grid(row=1, column=0, sticky="nsew", pady=(12, 0))
        ctk.CTkLabel(ifc.header, text="click one to graph it", font=F(11), text_color=FAINT).pack(side="right")
        self.if_list = ctk.CTkScrollableFrame(ifc, fg_color="transparent")
        self.if_list.pack(fill="both", expand=True, padx=8, pady=(0, 10))

    def _wan_changed(self, _=None):
        self.prev = None
        self.peak = [0, 0]
        self.graph.clear()
        self.poll()

    # ------------------------------------------------ polling
    def interval_ms(self):
        try:
            return int(self.interval_var.get().split()[0]) * 1000
        except ValueError:
            return 5000

    def schedule_poll(self):
        if self.poll_job:
            self.after_cancel(self.poll_job)
            self.poll_job = None
        if self.session and self.auto_var.get():
            self.poll_job = self.after(self.interval_ms(), self.poll)

    def poll(self, full=False):
        if not self.session:
            return
        if self.polling:
            self.schedule_poll()
            return
        self.polling = True
        sess = self.session
        iface = self.wan_var.get()
        n = self.poll_n
        self.poll_n += 1
        slot = self.cell_slot

        def safe(cmd, timeout=30):
            try:
                return sess.run(cmd, read_timeout=timeout)
            except Exception as e:
                if not sess.is_alive():
                    raise
                return f"% error: {e}"

        def work():
            r = {"t": time.time(), "iface": iface}
            r["wan"] = cisco.parse_interface(safe(f"show interfaces {iface}"))
            if full or n % 4 == 0:
                r["cpu"] = cisco.parse_cpu(safe("show processes cpu | include CPU utilization"))
                r["mem"] = cisco.parse_memory(safe("show processes memory | include Processor Pool"))
                r["brief"] = cisco.parse_ip_brief(safe("show ip interface brief"))
                r["cell"] = cisco.parse_cellular(safe(f"show cellular {slot} radio"),
                                                 safe(f"show cellular {slot} network"))
            if full or n % 12 == 0:
                r["ver"] = cisco.parse_version(safe("show version"))
                r["temp"] = cisco.parse_temps(safe("show environment | include Celsius"))
            return r

        def done(r):
            self.polling = False
            if sess is not self.session:
                return
            self._apply_poll(r)
            self.schedule_poll()

        def fail(e):
            self.polling = False
            if sess is not self.session:
                return
            if not sess.is_alive():
                self._lost(e)
            else:
                self.log(f"Refresh error: {e}", "warn")
                self.schedule_poll()

        self.bg(work, done, fail)

    def _apply_poll(self, r):
        w = r["wan"]
        if "ver" in r:
            v = r["ver"]
            if v.get("hostname"):
                self.hostname = v["hostname"]
            self.t_router.set(v.get("hostname") or "—", v.get("model") or "")
            self.t_sw.set(v.get("version") or "—", f"S/N {v['serial']}" if v.get("serial") else "")
            self.t_up.set(short_uptime(v.get("uptime")), (v.get("reload_reason") or "")[:34])
        if "temp" in r:
            t = r["temp"]
            self.t_temp.set(f"{t} °C" if t is not None else "—", "hottest sensor" if t else "not reported",
                            BAD if (t or 0) >= 75 else WARN if (t or 0) >= 60 else TEXT)
        if r.get("cpu"):
            c = r["cpu"]
            self.t_cpu.set(f"{c['5s']}%", f"1 min {c['1m']}%  ·  5 min {c['5m']}%",
                           BAD if c["5s"] >= 85 else WARN if c["5s"] >= 60 else TEXT)
        if r.get("mem"):
            m = r["mem"]
            self.t_mem.set(f"{m['pct']:.0f}%", f"{m['used'] / 1048576:,.0f} of {m['total'] / 1048576:,.0f} MB",
                           BAD if m["pct"] >= 90 else WARN if m["pct"] >= 75 else TEXT)
        if "brief" in r:
            self._apply_brief(r["brief"])
        if "cell" in r:
            self._apply_cell(r["cell"])

        # WAN
        if not w.get("name"):
            self.wan_pill.set("not found", FAINT)
            self.wan_info.configure(text=f"Couldn't read {r['iface']} — pick another interface above.")
            return
        st = (w.get("status") or "").lower()
        proto = (w.get("protocol") or "").lower()
        if "admin" in st:
            self.wan_pill.set("SHUT DOWN", FAINT)
        elif st == "up" and proto == "up":
            self.wan_pill.set("UP", GOOD)
        else:
            self.wan_pill.set("DOWN", BAD)
        bits = [w.get("ip") or "no IP address"]
        if w.get("duplex") or w.get("speed"):
            bits.append(f"{w.get('speed') or ''} {w.get('duplex') or ''}".strip())
        if w.get("media"):
            bits.append(w["media"].strip())
        if w.get("mac"):
            bits.append(w["mac"])
        info = "    ·    ".join(bits)
        if w.get("description"):
            info = w["description"] + "\n" + info
        self.wan_info.configure(text=info)

        # rates: prefer real counter deltas; IOS-XE refreshes counters every few seconds
        t = r["t"]
        rx = tx = None
        p = self.prev
        if p and p["iface"] == r["iface"] and w.get("in_bytes") is not None:
            dib = w["in_bytes"] - p["ib"]
            dob = w["out_bytes"] - p["ob"]
            dt = t - p["t"]
            if dib == 0 and dob == 0 and (w.get("in_rate_bps") or 0) > 0:
                rx, tx = self.last_rates           # counters not refreshed yet
            elif dib >= 0 and dob >= 0 and dt > 0.5:
                rx, tx = dib * 8 / dt, dob * 8 / dt
                self.prev = {"t": t, "ib": w["in_bytes"], "ob": w["out_bytes"], "iface": r["iface"]}
            else:                                  # counters were cleared
                self.prev = None
        if rx is None:
            rx, tx = w.get("in_rate_bps") or 0, w.get("out_rate_bps") or 0
            if w.get("in_bytes") is not None:
                self.prev = {"t": t, "ib": w["in_bytes"], "ob": w["out_bytes"], "iface": r["iface"]}
        self.last_rates = (rx, tx)
        self.peak = [max(self.peak[0], rx), max(self.peak[1], tx)]
        self.graph.push(rx, tx)
        self.peak_lbl.configure(text=f"peak  RX {fmt_bps(self.peak[0])}   TX {fmt_bps(self.peak[1])}")

        self.w["rx"].set(fmt_bps(rx), f"{fmt_big(w.get('in_bytes'))} bytes total", RX_COLOR)
        self.w["tx"].set(fmt_bps(tx), f"{fmt_big(w.get('out_bytes'))} bytes total", TX_COLOR)
        self.w["pin"].set(fmt_big(w.get("in_pkts")), fmt_int(w.get("in_pkts")))
        self.w["pout"].set(fmt_big(w.get("out_pkts")), fmt_int(w.get("out_pkts")))

        def err_tile(tile, val, hint):
            col = TEXT if not val else (WARN if val < 100 else BAD)
            tile.set(fmt_int(val), hint if val else "clean", col)

        err_tile(self.w["ierr"], w.get("in_errors"), "since last clear")
        err_tile(self.w["crc"], w.get("crc"), "check cable / SFP")
        err_tile(self.w["oerr"], w.get("out_errors"), "since last clear")
        di, do = w.get("in_drops") or 0, w.get("out_drops") or 0
        self.w["drops"].set(f"{fmt_int(di)} / {fmt_int(do)}", "queue drops" if (di or do) else "clean",
                            WARN if (di or do) else TEXT)
        foot = [f"Counters last cleared: {w.get('last_clear') or '—'}",
                f"Interface resets: {fmt_int(w.get('resets'))}"]
        if w.get("reliability") is not None:
            foot.append(f"Reliability {w['reliability']}/255")
        if w.get("mtu"):
            foot.append(f"MTU {w['mtu']}")
        foot.append(f"Updated {datetime.now():%H:%M:%S}")
        self.wan_foot.configure(text="     ·     ".join(foot))

    def _apply_brief(self, rows):
        if not rows:
            return
        names = [x["name"] for x in rows if not x["name"].lower().startswith(("loopback", "null"))]
        cur = self.wan_var.get()
        if cur not in names:
            names.insert(0, cur)
        self.wan_menu.configure(values=names)
        for x in rows:
            if x["name"].lower().startswith("cellular") and x["status"] == "up":
                self.cell_slot = x["name"][len("Cellular"):]
                break
        else:
            for x in rows:
                if x["name"].lower().startswith("cellular"):
                    self.cell_slot = x["name"][len("Cellular"):]
                    break
        for wdg in self.if_list.winfo_children():
            wdg.destroy()
        for x in rows:
            st = x["status"]
            if "admin" in st:
                col, label = FAINT, "shut"
            elif st == "up" and x["protocol"] == "up":
                col, label = GOOD, "up"
            else:
                col, label = BAD, "down"
            sel = x["name"] == cur
            row = ctk.CTkFrame(self.if_list, fg_color=CARD_2 if sel else "transparent", corner_radius=8,
                               cursor="hand2")
            row.pack(fill="x", pady=1)
            dot = ctk.CTkLabel(row, text="●", font=F(13), text_color=col, width=18)
            dot.pack(side="left", padx=(10, 6), pady=5)
            nm = ctk.CTkLabel(row, text=x["name"], font=F(12, "bold" if sel else "normal"), text_color=TEXT, anchor="w")
            nm.pack(side="left")
            ip = ctk.CTkLabel(row, text=f"{x['ip'] if x['ip'] != 'unassigned' else ''}   {label}",
                              font=MF(11), text_color=MUTED)
            ip.pack(side="right", padx=10)
            for wdg in (row, dot, nm, ip):
                wdg.bind("<Button-1>", lambda e, n=x["name"]: self._pick_iface(n))

    def _pick_iface(self, name):
        if name == self.wan_var.get():
            return
        self.wan_var.set(name)
        self._wan_changed()

    def _apply_cell(self, c):
        if all(v is None for v in c.values()):
            self.cell_pill.set("none", FAINT)
            self.cell_grade.configure(text="No cellular data")
            self.cell_sub.configure(text=f"No modem answered on Cellular{self.cell_slot}")
            self.bars.set(0, FAINT)
            for t in self.c.values():
                t.set("—", "")
            return
        label, bars = cisco.signal_grade(c.get("rsrp"))
        col = {4: GOOD, 3: GOOD, 2: WARN, 1: BAD, 0: BAD}[bars]
        self.bars.set(bars, col)
        self.cell_grade.configure(text=label, text_color=col)
        sub = "  ·  ".join(x for x in (c.get("operator"), c.get("rat"),
                                         f"Band {c['band']}" if c.get("band") else None) if x)
        self.cell_sub.configure(text=sub or f"Cellular{self.cell_slot}")
        svc = (c.get("service") or "").strip()
        if svc.lower() == "normal":
            self.cell_pill.set("In service" + (" · roaming" if (c.get("roaming") or "").lower() == "roaming" else ""), GOOD)
        elif svc:
            self.cell_pill.set(svc, WARN)
        else:
            self.cell_pill.set(c.get("ps_state") or "unknown", FAINT)
        self.c["rsrp"].set(f"{c['rsrp']} dBm" if c.get("rsrp") is not None else "—", "> -90 is good")
        self.c["rsrq"].set(f"{c['rsrq']:g} dB" if c.get("rsrq") is not None else "—", "> -12 is good")
        self.c["snr"].set(f"{c['snr']:g} dB" if c.get("snr") is not None else "—", "> 10 is good")
        self.c["rssi"].set(f"{c['rssi']} dBm" if c.get("rssi") is not None else "—", "total power")

    # ------------------------------------------------ easy buttons
    def _build_actions(self, tab):
        tab.grid_columnconfigure(0, weight=0)
        tab.grid_columnconfigure(1, weight=1)
        tab.grid_rowconfigure(0, weight=1)

        col = ctk.CTkScrollableFrame(tab, fg_color="transparent", width=430)
        col.grid(row=0, column=0, sticky="nsew", padx=(0, 12))

        def group(title, blurb):
            c = Card(col, title)
            c.pack(fill="x", pady=(0, 12))
            ctk.CTkLabel(c, text=blurb, font=F(12), text_color=FAINT, anchor="w", justify="left",
                         wraplength=380).pack(fill="x", padx=18, pady=(0, 8))
            g = ctk.CTkFrame(c, fg_color="transparent")
            g.pack(fill="x", padx=14, pady=(0, 14))
            g.grid_columnconfigure((0, 1), weight=1, uniform="b")
            g._n = 0
            return g

        def btn(g, text, cmd, kind="normal"):
            colors = {
                "normal": dict(fg_color=CARD_2, hover_color=BORDER, border_color=BORDER, text_color=TEXT),
                "danger": dict(fg_color="#3a1b1d", hover_color="#57242a", border_color="#6b2a2f", text_color="#ffb3b0"),
                "warn": dict(fg_color="#33280f", hover_color="#4a3a14", border_color="#6b5418", text_color="#ffd58a"),
                "primary": dict(fg_color=ACCENT, hover_color=ACCENT_HOVER, border_color=ACCENT, text_color="#ffffff"),
            }[kind]
            r, c = divmod(g._n, 2)
            g._n += 1
            b = ctk.CTkButton(g, text=text, height=44, font=F(13, "bold"), border_width=1,
                              corner_radius=10, command=cmd, **colors)
            b.grid(row=r, column=c, sticky="ew", padx=4, pady=4)
            return b

        g = group("Power & config", "Reload safely. A scheduled reload is a safety net: if a change locks you out, the router reboots itself back to the saved config.")
        btn(g, "Reload now", self.act_reload, "danger")
        btn(g, "Schedule reload…", self.act_reload_in, "warn")
        btn(g, "Cancel scheduled reload", self.act_reload_cancel)
        btn(g, "Save config (write mem)", self.act_save, "primary")
        btn(g, "Show reload status", lambda: self.run_show("show reload", "Reload status"))
        btn(g, "Backup config to file…", self.act_backup)

        g = group("WAN Ethernet", "Acts on the interface picked on the Dashboard.")
        btn(g, "Bounce WAN port", self.act_bounce, "warn")
        btn(g, "Clear WAN counters", self.act_clear_counters)
        btn(g, "Renew DHCP lease", self.act_dhcp)
        btn(g, "WAN interface details", lambda: self.run_show(f"show interfaces {self.wan_var.get()}", "WAN details"))

        pc = Card(col, "Ping & trace")
        pc.pack(fill="x", pady=(0, 12))
        pr = ctk.CTkFrame(pc, fg_color="transparent")
        pr.pack(fill="x", padx=18, pady=(0, 6))
        self.ping_target = ctk.CTkEntry(pr, height=38, font=F(13), fg_color=CARD_2, border_color=BORDER,
                                        placeholder_text="8.8.8.8 or hostname")
        self.ping_target.insert(0, "8.8.8.8")
        self.ping_target.pack(side="left", fill="x", expand=True)
        self.ping_count = ctk.CTkOptionMenu(pr, values=["5", "20", "100"], width=70, height=38, font=F(12),
                                            fg_color=CARD_2, button_color=CARD_2, button_hover_color=BORDER)
        self.ping_count.pack(side="left", padx=(8, 0))
        self.ping_result = ctk.CTkLabel(pc, text="Pings from the router itself, not from this PC.",
                                        font=F(12), text_color=FAINT, anchor="w")
        self.ping_result.pack(fill="x", padx=18)
        g = ctk.CTkFrame(pc, fg_color="transparent")
        g.pack(fill="x", padx=14, pady=(6, 14))
        g.grid_columnconfigure((0, 1), weight=1, uniform="b")
        g._n = 0
        btn(g, "Ping", self.act_ping, "primary")
        btn(g, "Traceroute", self.act_trace)
        self.ping_target.bind("<Return>", lambda e: self.act_ping())

        g = group("Cellular", "LTE modem on the IR1101 (pluggable module).")
        btn(g, "Signal & radio", lambda: self.run_show(f"show cellular {self.cell_slot} radio", "Cellular radio"))
        btn(g, "Network / carrier", lambda: self.run_show(f"show cellular {self.cell_slot} network", "Cellular network"))
        btn(g, "Connection & SIM", lambda: self.run_show(f"show cellular {self.cell_slot} connection", "Cellular connection"))
        btn(g, "Reset modem", self.act_modem_reset, "warn")

        g = group("Look around", "Read-only — safe to click anytime.")
        for label, cmd in (("Interfaces (brief)", "show ip interface brief"),
                           ("Routing table", "show ip route"),
                           ("Recent logs", "show logging"),
                           ("ARP table", "show ip arp"),
                           ("NAT translations", "show ip nat translations"),
                           ("Running config", "show running-config"),
                           ("Version & hardware", "show version"),
                           ("Inventory / serials", "show inventory"),
                           ("Clock & NTP", "show clock detail"),
                           ("Who's logged in", "show users")):
            btn(g, label, lambda c=cmd, l=label: self.run_show(c, l))

        # output console
        out = Card(tab)
        out.grid(row=0, column=1, sticky="nsew")
        oh = ctk.CTkFrame(out, fg_color="transparent")
        oh.pack(fill="x", padx=18, pady=(14, 6))
        self.out_title = ctk.CTkLabel(oh, text="Output", font=F(15, "bold"), text_color=TEXT)
        self.out_title.pack(side="left")
        self.out_meta = ctk.CTkLabel(oh, text="Click a button on the left", font=F(12), text_color=FAINT)
        self.out_meta.pack(side="left", padx=12)
        for txt, fn in (("Save…", self._save_output), ("Copy", self._copy_output)):
            ctk.CTkButton(oh, text=txt, width=70, height=28, font=F(12), fg_color="transparent",
                          border_width=1, border_color=BORDER, hover_color=CARD_2, command=fn).pack(side="right", padx=(6, 0))
        self.out_box = ctk.CTkTextbox(out, font=MF(13), fg_color="#0a0e13", text_color="#cfe3f2",
                                      wrap="none", corner_radius=10, border_width=0)
        self.out_box.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        self.out_box.insert("end", "Results from the easy buttons show up here.\n")
        self.out_box.configure(state="disabled")

    def _need(self):
        if not self.session:
            self.status("Not connected — click Reconnect or go back to Connect.", WARN)
            return False
        return True

    def show_output(self, title, text, meta=None, color=FAINT):
        self.out_title.configure(text=title)
        self.out_meta.configure(text=meta or f"{datetime.now():%H:%M:%S}", text_color=color)
        self.out_box.configure(state="normal")
        self.out_box.delete("1.0", "end")
        self.out_box.insert("end", (text or "(no output)").rstrip() + "\n")
        self.out_box.configure(state="disabled")

    def run_action(self, title, fn, after=None, switch=True):
        """Run any session call in the background and show its output."""
        if not self._need():
            return
        if switch:
            self.tabs.set("Easy Buttons")
        self.show_output(title, "Working…", "running", ACCENT)
        self.status(f"{title} …")
        self.log(f"▶ {title}")
        sess = self.session

        def done(out):
            self.show_output(title, out, f"done {datetime.now():%H:%M:%S}", GOOD)
            self.status(f"{title} — done", GOOD)
            if after:
                after(out)

        def fail(e):
            self.show_output(title, f"{type(e).__name__}: {e}", "failed", BAD)
            self.log(f"{title} failed: {e}", "bad")
            self.status(f"{title} failed", BAD)
            if sess is self.session and not sess.is_alive():
                self._lost(e)

        self.bg(fn, done, fail)

    def run_show(self, cmd, title):
        if not self._need():
            return
        sess = self.session
        self.run_action(f"{title}   ·   {cmd}", lambda: sess.run(cmd, read_timeout=60))

    # --- individual actions
    def act_reload(self):
        if not self._need():
            return
        r = ask(self, title="Reload router now?",
                message=f"{self.hostname or 'The router'} will reboot right away. The WAN, cellular link and this "
                        "SSH session will drop for about 3–5 minutes.",
                confirm="Reload now", danger=True, checkbox="Save the running config first", check_default=True)
        if not r:
            return
        sess = self.session

        def after(_):
            if not sess.demo:
                self._lost("router is reloading")
                self.h_pill.set("Reloading", WARN)
                self.status("Router is reloading — click Reconnect in a few minutes.", WARN)
        self.run_action("Reload", lambda: sess.reload(save_first=r["check"]), after)

    def act_reload_in(self):
        if not self._need():
            return
        r = ask(self, title="Schedule a reload",
                message="The router will reboot after this many minutes unless you cancel it. "
                        "Use it before risky changes — if you lock yourself out, it rolls back to the saved config.",
                confirm="Schedule", entry="Minutes from now", entry_default="10")
        if not r:
            return
        try:
            mins = int(r["entry"])
            assert 1 <= mins <= 1440
        except (ValueError, AssertionError):
            self.status("Minutes must be a number from 1 to 1440.", WARN)
            return
        sess = self.session
        self.run_action(f"Reload in {mins} min", lambda: sess.reload(False, mins))

    def act_reload_cancel(self):
        if not self._need():
            return
        sess = self.session
        self.run_action("Cancel scheduled reload", sess.cancel_reload)

    def act_save(self):
        if not self._need():
            return
        sess = self.session
        self.run_action("Save config", sess.save)

    def act_backup(self):
        if not self._need():
            return
        sess = self.session

        def after(text):
            name = f"{safe_name(self.hostname)}_{datetime.now():%Y-%m-%d_%H%M}.cfg"
            path = filedialog.asksaveasfilename(parent=self, title="Save config backup", initialfile=name,
                                                defaultextension=".cfg",
                                                filetypes=[("Cisco config", "*.cfg"), ("Text", "*.txt"), ("All files", "*.*")])
            if path:
                Path(path).write_text(text, encoding="utf-8")
                self.log(f"Config saved to {path}", "good")
                self.status(f"Backup saved: {path}", GOOD)
        self.run_action("Backup running-config", lambda: sess.run("show running-config", read_timeout=90), after)

    def act_bounce(self):
        if not self._need():
            return
        iface = self.wan_var.get()
        r = ask(self, title=f"Bounce {iface}?",
                message=f"Sends 'shutdown' then 'no shutdown' on {iface}. Traffic drops for a few seconds. "
                        "If you are SSH'd in over this same port, the session may pause briefly.",
                confirm="Bounce port", danger=True)
        if not r:
            return
        sess = self.session
        self.run_action(f"Bounce {iface}", lambda: sess.bounce_interface(iface))

    def act_clear_counters(self):
        if not self._need():
            return
        iface = self.wan_var.get()
        sess = self.session

        def after(_):
            self.prev = None
            self.peak = [0, 0]
            self.poll()
        self.run_action(f"Clear counters on {iface}", lambda: sess.clear_counters(iface), after, switch=False)

    def act_dhcp(self):
        if not self._need():
            return
        iface = self.wan_var.get()
        sess = self.session
        self.run_action(f"Renew DHCP on {iface}", lambda: sess.renew_dhcp(iface))

    def act_ping(self):
        if not self._need():
            return
        target = self.ping_target.get().strip()
        if not re.fullmatch(r"[A-Za-z0-9.\-:]+", target or ""):
            self.status("Enter an IP address or hostname to ping.", WARN)
            return
        count = int(self.ping_count.get())
        sess = self.session
        self.ping_result.configure(text=f"Pinging {target} …", text_color=MUTED)

        def after(out):
            p = cisco.parse_ping(out)
            if not p:
                self.ping_result.configure(text="No reply summary — see output.", text_color=WARN)
                return
            col = GOOD if p["pct"] == 100 else WARN if p["pct"] > 0 else BAD
            rtt = f"   ·   avg {p['avg']} ms (min {p['min']} / max {p['max']})" if p["avg"] else ""
            self.ping_result.configure(text=f"{p['pct']}% success ({p['ok']}/{p['sent']}){rtt}", text_color=col)
        self.run_action(f"Ping {target}", lambda: sess.ping(target, count), after)

    def act_trace(self):
        if not self._need():
            return
        target = self.ping_target.get().strip()
        if not re.fullmatch(r"[A-Za-z0-9.\-:]+", target or ""):
            self.status("Enter an IP address or hostname.", WARN)
            return
        sess = self.session
        self.run_action(f"Traceroute {target}", lambda: sess.traceroute(target))

    def act_modem_reset(self):
        if not self._need():
            return
        r = ask(self, title="Reset the LTE modem?",
                message=f"Power-cycles the modem on Cellular{self.cell_slot}. Cellular data drops for 1–2 minutes. "
                        "Ethernet WAN is not affected.", confirm="Reset modem", danger=True)
        if not r:
            return
        sess, slot = self.session, self.cell_slot
        self.run_action("Reset cellular modem", lambda: sess.modem_reset(slot))

    def _copy_output(self):
        self.clipboard_clear()
        self.clipboard_append(self.out_box.get("1.0", "end"))
        self.status("Output copied to clipboard", GOOD)

    def _save_output(self):
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".txt",
                                            initialfile=f"{safe_name(self.hostname)}_{datetime.now():%Y%m%d_%H%M%S}.txt")
        if path:
            Path(path).write_text(self.out_box.get("1.0", "end"), encoding="utf-8")
            self.status(f"Saved {path}", GOOD)

    # ------------------------------------------------ terminal
    def _build_terminal(self, tab):
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)
        chips = ctk.CTkFrame(tab, fg_color="transparent")
        chips.grid(row=0, column=0, sticky="ew", pady=(4, 8))
        for c in ("show ip int brief", "show int Gi0/0/0", "show cellular 0/1/0 all",
                  "show ip route", "show logging", "show run"):
            ctk.CTkButton(chips, text=c, height=28, font=MF(11), fg_color=CARD, hover_color=CARD_2,
                          border_width=1, border_color=BORDER, corner_radius=14,
                          command=lambda c=c: self._term_fill(c)).pack(side="left", padx=(0, 6))

        self.term = ctk.CTkTextbox(tab, font=MF(13), fg_color="#0a0e13", text_color="#d6e2ec",
                                   wrap="none", corner_radius=12, border_width=1, border_color=BORDER)
        self.term.grid(row=1, column=0, sticky="nsew")
        self.term.tag_config("cmd", foreground=RX_COLOR)
        self.term.tag_config("err", foreground=BAD)
        self.term.tag_config("note", foreground=FAINT)
        self.term.insert("end", "IR Pilot terminal — type any IOS command and press Enter.\n"
                                "↑/↓ for history.  Turn on Config mode to send configuration lines.\n\n", "note")
        self.term.configure(state="disabled")

        bar = ctk.CTkFrame(tab, fg_color=CARD, corner_radius=12, border_width=1, border_color=BORDER)
        bar.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        self.term_prompt = ctk.CTkLabel(bar, text="Router#", font=MF(13), text_color=GOOD)
        self.term_prompt.pack(side="left", padx=(14, 6), pady=8)
        self.term_entry = ctk.CTkEntry(bar, height=36, font=MF(13), fg_color="#0a0e13", border_color=BORDER)
        self.term_entry.pack(side="left", fill="x", expand=True, pady=8)
        self.term_entry.bind("<Return>", lambda e: self.term_send())
        self.term_entry.bind("<Up>", lambda e: self._term_hist(-1))
        self.term_entry.bind("<Down>", lambda e: self._term_hist(1))
        ctk.CTkButton(bar, text="Send", width=80, height=36, font=F(13, "bold"), fg_color=ACCENT,
                      hover_color=ACCENT_HOVER, command=self.term_send).pack(side="right", padx=(6, 10))
        ctk.CTkButton(bar, text="Clear", width=64, height=36, font=F(12), fg_color="transparent",
                      border_width=1, border_color=BORDER, hover_color=CARD_2,
                      command=self._term_clear).pack(side="right", padx=(6, 0))
        self.cfg_var = tk.BooleanVar(value=False)
        ctk.CTkSwitch(bar, text="Config mode", variable=self.cfg_var, font=F(12), progress_color=WARN,
                      command=self._cfg_toggle).pack(side="right", padx=10)

    def _cfg_toggle(self):
        self.term_prompt.configure(text=(self.hostname or "Router") + ("(config)#" if self.cfg_var.get() else "#"),
                                   text_color=WARN if self.cfg_var.get() else GOOD)

    def _term_fill(self, c):
        self.term_entry.delete(0, "end")
        self.term_entry.insert(0, c)
        self.term_entry.focus_set()

    def _term_hist(self, d):
        if not self.term_history:
            return "break"
        self.term_hist_i = max(0, min(len(self.term_history), self.term_hist_i + d))
        self.term_entry.delete(0, "end")
        if self.term_hist_i < len(self.term_history):
            self.term_entry.insert(0, self.term_history[self.term_hist_i])
        return "break"

    def _term_write(self, text, tag=None):
        self.term.configure(state="normal")
        self.term.insert("end", text, tag)
        self.term.see("end")
        self.term.configure(state="disabled")

    def _term_clear(self):
        self.term.configure(state="normal")
        self.term.delete("1.0", "end")
        self.term.configure(state="disabled")

    def term_send(self):
        cmd = self.term_entry.get().strip()
        if not cmd and not self.term_pending:
            return
        if not self._need():
            return
        self.term_entry.delete(0, "end")
        if cmd:
            self.term_history.append(cmd)
        self.term_hist_i = len(self.term_history)
        low = cmd.lower()
        cfg = self.cfg_var.get()
        prompt = self.term_prompt.cget("text")
        self._term_write(f"{prompt} {cmd}\n", "cmd")

        if not cfg and re.match(r"^(reload|rel|reloa)\b", low) and not self.term_pending:
            self._term_write("Use the Reload buttons on the Easy Buttons tab — they handle the prompts safely.\n\n", "err")
            return
        if not cfg and re.match(r"^conf(igure)?( t(erminal)?)?$", low):
            self.cfg_var.set(True)
            self._cfg_toggle()
            self._term_write("Config mode is on. Each line you send is applied with send_config_set. "
                             "Type 'end' or flip the switch to leave.\n\n", "note")
            return
        if cfg and low in ("end", "exit"):
            self.cfg_var.set(False)
            self._cfg_toggle()
            return

        sess = self.session
        interactive = self.term_pending or re.match(r"^(clear|copy|delete|erase|write erase|test|squeeze|format)\b", low)

        def work():
            if cfg:
                return sess.config([cmd])
            if interactive and hasattr(sess, "conn") and sess.conn:
                with sess.lock:
                    return sess.conn.send_command_timing(cmd, read_timeout=30)
            return sess.run(cmd, read_timeout=90)

        def done(out):
            out = (out or "").rstrip()
            tail = out.splitlines()[-1].strip() if out else ""
            self.term_pending = bool(tail) and tail.endswith(("]", "?", ":", "]?")) and not tail.endswith("#")
            self._term_write((out + "\n\n") if out else "\n", "err" if out.startswith("%") else None)
            if self.term_pending:
                self._term_write("(router is asking a question — type your answer, or just press Enter to accept)\n", "note")

        def fail(e):
            self.term_pending = False
            self._term_write(f"{type(e).__name__}: {e}\n\n", "err")
            if not sess.is_alive():
                self._lost(e)

        self.bg(work, done, fail)

    # ------------------------------------------------ activity log
    def _build_activity(self, tab):
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(0, weight=1)
        self.act_box = ctk.CTkTextbox(tab, font=MF(12), fg_color="#0a0e13", text_color=MUTED,
                                      corner_radius=12, border_width=1, border_color=BORDER)
        self.act_box.grid(row=0, column=0, sticky="nsew", pady=(4, 0))
        self.act_box.tag_config("good", foreground=GOOD)
        self.act_box.tag_config("bad", foreground=BAD)
        self.act_box.tag_config("warn", foreground=WARN)
        self.act_box.configure(state="disabled")

    def log(self, msg, tag=None):
        box = getattr(self, "act_box", None)
        if not box:
            return
        box.configure(state="normal")
        box.insert("end", f"{datetime.now():%Y-%m-%d %H:%M:%S}   {msg}\n", tag)
        box.see("end")
        box.configure(state="disabled")

    # ------------------------------------------------ status bar
    def _build_statusbar(self):
        sb = ctk.CTkFrame(self.main, fg_color=SIDEBAR, corner_radius=0, height=30)
        sb.grid(row=1, column=0, sticky="ew")
        self.status_dot = ctk.CTkLabel(sb, text="●", font=F(12), text_color=FAINT)
        self.status_dot.pack(side="left", padx=(16, 6))
        self.status_lbl = ctk.CTkLabel(sb, text="Ready", font=F(12), text_color=MUTED)
        self.status_lbl.pack(side="left")

    def status(self, msg, color=MUTED):
        self.status_lbl.configure(text=msg)
        self.status_dot.configure(text_color=color)

    def _quit(self):
        if self.session:
            try:
                self.session.disconnect()
            except Exception:
                pass
        self.destroy()


def main():
    app = App()
    if "--demo" in sys.argv:
        app.after(300, app.connect_demo)
    app.mainloop()


if __name__ == "__main__":
    main()
