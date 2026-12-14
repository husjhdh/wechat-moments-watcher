# -*- coding: utf-8 -*-
"""
朋友圈监控 · 窗口版

在 wechat_moments_watcher.py（后台截图、滚动拼长图、识别好友这些核心逻辑，原样不动）外面套一个窗口：
  · 开始 / 停止监控、立即检查一轮；显示正在做什么、上一轮结果、下一轮几点
  · 新截图：按好友浏览缩略图，点一下打开大图
  · 运行日志：实时滚动，报错标红
  · 设置：好友名单、检查间隔、关掉窗口时缩到托盘
  · 右下角托盘图标；有新截图或报错时右下角弹提醒

打包成 exe（python build_exe.py）后，别的电脑不用装 Python 或任何库也能直接运行。
截图、记录、日志、设置都放在 exe 旁边。
"""
import codecs
import ctypes
import datetime
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import traceback
import tkinter as tk
from tkinter import messagebox, ttk

import win32api
import win32con
import win32gui
import win32process
import win32ui
from PIL import Image, ImageTk

FROZEN = getattr(sys, "frozen", False)
APP_DIR = os.path.dirname(os.path.abspath(sys.executable if FROZEN else __file__))
RES_DIR = getattr(sys, "_MEIPASS", APP_DIR)
os.chdir(APP_DIR)  # 核心脚本用相对路径：截图、记录、日志都在程序旁边


class _Null:
    """打包成无黑窗口的 exe 后没有控制台，print 之类的输出直接丢掉"""

    def write(self, s):
        return len(s)

    def flush(self):
        pass

    def isatty(self):
        return False


if sys.stdout is None:
    sys.stdout = _Null()
if sys.stderr is None:
    sys.stderr = _Null()

APP_TITLE = "朋友圈监控"
LOG_FILE = "watcher.log"
CONFIG_FILE = "设置.json"
SHOTS_DIR = "moments_shots"
WATCH_MUTEX = "Local\\wechat_moments_watcher"   # 和命令行版共用：同一时间只能有一份在监控
APP_MUTEX = "Local\\wechat_moments_watcher_app"  # 窗口版本身只开一个
TRAY_CLASS = "MomentsWatcherTray"
ICON_PATH = next((p for p in (os.path.join(RES_DIR, "app.ico"), os.path.join(APP_DIR, "打包", "app.ico"))
                  if os.path.exists(p)), None)

GREEN, BLUE, GRAY, ORANGE, RED = "#1a7f37", "#0969da", "#6e7781", "#bc4c00", "#cf222e"
FONT = ("Microsoft YaHei UI", 10)
FONT_B = ("Microsoft YaHei UI", 10, "bold")
FONT_BIG = ("Microsoft YaHei UI", 15, "bold")
FONT_SMALL = ("Microsoft YaHei UI", 9)
PAGE_BG = "#f3f4f6"

# 日志里算"报错"的行
ERROR_PATTERNS = ("出错：", "Traceback", "Error", "Exception", "没找到「", "自动切换失败", "截图是空白",
                  "没能从最小化还原", "不在朋友圈页面，本轮跳过", "不在朋友圈页面，游戏期间不自动切换",
                  "刷新后朋友圈一直是空白", "重新还原窗口也没用", "停止往下拼接", "没响应后台滚轮",
                  "窗口变小了", "前后两帧没法拼", "警告：", "加载失败")
IGNORE_PATTERNS = ("你正在使用微信", "游戏/全屏程序", "游戏期间：还没确认", "画面恢复了", "对上了",
                   "回到顶部重新拼接")
LINE_RE = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\] (.*)$")


def is_error(msg):
    return any(p in msg for p in ERROR_PATTERNS) and not any(p in msg for p in IGNORE_PATTERNS)


# ---------------- 互斥量：同一时间只能有一份在监控 ----------------
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateMutexW.restype = ctypes.c_void_p
_k32.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p)
_k32.OpenMutexW.restype = ctypes.c_void_p
_k32.OpenMutexW.argtypes = (ctypes.c_uint32, ctypes.c_bool, ctypes.c_wchar_p)
_k32.CloseHandle.argtypes = (ctypes.c_void_p,)
ERROR_ALREADY_EXISTS = 183
SYNCHRONIZE = 0x00100000


def create_mutex(name):
    """抢到了返回句柄；已经有人占着返回 None"""
    h = _k32.CreateMutexW(None, False, name)
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        if h:
            _k32.CloseHandle(h)
        return None
    return h


def mutex_exists(name):
    h = _k32.OpenMutexW(SYNCHRONIZE, False, name)
    if h:
        _k32.CloseHandle(h)
        return True
    return False


# ---------------- 设置 ----------------
def load_config():
    cfg = {"friends": None, "interval_min": None, "tray_on_close": True, "auto_start": False,
           "tray_tip_shown": False}
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        if isinstance(data, dict):
            cfg.update({k: v for k, v in data.items() if k in cfg})
    except Exception:
        pass  # 没有设置文件 / 文件坏了：用默认值
    return cfg


def save_config(cfg):
    try:
        tmp = CONFIG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CONFIG_FILE)
    except Exception:
        pass


# ---------------- 日志文件：写（监控线程）和实时读（窗口） ----------------
def _file_encoding(path):
    """沿用文件原来的编码：命令行版写的是 UTF-16（带 BOM），新文件也用 UTF-16，手机推送那边按 BOM 读"""
    try:
        with open(path, "rb") as f:
            head = f.read(3)
    except OSError:
        return None
    if not head:
        return None
    if head[:2] == b"\xff\xfe":
        return "utf-16-le"
    return "utf-8"


class LogWriter:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()

    def write(self, line):
        with self.lock:
            try:
                enc = _file_encoding(self.path)
                if enc is None:
                    with open(self.path, "w", encoding="utf-16") as f:  # 新文件：带 BOM 的 UTF-16
                        f.write(line + "\n")
                else:
                    with open(self.path, "a", encoding=enc) as f:
                        f.write(line + "\n")
            except Exception:
                pass


class LogTail:
    """记住读到哪儿了，每次只读新写进来的行（不管是窗口版自己写的，还是命令行版写的）"""

    def __init__(self, path):
        self.path = path
        self.pos = 0
        self.dec = None
        self.buf = ""

    def read_new(self):
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return []
        if size < self.pos:  # 文件被清空/换掉了：从头读
            self.pos, self.dec, self.buf = 0, None, ""
        if size == self.pos:
            return []
        try:
            with open(self.path, "rb") as f:
                if self.dec is None:
                    head = f.read(3)
                    if head[:2] == b"\xff\xfe":
                        enc, start = "utf-16-le", 2
                    elif head == b"\xef\xbb\xbf":
                        enc, start = "utf-8", 3
                    else:
                        enc, start = "utf-8", 0
                    self.dec = codecs.getincrementaldecoder(enc)(errors="replace")
                    self.pos = max(self.pos, start)
                f.seek(self.pos)
                data = f.read(size - self.pos)
        except OSError:
            return []
        self.pos += len(data)
        text = self.buf + self.dec.decode(data)
        lines = text.split("\n")
        self.buf = lines.pop()  # 最后一行可能还没写完
        return [ln.rstrip("\r") for ln in lines if ln.strip()]


# ---------------- 托盘图标（自己的线程 + 隐藏窗口收消息） ----------------
NIF_INFO = 0x10
NIIF_INFO, NIIF_WARNING = 0x1, 0x2


class Tray:
    WM_TRAY = win32con.WM_USER + 20
    NIN_BALLOONUSERCLICK = win32con.WM_USER + 5
    CMD_SHOW, CMD_CHECK, CMD_QUIT = 1001, 1002, 1003

    def __init__(self, on_event):
        self.on_event = on_event  # 在托盘线程里调用：只往队列里放消息
        self.hwnd = None
        self.hicon = None
        self.ok = False
        self.tip = APP_TITLE
        self.ready = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()
        self.ready.wait(5)

    def _run(self):
        try:
            hinst = win32api.GetModuleHandle(None)
            self.msg_taskbar = win32gui.RegisterWindowMessage("TaskbarCreated")
            wc = win32gui.WNDCLASS()
            wc.hInstance = hinst
            wc.lpszClassName = TRAY_CLASS
            wc.lpfnWndProc = {self.WM_TRAY: self._on_tray, win32con.WM_COMMAND: self._on_command,
                              win32con.WM_DESTROY: self._on_destroy, self.msg_taskbar: self._on_taskbar}
            cls = win32gui.RegisterClass(wc)
            self.hwnd = win32gui.CreateWindow(cls, TRAY_CLASS, win32con.WS_OVERLAPPED, 0, 0, 0, 0, 0, 0, hinst, None)
            cx = win32api.GetSystemMetrics(win32con.SM_CXSMICON)
            if ICON_PATH:
                self.hicon = win32gui.LoadImage(0, ICON_PATH, win32con.IMAGE_ICON, cx, cx,
                                                win32con.LR_LOADFROMFILE)
            else:
                self.hicon = win32gui.LoadIcon(0, win32con.IDI_APPLICATION)
            self._add()
            self.ok = True
        except Exception:
            self.ok = False
            self.ready.set()
            return
        self.ready.set()
        win32gui.PumpMessages()

    def _add(self):
        flags = win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP
        win32gui.Shell_NotifyIcon(win32gui.NIM_ADD, (self.hwnd, 0, flags, self.WM_TRAY, self.hicon, self.tip))

    def _on_taskbar(self, hwnd, msg, wparam, lparam):
        try:  # 资源管理器重启后托盘图标会丢，重新加上
            self._add()
        except Exception:
            pass
        return 0

    def _on_tray(self, hwnd, msg, wparam, lparam):
        if lparam in (win32con.WM_LBUTTONUP, win32con.WM_LBUTTONDBLCLK):
            self.on_event("show")
        elif lparam == self.NIN_BALLOONUSERCLICK:
            self.on_event("balloon")
        elif lparam == win32con.WM_RBUTTONUP:
            self._menu()
        return 0

    def _menu(self):
        menu = win32gui.CreatePopupMenu()
        win32gui.AppendMenu(menu, win32con.MF_STRING, self.CMD_SHOW, "打开窗口")
        win32gui.AppendMenu(menu, win32con.MF_STRING, self.CMD_CHECK, "立即检查一次")
        win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
        win32gui.AppendMenu(menu, win32con.MF_STRING, self.CMD_QUIT, "退出（停止监控）")
        try:
            win32gui.SetMenuDefaultItem(menu, self.CMD_SHOW, False)
            x, y = win32gui.GetCursorPos()
            win32gui.SetForegroundWindow(self.hwnd)
            win32gui.TrackPopupMenu(menu, win32con.TPM_LEFTALIGN | win32con.TPM_RIGHTBUTTON,
                                    x, y, 0, self.hwnd, None)
            win32gui.PostMessage(self.hwnd, win32con.WM_NULL, 0, 0)
        except Exception:
            pass
        finally:
            win32gui.DestroyMenu(menu)

    def _on_command(self, hwnd, msg, wparam, lparam):
        cmd = win32api.LOWORD(wparam)
        ev = {self.CMD_SHOW: "show", self.CMD_CHECK: "check", self.CMD_QUIT: "quit"}.get(cmd)
        if ev:
            self.on_event(ev)
        return 0

    def _on_destroy(self, hwnd, msg, wparam, lparam):
        try:
            win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (self.hwnd, 0))
        except Exception:
            pass
        win32gui.PostQuitMessage(0)
        return 0

    def set_tip(self, text):
        text = text[:120]
        if not self.ok or text == self.tip:
            return
        self.tip = text
        try:
            win32gui.Shell_NotifyIcon(win32gui.NIM_MODIFY, (self.hwnd, 0, win32gui.NIF_TIP, self.WM_TRAY,
                                                            self.hicon, self.tip))
        except Exception:
            pass

    def notify(self, title, text, warn=False):
        if not self.ok:
            return
        try:
            win32gui.Shell_NotifyIcon(win32gui.NIM_MODIFY, (
                self.hwnd, 0, NIF_INFO, self.WM_TRAY, self.hicon, self.tip,
                text[:250], 10, title[:60], NIIF_WARNING if warn else NIIF_INFO))
        except Exception:
            pass

    def close(self):
        if self.hwnd:
            try:
                win32gui.PostMessage(self.hwnd, win32con.WM_CLOSE, 0, 0)
            except Exception:
                pass


# ---------------- 监控线程：和命令行版 main() 的循环一样，只是能随时停、能"立即检查" ----------------
class Monitor:
    def __init__(self, app):
        self.app = app
        self.thread = None
        self.stop_evt = threading.Event()
        self.wake_evt = threading.Event()
        self.mutex = None
        self.busy = False
        self.stopping = False
        self.gaming_wait = False
        self.next_at = None
        self.round_started = None

    @property
    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def start(self):
        if self.running:
            return "ok"
        h = create_mutex(WATCH_MUTEX)
        if not h:
            return "busy"
        self.mutex = h
        self.stop_evt.clear()
        self.wake_evt.clear()
        self.stopping = False
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        return "ok"

    def stop(self):
        if not self.running:
            return
        self.stopping = True
        self.stop_evt.set()
        self.wake_evt.set()
        core = self.app.core
        if self.busy and core is not None and core._guard_hwnd:
            core._user_active = True  # 让这一轮尽快收尾（会把微信窗口放回原处）

    def check_now(self):
        if self.running and not self.busy and not self.stopping:
            self.wake_evt.set()

    def _interrupted(self):
        return self.stop_evt.is_set() or self.wake_evt.is_set()

    def _run(self):
        core = self.app.core
        try:
            core.set_dpi_aware()
            state = core.load_state()
            core.log(f"开始后台监控：{', '.join(core.FRIENDS)}，每 {self.app.interval()} 分钟一次（窗口版）")
            di = core.display_info()
            if di:
                core.log(f"当前屏幕：缩放 {di[0]}%，显卡 {di[1]}")
            if core.KEEP_AWAKE:
                core.keep_awake(True)
            while not self.stop_evt.is_set():
                self.wake_evt.clear()
                round_start = time.time()
                self.round_started, self.next_at, self.gaming_wait = round_start, None, False
                self.busy = True
                try:
                    if core.FRIENDS:
                        core.check_once(state, False)
                    else:
                        core.log("好友名单是空的，本轮跳过（在「设置」里添加要监控的好友）")
                except Exception as e:
                    core.log(f"出错：{e!r}，下轮重试")
                finally:
                    self.busy = False
                round_end = time.time()
                # 间隔从【这一轮开始】算起；改了检查间隔马上按新的算
                while not self._interrupted():
                    self.next_at = max(round_start + self.app.interval() * 60, round_end + 5)
                    left = self.next_at - time.time()
                    if left <= 0:
                        break
                    self.wake_evt.wait(min(1.0, left))
                # 打游戏期间拉长间隔（游戏关了马上恢复正常间隔）
                game_until = round_start + core.GAME_INTERVAL_MIN * 60
                while not self._interrupted() and time.time() < game_until and core.is_gaming_now():
                    self.gaming_wait, self.next_at = True, game_until
                    self.wake_evt.wait(min(30.0, max(1.0, game_until - time.time())))
                self.gaming_wait = False
        except Exception as e:
            try:
                core.log(f"出错：{e!r}，监控停止了")
            except Exception:
                pass
        finally:
            try:
                core.keep_awake(False)
            except Exception:
                pass
            if self.mutex:
                _k32.CloseHandle(self.mutex)
                self.mutex = None
            self.busy, self.next_at, self.gaming_wait = False, None, False
            core.log("已停止监控")
            self.stopping = False


# ---------------- 小工具 ----------------
def fmt_ts(ts):
    """今日只显示时间，其他日期加上月日。"""
    try:
        t = datetime.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
    except Exception:
        return ts
    return fmt_dt(t)


def fmt_dt(t):
    today = datetime.date.today()
    if t.date() == today:
        return f"{t:%H:%M}"
    if t.date() == today - datetime.timedelta(days=1):
        return f"昨天 {t:%H:%M}"
    return f"{t.month}月{t.day}日 {t:%H:%M}"


def open_path(p):
    try:
        os.startfile(os.path.abspath(p))
    except Exception as e:
        messagebox.showerror(APP_TITLE, f"打不开：{p}\n{e}")


def show_in_folder(p):
    try:
        subprocess.Popen(["explorer", "/select,", os.path.abspath(p)])
    except Exception:
        pass


def print_window(hwnd):
    """把整个窗口（含标题栏）截成图片，自检用"""
    l, t, r, b = win32gui.GetWindowRect(hwnd)
    w, h = r - l, b - t
    hdc = win32gui.GetWindowDC(hwnd)
    mfc = win32ui.CreateDCFromHandle(hdc)
    mem = mfc.CreateCompatibleDC()
    bmp = win32ui.CreateBitmap()
    bmp.CreateCompatibleBitmap(mfc, w, h)
    mem.SelectObject(bmp)
    try:
        ctypes.windll.user32.PrintWindow(hwnd, mem.GetSafeHdc(), 2)
        bits = bmp.GetBitmapBits(True)
        return Image.frombuffer("RGB", (w, h), bits, "raw", "BGRX", 0, 1).copy()
    finally:
        win32gui.DeleteObject(bmp.GetHandle())
        mem.DeleteDC()
        mfc.DeleteDC()
        win32gui.ReleaseDC(hwnd, hdc)


def loaded_modules():
    try:
        h = win32api.GetCurrentProcess()
        return sorted({win32process.GetModuleFileNameEx(h, m) for m in win32process.EnumProcessModules(h)})
    except Exception as e:
        return [repr(e)]


# ---------------- 「新截图」页 ----------------
class Gallery(ttk.Frame):
    MAX_SHOW = 60
    ALL = "全部好友"

    def __init__(self, master, app):
        super().__init__(master)
        self.app = app
        s = app.scale
        self.tw, self.th = int(280 * s), int(210 * s)
        bar = ttk.Frame(self, padding=(12, 10, 12, 6))
        bar.pack(fill="x")
        ttk.Label(bar, text="好友").pack(side="left")
        self.filter = tk.StringVar(value=self.ALL)
        self.combo = ttk.Combobox(bar, textvariable=self.filter, state="readonly", width=16, values=[self.ALL])
        self.combo.pack(side="left", padx=(6, 10))
        self.combo.bind("<<ComboboxSelected>>", lambda e: self.refresh())
        ttk.Button(bar, text="刷新", command=self.refresh).pack(side="left")
        self.info = ttk.Label(bar, text="", foreground=GRAY)
        self.info.pack(side="left", padx=12)
        ttk.Label(bar, text="点图片打开大图，右键在文件夹里显示", foreground=GRAY).pack(side="right")

        body = ttk.Frame(self)
        body.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(body, highlightthickness=0, bg=PAGE_BG, yscrollincrement=int(40 * s))
        vsb = ttk.Scrollbar(body, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.inner = tk.Frame(self.canvas, bg=PAGE_BG)
        self.win_id = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", self._on_resize)
        # 鼠标停在缩略图上也要能滚：统一接住滚轮，看鼠标是不是在这一页里
        self.canvas.bind_all("<MouseWheel>", self._wheel, add="+")
        self.cache = {}
        self.cards = []
        self.cols = 0
        self.sig = None
        self.empty = None

    def _wheel(self, e):
        try:
            under = self.winfo_containing(e.x_root, e.y_root)
        except Exception:
            return
        if under is None or not str(under).startswith(str(self.canvas)):
            return
        if self.inner.winfo_height() > self.canvas.winfo_height():
            self.canvas.yview_scroll(int(-e.delta / 120), "units")

    def files(self):
        out = []
        if not os.path.isdir(SHOTS_DIR):
            return out
        for friend in os.listdir(SHOTS_DIR):
            d = os.path.join(SHOTS_DIR, friend)
            if not os.path.isdir(d):
                continue
            for name in os.listdir(d):
                if name.lower().endswith(".png"):
                    p = os.path.join(d, name)
                    try:
                        mt = os.path.getmtime(p)
                    except OSError:
                        continue
                    out.append((mt, friend, name, p))
        out.sort(reverse=True)
        return out

    def refresh(self):
        all_files = self.files()
        friends = sorted({f for _, f, _, _ in all_files})
        self.combo["values"] = [self.ALL] + friends
        sel = self.filter.get()
        if sel != self.ALL and sel not in friends:
            sel = self.ALL
            self.filter.set(sel)
        files = [x for x in all_files if sel == self.ALL or x[1] == sel]
        shown = files[:self.MAX_SHOW]
        if not files:
            self.info.config(text="")
        elif len(files) > len(shown):
            self.info.config(text=f"共 {len(files)} 张，这里显示最新的 {len(shown)} 张")
        else:
            self.info.config(text=f"共 {len(files)} 张")
        sig = [(p, mt) for mt, _, _, p in shown]
        if sig == self.sig:
            return
        self.sig = sig
        for c in self.cards:
            c.destroy()
        if self.empty is not None:
            self.empty.destroy()
            self.empty = None
        self.cards = [self._card(*x) for x in shown]
        if not shown:
            self.empty = tk.Label(self.inner, bg=PAGE_BG, fg=GRAY, font=FONT, justify="left",
                                  text="还没有截图。\n名单里的好友发新动态、或者动态下面有新评论时，截图会出现在这里。")
            self.empty.grid(row=0, column=0, padx=20, pady=20, sticky="w")
        self._layout(force=True)
        self.canvas.yview_moveto(0)

    def _thumb(self, path, mt):
        c = self.cache.get(path)
        if c and c[0] == mt:
            return c[1]
        try:
            with Image.open(path) as im0:
                im = im0.convert("RGB")
            scale = min(1.0, self.tw / im.width)
            im = im.resize((max(1, int(im.width * scale)), max(1, int(im.height * scale))),
                           Image.Resampling.LANCZOS)
            if im.height > self.th:
                im = im.crop((0, 0, im.width, self.th))
        except Exception:
            im = Image.new("RGB", (self.tw, 60), (235, 235, 235))
        ph = ImageTk.PhotoImage(im)
        self.cache[path] = (mt, ph)
        return ph

    def _card(self, mt, friend, name, path):
        f = tk.Frame(self.inner, bg="white", highlightbackground="#d0d7de", highlightthickness=1, cursor="hand2")
        img = self._thumb(path, mt)
        pic = tk.Label(f, image=img, bg="white", cursor="hand2")
        pic.image = img
        pic.pack(padx=8, pady=(8, 4))
        kind = "评论更新" if "评论更新" in name else "新动态"
        title = tk.Label(f, text=f"{friend} · {kind}", font=FONT_B, bg="white", anchor="w", cursor="hand2",
                         fg=ORANGE if kind == "评论更新" else GREEN)
        title.pack(fill="x", padx=10)
        sub = tk.Label(f, text=fmt_dt(datetime.datetime.fromtimestamp(mt)), font=FONT_SMALL, fg=GRAY,
                       bg="white", anchor="w", cursor="hand2")
        sub.pack(fill="x", padx=10, pady=(0, 8))
        for wdg in (f, pic, title, sub):
            wdg.bind("<Button-1>", lambda e, p=path: open_path(p))
            wdg.bind("<Button-3>", lambda e, p=path: show_in_folder(p))
        return f

    def _on_resize(self, e):
        self.canvas.itemconfigure(self.win_id, width=e.width)
        self._layout()

    def _layout(self, force=False):
        width = max(1, self.canvas.winfo_width())
        cols = max(1, width // (self.tw + 36))
        if cols == self.cols and not force:
            return
        old = self.cols
        self.cols = cols
        for i in range(max(old, cols) + 1):
            self.inner.grid_columnconfigure(i, weight=0, uniform="")
        for i in range(cols):
            self.inner.grid_columnconfigure(i, weight=1, uniform="c")
        for i, c in enumerate(self.cards):
            c.grid(row=i // cols, column=i % cols, padx=8, pady=8, sticky="n")
        if self.empty is not None:  # 空的时候提示文字横跨所有列，不然会被挤成一小段
            self.empty.grid(row=0, column=0, columnspan=cols, padx=20, pady=20, sticky="w")


# ---------------- 「运行日志」页 ----------------
class LogView(ttk.Frame):
    MAX_LINES = 3000

    def __init__(self, master, app):
        super().__init__(master)
        bar = ttk.Frame(self, padding=(12, 10, 12, 6))
        bar.pack(fill="x")
        ttk.Label(bar, text="红色是报错，绿色是截到了新动态 / 新评论", foreground=GRAY).pack(side="left")
        ttk.Button(bar, text="打开日志文件", command=lambda: open_path(LOG_FILE)).pack(side="right")
        body = ttk.Frame(self)
        body.pack(fill="both", expand=True)
        self.text = tk.Text(body, wrap="word", font=FONT_SMALL, state="disabled", relief="flat",
                            padx=10, pady=6, bg="white", spacing1=2)
        vsb = ttk.Scrollbar(body, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        self.text.tag_configure("ts", foreground="#8c959f")
        self.text.tag_configure("err", foreground=RED)
        self.text.tag_configure("new", foreground=GREEN, font=("Microsoft YaHei UI", 9, "bold"))

    def append(self, items):
        if not items:
            return
        at_bottom = self.text.yview()[1] > 0.999
        self.text.config(state="normal")
        for line, kind in items:
            m = LINE_RE.match(line)
            if m:
                self.text.insert("end", f"{m.group(1)[5:]}  ", "ts")
                self.text.insert("end", m.group(2) + "\n", kind or ())
            else:
                self.text.insert("end", line + "\n", kind or ())
        n = int(self.text.index("end-1c").split(".")[0])
        if n > self.MAX_LINES:
            self.text.delete("1.0", f"{n - self.MAX_LINES + 500}.0")
        self.text.config(state="disabled")
        if at_bottom:
            self.text.see("end")


# ---------------- 「设置」页 ----------------
class Settings(ttk.Frame):
    def __init__(self, master, app):
        super().__init__(master, padding=16)
        self.app = app
        wrap = int(640 * app.scale)

        lf = ttk.LabelFrame(self, text="要监控的好友", padding=12)
        lf.pack(fill="x")
        ttk.Label(lf, text="写朋友圈里显示的名字；给好友设了备注的，写备注名。改动从下一轮检查开始生效。",
                  foreground=GRAY, wraplength=wrap).pack(anchor="w")
        row = ttk.Frame(lf)
        row.pack(fill="x", pady=(8, 0))
        self.lb = tk.Listbox(row, height=5, activestyle="none", font=FONT, relief="solid", borderwidth=1,
                             highlightthickness=0, exportselection=False)
        self.lb.pack(side="left", fill="both", expand=True)
        side = ttk.Frame(row)
        side.pack(side="left", fill="y", padx=(8, 0))
        ttk.Button(side, text="删除选中", command=self.remove).pack(fill="x")
        add = ttk.Frame(lf)
        add.pack(fill="x", pady=(8, 0))
        self.entry = ttk.Entry(add, font=FONT)
        self.entry.pack(side="left", fill="x", expand=True)
        self.entry.bind("<Return>", lambda e: self.add())
        ttk.Button(add, text="添加好友", command=self.add).pack(side="left", padx=(8, 0))

        lf2 = ttk.LabelFrame(self, text="检查频率", padding=12)
        lf2.pack(fill="x", pady=(12, 0))
        row2 = ttk.Frame(lf2)
        row2.pack(anchor="w")
        ttk.Label(row2, text="每隔").pack(side="left")
        self.iv = tk.StringVar(value=str(app.interval()))
        sp = ttk.Spinbox(row2, from_=1, to=60, width=4, textvariable=self.iv, command=self.save_interval,
                         font=FONT)
        sp.pack(side="left", padx=6)
        sp.bind("<FocusOut>", lambda e: self.save_interval())
        sp.bind("<Return>", lambda e: self.save_interval())
        ttk.Label(row2, text="分钟检查一次（全屏时降低识别负载）").pack(side="left")

        lf3 = ttk.LabelFrame(self, text="窗口", padding=12)
        lf3.pack(fill="x", pady=(12, 0))
        self.tray_var = tk.BooleanVar(value=bool(app.cfg["tray_on_close"]))
        self.auto_var = tk.BooleanVar(value=bool(app.cfg["auto_start"]))
        ttk.Checkbutton(lf3, text="关掉窗口时缩到右下角托盘，在后台继续监控（不勾的话关窗口就退出）",
                        variable=self.tray_var, command=self.save_flags).pack(anchor="w")
        ttk.Checkbutton(lf3, text="打开程序时自动开始监控", variable=self.auto_var,
                        command=self.save_flags).pack(anchor="w", pady=(6, 0))

        bottom = ttk.Frame(self)
        bottom.pack(fill="x", pady=(16, 0))
        ttk.Label(bottom, text=f"截图、记录、日志和设置都保存在：{APP_DIR}", foreground=GRAY,
                  wraplength=wrap).pack(side="left")
        ttk.Button(bottom, text="打开这个文件夹", command=lambda: open_path(APP_DIR)).pack(side="right")
        self.refresh_list()

    def refresh_list(self):
        self.lb.delete(0, "end")
        friends = self.app.cfg["friends"]
        if friends is None:
            self.lb.insert("end", "（正在加载…）")
            return
        for f in friends:
            self.lb.insert("end", f)

    def add(self):
        if self.app.cfg["friends"] is None:
            return
        name = self.entry.get().strip()
        if not name:
            return
        if not self.app.core or not self.app.core.valid_friend(name):
            messagebox.showinfo(APP_TITLE, "请使用可作为 Windows 文件夹名的好友备注。")
            return
        friends = list(self.app.cfg["friends"])
        if name in friends:
            messagebox.showinfo(APP_TITLE, f"「{name}」已经在名单里了")
            return
        friends.append(name)
        self.app.set_friends(friends)
        self.entry.delete(0, "end")
        self.refresh_list()

    def remove(self):
        if self.app.cfg["friends"] is None:
            return
        sel = self.lb.curselection()
        if not sel:
            messagebox.showinfo(APP_TITLE, "先在名单里点一下要删除的好友")
            return
        name = self.lb.get(sel[0])
        if not messagebox.askyesno(APP_TITLE, f"不再监控「{name}」？\n\n以前截的图不会删除。"):
            return
        self.app.set_friends([f for f in self.app.cfg["friends"] if f != name])
        self.refresh_list()

    def save_interval(self):
        try:
            v = max(1, min(60, int(float(self.iv.get()))))
        except ValueError:
            v = self.app.interval()
        self.iv.set(str(v))
        if v != self.app.cfg.get("interval_min"):
            self.app.cfg["interval_min"] = v
            save_config(self.app.cfg)

    def save_flags(self):
        self.app.cfg["tray_on_close"] = bool(self.tray_var.get())
        self.app.cfg["auto_start"] = bool(self.auto_var.get())
        save_config(self.app.cfg)


# ---------------- 主窗口 ----------------
class App:
    def __init__(self, selftest_dir=None):
        self.selftest_dir = selftest_dir
        self.cfg = load_config()
        self.q = queue.Queue()
        self.core = None
        self.core_error = False
        self.monitor = Monitor(self)
        self.log_writer = LogWriter(LOG_FILE)
        self.tail = LogTail(LOG_FILE)
        self.last_round = None   # (时间, 文字, 是否出问题)
        self.last_scan = None    # (时间, 步数)
        self.err_seen = {}
        self.last_err_pop = 0.0
        self.other_running = False
        self._mutex_checked = 0.0
        self._quitting = False
        self.tray = None

        root = self.root = tk.Tk()
        root.title(APP_TITLE)
        if ICON_PATH:
            try:
                root.iconbitmap(default=ICON_PATH)
            except Exception:
                pass
        self.scale = root.winfo_fpixels("1i") / 96.0
        s = self.scale
        if selftest_dir:
            # 自检：几乎全透明（屏幕外的窗口不会完整重画，截不全），不打扰正在用电脑的人
            root.geometry(f"{int(1000 * s)}x{int(700 * s)}+40+40")
            root.attributes("-alpha", 0.01)
        else:
            root.geometry(f"{int(1000 * s)}x{int(700 * s)}")
        root.minsize(int(640 * s), int(460 * s))
        root.option_add("*Font", FONT)
        style = ttk.Style()
        style.configure(".", font=FONT)
        style.configure("TNotebook.Tab", padding=(16, 6))
        style.configure("TLabelframe.Label", font=FONT_B)
        root.report_callback_exception = self._tk_error

        # 顶部：状态 + 按钮
        head = ttk.Frame(root, padding=(16, 12, 16, 8))
        head.pack(fill="x")
        left = ttk.Frame(head)
        left.pack(side="left", fill="x", expand=True)
        line1 = ttk.Frame(left)
        line1.pack(anchor="w")
        self.dot = tk.Label(line1, text="●", font=("Microsoft YaHei UI", 14), fg=GRAY)
        self.dot.pack(side="left")
        self.status = ttk.Label(line1, text="正在加载…", font=FONT_BIG)
        self.status.pack(side="left", padx=(6, 0))
        self.sub = ttk.Label(left, text="", foreground=GRAY, wraplength=int(600 * s))
        self.sub.pack(anchor="w", pady=(2, 0))
        self.last = ttk.Label(left, text="", wraplength=int(600 * s))
        self.last.pack(anchor="w", pady=(2, 0))
        btns = ttk.Frame(head)
        btns.pack(side="right", anchor="n")
        self.btn_toggle = ttk.Button(btns, text="开始监控", width=10, command=self.toggle)
        self.btn_toggle.pack(side="left")
        self.btn_now = ttk.Button(btns, text="立即检查", width=10, command=self.check_now)
        self.btn_now.pack(side="left", padx=(8, 0))
        ttk.Button(btns, text="打开截图文件夹", command=self.open_shots).pack(side="left", padx=(8, 0))

        self.nb = ttk.Notebook(root)
        self.nb.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        self.gallery = Gallery(self.nb, self)
        self.logview = LogView(self.nb, self)
        self.settings = Settings(self.nb, self)
        self.nb.add(self.gallery, text="新截图")
        self.nb.add(self.logview, text="运行日志")
        self.nb.add(self.settings, text="设置")

        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.gallery.refresh()
        # 先把已有日志显示出来（只显示，不弹提醒）
        old = self.tail.read_new()
        self.logview.append([(ln, self._handle_line(ln, initial=True)) for ln in old[-500:]])
        self.logview.text.see("end")
        if not selftest_dir:
            self.tray = Tray(lambda ev: self.q.put(("tray", ev)))
        threading.Thread(target=self._load_core, daemon=True).start()
        root.after(250, self._poll)
        root.after(300, self._tick)

    # ---- 核心程序在后台加载（文字识别模型要几秒），窗口先出来 ----
    def _load_core(self):
        try:
            import wechat_moments_watcher as core
            self.q.put(("core", core))
        except Exception:
            self.q.put(("core_err", traceback.format_exc()))

    def _on_core(self, core):
        self.core = core
        core.log = self._log  # 核心程序的日志改由窗口版写（同一个 watcher.log）
        if not isinstance(self.cfg.get("friends"), list) or not all(core.valid_friend(n) for n in self.cfg["friends"]):
            self.cfg["friends"] = list(core.FRIENDS)
            save_config(self.cfg)
        core.FRIENDS[:] = self.cfg["friends"]
        self.settings.refresh_list()
        self.settings.iv.set(str(self.interval()))
        if self.selftest_dir:
            self.root.after(500, self._selftest)
            return
        if not core.FRIENDS:
            self.nb.select(self.settings)
        elif self.cfg["auto_start"]:
            self.start_monitor(auto=True)

    def interval(self):
        v = self.cfg.get("interval_min")
        if isinstance(v, (int, float)) and v >= 1:
            return int(v)
        return int(getattr(self.core, "INTERVAL_MIN", 1)) if self.core else 1

    def set_friends(self, friends):
        self.cfg["friends"] = friends
        save_config(self.cfg)
        if self.core:
            self.core.FRIENDS[:] = friends
            self._log(f"好友名单改成：{', '.join(friends) or '（空）'}（下一轮开始生效）")

    # ---- 日志（监控线程里调用） ----
    def _log(self, msg):
        mon = self.monitor
        if mon.stopping:
            if msg.startswith("你正在使用微信，本轮中止"):
                msg = "按了「停止监控」，这一轮中途结束（微信窗口已放回原处）"
            core = self.core
            if core is not None and core._guard_hwnd:
                core._user_active = True
        self.log_writer.write(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}")

    def _tk_error(self, exc, val, tb):
        detail = "".join(traceback.format_exception(exc, val, tb)).strip().replace("\n", " | ")
        self._log(f"窗口程序出错：{detail}")

    # ---- 按钮 ----
    def start_monitor(self, auto=False):
        if not self.core:
            return
        if not self.core.FRIENDS:
            if not auto:
                messagebox.showinfo(APP_TITLE, "好友名单是空的，先在「设置」里添加要监控的好友。")
                self.nb.select(self.settings)
            return
        r = self.monitor.start()
        if r == "busy":
            self.other_running = True
            if not auto:
                messagebox.showinfo(APP_TITLE, "命令行版的朋友圈监控（「启动朋友圈监控.bat」打开的那个黑色窗口）"
                                               "正在运行。\n\n同一时间只能运行一份。先把那个窗口关掉，再点「开始监控」。")

    def toggle(self):
        if self.monitor.running:
            self.monitor.stop()
        else:
            self.start_monitor()

    def check_now(self):
        self.monitor.check_now()

    def open_shots(self):
        os.makedirs(SHOTS_DIR, exist_ok=True)
        open_path(SHOTS_DIR)

    # ---- 窗口 / 托盘 ----
    def show_window(self, tab=None):
        self.root.deiconify()
        if self.root.state() == "iconic":
            self.root.state("normal")
        if tab is not None:
            self.nb.select(tab)
        self.root.lift()
        try:
            win32gui.SetForegroundWindow(int(self.root.wm_frame(), 16))
        except Exception:
            pass

    def on_close(self):
        if self.cfg["tray_on_close"] and self.tray and self.tray.ok:
            self.root.withdraw()
            if not self.cfg.get("tray_tip_shown"):
                self.tray.notify("朋友圈监控还在后台运行", "点右下角托盘里的图标可以重新打开窗口；右键图标可以退出。")
                self.cfg["tray_tip_shown"] = True
                save_config(self.cfg)
        else:
            self.quit_app()

    def quit_app(self):
        if self._quitting:
            return
        self._quitting = True
        if self.monitor.running:
            self.monitor.stop()
            t0 = time.time()

            def wait():
                if self.monitor.running and time.time() - t0 < 180:
                    self.root.after(300, wait)
                else:
                    self._final_quit()
            wait()
        else:
            self._final_quit()

    def _final_quit(self):
        if self.tray:
            self.tray.close()
        self.root.destroy()

    # ---- 定时：处理消息、读新日志 ----
    def _poll(self):
        try:
            while True:
                kind, val = self.q.get_nowait()
                if kind == "core":
                    self._on_core(val)
                elif kind == "core_err":
                    self.core_error = True
                    self.logview.append([(f"核心程序加载失败：{val}", "err")])
                elif kind == "tray":
                    if val == "show":
                        self.show_window()
                    elif val == "balloon":
                        self.show_window(self.gallery if self._last_pop_new else self.logview)
                    elif val == "check":
                        self.check_now()
                    elif val == "quit":
                        self.quit_app()
        except queue.Empty:
            pass
        lines = self.tail.read_new()
        if lines:
            self.logview.append([(ln, self._handle_line(ln)) for ln in lines])
        self.root.after(500, self._poll)

    _last_pop_new = True

    def _handle_line(self, line, initial=False):
        m = LINE_RE.match(line)
        ts, msg = (m.group(1), m.group(2)) if m else ("", line)
        kind = None
        if msg.startswith("新动态：") or msg.startswith("评论更新："):
            kind = "new"
        elif is_error(msg):
            kind = "err"
        ms = re.search(r"扫描了 (\d+) 步", msg)
        if ms:
            self.last_scan = (ts, int(ms.group(1)))
        mr = re.search(r"本轮完成，新截图 (\d+) 张", msg)
        if mr:
            steps = ""
            if self.last_scan and self.last_scan[0][:13] == ts[:13]:
                steps = f"扫描 {self.last_scan[1]} 步，"
            self.last_round = (ts, f"{steps}新截图 {mr.group(1)} 张", False)
        elif ("本轮跳过" in msg or "本轮中止" in msg or "这一轮中途结束" in msg) and "你正在使用微信" not in msg:
            self.last_round = (ts, msg, kind == "err")
        if initial:
            return kind
        if kind == "new":
            mn = re.match(r"新动态：(.+?) → ", msg)
            mc = re.match(r"评论更新：(.+?)（评论 (\d+) → (\d+) 条）", msg)
            if self.tray:
                self._last_pop_new = True
                if mn:
                    self.tray.notify(f"{mn.group(1)} 发了新动态", "已经截图保存，点这里查看")
                elif mc:
                    self.tray.notify(f"{mc.group(1)} 的动态有新评论",
                                     f"评论 {mc.group(2)} → {mc.group(3)} 条，已经截图保存，点这里查看")
            self.root.after(300, self.gallery.refresh)
        elif kind == "err":
            key = re.sub(r"\d+", "#", msg)[:60]
            now = time.time()
            # 同一种报错一小时内只提醒一次；两次提醒至少隔 3 分钟
            if now - self.err_seen.get(key, 0) > 3600 and now - self.last_err_pop > 180:
                self.err_seen[key] = now
                self.last_err_pop = now
                if self.tray:
                    self._last_pop_new = False
                    self.tray.notify("朋友圈监控报错", msg, warn=True)
        return kind

    def _tick(self):
        now = time.time()
        m = self.monitor
        if not m.running and now - self._mutex_checked > 3:
            self.other_running = mutex_exists(WATCH_MUTEX)
            self._mutex_checked = now
        if self.core_error:
            st, color, sub = "加载失败", RED, "核心程序加载出错，详情见「运行日志」"
        elif self.core is None:
            st, color, sub = "正在加载…", GRAY, "第一次打开要加载文字识别模型，稍等几秒"
        elif m.running:
            if m.stopping:
                st, color, sub = "正在停止…", ORANGE, "等这一轮收尾，微信窗口会放回原处"
            elif m.busy:
                st, color = "正在检查朋友圈…", BLUE
                sub = f"这一轮 {datetime.datetime.fromtimestamp(m.round_started):%H:%M} 开始，一般一分钟左右做完"
            else:
                st, color = "正在监控", GREEN
                if m.next_at:
                    left = max(0, int(m.next_at - now))
                    sub = (f"下一轮 {datetime.datetime.fromtimestamp(m.next_at):%H:%M} 开始"
                           f"（还有 {left // 60} 分 {left % 60:02d} 秒）")
                    if m.gaming_wait:
                        sub += "；正在打游戏，检查放慢"
                else:
                    sub = ""
        elif self.other_running:
            st, color = "命令行版正在监控", GREEN
            sub = ("「启动朋友圈监控.bat」打开的那个窗口正在监控，这里同步显示它的日志和截图。"
                   "想改用窗口版：先关掉那个窗口，再点「开始监控」。")
        else:
            st, color, sub = "已停止", GRAY, "点右边的「开始监控」开始"
        if self.last_round:
            ts, text, bad = self.last_round
            last = f"上一轮（{fmt_ts(ts)}）：{text}"
        else:
            last, bad = "", False
        self.dot.config(fg=color)
        self.status.config(text=st)
        self.sub.config(text=sub)
        self.last.config(text=last, foreground=RED if bad else "")
        self.btn_toggle.config(text="停止监控" if m.running else "开始监控",
                               state="disabled" if (self.core is None or m.stopping or self._quitting) else "normal")
        self.btn_now.config(state="normal" if (m.running and not m.busy and not m.stopping) else "disabled")
        if self.tray:
            self.tray.set_tip(f"朋友圈监控：{st}")
        if not self._quitting:
            self.root.after(1000, self._tick)

    # ---- 自检（打包后验证用）：截三个页面、试一次文字识别、列出加载的库，然后退出 ----
    def _selftest(self):
        out = self.selftest_dir
        os.makedirs(out, exist_ok=True)
        res = {"frozen": FROZEN, "python": sys.version, "res_dir": RES_DIR, "app_dir": APP_DIR,
               "friends": list(self.core.FRIENDS), "other_running": mutex_exists(WATCH_MUTEX),
               "icon": ICON_PATH}
        files = self.gallery.files()
        try:
            t0 = time.time()
            img = Image.new("RGB", (400, 100), "white")
            lines = self.core.ocr_lines(img)
            res["ocr_file"] = None
            res["ocr_lines"] = len(lines)
            res["ocr_sample"] = [ln["text"] for ln in lines[:4]]
            res["ocr_sec"] = round(time.time() - t0, 1)
        except Exception:
            res["ocr_error"] = traceback.format_exc()
        res["modules"] = loaded_modules()
        hwnd = int(self.root.wm_frame(), 16)
        tabs = [("gallery", self.gallery), ("log", self.logview), ("settings", self.settings)]

        def shot(i):
            if i > 0:
                try:
                    self.root.update()
                    print_window(hwnd).save(os.path.join(out, f"tab_{tabs[i - 1][0]}.png"))
                except Exception:
                    res.setdefault("shot_errors", []).append(traceback.format_exc())
            if i < len(tabs):
                self.nb.select(tabs[i][1])
                self.root.after(1200, lambda: shot(i + 1))
            else:
                with open(os.path.join(out, "selftest.json"), "w", encoding="utf-8") as f:
                    json.dump(res, f, ensure_ascii=False, indent=2)
                self.root.destroy()
        shot(0)


def main():
    selftest = None
    if "--selftest" in sys.argv:
        i = sys.argv.index("--selftest")
        selftest = sys.argv[i + 1] if i + 1 < len(sys.argv) else os.path.join(APP_DIR, "调试文件", "selftest")
    # 截图和坐标都用物理像素（必须在创建窗口之前设置）
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("MomentsWatcher.App")
    except Exception:
        pass
    if not selftest:
        if not create_mutex(APP_MUTEX):
            # 已经开着一个：把它的窗口叫出来
            h = win32gui.FindWindow(TRAY_CLASS, None)
            if h:
                win32gui.PostMessage(h, Tray.WM_TRAY, 0, win32con.WM_LBUTTONUP)
            return
    App(selftest).root.mainloop()


if __name__ == "__main__":
    main()
