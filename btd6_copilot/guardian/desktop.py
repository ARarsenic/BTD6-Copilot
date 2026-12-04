"""Local controls for a live Guardian session."""

from collections import deque
from datetime import datetime
import os
import subprocess
import sys
from threading import Event, Lock, Thread
import tkinter as tk
from tkinter import messagebox, ttk

from ..paths import MAPS
from ..win32.window import Windows
from .session import run_guardian


REPLAYS = MAPS.parent / "runs" / "instant"
STATUS = {"waiting": "等待回合", "observing": "监测中", "warning": "预警",
          "urgent": "紧急", "unknown": "画面待确认"}
COLORS = {"observing": "#13694f", "warning": "#9a5b00", "urgent": "#b13428"}


def monitor(windows, arguments, stop, notify):
    try:
        matches = windows.windows(arguments.exe)
        if len(matches) != 1:
            raise RuntimeError(f"找到 {len(matches)} 个游戏窗口，请打开一个 BTD6 对局后重试。")
        run_guardian(arguments, windows, matches[0][0], stopped=stop.is_set, on_event=notify)
    except Exception as exc:
        notify("failure", {"message": str(exc) or type(exc).__name__})


class GuardianWindow:
    def __init__(self, root, windows):
        self.root = root
        self.windows = windows
        self.worker = None
        self.stop = Event()
        self.lock = Lock()
        self.latest = None
        self.messages = deque(maxlen=100)
        self.closing = False
        root.title("BTD6 · Guardian")
        root.minsize(560, 445)
        body = ttk.Frame(root, padding=18)
        body.pack(fill="both", expand=True)
        header = ttk.Frame(body)
        header.pack(fill="x")
        ttk.Label(header, text="Guardian", font=("Segoe UI", 19, "bold")).pack(side="left")
        self.state = ttk.Label(header, text="未启动", font=("Microsoft YaHei UI", 12, "bold"))
        self.state.pack(side="right")
        self.detail = ttk.Label(body, text="选择地图后开始监测。", wraplength=520)
        self.detail.pack(anchor="w", pady=(4, 12))

        settings = ttk.LabelFrame(body, text="对局设置", padding=10)
        settings.pack(fill="x")
        ttk.Label(settings, text="地图").grid(row=0, column=0, sticky="w")
        names = sorted(p.name for p in MAPS.iterdir() if p.is_dir() and
                       any((p / name).is_file() for name in ("16x9.json", "16x10.json")))
        self.map = ttk.Combobox(settings, values=names, state="readonly", width=22)
        self.map.grid(row=0, column=1, sticky="w", padx=6)
        if names:
            self.map.set("monkey_meadow" if "monkey_meadow" in names else names[0])
        options = (("enable_input", "自动降速与暂停", False), ("always_on", "常开监测 / F9", True),
                   ("auto_sl", "自动 SL", True), ("focus_on_warning", "预警时切回前台", True))
        self.values, self.checks = {}, {}
        for i, (key, label, default) in enumerate(options):
            value = self.values[key] = tk.BooleanVar(root, default)
            check = self.checks[key] = ttk.Checkbutton(settings, text=label, variable=value,
                                                       command=self.controls)
            check.grid(row=1+i//2, column=i%2, sticky="w", padx=(0,12), pady=(6,0))
        actions = ttk.Frame(body)
        actions.pack(fill="x", pady=12)
        self.start_button = ttk.Button(actions, text="开始监测", command=self.start)
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(actions, text="停止", command=self.request_stop)
        self.stop_button.pack(side="left", padx=6)
        ttk.Button(actions, text="打开最新回放", command=self.open_replay).pack(side="right")
        ttk.Button(actions, text="回放目录", command=self.open_folder).pack(side="right", padx=6)
        ttk.Label(body, text="运行记录").pack(anchor="w")
        self.log = tk.Text(body, height=7, width=65, state="disabled", wrap="word",
                           font=("Microsoft YaHei UI", 9), bg="#f5f7f7", relief="flat", padx=8, pady=5)
        self.log.pack(fill="both", expand=True, pady=4)
        ttk.Label(body, text="F8 保存最近 20 秒回放    ·    F12 停止监测").pack(anchor="w")
        self.controls()
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(120, self.poll)

    def controls(self):
        busy = self.worker is not None
        self.map.configure(state="disabled" if busy else "readonly")
        for key, check in self.checks.items():
            enabled = not busy and (key == "enable_input" or self.values["enable_input"].get())
            check.state(["!disabled" if enabled else "disabled"])
        self.start_button.state(["disabled" if busy or not self.map.get() else "!disabled"])
        self.stop_button.state(["!disabled" if busy and not self.stop.is_set() else "disabled"])

    def start(self):
        from ..__main__ import parser

        if self.worker is not None:
            return
        argv = ["guardian", "--map", self.map.get(), "--out", str(REPLAYS), "--instant-replay"]
        if self.values["enable_input"].get():
            argv.extend("--" + key.replace("_", "-") for key, value in self.values.items() if value.get())
        args = parser().parse_args(argv)
        self.stop.clear()
        self.worker = Thread(target=monitor, args=(self.windows, args, self.stop, self.notify))
        self.state.configure(text="正在连接", foreground="#234958")
        self.detail.configure(text=self.map.get())
        self.append(f"启动监测 · {self.map.get()}")
        self.controls()
        self.worker.start()

    def notify(self, event, data):
        # Keep only the newest HUD reading. Never queue image or track data in the UI.
        with self.lock:
            if event == "observation":
                self.latest = {k: data.get(k) for k in
                               ("round", "lives", "shield", "status", "route", "remaining_px", "reason")}
            elif event == "risk":
                self.messages.append(f"{STATUS[data['status']]} · 帧 {data['seq']} · {data['reason']}")
            elif event in ("action", "sl_action"):
                self.messages.append(f"操作 · {data['action']}")
            elif event == "sl_result":
                self.messages.append(f"SL · {data['reason']}")
            elif event == "failure":
                self.messages.append(f"运行失败 · {data['message']}")

    def append(self, message):
        self.log.configure(state="normal")
        self.log.insert("end", f"{datetime.now():%H:%M:%S}   {message}\n")
        self.log.delete("1.0", "end-101lines")
        self.log.see("end")
        self.log.configure(state="disabled")

    def poll(self):
        finished = self.worker is not None and not self.worker.is_alive()
        with self.lock:
            latest, self.latest = self.latest, None
            messages = list(self.messages)
            self.messages.clear()
        for message in messages:
            self.append(message)
        if latest and not self.stop.is_set():
            status = latest["status"]
            self.state.configure(text=STATUS.get(status, status), foreground=COLORS.get(status, "#536070"))
            fields = [f"{name} {latest[key]}" for key, name in
                      (("round","回合"), ("lives","生命"), ("shield","护盾"), ("route","出口"))
                      if latest[key] is not None and (key != "route" or status in ("warning","urgent"))]
            if latest["remaining_px"] is not None:
                fields.append(f"距出口 {latest['remaining_px']:.0f} px")
            self.detail.configure(text="   ·   ".join(fields + [latest["reason"]]))
        if finished:
            self.worker.join()
            self.worker = None
            self.state.configure(text="已停止", foreground="#536070")
            self.detail.configure(text="可调整设置后重新启动。")
            self.controls()
        if self.closing and self.worker is None:
            self.root.destroy()
        else:
            self.root.after(120, self.poll)

    def request_stop(self):
        self.stop.set()
        self.state.configure(text="正在停止", foreground="#536070")
        self.controls()

    def close(self):
        if self.worker is None:
            self.root.destroy()
        else:
            self.closing = True
            self.request_stop()

    def open_folder(self):
        REPLAYS.mkdir(parents=True, exist_ok=True)
        os.startfile(REPLAYS)

    def open_replay(self):
        clips = (p for p in REPLAYS.glob("*") if not p.name.endswith(".partial")
                 and (p / "events.jsonl").is_file())
        clip = max(clips, key=lambda p: p.name, default=None)
        if clip is None:
            messagebox.showinfo("即时回放", "还没有保存的回放。运行中按 F8 可保存一段。", parent=self.root)
            return
        subprocess.Popen([sys.executable, "-m", "btd6_copilot", "replay", str(clip)],
                         cwd=MAPS.parent, creationflags=subprocess.CREATE_NO_WINDOW)


def launch():
    # Establish per-monitor DPI awareness before Tk creates the first HWND.
    windows = Windows()
    root = tk.Tk()
    GuardianWindow(root, windows)
    root.mainloop()
    return 0
