# -*- coding: utf-8 -*-
"""
微信朋友圈 · 指定好友新动态自动截图（Windows 电脑版微信 · 纯后台版）

原理：
  PrintWindow 后台截取「朋友圈」窗口 → 向窗口投递滚轮/点击消息完成刷新和翻页
  → 本地 OCR 识别每条动态的发布人 → 名单内且未见过的动态单独裁剪保存成 PNG。
  不模拟系统鼠标或按键。微信偶尔会自行激活，检测到用户切换时停止本轮操作。
  微信可以被其他窗口挡住，也可以最小化
  （最小化时每轮会在屏幕外临时还原，截完再最小化回去）。
  只截屏和发送窗口消息，不读取/修改微信内存或网络协议。

安装依赖（只需一次）：
  pip install pywin32 pillow numpy rapidocr_onnxruntime

用法：
  1. 先在 moments_app.py 的设置里添加好友，再登录电脑版微信，打开「朋友圈」窗口，放到其他窗口后面即可（别最小化）。
  2. 先自检，确认后台截图和后台滚动在你的微信版本上有效：
         python wechat_moments_watcher.py --test
     会生成 调试文件/debug_before.png / 调试文件/debug_after.png，两张应分别是滚动前后的画面。
     如果滚动没生效，把配置里的 SCROLL_METHOD 改成 "key" 再试。
  3. 校准刷新按钮位置：
         python wechat_moments_watcher.py --calibrate
  4. 正式运行：
         python wechat_moments_watcher.py
     只跑一轮：  python wechat_moments_watcher.py --once
     首次运行默认只"记住"已有动态不截图；想把已有的也截下来加 --save-existing
"""

import argparse
import ctypes
import datetime
import difflib
import hashlib
import json
import os
import re
import sys
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager

# 在载入 NumPy / OpenCV 前限制它们各自的线程池，避免和 OCR 同时占满 CPU。
if __name__ == "__main__":
    for _pool in ("OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_NUM_THREADS"):
        os.environ.setdefault(_pool, "1")

import cv2
import numpy as np
import win32api
import win32con
import win32gui
import win32process
import win32ui
from PIL import Image, ImageChops, ImageStat
from rapidocr_onnxruntime import RapidOCR

# ====================== 配置区：按需修改 ======================
# 要监控的好友（写朋友圈里显示的名字；设了备注的写备注名）
FRIENDS = []  # 名单只从本地设置加载

WINDOW_TITLE = "朋友圈"     # 旧版微信的独立朋友圈窗口标题
MAIN_WINDOW_TITLES = ("WeChat", "微信", "Weixin")
STANDALONE_REFRESH_POS = (125, 30)  # 朋友圈独立窗口左上角刷新按钮（窗口内坐标，靠左对齐）  # 微信 4.x 主窗口标题（朋友圈在主窗口里）
INTERVAL_MIN = 1           # 每隔多少分钟检查一次；0 = 一轮查完歇 REST_SEC 秒就接着查

REST_SEC = 5.0             # 两轮之间至少歇这么多秒
GAME_INTERVAL_MIN = 0
SCROLL_PAGES = 1
FOLLOW_MAX_STEPS = 10       # 名单好友的动态/评论没显示完整时，最多再往下追几步
WATCH_HOURS = 1             # 一直往下看，直到看到这么多小时以前的动态（这段时间内的动态都检查评论）

MAX_SCAN_STEPS = 30         # 每轮最多往下滚几步（防止朋友圈太长时一轮耗时过久）
SCROLL_METHOD = "wheel"     # "wheel" = 后台滚轮消息；"key" = 后台 PageDown 按键消息
WHEEL_NOTCHES = 5           # wheel 模式下每步滚几格（每步保留足够重叠用于拼接长图）


WAIT_AFTER_REFRESH = 4      # 点刷新后等待加载的秒数（不会短于 SELF_ACTIVATE_WINDOW：那几秒要用来判断微信有没有抢焦点）


REFRESH_QUIET = (8.8, 11.5)  # 点刷新后的这段时间（秒）里不往下滚：微信那一下万一把画面拽回顶部，也不会打断正在滚的一步
FULL_SCAN_EVERY_MIN = 10    # 每隔这么多分钟完整看一遍（看满 WATCH_HOURS 小时）；其余轮次是「快查」，
                            # 只看到"还在跟踪的名单好友动态里最早那条"那么早（见 scan_target）
QUICK_MIN_STEPS = 2         # 快查至少往下滚几步
GONE_RECHECK_MIN = 10       # 刚记了"不见了"的动态，这么多分钟内快查时还照样看到它那么早（万一只是那一轮没认出来）
WAIT_AFTER_SCROLL = 1.2     # 每次滚动后等待渲染的秒数
LOCK_SCREEN_PROCESSES = ["lockapp.exe", "logonui.exe"]  # 锁屏/登录界面：不算游戏
NOT_GAME_PROCESSES = ["screenclippinghost.exe", "snippingtool.exe"]  # 系统截图工具（全屏覆盖层），不算游戏
GAME_PROCESSES = []  # 可选的全屏模式进程名
DETECT_FULLSCREEN = True        # 前台是铺满屏幕的程序（全屏游戏/全屏视频）时也进入游戏静默模式
GAME_MODE = True                # True = 游戏时静默检查；False = 游戏时整轮跳过
KEEP_AWAKE = True               # 脚本运行期间阻止电脑自动睡眠（屏幕仍可照常熄灭）；脚本停止后自动解除
OCR_THREADS = 1                 # 游戏 / 全屏时单线程识别
OCR_THREADS_FAST = 2            # 平时限制并行度，给前台应用留出 CPU
OCR_CACHE_SIZE = 12             # 只缓存完全相同画面的识别结果，不保留原图
DEBUG_SCREENSHOTS = False  # 调试画面可能包含其他人的动态，仅在排查问题时开启
DEBUG_CANVAS_INTERVAL = 300     # 普通调试长图最多每 5 分钟写一次，动态截图不受影响
AUTO_SWITCH = True          # 不在朋友圈页面时自动切过去
SWITCH_ONLY_WHEN_IDLE = True  # 只在微信最小化/不是当前活动窗口时才切换，避免打断你聊天
DISCOVER_ICON_POS = (38, 320)  # 微信 4.x 左侧竖栏「发现」(指南针) 图标的窗口内坐标
OCR_MIN_SCORE = 0.6         # OCR 置信度下限
OUT_DIR = "moments_shots"   # 截图保存目录（每个好友一个子目录）
STATE_FILE = "moments_state.json"
# ============================================================

def valid_friend(name):
    """名单用于创建子目录，禁止路径分隔符、设备名和相对路径。"""
    return (isinstance(name, str) and bool(name.strip()) and name == name.strip()
            and not any(ch in name for ch in "/\\:") and not name.endswith(".")
            and not os.path.isreserved(name))


def now_minutes():
    return int(time.time() // 60)


def parse_age(text):
    """把「5分钟前」「2小时前」「昨天」「1月1日」解析成 (至少多少分钟前, 精度分钟数)；读不出返回 None"""
    t = re.sub(r"\s+", "", text)
    if "刚刚" in t:
        return 0, 1
    m = re.search(r"(\d+)分钟前", t)
    if m:
        return int(m.group(1)), 1
    m = re.search(r"(\d+)小时前", t)
    if m:
        return int(m.group(1)) * 60, 60
    if "昨天" in t:
        return 1440, 1440
    if "前天" in t:
        return 2880, 1440
    m = re.search(r"(\d+)天前", t)
    if m:
        return int(m.group(1)) * 1440, 1440
    m = re.search(r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日", t)
    if m:
        today = datetime.date.today()
        try:
            d = datetime.date(int(m.group(1) or today.year), int(m.group(2)), int(m.group(3)))
            if d > today:
                d = d.replace(year=d.year - 1)
            return (today - d).days * 1440, 1440
        except ValueError:
            return None
    return None


TIME_RE = re.compile(r"(刚刚|\d+\s*分钟前|\d+\s*小时前|昨天|前天|\d+\s*天前|\d{1,2}月\d{1,2}日|\d{4}年)")


def shot_path(folder, now_dt, suffix=""):
    """按时间命名截图，同一分钟内重名时添加序号。"""
    base = f"{now_dt:%Y-%m-%d %H}点{now_dt:%M}分{suffix}"
    path = os.path.join(folder, base + ".png")
    n = 2
    while os.path.exists(path):
        path = os.path.join(folder, f"{base} ({n}).png")
        n += 1
    return path


PW_CLIENTONLY = 0x1
PW_RENDERFULLCONTENT = 0x2   # Win8.1+，能截到 GPU/DirectComposition 渲染的内容
WHEEL_DELTA = 120
_ocr = None


FROZEN = getattr(sys, "frozen", False)  # 是否是打包后的 exe


def save_debug(img, filename, **kwargs):
    if DEBUG_SCREENSHOTS:
        os.makedirs("调试文件", exist_ok=True)
        img.save(filename, **kwargs)


def log(msg):
    line = f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    if FROZEN:  # exe 双击运行时没有 Tee-Object，自己把日志追加到 watcher.log
        try:
            with open("watcher.log", "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass


def set_dpi_aware():
    # 让截图和坐标都使用物理像素，避免高分屏缩放错位
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


# ---------------- 状态存取 ----------------
STATE_BACKUP = "moments_state.自动备份.json"  # 每次保存时，上一份完好的记录留在这里


def _read_state_file(path):
    """读一份记录文件：文件不存在返回 None；读不出来或内容不对就抛异常"""
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        s = json.load(f)
    if not isinstance(s, dict) or not isinstance(s.get("posts", {}), dict):
        raise ValueError("内容不是监控记录")
    return s


def load_state():
    s = None
    try:
        s = _read_state_file(STATE_FILE)
        missing = s is None
    except Exception as e:
        # 记录文件坏了（比如正写到一半时断电）：挪到一边留底，改用上一份自动备份，
        # 不然会把所有动态都当成没见过的、重新登记一遍
        missing = False
        bad = f"moments_state.损坏 {datetime.datetime.now():%Y-%m-%d %H点%M分%S秒}.json"
        try:
            os.replace(STATE_FILE, bad)
        except Exception:
            bad = None
        log(f"警告：记录文件 {STATE_FILE} 读不出来（{e!r}）" + (f"，已改名为 {bad} 留底" if bad else ""))
    if s is None:
        try:
            s = _read_state_file(STATE_BACKUP)
            if s is not None:
                log(f"警告：{'没找到记录文件' if missing else '记录文件坏了'}，改用自动备份 {STATE_BACKUP} "
                    "里的记录（最多比原来旧一轮；想从头开始就把这两个文件都删掉）")
        except Exception as e:
            log(f"警告：自动备份 {STATE_BACKUP} 也读不出来（{e!r}），按首次运行重新登记当前已有动态")
    s = s or {}
    s.pop("seen", None)       # 很早以前的记录方式，早就不用了
    s.pop("comments", None)
    s.setdefault("refresh_client_pos", None)
    s.setdefault("initialized", False)
    s.setdefault("refresh_stats", [0, 0])  # [点刷新的次数, 其中微信抢焦点的次数]
    # 指纹 → [{t: 估算发布时刻(分钟), g: 时间精度, c: 评论条数, f: 好友, k: 正文, ls: 最后一次看到(分钟)}]
    s.setdefault("posts", {})
    s.setdefault("last_round", None)
    if s.get("fp_version") != 4:
        # 记录格式升级：旧记录作废，下一轮重新登记当前已有动态（不截图），避免重复截图
        s["posts"], s["initialized"], s["fp_version"] = {}, False, 4
    return s


def save_state(s):
    s.pop("seen", None)
    s.pop("comments", None)
    # 只保留最近 60 天的动态记录
    cutoff = now_minutes() - 60 * 1440
    s["posts"] = {fp: [r for r in recs if r["t"] >= cutoff] for fp, recs in s.get("posts", {}).items()}
    s["posts"] = {fp: recs for fp, recs in s["posts"].items() if recs}
    data = json.dumps(s, ensure_ascii=False, indent=2)
    # 先完整写到临时文件，再一下子换上去：写到一半断电/被关掉，原来的记录也不会坏。
    # 换之前把原来那份留作自动备份
    tmp = STATE_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if os.path.exists(STATE_FILE):
            os.replace(STATE_FILE, STATE_BACKUP)
        os.replace(tmp, STATE_FILE)
    except OSError:
        # 换文件没成功（比如文件正被别的程序打开着）：退回老办法直接写
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            f.write(data)


# ---------------- 窗口 ----------------
def find_window():
    """优先找独立的「朋友圈」窗口（旧版微信）；
    找不到就用微信 4.x 主窗口（朋友圈显示在主窗口里）"""
    standalone, main = [], []

    def cb(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd):
            return
        title = win32gui.GetWindowText(hwnd).strip()
        cls = win32gui.GetClassName(hwnd)
        if title == WINDOW_TITLE:
            standalone.append(hwnd)
        elif title in MAIN_WINDOW_TITLES and cls.startswith("Qt") and cls.endswith("QWindowIcon"):
            main.append(hwnd)
    win32gui.EnumWindows(cb, None)

    def size_ok(h):
        # 排除同名的小窗口（比如鼠标悬停时弹出的「朋友圈」文字提示）；最小化的窗口按还原后的大小算
        try:
            if win32gui.IsIconic(h):
                _, _, _, _, rc = win32gui.GetWindowPlacement(h)
                w, ht = rc[2] - rc[0], rc[3] - rc[1]
            else:
                l, t, r, b = win32gui.GetWindowRect(h)
                w, ht = r - l, b - t
            return w * ht if w >= 300 and ht >= 300 else 0
        except Exception:
            return 0

    standalone = sorted((h for h in standalone if size_ok(h)), key=size_ok, reverse=True)
    main = sorted((h for h in main if size_ok(h)), key=size_ok, reverse=True)
    global _standalone
    _standalone = bool(standalone)
    if standalone:
        return standalone[0]
    return main[0] if main else None


_standalone = False  # 当前用的是朋友圈独立窗口（True）还是微信主窗口（False）


def feed_x0(width):
    """内容区左边界：主窗口要避开左侧导航栏；独立窗口整个都是朋友圈"""
    return 0 if _standalone else int(width * 0.35)


def rk(key):
    """独立窗口和主窗口的刷新按钮位置、统计分开保存"""
    return key + "_standalone" if _standalone else key


def find_moments_nav(lines, img_width):
    """在左侧「发现」面板里找「朋友圈」这一项，返回 OCR 行"""
    for l in lines:
        if l["text"] == "朋友圈" and l["x1"] < img_width * 0.4:
            return l
    return None


def nav_selected(img, nav):
    """「朋友圈」这一项是否处于绿色选中状态（取文字右侧的背景色判断）"""
    y = int((nav["y0"] + nav["y1"]) / 2)
    xs = [int(nav["x1"]) + d for d in (20, 40, 60)]
    greens = 0
    for x in xs:
        if x >= img.width:
            continue
        r, g, b = img.getpixel((x, y))[:3]
        if g > 120 and g > r + 50 and g > b + 20:
            greens += 1
    return greens >= 2


def hide_new_standalone():
    """微信 4.x 点「朋友圈」会弹出一个独立的朋友圈窗口，直接显示在屏幕上、还会反复跳到最前面。
    这是脚本自己打开的：立刻把它最小化（不激活），结束本轮；下一轮起用它在屏幕外后台检查"""
    found = []

    def cb(h, _):
        if win32gui.IsWindowVisible(h) and win32gui.GetWindowText(h).strip() == WINDOW_TITLE:
            l, t, r, b = win32gui.GetWindowRect(h)
            if r - l >= 300 and b - t >= 300:
                found.append(h)
    win32gui.EnumWindows(cb, None)
    for h in found:
        guard()
        if not win32gui.IsIconic(h):
            win32gui.ShowWindow(h, win32con.SW_SHOWMINNOACTIVE)
    if found:
        raise RoundAbort("朋友圈在新窗口里打开了，已把它最小化；下一轮起在屏幕外后台检查")


def switch_to_moments(hwnd):
    """后台点击「发现」→「朋友圈」，最多尝试 3 次。返回是否成功切到朋友圈页面"""
    if _standalone:
        return True  # 独立窗口不需要切换，绝不能乱点
    for attempt in range(3):
        img = capture(hwnd)
        nav = find_moments_nav(ocr_lines(img), img.width)
        if not nav:  # 还没在「发现」面板，先点指南针
            post_click(hwnd, *DISCOVER_ICON_POS)
            time.sleep(1.5)
            img = capture(hwnd)
            nav = find_moments_nav(ocr_lines(img), img.width)
            if not nav:
                continue
        if nav_selected(img, nav):
            log("已切换到朋友圈页面")
            return True
        y = int((nav["y0"] + nav["y1"]) / 2)
        # 轮流点：文字中心 → 文字左侧的图标 → 文字右侧空白处
        xs = [int((nav["x0"] + nav["x1"]) / 2), int(nav["x0"]) - 25, int(nav["x1"]) + 60]
        post_click(hwnd, xs[attempt], y)
        time.sleep(2.5)
        img = capture(hwnd)
        nav = find_moments_nav(ocr_lines(img), img.width)
        if nav and nav_selected(img, nav):
            log(f"已自动切换到朋友圈页面（第 {attempt + 1} 次尝试）")
            time.sleep(1.5)  # 等动态加载
            hide_new_standalone()
            return True
    log("自动切换失败：后台点击「朋友圈」没有生效")
    return False


def on_moments_page(lines, img_height, img=None):
    """确认微信当前显示的是朋友圈页面。
    微信 4.x 主窗口：左侧「朋友圈」一项须为绿色选中；旧版独立窗口：顶部有「朋友圈」字样即可"""
    if _standalone:
        return True  # 独立窗口永远是朋友圈，不需要判断，也不会去点"切换页面"
    if img is not None:
        nav = find_moments_nav(lines, img.width)
        if nav:
            return nav_selected(img, nav)
    return any("朋友圈" in l["text"] and l["y0"] < img_height * 0.2 for l in lines)


def set_window_animation(hwnd, enabled):
    """开关这个窗口的系统最小化/还原动画（DWMWA_TRANSITIONS_FORCEDISABLED）"""
    try:
        val = ctypes.c_int(0 if enabled else 1)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 3, ctypes.byref(val), ctypes.sizeof(val))
    except Exception:
        pass


_hidden = None  # (窗口, 原始位置信息)：本轮把最小化的窗口临时还原到了屏幕外
MOVE_OFFSCREEN = True  # 窗口没最小化、摆在屏幕上时，每轮检查期间也挪到屏幕外，查完放回原处


def restore_offscreen(hwnd, placement):
    """把最小化的窗口不闪烁地还原到屏幕外"""
    global _last_restore
    _last_restore = time.time()
    flags, _, ptmin, ptmax, rc = placement
    w, h = rc[2] - rc[0], rc[3] - rc[1]
    vx = win32api.GetSystemMetrics(76)   # SM_XVIRTUALSCREEN：所有显示器最左边
    vy = win32api.GetSystemMetrics(77)   # SM_YVIRTUALSCREEN
    x, y = vx - w - 200, vy              # 放到所有屏幕的左侧之外
    GWL_EXSTYLE, WS_EX_LAYERED, WS_EX_TRANSPARENT, LWA_ALPHA = -20, 0x80000, 0x20, 0x2
    ex = win32gui.GetWindowLong(hwnd, GWL_EXSTYLE)
    try:
        # ① 先让窗口几乎完全透明、鼠标可穿透：接下来还原的一瞬间屏幕上看不到它
        win32gui.SetWindowLong(hwnd, GWL_EXSTYLE, ex | WS_EX_LAYERED | WS_EX_TRANSPARENT)
        win32gui.SetLayeredWindowAttributes(hwnd, 0, 1, LWA_ALPHA)
        # ② 去掉"还原为最大化"，并把还原位置设在屏幕左边缘外（只留 1 像素在屏幕内，系统就不会把它拉回屏幕中间），
        #    保持最小化状态，再不激活地还原
        edge = (vx - w + 1, rc[1], vx + 1, rc[1] + h)
        win32gui.SetWindowPlacement(hwnd, (flags & ~0x2, win32con.SW_SHOWMINNOACTIVE, ptmin, ptmax, edge))
        win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
        # ③ 用 SetWindowPos 移到屏幕外（SetWindowPlacement 会把完全在屏幕外的位置强行拉回屏幕，所以不能用它）
        win32gui.SetWindowPos(hwnd, win32con.HWND_BOTTOM, x, y, w, h, win32con.SWP_NOACTIVATE)
        time.sleep(0.3)
    finally:
        # ④ 已经在屏幕外了，恢复不透明，保证截图正常
        win32gui.SetLayeredWindowAttributes(hwnd, 0, 255, LWA_ALPHA)
        win32gui.SetWindowLong(hwnd, GWL_EXSTYLE, ex)
    time.sleep(1.5)  # 等微信重新渲染
    _last_restore = time.time()  # 从还原完开始再算几秒：这段时间里窗口跳到前台是微信自己干的
    l, t, r, b = win32gui.GetWindowRect(hwnd)
    if r > vx + 5:
        log(f"警告：朋友圈窗口没能移到屏幕外（当前位置 {l},{t}），可能会在屏幕上闪现")


def ensure_restored(hwnd):
    """微信有时会自己把窗口缩回最小化（它内部还记着"窗口是最小化的"）：发现了就再在屏幕外还原一次。
    本轮开始时窗口没最小化、途中才被微信缩回去的情况也处理：记下位置，本轮结束时照样缩回最小化"""
    global _hidden
    if not win32gui.IsIconic(hwnd):
        return False
    if _hidden and _hidden[0] == hwnd:
        placement = _hidden[1]
    elif _guard_hwnd == hwnd:
        placement = win32gui.GetWindowPlacement(hwnd)
        set_window_animation(hwnd, False)
        _hidden = (hwnd, placement)
    else:
        return False
    log("朋友圈窗口被微信自己缩回了最小化，已再次在屏幕外还原")
    restore_offscreen(hwnd, placement)
    return True


def rerender(hwnd):
    """画面一直空白时：把屏幕外的朋友圈窗口最小化、再在屏幕外还原一次，让微信重新绘制。
    只在窗口是脚本自己放到屏幕外的情况下做（你自己摆在屏幕上的窗口不动它）；做不了返回 None"""
    if not (_hidden and _hidden[0] == hwnd):
        return None
    try:
        win32gui.ShowWindow(hwnd, win32con.SW_SHOWMINNOACTIVE)
        time.sleep(0.5)
        restore_offscreen(hwnd, _hidden[1])
        return capture_ready(hwnd, tries=3)
    except Exception:
        return None


BLANK_WAIT = 12  # 画面空白、重新还原也没用时，再多等这么多秒看微信会不会自己画出来


def wait_unblank(hwnd, seconds=BLANK_WAIT, every=2.0):
    """隔一会儿截一张，最多等 seconds 秒；画出来了返回那张图，一直空白返回 None"""
    t_end = time.time() + seconds
    while time.time() < t_end:
        time.sleep(every)
        guard()
        img = capture(hwnd)
        if not is_blank(img):
            return img
    return None


def recover_blank(hwnd, state, quiet, allow_refresh=True):
    """朋友圈画面一直是空白（实测只在电脑待机、屏幕关着时出现，微信那一下没把界面画出来）：
    ① 在屏幕外最小化再还原，逼它重画；② 再多等一会儿；③ 还不行就点刷新，让它重新加载。
    返回 ("ok", 图)：画面恢复了，滚动位置没变；("refreshed", 图)：点了刷新才恢复，已经回到顶部；
    ("fail", None)：都没用"""
    img = rerender(hwnd)
    if img is not None and not is_blank(img):
        return "ok", img
    img = wait_unblank(hwnd)
    if img is not None:
        return "ok", img
    if not allow_refresh or not refresh(hwnd, state, quiet=quiet):
        return "fail", None
    img = capture_ready(hwnd, need_post=True, tries=6, wait=2)
    return ("fail", None) if is_blank(img) else ("refreshed", img)


def offscreen(hwnd):
    """窗口是否整个在所有屏幕之外（上次没能正常缩回去，残留在屏幕外）"""
    l, t, r, b = win32gui.GetWindowRect(hwnd)
    vx, vy = win32api.GetSystemMetrics(76), win32api.GetSystemMetrics(77)
    vw, vh = win32api.GetSystemMetrics(78), win32api.GetSystemMetrics(79)
    return r <= vx + 2 or l >= vx + vw - 2 or b <= vy + 2 or t >= vy + vh - 2


def onscreen_rect(rc):
    """把一个（可能在屏幕外的）窗口位置挪回主屏幕中间，大小不变"""
    w, h = rc[2] - rc[0], rc[3] - rc[1]
    sw, sh = win32api.GetSystemMetrics(0), win32api.GetSystemMetrics(1)
    x, y = max(0, (sw - w) // 2), max(0, (sh - h) // 2)
    return (x, y, x + w, y + h)


@contextmanager
def renderable(hwnd):
    """最小化的窗口 Windows 不会绘制，PrintWindow 截不到内容。
    如果微信是最小化的：在屏幕可见区域之外把它还原（不激活、不抢焦点），
    用完再原样最小化回去，并恢复它原来的位置——你看到的微信始终是最小化的。"""
    global _hidden
    placement = win32gui.GetWindowPlacement(hwnd)
    flags, _, ptmin, ptmax, rc = placement
    if win32gui.IsIconic(hwnd):
        if offscreen_rc(rc):
            rc = onscreen_rect(rc)  # 记着的还原位置在屏幕外（以前残留的），改成屏幕中间
            placement = (flags, placement[1], ptmin, ptmax, rc)
        set_window_animation(hwnd, False)  # 关掉系统的"从任务栏放大"动画，那段动画会在屏幕上闪一下
        restore_offscreen(hwnd, placement)
        _hidden = (hwnd, placement)
    elif offscreen(hwnd):
        # 上次没能正常缩回去、残留在屏幕外：直接用，本轮结束时缩回最小化，还原位置改成屏幕中间
        placement = (flags, placement[1], ptmin, ptmax, onscreen_rect(rc))
        set_window_animation(hwnd, False)
        _hidden = (hwnd, placement)
    moved = None
    if (MOVE_OFFSCREEN and not _hidden and placement[1] != win32con.SW_SHOWMAXIMIZED
            and win32gui.GetForegroundWindow() != hwnd):

        l, t, r, b = win32gui.GetWindowRect(hwnd)
        vx, vy = win32api.GetSystemMetrics(76), win32api.GetSystemMetrics(77)
        set_window_animation(hwnd, False)
        win32gui.SetWindowPos(hwnd, 0, vx - (r - l) - 200, vy, 0, 0,
                              win32con.SWP_NOACTIVATE | win32con.SWP_NOZORDER | win32con.SWP_NOSIZE)
        moved = (l, t, r, b)
        time.sleep(0.5)  # 等微信在新位置画好
    try:
        yield
    finally:
        if moved:
            if _hidden and _hidden[0] == hwnd:
                # 途中被微信自己缩回了最小化、又在屏幕外还原过：下面照常缩回最小化，还原位置用挪走前的原处
                _hidden = (hwnd, tuple(_hidden[1][:4]) + (moved,))
            else:
                try:
                    win32gui.SetWindowPos(hwnd, 0, moved[0], moved[1], 0, 0,
                                          win32con.SWP_NOACTIVATE | win32con.SWP_NOZORDER | win32con.SWP_NOSIZE)
                finally:
                    set_window_animation(hwnd, True)
        if _hidden and _hidden[0] == hwnd:
            flags, _, ptmin, ptmax, rc = _hidden[1]
            if _user_active and _watcher and _watcher.opened_target:
                # 扫描途中你点开了微信：把它放回原来的位置正常显示，而不是留在屏幕外或再次最小化
                show = win32con.SW_SHOWMAXIMIZED if flags & 0x2 else win32con.SW_SHOWNORMAL
                win32gui.SetWindowPlacement(hwnd, (flags, show, ptmin, ptmax, rc))
            else:
                # 先在屏幕外直接最小化（不会经过你看得见的位置），再把"还原时的位置"改回原处（已最小化，不会显示）
                win32gui.ShowWindow(hwnd, win32con.SW_SHOWMINNOACTIVE)
                time.sleep(0.2)
                win32gui.SetWindowPlacement(
                    hwnd, (flags, win32con.SW_SHOWMINNOACTIVE, ptmin, ptmax, rc))
            time.sleep(0.3)
            set_window_animation(hwnd, True)  # 恢复系统动画，你平时点开/最小化它时一切照旧
        _hidden = None


def offscreen_rc(rc):
    vx, vy = win32api.GetSystemMetrics(76), win32api.GetSystemMetrics(77)
    vw, vh = win32api.GetSystemMetrics(78), win32api.GetSystemMetrics(79)
    return rc[2] <= vx + 2 or rc[0] >= vx + vw - 2 or rc[3] <= vy + 2 or rc[1] >= vy + vh - 2


def client_size(hwnd):
    _, _, w, h = win32gui.GetClientRect(hwnd)
    return w, h


def target_at(hwnd, cx, cy):
    """找到客户区某点下最深层的子窗口（大多数情况下就是 hwnd 本身），返回 (目标句柄, 该句柄内坐标)"""
    target, x, y = hwnd, cx, cy
    while True:
        try:
            child = win32gui.ChildWindowFromPointEx(
                target, (x, y), win32con.CWP_SKIPINVISIBLE | win32con.CWP_SKIPDISABLED)
        except Exception:
            child = None
        if not child or child == target:
            return target, x, y
        sx, sy = win32gui.ClientToScreen(target, (x, y))
        x, y = win32gui.ScreenToClient(child, (sx, sy))
        target = child


def make_lparam(x, y):
    return ((y & 0xFFFF) << 16) | (x & 0xFFFF)


# ---------------- 后台截图 ----------------
def capture(hwnd):
    guard()
    # 微信自己缩回了最小化：先在屏幕外重新还原，而不是截到一个小条然后中止本轮
    # （刚还原完它有时又马上缩回去，所以多试几次）
    for _ in range(3):
        ensure_restored(hwnd)
        w, h = client_size(hwnd)
        if (w >= 300 and h >= 300) or not win32gui.IsIconic(hwnd):
            break
        time.sleep(0.5)
    if w <= 0 or h <= 0:
        raise RuntimeError("窗口客户区大小为 0（是否被最小化？）")
    hwnd_dc = win32gui.GetWindowDC(hwnd)
    mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
    mem_dc = mfc_dc.CreateCompatibleDC()
    bmp = win32ui.CreateBitmap()
    bmp.CreateCompatibleBitmap(mfc_dc, w, h)
    mem_dc.SelectObject(bmp)
    try:
        ok = ctypes.windll.user32.PrintWindow(hwnd, mem_dc.GetSafeHdc(),
                                              PW_CLIENTONLY | PW_RENDERFULLCONTENT)
        if not ok:
            raise RuntimeError("PrintWindow 调用失败")
        info = bmp.GetInfo()
        bits = bmp.GetBitmapBits(True)
        img = Image.frombuffer("RGB", (info["bmWidth"], info["bmHeight"]), bits, "raw", "BGRX", 0, 1)
        return img.copy()
    finally:
        win32gui.DeleteObject(bmp.GetHandle())
        mem_dc.DeleteDC()
        mfc_dc.DeleteDC()
        win32gui.ReleaseDC(hwnd, hwnd_dc)


def capture_ready(hwnd, need_post=False, tries=6, wait=1.5):
    """截图；如果是空白（刷新/加载中），等一会儿再截。need_post=True 时还要求画面里至少有一条动态，
    并且画面已经稳定（微信加载完、不再变化），避免拿到只画了一半的画面当第一帧"""
    if ensure_restored(hwnd):
        time.sleep(2)  # 刚被重新还原，微信要重画整个界面
    img = capture(hwnd)
    for _ in range(tries):
        if not is_blank(img) and img.height >= 300:
            if stale_scale(img):
                img = settle_scale(hwnd, img, "截到的画面只画了左上角（屏幕缩放刚变）")
            if need_post:
                img = wait_stable(hwnd, img)
            if blank_tail(img) >= PARTIAL_TAIL:
                img = repaint_until_full(hwnd, img)
            return img
        time.sleep(wait)
        if ensure_restored(hwnd):
            time.sleep(2)
        img = capture(hwnd)
    return img


def wait_stable(hwnd, img, tries=5, wait=1.0):
    """隔一会儿再截一张，直到前后两张完全一样（动态、图片都加载完了）；最多等 tries 次"""
    for _ in range(tries):
        time.sleep(wait)
        ensure_restored(hwnd)
        nxt = capture(hwnd)
        if same_image(nxt, img):
            return nxt
        img = nxt
    return img


def blank_tail(img):
    """画面底部连续纯色（没画出来）的高度"""
    g = np.asarray(img.convert("L"), dtype=np.int16)
    rows = g.std(axis=1) < 2
    n = 0
    for r in rows[::-1]:
        if not r:
            break
        n += 1
    return n


PARTIAL_TAIL = 100  # 底部空白超过这么多像素，怀疑是只画了一半的帧


def repaint_until_full(hwnd, img, tries=8, wait=0.4):
    """屏幕外的朋友圈窗口会"闪"：同一位置连续截图，有时下半截是空白、过零点几秒又画全了（实测与窗口位置无关）。
    连续多截几张，取底部空白最少的那张（只画一半的帧只是缺了下面，上面内容一样）"""
    best, best_tail = img, blank_tail(img)
    for _ in range(tries):
        if best_tail == 0:
            break
        time.sleep(wait)
        ensure_restored(hwnd)
        cur = capture(hwnd)
        if cur.size != best.size:
            continue
        t = blank_tail(cur)
        if t < best_tail:
            best, best_tail = cur, t
    return best


def is_blank(img):
    stat = ImageStat.Stat(img.convert("L"))
    return stat.stddev[0] < 2  # 几乎纯色 = 没截到内容


def stale_scale(img):
    """屏幕缩放刚变（息屏/亮屏时 125% ↔ 150%）的那几秒：窗口已经按新比例变大，微信却还按旧比例画，
    内容只占左上角一块，右侧和底部大片空白。
    是这种画面就返回 True。正常画面右边有滚动条、分隔线、封面图，不会整条从上到下都是纯色"""
    g = np.asarray(img.convert("L"), dtype=np.int16)
    h, w = g.shape
    flat_col = g.std(axis=0) < 2
    right = 0
    for c in flat_col[::-1]:
        if not c:
            break
        right += 1
    if right < w * 0.05 or right > w * 0.5:
        return False
    f = (w - right) / w          # 微信实际画了多宽（占窗口的比例）
    bottom = int(h * (1 - f)) - 4
    return bottom > 10 and bool((g[h - bottom:, :].std(axis=1) < 2).all())


def settle_scale(hwnd, img, why):
    """画面还是按旧缩放比例画的 / 窗口大小刚变：等微信按新比例画好（最多 10 秒），返回画好的一帧"""
    log(f"  └ {why}，等微信按新的屏幕比例重画")
    prev = img
    for _ in range(10):
        time.sleep(1)
        cur = capture(hwnd)
        if cur.size == prev.size and not stale_scale(cur) and not is_blank(cur):
            return cur
        prev = cur
    return prev


def same_image(a, b):
    if a.size != b.size:
        return False
    return ImageChops.difference(a.convert("L"), b.convert("L")).getbbox() is None


# ---------------- 用户操作保护 ----------------
class RoundAbort(Exception):
    """本轮无法继续（比如朋友圈窗口在检查途中被最小化了）"""


def check_size(img, hwnd):
    if img.width < 300 or img.height < 300:
        try:
            st = f"最小化={bool(win32gui.IsIconic(hwnd))} 位置={win32gui.GetWindowRect(hwnd)}"
        except Exception:
            st = ""
        raise RoundAbort(f"检查途中朋友圈窗口变小了（截图 {img.width}x{img.height}，{st}），本轮中止")


class UserActive(Exception):
    """检测到你开始使用微信 / 微信已不在朋友圈页面，立即中止本轮"""


_guard_hwnd = None   # 监控进行中时为微信窗口句柄
_last_click = 0.0    # 脚本最近一次向微信发送点击的时间
_last_restore = 0.0  # 脚本最近一次在屏幕外还原朋友圈窗口的时间（还原时微信有时会自己把窗口激活）
BLANK_RETRY_SEC = 30  # 这一轮因为画面一直空白没查完：过这么多秒就重查一次（重查的那一轮再空白就照常等下一轮）
_blank_fail = False   # 这一轮因为画面一直空白没查完
_blank_retry_left = 0  # 这一轮要是因为空白没查完，后面还会不会马上重查（只有后台监控的主循环会设成 1）


def blank_failed():
    """记下这一轮因为画面空白没查完；返回接在日志后面的话（马上会重查就说明一下）"""
    global _blank_fail
    _blank_fail = True
    return f"，{BLANK_RETRY_SEC} 秒后重查一次" if _blank_retry_left > 0 else ""


_user_active = False  # 本轮中检测到你主动打开了微信
_watcher = None       # 本轮的 FocusWatcher
SELF_ACTIVATE_WINDOW = 4.0  # 点击后这么多秒内微信跳到前台，视为微信"自己抢焦点"而非你打开
USER_CLICK_WINDOW = 1.5     # 你在微信窗口/任务栏/托盘上按下鼠标后这么多秒内微信到了前台，算你自己打开的
# 点在这些窗口上也算你要打开微信：任务栏（主屏/副屏）、托盘图标的溢出面板（Win10/Win11）
USER_OPEN_CLASSES = ("Shell_TrayWnd", "Shell_SecondaryTrayWnd", "NotifyIconOverflowWindow",
                     "TopLevelWindowForOverflowXamlIsland")


def guard():
    if _user_active:
        if _watcher and _watcher.fails:
            raise UserActive("未能切回原窗口，已停止尝试")
        raise UserActive("你正在使用微信")


FOCUS_RETRIES = 2  # 仅用系统窗口接口，绝不模拟 Alt、鼠标或绑定前台线程


def restore_foreground(source, target):
    """只尝试将焦点还给仍然可见的原窗口。用户切到了第三个窗口就放弃。"""
    if (not target or not win32gui.IsWindow(target) or not win32gui.IsWindowVisible(target)
            or win32gui.IsIconic(target) or win32gui.GetForegroundWindow() != source):
        return False
    ctypes.windll.user32.SetForegroundWindow(target)
    return win32gui.GetForegroundWindow() == target


def window_pid(h):
    try:
        return win32process.GetWindowThreadProcessId(h)[1]
    except Exception:
        return 0


def process_elevated(pid):
    """这个进程是不是以管理员身份运行。读不了它的权限信息也当作是（普通程序读不了管理员程序的）。
    管理员程序的窗口，普通程序没法把焦点交还给它"""
    if not pid:
        return False
    try:
        import win32security
        h = win32api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        try:
            tok = win32security.OpenProcessToken(h, win32con.TOKEN_QUERY)
            try:
                return bool(win32security.GetTokenInformation(tok, win32security.TokenElevation))
            finally:
                win32api.CloseHandle(tok)
        finally:
            win32api.CloseHandle(h)
    except Exception:
        return True


_self_elevated = None
_elevated_skip = None    # 因为管理员程序在最前面而跳过时，那个程序的名字（只在开始/结束时各记一次日志）
ELEVATED_WAIT_SEC = 10   # 管理员程序在最前面时，隔这么久再看一次


def foreground_elevated():
    """最前面的窗口属于管理员程序、而监控自己不是管理员：点刷新后微信要是跳出来，焦点切不回去"""
    global _self_elevated
    if _self_elevated is None:
        _self_elevated = process_elevated(os.getpid())
    if _self_elevated:
        return False
    fg = win32gui.GetForegroundWindow()
    return bool(fg) and process_elevated(window_pid(fg))


class FocusWatcher(threading.Thread):
    """用户主动打开任何微信窗口时让出操作。仅在脚本操作刚导致微信激活时有限次切回。"""

    def __init__(self, hwnd):
        super().__init__(daemon=True)
        self.hwnd = hwnd
        self.gaming = False
        self.wx_pid = window_pid(hwnd)
        self.prev = win32gui.GetForegroundWindow()
        if self.is_wechat(self.prev) and not win32gui.IsWindowVisible(self.prev):
            self.prev = None  # 开始时焦点就在隐藏着的微信主窗口上（之前被它抢走的）：那不是你在用，没有可还的窗口
        self.stop_evt = threading.Event()
        self.steals = 0  # 微信抢了几次焦点（一次 = 从跳出来到被切回去）
        self.fails = 0   # 其中有几次没能切回去
        self.opened_target = False
        self.attempts = 0  # 整轮共用上限，微信反复激活也不会无限争夺焦点
        self.return_pending = False
        self.yield_evt = threading.Event()
        self.user_click_t = float("-inf")   # 你最近一次在微信窗口/任务栏/托盘上按下鼠标的时间
        self._btn_down = False
        self.user_switch_t = float("-inf")
        self.user_opens = 0       # 本轮认出你自己点开微信几次（没切回去）

    def is_wechat(self, h):
        return bool(h) and (h == self.hwnd or bool(self.wx_pid and window_pid(h) == self.wx_pid))

    def _note_user_click(self):
        """记下你真正按下鼠标的时间和位置（只认物理按键：脚本给微信发的点击是后台消息，不会被算进来）。
        只记点在微信窗口或任务栏/托盘上的那一下；在游戏里点不算"""
        down = any(win32api.GetAsyncKeyState(k) & 0x8000 for k in (win32con.VK_LBUTTON, win32con.VK_RBUTTON))
        if down and not self._btn_down:
            try:
                h = win32gui.WindowFromPoint(win32gui.GetCursorPos())
                root = win32gui.GetAncestor(h, 2) if h else 0  # GA_ROOT
                if root and (self.is_wechat(root) or win32gui.GetClassName(root) in USER_OPEN_CLASSES):
                    self.user_click_t = time.time()
            except Exception:
                pass
        self._btn_down = down

    def _observe(self):
        global _user_active
        self._note_user_click()
        now = time.time()
        # 切换窗口的快捷键与后台刷新恰好重叠时，优先保留用户选择的窗口。
        if (win32api.GetAsyncKeyState(win32con.VK_LWIN) & 0x8000
                or win32api.GetAsyncKeyState(win32con.VK_RWIN) & 0x8000
                or (win32api.GetAsyncKeyState(win32con.VK_MENU) & 0x8000
                    and win32api.GetAsyncKeyState(win32con.VK_TAB) & 0x8000)):
            self.user_switch_t = now
        fg = win32gui.GetForegroundWindow()
        if not fg:
            return
        if not self.is_wechat(fg):
            self.prev = fg
            self.return_pending = False
            return
        visible = win32gui.IsWindowVisible(fg)
        by_user = now - max(self.user_click_t, self.user_switch_t) < USER_CLICK_WINDOW
        just_poked = now - max(_last_click, _last_restore) < SELF_ACTIVATE_WINDOW
        if visible and (by_user or not just_poked or fg == self.prev):
            self.opened_target = fg == self.hwnd
            self.user_opens += 1
            _user_active = True
            return
        if not just_poked or not self.prev or self.is_wechat(self.prev):
            return
        if not self.return_pending:
            self.steals += 1
            self.return_pending = True
        if self.attempts >= FOCUS_RETRIES:
            self.fails += 1
            _user_active = True
            return
        self.attempts += 1
        if restore_foreground(fg, self.prev):
            self.return_pending = False

    def run(self):
        while not self.stop_evt.is_set() and not _user_active:
            try:
                self._observe()
                if _user_active:
                    self.yield_evt.set()
                    return
            except Exception:
                # 窗口可能在查询期间被关闭。
                pass
            recent = time.time() - max(_last_click, _last_restore) < SELF_ACTIVATE_WINDOW
            self.stop_evt.wait(0.02 if recent else 0.08)


def foreground_exe():
    """前台窗口所属程序的文件名（小写）"""
    try:
        fg = win32gui.GetForegroundWindow()
        _, pid = win32process.GetWindowThreadProcessId(fg)
        h = win32api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        try:
            return os.path.basename(win32process.GetModuleFileNameEx(h, 0)).lower()
        finally:
            win32api.CloseHandle(h)
    except Exception:
        return ""


def foreground_is_fullscreen():
    """前台窗口是否铺满整个显示器（全屏游戏、无边框游戏、全屏视频等）"""
    fg = win32gui.GetForegroundWindow()
    if not fg:
        return False
    if win32gui.GetClassName(fg) in ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
        return False  # 桌面 / 任务栏
    try:
        l, t, r, b = win32gui.GetWindowRect(fg)
        mon = win32api.MonitorFromWindow(fg, 2)  # MONITOR_DEFAULTTONEAREST
        ml, mt, mr, mb = win32api.GetMonitorInfo(mon)["Monitor"]
        return l <= ml and t <= mt and r >= mr and b >= mb
    except Exception:
        return False


# ---------------- 后台滚动 / 点击 ----------------
def post_wheel(hwnd, notches):
    """notches > 0 向上，< 0 向下。WM_MOUSEWHEEL 的 lParam 是屏幕坐标"""
    w, h = client_size(hwnd)
    cx, cy = w // 2, h // 2
    guard()
    # 先把"鼠标"移到内容区中间：刚点过顶部刷新按钮时，微信以为鼠标还在标题栏上，会不理滚轮
    target, tx, ty = target_at(hwnd, cx, cy)
    win32api.PostMessage(target, win32con.WM_MOUSEMOVE, 0, make_lparam(tx, ty))
    time.sleep(0.05)
    sx, sy = win32gui.ClientToScreen(hwnd, (cx, cy))
    lparam = make_lparam(sx, sy)
    step = WHEEL_DELTA if notches > 0 else -WHEEL_DELTA
    for _ in range(abs(notches)):
        guard()
        wparam = (step & 0xFFFF) << 16
        win32api.PostMessage(hwnd, win32con.WM_MOUSEWHEEL, wparam, lparam)
        time.sleep(0.03)


def post_key(hwnd, vk, times=1):
    for _ in range(times):
        guard()
        win32api.PostMessage(hwnd, win32con.WM_KEYDOWN, vk, 0x00000001)
        win32api.PostMessage(hwnd, win32con.WM_KEYUP, vk, 0xC0000001)
        time.sleep(0.05)


_step_notches = WHEEL_NOTCHES  # 每步滚几格；对不齐时会自动减小


def scroll_down_one_page(hwnd):
    if SCROLL_METHOD == "key":
        post_key(hwnd, win32con.VK_NEXT)
    else:
        post_wheel(hwnd, -_step_notches)
    time.sleep(WAIT_AFTER_SCROLL)


def post_wheel_once(hwnd, notches):
    """一条滚轮消息滚 notches 格（正数向上）"""
    guard()
    w, h = client_size(hwnd)
    cx, cy = w // 2, h // 2
    target, tx, ty = target_at(hwnd, cx, cy)
    win32api.PostMessage(target, win32con.WM_MOUSEMOVE, 0, make_lparam(tx, ty))
    time.sleep(0.05)
    guard()
    sx, sy = win32gui.ClientToScreen(hwnd, (cx, cy))
    win32api.PostMessage(hwnd, win32con.WM_MOUSEWHEEL, ((WHEEL_DELTA * notches) & 0xFFFF) << 16,
                         make_lparam(sx, sy))


def nearly_same(a, b):
    if a.size != b.size:
        return False
    return np.abs(np.asarray(a.convert("L"), dtype=np.int16) - np.asarray(b.convert("L"), dtype=np.int16)).mean() < 1


def scroll_to_top(hwnd):
    """每次发一条「往上 50 格」的滚轮消息，画面不再变化就是到顶了。
    千万不能连发几百条一格的消息：到顶后多出来的每一条都会触发下拉刷新的回弹动画，
    在微信里排队几十秒，之后会在往下扫描途中把画面突然拽回顶部"""
    if SCROLL_METHOD == "key":
        post_key(hwnd, win32con.VK_HOME)
        post_key(hwnd, win32con.VK_PRIOR, 20)
        time.sleep(WAIT_AFTER_SCROLL)
        return
    prev = capture(hwnd)
    for _ in range(12):
        post_wheel_once(hwnd, 50)
        time.sleep(0.8)
        cur = capture(hwnd)
        if nearly_same(cur, prev):
            break
        prev = cur
    time.sleep(0.5)


def post_click(hwnd, cx, cy):
    global _last_click
    guard()
    _last_click = time.time()
    target, x, y = target_at(hwnd, cx, cy)
    # 先从旁边"移入"再停留，让界面产生悬停状态，再按下/松开
    win32api.PostMessage(target, win32con.WM_MOUSEMOVE, 0, make_lparam(max(0, x - 5), y))
    time.sleep(0.1)
    lp = make_lparam(x, y)
    win32api.PostMessage(target, win32con.WM_MOUSEMOVE, 0, lp)
    time.sleep(0.25)
    guard()
    if _watcher and time.time() - max(_watcher.user_click_t, _watcher.user_switch_t) < USER_CLICK_WINDOW:
        raise RoundAbort("正在切换窗口，本轮取消点击")
    fg = win32gui.GetForegroundWindow()
    if _watcher and _watcher.is_wechat(fg) and win32gui.IsWindowVisible(fg):
        raise UserActive("微信已在前台，取消点击")
    if _watcher and not _watcher.gaming and is_gaming_now():
        raise RoundAbort("刚切到游戏或全屏程序，本轮取消点击")
    win32api.PostMessage(target, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lp)
    time.sleep(0.12)
    win32api.PostMessage(target, win32con.WM_LBUTTONUP, 0, lp)
    _last_click = time.time()


REFRESH_CLEAN_CLICKS = 10  # 点刷新后微信跳到过最前面的话，之后要连续这么多次点刷新都没再发生，游戏期间才重新点


def refresh_clicks_needed(state):
    """游戏期间能不能点刷新：还得再顺利点几次刷新（微信没跳到最前面）才算安全，0 = 现在就安全。
    从没跳出来过：点够 3 次就算；跳出来过：那之后要连续 REFRESH_CLEAN_CLICKS 次都没再发生。
    """

    clicks, steals = (state.get(rk("refresh_stats")) or [0, 0])[:2]
    if not steals:
        return max(0, 3 - clicks)
    last = state.get(rk("refresh_last_steal"))  # 最近一次跳出来，是第几次点刷新的时候
    if not isinstance(last, int) or not 0 <= last <= clicks:
        return REFRESH_CLEAN_CLICKS  # 老版本留下的记录没记这个：从下一次点刷新起重新数
    return max(0, REFRESH_CLEAN_CLICKS - (clicks - last))


def refresh_click_safe(state):
    """点刷新按钮是否已被证实不会让微信抢焦点"""
    return refresh_clicks_needed(state) == 0


STANDALONE_REFRESH_DPI = 120  # STANDALONE_REFRESH_POS 是在这个 DPI（125% 缩放）下量的
_last_refresh = 0.0  # 脚本最近一次点刷新按钮的时间


def wait_refresh_quiet():
    """点刷新后第 10.5 秒前后微信还会动一下（可能把画面拽回顶部）：正好赶上这一段就先别滚，等它过去"""
    dt = time.time() - _last_refresh
    if REFRESH_QUIET[0] <= dt < REFRESH_QUIET[1]:
        time.sleep(REFRESH_QUIET[1] - dt)


def window_dpi(hwnd):
    try:
        d = ctypes.windll.user32.GetDpiForWindow(hwnd)
        return d or STANDALONE_REFRESH_DPI
    except Exception:
        return STANDALONE_REFRESH_DPI


def refresh(hwnd, state, quiet=False):
    """点刷新。返回 False 表示静默模式下不能安全地点刷新"""
    pos = state.get(rk("refresh_client_pos"))
    if not pos and _standalone:
        # 默认位置是在 125% 缩放（DPI 120）下量的；显示缩放变了，按钮位置也按比例变
        k = window_dpi(hwnd) / STANDALONE_REFRESH_DPI
        pos = [int(round(STANDALONE_REFRESH_POS[0] * k)), int(round(STANDALONE_REFRESH_POS[1] * k))]
    if not pos:
        log("未校准刷新按钮（运行 --calibrate），本轮只检查窗口当前内容")
        return True
    if quiet and not refresh_click_safe(state):
        return False
    # 独立朋友圈窗口：点刷新按钮本身就会回到顶部，不要再用滚轮往上滚——
    # 在顶部继续往上滚会触发「下拉刷新」，微信要忙十几秒，期间滚轮被卡住，加载完又把画面拽回顶部
    if not _standalone:
        scroll_to_top(hwnd)
    from_right = state.get(rk("refresh_from_right"))
    if from_right is not None:  # 刷新按钮靠右对齐，按距右边缘的距离定位，窗口宽度变了也能点准
        pos = [client_size(hwnd)[0] - from_right, pos[1]]
    before = _watcher.steals if _watcher else 0
    if foreground_elevated():  # 这一轮开始后你才切到了管理员程序（比如刚打开游戏）：这时点了切不回去
        raise RoundAbort("最前面换成了以管理员身份运行的程序，这一轮先不点刷新")
    post_click(hwnd, pos[0], pos[1])
    global _last_refresh
    _last_refresh = time.time()
    delay = max(WAIT_AFTER_REFRESH, SELF_ACTIVATE_WINDOW)
    if not _watcher:
        time.sleep(delay)
    else:
        _watcher.yield_evt.wait(delay)  # 主动打开微信时立即结束等待并放回窗口
        stats = state.setdefault(rk("refresh_stats"), [0, 0])
        stats[0] += 1
        last = state.get(rk("refresh_last_steal"))
        if stats[1] and not (isinstance(last, int) and 0 <= last < stats[0]):
            state[rk("refresh_last_steal")] = stats[0] - 1  # 老记录没记上次是第几次点的时候跳出来的：从这一次起重新数
        if _watcher.steals > before and not _watcher.user_opens:
            stats[1] += 1
            state[rk("refresh_last_steal")] = stats[0]
            log(f"刷新时微信自行激活，游戏期间暂缓检查，平时连续 {REFRESH_CLEAN_CLICKS} 轮正常后恢复")
    guard()
    if not _standalone:
        scroll_to_top(hwnd)
    return True


# ---------------- OCR 与动态切分 ----------------
def _ocr_engine():
    global _ocr
    if _ocr is None:
        ocr_lines(Image.new("RGB", (8, 8), (250, 250, 250)))
    return _ocr


_ocr_engines = {}            # 线程数 → 识别引擎（线程数是建引擎时定死的，所以快、慢各留一个）
_ocr_threads = OCR_THREADS   # 现在用的是几个线程的那个引擎
_ocr_patched = False
_ocr_cache = OrderedDict()
_last_debug_canvas = float("-inf")


def set_ocr_speed(fast):
    """不在游戏时用线程多的引擎（快），游戏期间用线程少的（不抢游戏的 CPU）。引擎用到时才建"""
    global _ocr, _ocr_threads
    cv2.setNumThreads(1)
    _ocr_threads = OCR_THREADS_FAST if fast else OCR_THREADS
    _ocr = _ocr_engines.get(_ocr_threads)


def ocr_lines(img):
    """只复用像素完全一致的截图，调用方修改坐标不会污染缓存。"""
    guard()
    pixels = np.asarray(img)
    key = (img.mode, img.size, hashlib.sha256(pixels).digest())
    if key in _ocr_cache:
        _ocr_cache.move_to_end(key)
        return [dict(line) for line in _ocr_cache[key]]
    lines = _recognize(pixels)
    if lines and OCR_CACHE_SIZE > 0:
        _ocr_cache[key] = [dict(line) for line in lines]
        if len(_ocr_cache) > OCR_CACHE_SIZE:
            _ocr_cache.popitem(last=False)
    return lines


def _recognize(pixels):
    global _ocr, _ocr_patched
    if _ocr is None:
        # RapidOCR 不接收线程数参数，默认会占满所有 CPU 核心、空闲时还让线程空转。
        # 在它创建 onnxruntime 会话的地方限制线程数并关掉空转，避免打游戏时卡顿
        if not _ocr_patched:
            _ocr_patched = True
            try:
                import rapidocr_onnxruntime.utils as _ru
                _orig_opts = _ru.SessionOptions

                def _limited_opts():
                    o = _orig_opts()
                    o.intra_op_num_threads = _ocr_threads  # 建引擎那一刻要的线程数
                    o.inter_op_num_threads = 1
                    try:
                        o.add_session_config_entry("session.intra_op.allow_spinning", "0")
                    except Exception:
                        pass
                    return o
                _ru.SessionOptions = _limited_opts
            except Exception:
                pass
        _ocr = _ocr_engines[_ocr_threads] = RapidOCR()
    result, _ = _ocr(pixels)
    lines = []
    for box, text, score in result or []:
        if float(score) < 0.3:
            continue
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        lines.append({"text": text.strip(), "x0": min(xs), "x1": max(xs),
                      "y0": min(ys), "y1": max(ys), "score": float(score)})
    lines.sort(key=lambda d: (d["y0"], d["x0"]))
    return lines


def normalize(name):
    return re.sub(r"\s+", "", name)


def _is_box(img, x, y):
    """评论区是浅灰底（约 RGB 240），页面背景约 250"""
    if not (0 <= x < img.width and 0 <= y < img.height):
        return False
    r, g, b = img.getpixel((x, y))[:3]
    return 232 <= r <= 245 and abs(r - g) <= 4 and abs(r - b) <= 4


COMMENT_BOX_GAP = 60  # 评论灰框顶边离时间行最多这么远；时间行下面不到这么高长图就结束了，就判断不了有没有评论


def _box_left(img, x_near, y):
    """第 y 行里评论灰框的左边界是哪一列：在名字左边界附近找「左边一列不是灰框、往右连着 6 列都是灰框」的地方。
    没有返回 None"""
    x_near = int(x_near)
    for x in range(x_near - 6, x_near + 17):
        if all(_is_box(img, x + k, y) for k in range(6)):
            return None if _is_box(img, x - 1, y) else x
    return None


def comment_box(img, name_x0, time_y1):
    """找时间行下方的点赞/评论灰框。返回 (top, bottom, 是否完整)；没有评论区返回 None"""
    # 灰框和名字是左对齐的，但文字识别给的名字左边界 name_x0 比真正的边界偏左几个像素，每次还不一样，屏幕缩放
    # 越大偏得越多（实测 125% 时偏 2~3，150% 时偏 2~5）。以前固定拿 name_x0+4 这一列当"灰框里面"：150% 时它偶尔
    # 落到灰框左边界外面，那一轮就当成没有评论；连着两轮这样，评论数被记成 0，之后再数对就误截一张"评论更新"

    # 现在先按像素找到灰框的左边界，再从边界往里、往外各取一列；找不到边界时照旧按 name_x0 猜
    x_in, x_out = int(name_x0) + 4, int(name_x0) - 6
    y = int(time_y1) + 2
    limit = min(img.height, int(time_y1) + COMMENT_BOX_GAP)
    for yy in range(y, limit):
        if _box_left(img, name_x0, yy) is not None:
            # 灰框是圆角的，头几行的边界偏右：取往下十几行里最靠左的当直边
            edge = min(e for e in (_box_left(img, name_x0, r) for r in range(yy, min(img.height, yy + 16)))
                       if e is not None)
            x_in, x_out = edge + 2, edge - 4
            break
    top = None
    while y < limit:
        if _is_box(img, x_in, y) and not _is_box(img, x_out, y):
            top = y
            break
        y += 1
    if top is None:
        return None
    y = top
    while y < img.height and _is_box(img, x_in, y):
        y += 1
    if y - top < 20 and y < img.height - 2:
        return None  # 太矮，不是评论区（可能是分隔线等）
    # 灰框下方必须紧接着页面白底，才说明评论区完整显示（否则是被窗口底边截断）；
    # 离图片底边太近也不算完整（窗口最底下一两行可能接近白色，会造成误判）
    complete = False
    if y > img.height - 12:
        return top, y, False
    for dy in range(1, 6):
        if y + dy < img.height:
            r, g, bb = img.getpixel((x_in, y + dy))[:3]
            if min(r, g, bb) >= 247:
                complete = True
                break
    return top, y, complete


def extract_comments(lines, name_x0, box_top, box_bottom):
    """灰框里的评论行（不含点赞名单）。
    点赞名单总在最前面、不含冒号、多人时用逗号分隔（可能折成几行）；评论是「某某：内容」。
    评论内容 OCR 读不全时（比如存在混排字符）可能只剩评论人名字，这种行也保留，
    这样只要出现新的评论人就能发现。"""
    inside = [l for l in lines
              if box_top <= l["y0"] and l["y1"] <= box_bottom + 2 and l["x0"] >= name_x0 - 5]
    has_colon = lambda t: "：" in t or ":" in t
    i = 0
    if inside and not has_colon(inside[0]["text"]):
        i = 1  # 第一行无冒号 = 点赞名单
        while i < len(inside) and not has_colon(inside[i]["text"]) and \
                ("，" in inside[i]["text"] or "," in inside[i]["text"]):
            i += 1  # 点赞名单折行
    return [t for t in (_norm_text(l["text"]) for l in inside[i:]) if t]


def _is_author_blue(px):
    r, g, b = px[:3]
    return b >= 100 and b - r >= 40 and b - g >= 15


def count_comments(img, lines, name_x0, box_top, box_bottom):
    """数评论条数：每条评论以蓝色评论人名字开头（折行是黑字），按像素数"蓝色开头、后面有黑字"的行。
    同一画面像素完全一致，所以结果稳定，不受 OCR 误差影响。
    「全文」「收起」链接也是蓝色但后面没有黑字，不计入；点赞名单（在最前面）不计入。"""
    x0 = int(name_x0)
    start = box_top
    # 先按"整行没有任何字迹"的空白行，把评论区切成一行一行的文字
    right = min(img.width - 30, x0 + 700)
    A = np.asarray(img.convert("RGB"), dtype=np.int16)
    region = A[int(start):int(box_bottom), x0 + 4:right]
    if region.size == 0:
        return 0
    box_col = np.array([240, 240, 240])
    ink = (np.abs(region - box_col).max(axis=2) > 25).any(axis=1)
    lines_y, y = [], 0
    while y < len(ink):
        if ink[y]:
            y0 = y
            while y < len(ink) and ink[y]:
                y += 1
            lines_y.append((int(start) + y0, int(start) + y - 1))
        y += 1
    has_colon = lambda t: "：" in t or ":" in t
    count = 0
    in_likes = True  # 点赞名单总在评论区最前面
    for y0, y1 in lines_y:
        if y1 - y0 < 6:
            continue
        seg = A[y0:y1 + 1, x0 + 6:right]
        R, G, B = seg[:, :, 0], seg[:, :, 1], seg[:, :, 2]
        blue = (B >= 100) & (B - R >= 40) & (B - G >= 15)
        dark = int(((np.maximum(np.maximum(R, G), B) < 120) & (B - R < 25)).sum())
        if in_likes:
            # 点赞行：全是蓝色名字（几乎没有黑字），且 OCR 读到的文字里没有冒号
            ocr_text = "".join(l["text"] for l in lines if y0 - 4 <= (l["y0"] + l["y1"]) / 2 <= y1 + 4)
            if dark < 30 and blue.sum() > 30 and not has_colon(ocr_text):
                continue
            in_likes = False
        # 行首（前 18 像素）要有蓝色 → 以评论人名字开头
        if not blue[:, :18].any():
            continue
        # 蓝色名字后面只要有深色像素（冒号、黑字、表情的深色部分）就是一条评论；「全文」只有蓝色
        if dark >= 3:
            count += 1
    return count


def _norm_text(t):
    return re.sub(r"[\s\W_]+", "", t)


TAIL_TIME_RE = re.compile(r"(刚刚|\d+分钟前|\d+小时前|昨天|前天|\d+天前).{0,3}$")


def post_fingerprint(img, lines, friend, name_ln, time_ln):
    """一条动态的稳定指纹：只取与名字左对齐的正文文字（排除照片里的字），去空格标点；
    纯图片动态没有正文，则用图片区域的缩略图特征"""
    # OCR 偶尔把定位行和下面的时间行（「18分钟前」+ 删除图标）读成一行，时间每轮都在变，要去掉
    body = [TAIL_TIME_RE.sub("", _norm_text(l["text"])) for l in lines
            if name_ln["y1"] <= l["y0"] < time_ln["y0"] and abs(l["x0"] - name_ln["x0"]) <= 6
            and l["score"] >= OCR_MIN_SCORE]
    body = [t for t in body if t and t not in ("全文", "收起")]  # 折叠/展开链接不算正文（点开「全文」前后指纹不变）
    if body:
        key = "T|" + "".join(body)  # 不按行分隔：窗口宽度变了、换行位置不同，指纹也不变
    else:
        region = img.crop((int(name_ln["x0"]), int(name_ln["y1"]) + 4,
                           min(img.width, int(name_ln["x0"]) + 500), int(time_ln["y0"]) - 4))
        small = region.convert("L").resize((8, 8))
        px = list(small.getdata())
        avg = sum(px) / len(px)
        key = "I|" + "".join("1" if v > avg else "0" for v in px)
    return hashlib.md5((friend + "|" + key).encode("utf-8")).hexdigest(), key


def similar_key(a, b):
    """两条动态的正文（或图片特征）是否足够相似：用于 OCR 有个别字读得不一样时仍认出是同一条"""
    if not a or not b or a[:2] != b[:2]:
        return False
    if a.startswith("I|"):
        return sum(x != y for x, y in zip(a[2:], b[2:])) <= 8
    if difflib.SequenceMatcher(None, a[2:], b[2:]).ratio() >= 0.85:
        return True
    # 一条是折叠着读的、一条是点开「全文」后读的：短的那条和长的开头那段对得上就算同一条
    s, l = sorted((a[2:], b[2:]), key=len)
    return len(s) >= 15 and len(l) > len(s) and difflib.SequenceMatcher(None, s, l[:len(s)]).ratio() >= 0.9


def loose_key(a, b):
    """发布时间前后几分钟内都对得上时用的宽松比对：正文很短时，
    OCR 每轮读出来的字可能差很多。图片特征照旧按严格标准"""
    if not a or not b or a[:2] != b[:2]:
        return False
    if a.startswith("I|"):
        return similar_key(a, b)
    return difflib.SequenceMatcher(None, a[2:], b[2:]).ratio() >= 0.5


def find_record(state, post, now, used):
    """在已有记录里找这条动态，返回 (指纹, 下标)；没见过返回 (指纹, None)"""
    friend, fp, age = post["friend"], post["fp"], post["age"]
    recs = state["posts"].get(fp, [])

    def time_ok(r):
        return (not age) or abs(r["t"] - (now - age[0])) <= max(r["g"], age[1]) + 5

    # ① 指纹完全一致；同样文字的动态可能有好几条（比如两条都只写了 test），用估算的发布时刻区分
    match = None
    if age:
        est = now - age[0]
        best = None
        for i, r in enumerate(recs):
            if (fp, i) in used:
                continue
            diff = abs(r["t"] - est)
            if diff <= max(r["g"], age[1]) + 5 and (best is None or diff < best[0]):
                best = (diff, i)
        match = best[1] if best else None
    else:
        free = [i for i in range(len(recs)) if (fp, i) not in used]
        match = free[0] if free else None
    if match is not None:
        return fp, match
    # ② 指纹不一致时模糊匹配：同一好友、发布时间吻合、正文相似（OCR 个别字不同 / 窗口宽度变了）。
    #    正文除了记录里的，还和以前读出来的其他写法（ka）比。先按严格标准找；找不到，再在
    #    "双方都精确到分钟、发布时间前后几分钟内对得上"的记录里放宽标准找
    for loose in (False, True):
        if loose and not (age and age[1] == 1):
            break
        for ofp, orecs in state["posts"].items():
            if ofp == fp:
                continue
            for i, r in enumerate(orecs):
                if (ofp, i) in used or r.get("f") != friend or not time_ok(r):
                    continue
                keys = [r.get("k")] + r.get("ka", [])
                if loose:
                    ok = r.get("g") == 1 and any(loose_key(k, post["key"]) for k in keys)
                else:
                    ok = any(similar_key(k, post["key"]) for k in keys)
                if not ok:
                    continue
                # 记住这次读出来的写法：过了一小时发布时间只精确到小时，那时就靠这些写法按严格标准认
                if post["key"] != r.get("k") and post["key"] not in r.get("ka", []):
                    r["ka"] = (r.get("ka", []) + [post["key"]])[-6:]
                    if loose:
                        log(f"  └ {friend} 的一条动态这次文字读成了「{post['key'][2:]}」"
                            f"（之前是「{(r.get('k') or '')[2:]}」），按发布时间认出是同一条")
                return ofp, i
    return fp, None


GONE_ROUNDS = 1  # 之前跟踪着的动态连续几轮都没找到，才算"不见了"（删了 / 设成了不可见）


def rec_brief(r):
    """日志里用来指明是哪条动态：正文开头 + 大概的发布时间"""
    k = r.get("k") or ""
    text = (k[2:22] + ("…" if len(k) > 22 else "")) if k.startswith("T|") and len(k) > 2 else "纯图片动态"
    when = datetime.datetime.fromtimestamp(r["t"] * 60)
    g = r.get("g", 1)
    when = f"{when:%m月%d日}" if g >= 1440 else f"{when:%m月%d日 %H:%M}" + ("前后" if g > 1 else "")
    return f"「{text}」（{when}发的）"


def mark_missing(state, used, now, coverage):
    """这一轮没找到的动态记一笔；连续 GONE_ROUNDS 轮都没找到的标成"不见了"，返回 [(记录, 是否多半是重复登记)]。
    used = 这一轮对上了的记录；coverage = 这一轮往下看到了多少分钟以前（读不出来传 None，这轮就不判断）。
    只判断"肯定在这次看过的范围里"的动态：比这次看到的最早一条明显更新，却没出现"""
    gone = []
    if coverage is None:
        return gone
    for fp, recs in state["posts"].items():
        for i, r in enumerate(recs):
            # 没有 ls 的是加这个功能以前的老记录、之后再也没见过的，不知道它什么时候不见的，不提醒
            if (fp, i) in used or "ls" not in r or r.get("gone") or r.get("f") not in FRIENDS:
                continue
            if now - r["t"] + age_slack(r) + 30 > coverage:
                continue  # 这次没看到那么早的地方，说明不了它在不在
            r["miss"] = r.get("miss", 0) + 1
            if r["miss"] < GONE_ROUNDS:
                continue
            r.pop("miss", None)
            r["gone"] = now
            # 其实还在、只是文字读得很不一样被当成新动态重新登记了一份的：最后一次见到它之后，
            # 同一个好友又多出一条发布时间对得上的新记录。这种不算消失
            dup = any(o is not r and o.get("f") == r.get("f") and o.get("fs", 0) > r["ls"]
                      and abs(o["t"] - r["t"]) <= max(o.get("g", 1), r.get("g", 1)) + 5
                      for orecs in state["posts"].values() for o in orecs)
            gone.append((r, dup))
    return gone


def scan_target(state, now):
    """这一轮要往下看到多少分钟以前。返回 WATCH_HOURS*60 = 完整看一遍；比它小 = 快查。
    快查只保证两件事：① 上一轮之后新发的动态肯定在范围里；② 还在跟踪的名单好友动态（24 小时内、没记"不见了"的，
    或者刚记了不见了的）都在范围里，评论变没变、还在不在都能判断（mark_missing 要求看到"发布时间 + 30 分钟"以前）。
    别的（很早以前发的、这次才冒出来的动态等）留给每 FULL_SCAN_EVERY_MIN 分钟一次的完整扫描"""
    full = WATCH_HOURS * 60
    last_full, last = state.get("last_full"), state.get("last_round")
    if not state.get("initialized") or not isinstance(last_full, (int, float)) or not isinstance(last, (int, float)):
        return full
    if now - last_full >= FULL_SCAN_EVERY_MIN or now < last_full:
        return full
    need = now - last + 15  # 和判断"新动态"用的范围一样（上一轮之后发的，留 15 分钟余量）
    for recs in state["posts"].values():
        for r in recs:
            if r.get("f") not in FRIENDS or "ls" not in r or now - r["t"] >= full:
                continue
            if r.get("gone") and now - r["gone"] > GONE_RECHECK_MIN:
                continue
            need = max(need, now - r["t"] + age_slack(r) + 30)
    return min(full, need + 2)  # 扫描本身要花一会儿，多留 2 分钟


def age_slack(r):
    """这条动态的发布时间 t 有多准（分钟）。第一次见到它时标的还是「N 分钟前」的，t 准到 1 分钟——
    后来标签变成「N 小时前」，记录里的 g 会被调成 60（那是给"认是不是同一条"用的），但 t 并没有变得不准。
    以前判断"这次看得够不够早"一律用 g，白白多要求往下看一小时"""
    g = r.get("g", 1)
    return 1 if g <= 60 and 0 <= r.get("fs", r["t"] + 999) - r["t"] < 60 else g


FLAP_LIMIT = 3  # 同一条动态"评论截了图、之后条数又变回去"达到这么多次，这条就改回等两轮确认再截


def comment_change(rec, comments):
    """已见过的动态这一轮数到 comments 条评论：更新记录。要截图就返回"上一次截到时是几条"，不用截返回 None。

    评论一变多就立刻截图，不等下一轮确认——等的话，对方每一轮都在加评论、或者很快把动态删了，就一张都截不到

    记录里：c = 确认过的条数（连续两轮数到一样）；inc = 上一轮数到的、还没确认的更多条数；
    hi = 还没确认、但已经截过图的最多条数；bk = 截过图之后连续几轮又数回原来的条数；
    flap = 截到的条数最后没站住的次数。
    评论内容很重复时长图偶尔会拼错（重复拼进一段）、多数出几条，这时会多截一张；同一条动态这样 FLAP_LIMIT 次
    以后，这条就改回"连续两轮数到同样的条数才截图"的老办法，免得反复截。"""
    prev = rec.get("c")
    if not isinstance(prev, int):
        rec["c"] = comments
        return None  # 第一次记录这条的评论条数，只记录不截图
    hi = rec.get("hi")
    if not isinstance(hi, int) or hi <= prev:
        hi = None
        rec.pop("hi", None)
        rec.pop("bk", None)
    if comments > prev:
        rec["dec"] = 0
        rec.pop("bk", None)
        base = prev if hi is None else hi  # 已经截到过的条数
        if rec.get("inc") == comments:
            # 连续两轮数到一样：确认。上一轮多半已经截过了（base == comments），那就不用再截
            rec["c"] = comments
            rec.pop("inc", None)
            rec.pop("hi", None)
            if base > comments:
                rec["flap"] = rec.get("flap", 0) + 1  # 之前截到的更多条数没站住
            return base if comments > base else None
        rec["inc"] = comments
        if comments <= base or rec.get("flap", 0) >= FLAP_LIMIT:
            return None
        rec["hi"] = comments
        return base
    rec.pop("inc", None)
    if hi is not None:
        # 截过图之后又数回了原来的条数：可能这一轮偶尔少数了，连续两轮都这样才当作之前那次数多了
        rec["bk"] = rec.get("bk", 0) + 1
        if rec["bk"] >= 2:
            rec.pop("hi", None)
            rec.pop("bk", None)
            rec["flap"] = rec.get("flap", 0) + 1
    if comments < prev:
        # 评论变少：可能是真的删了，也可能是这一轮偶尔少数了一条。连续两轮都少才更新记录，
        # 否则下一轮数对了会被误当成"新评论"
        rec["dec"] = rec.get("dec", 0) + 1
        if rec["dec"] == 1:
            rec["dt"] = time.time()  # 第一次数到变少的时刻
        if rec["dec"] >= 2:

            first = datetime.datetime.fromtimestamp(rec.pop("dt", None) or time.time())
            log(f"评论变少：{rec.get('f', '?')} {rec_brief(rec)}（评论 {prev} → {comments} 条），"
                f"{first:%H:%M:%S} 第一次看到变少")
            rec["c"], rec["dec"] = comments, 0
    else:
        rec["dec"] = 0
        rec.pop("dt", None)
    return None


def _is_page_bg(img, x, y):
    if not (0 <= x < img.width and 0 <= y < img.height):
        return False
    r, g, b = img.getpixel((x, y))[:3]
    return min(r, g, b) >= 245 and max(r, g, b) - min(r, g, b) <= 6


def is_post_header(img, ln):
    """真正的动态发布人：名字两侧是页面白底，左边有头像。
    用来排除朋友圈封面上的名字（叠在照片上）等误识别"""
    cy = int((ln["y0"] + ln["y1"]) / 2)
    x0, x1 = int(ln["x0"]), int(ln["x1"])
    if not (_is_page_bg(img, x0 - 8, cy) and _is_page_bg(img, x1 + 12, cy)):
        return False
    # 头像在名字左边约 15~65 像素处，应是非白底的图片
    avatar = [not _is_page_bg(img, x0 - dx, int(ln["y0"]) + 8) for dx in (25, 40, 55)]
    return sum(avatar) >= 2


def find_more_buttons(img):
    """找每条动态时间行右侧的「••」按钮：浅灰(约242)圆角块，宽 30~60 像素、高 16~32，两侧是白底，里面有蓝点。
    返回 [(y_top, y_bottom, x_left, x_right)]。用像素找，不依赖 OCR（「刚刚」这种短字 OCR 容易漏）"""
    A = np.asarray(img.convert("RGB"), dtype=np.int16)
    R, G, B = A[:, :, 0], A[:, :, 1], A[:, :, 2]
    btn = (R >= 236) & (R <= 246) & (np.abs(R - G) <= 3) & (B - R >= 0) & (B - R <= 6)
    bg = (R >= 247) & (G >= 247) & (B >= 247)
    blue = (B >= 100) & (B - R >= 40) & (B - G >= 15)
    h, w = btn.shape
    x_from = int(w * 0.5)
    cands = []  # (y, xs, xe)：这一行有一段长 30~60、两侧是白底的浅灰块
    for y in range(h):
        row = btn[y, x_from:]
        if not row.any():
            continue
        d = np.diff(np.concatenate(([0], row.view(np.int8), [0])))
        starts, ends = np.where(d == 1)[0], np.where(d == -1)[0]
        for s0, e0 in zip(starts, ends):
            xs, xe = x_from + s0, x_from + e0 - 1
            if 26 <= xe - xs <= 64 and xs - 2 >= 0 and xe + 2 < w and bg[y, xs - 2] and bg[y, xe + 2]:
                cands.append((y, xs, xe))
    # 按位置把相邻的行聚成块（中间蓝点所在的几行会断开，圆角处起点略有偏差，都要容忍）
    groups = []
    for y, xs, xe in cands:
        for g in groups:
            if y - g["y1"] <= 7 and abs(xs - g["xs"]) <= 8 and abs(xe - g["xe"]) <= 8:
                g["y1"] = y
                break
        else:
            groups.append({"y0": y, "y1": y, "xs": xs, "xe": xe})
    found = []
    for g in groups:
        if 14 <= g["y1"] - g["y0"] <= 36 and blue[g["y0"]:g["y1"] + 1, g["xs"]:g["xe"] + 1].any():
            found.append((g["y0"], g["y1"], g["xs"], g["xe"]))
    found.sort()
    return found


def read_time_label(img, x0, y0, y1):
    """OCR 漏掉时间文字时，把那一小块放大 2 倍单独识别"""
    box = img.crop((max(0, int(x0) - 4), max(0, y0 - 2), min(img.width, int(x0) + 160), min(img.height, y1 + 2)))
    big = box.resize((box.width * 2, box.height * 2))
    try:
        result, _ = _ocr_engine()(np.array(big))
    except Exception:
        return ""
    return "".join(t for _, t, _ in (result or []))


def oldest_age(img, lines):
    """画面里最下面一条动态的发布时间（分钟）；读不出返回 None"""
    for y0, y1, _, _ in reversed(find_more_buttons(img)):
        cy = (y0 + y1) / 2
        for l in lines:
            if abs((l["y0"] + l["y1"]) / 2 - cy) < 14 and TIME_RE.search(l["text"]):
                a = parse_age(l["text"])
                if a:
                    return a[0]
    return None


def coverage_age(img, lines):
    """这张长图肯定看到了多少分钟以前：取最下面三条动态的发布时间里最小的一个。
    朋友圈是按时间排的，最下面三条都比上面的早；只信一条的话，万一那条的时间读错（1 读成 11）就会高估。
    读得出时间的不到两条返回 None"""
    ages = []
    for y0, y1, _, _ in reversed(find_more_buttons(img)):
        cy = (y0 + y1) / 2
        for l in lines:
            if abs((l["y0"] + l["y1"]) / 2 - cy) < 14 and TIME_RE.search(l["text"]):
                a = parse_age(l["text"])
                if a:
                    ages.append(a[0])
                    break
        if len(ages) >= 3:
            break
    return min(ages) if len(ages) >= 2 else None


def match_friend(text, targets):
    """名字匹配，容忍 OCR 读错个别字：长度相近且相似度 ≥ 80% 即算匹配"""
    t = normalize(text)
    if t in targets:
        return targets[t]
    best, best_r = None, 0.0
    for k, v in targets.items():
        if len(k) >= 3 and abs(len(k) - len(t)) <= 1:
            r = difflib.SequenceMatcher(None, k, t).ratio()
            if r > best_r:
                best, best_r = v, r
    return best if best_r >= 0.8 else None


def find_posts(img, lines):
    """返回 [dict(friend, box, fp, comments, complete)]，只包含正文完整出现在画面里的动态。
    box 包含点赞和评论区；comments 为 None 表示评论区被画面底部截断、本页不判断评论"""
    targets = {normalize(f): f for f in FRIENDS}
    posts = []
    find_posts.incomplete = 0  # 名单好友中，正文或评论区还没显示完整的动态数
    find_posts.reasons = []
    buttons = find_more_buttons(img)
    for i, ln in enumerate(lines):
        friend = match_friend(ln["text"], targets)
        if not friend:
            continue
        cy = int((ln["y0"] + ln["y1"]) / 2)
        if _is_box(img, int(ln["x0"]) - 6, cy):
            continue  # 名字出现在别人的点赞/评论区里，不是发布人
        if not is_post_header(img, ln):
            continue  # 封面上的名字等，不是动态
        end = None
        # 首选：名字下方第一个「••」按钮所在行就是这条动态的时间行
        btn = next((b for b in buttons if b[0] > ln["y1"]), None)
        if btn:
            by0, by1 = btn[0], btn[1]
            cy_b = (by0 + by1) / 2
            label = next((l["text"] for l in lines
                          if abs((l["y0"] + l["y1"]) / 2 - cy_b) < 14 and abs(l["x0"] - ln["x0"]) < 40
                          and TIME_RE.search(l["text"])), None)
            if label is None:
                label = read_time_label(img, ln["x0"], by0, by1)
            end = {"text": label, "x0": ln["x0"], "y0": by0, "y1": by1}
        else:
            # 兜底：按 OCR 找时间文字
            for nxt in lines[i + 1:]:
                if abs(nxt["x0"] - ln["x0"]) < 40 and TIME_RE.search(nxt["text"]) and len(nxt["text"]) <= 20:
                    end = nxt
                    break
        if end is None:
            find_posts.incomplete += 1  # 被画面底部截断，需要继续往下拼
            find_posts.reasons.append(f"{friend}：名字在长图 y={int(ln['y0'])}，下方找不到时间行"
                                      f"（长图高 {img.height}，找到的按钮 {len(buttons)} 个）")
            continue
        top = max(0, int(ln["y0"]) - 15)
        bottom = min(img.height, int(end["y1"]) + 15)
        comments = 0
        cb = comment_box(img, ln["x0"], end["y1"])
        if cb is None and img.height - int(end["y1"]) < COMMENT_BOX_GAP:
            # 长图在时间行下面没多远就结束了：评论区可能还在下面没拼进来，不能当成"没有评论"
            # （否则评论数会被记成 0，等评论区再完整出现时误报"评论更新"）
            cb = (img.height, img.height, False)
        if cb:
            b_top, b_bottom, complete = cb
            bottom = min(img.height, b_bottom + 12)
            comments = count_comments(img, lines, ln["x0"], b_top, b_bottom) if complete else None
            age = parse_age(end.get("text") or "")
            if not complete and age and age[0] >= WATCH_HOURS * 60:
                pass  # 超出监控时间范围的旧动态：评论区再长也不往下追，免得每轮都报"未显示完整"
            elif not complete:
                find_posts.incomplete += 1
                find_posts.reasons.append(f"{friend}：评论区 y={b_top}~{b_bottom} 未显示完整（长图高 {img.height}）")
        left = max(0, int(ln["x0"]) - 110)  # 留出头像，去掉主窗口左侧导航栏
        right = img.width - 24  # 去掉右侧滚动条
        fp, key = post_fingerprint(img, lines, friend, ln, end)
        posts.append({"friend": friend, "box": (left, top, right, bottom), "fp": fp, "key": key, "comments": comments,
                      "age": parse_age(end["text"])})
    return posts


EXPAND_FULL_TEXT = True
FULL_TEXT_TOP = 70       # 窗口最上面这么高是标题栏，这里面的不点
_expand_off = False      # 本轮点了「全文」没展开：这一轮剩下的就不点了


def has_full_text_link(lines, box):
    """长图里 box 这一块（一条动态的截图范围）还有没点开的「全文」"""
    l0, t0, r0, b0 = box
    return any(_norm_text(l["text"]) == "全文" and t0 <= l["y0"] and l["y1"] <= b0 and l0 <= l["x0"] <= r0
               for l in lines)


def full_text_links(img, lines):
    """这一帧里名单好友的动态（正文和评论区）中的「全文」链接，按从上到下返回 [(好友, 链接那一行)]"""
    targets = {normalize(f): f for f in FRIENDS}
    out = []
    for i, ln in enumerate(lines):
        friend = match_friend(ln["text"], targets)
        if not friend:
            continue
        cy = int((ln["y0"] + ln["y1"]) / 2)
        if _is_box(img, int(ln["x0"]) - 6, cy) or not is_post_header(img, ln):
            continue
        # 这条动态到下一个发布人（和名字左对齐、左边有头像）为止
        end = next((l["y0"] for l in lines[i + 1:]
                    # 正文头一两行左边也是这条的头像，会被当成发布人：跳过头像那么高
                    if l["y0"] > ln["y0"] + 60 and abs(l["x0"] - ln["x0"]) <= 6 and is_post_header(img, l)),
                   img.height)
        for l in lines[i + 1:]:
            if l["y0"] >= end:
                break
            if (_norm_text(l["text"]) == "全文" and -6 <= l["x0"] - ln["x0"] <= 40
                    and l["y0"] > FULL_TEXT_TOP and l["y1"] < img.height - 8):
                out.append((friend, l))
    out.sort(key=lambda x: x[1]["y0"])
    return out


def expand_full_text(hwnd, shot):
    """当前这一帧里名单好友的动态有「全文」就点开（一次点一个，点完重截、再找下一个），长图里换成展开后的画面"""
    global _expand_off
    # 游戏期间不额外点「全文」，保留折叠截图，之后按已有逻辑补拍。
    if not EXPAND_FULL_TEXT or _expand_off or (_watcher and _watcher.gaming):
        return
    for _ in range(4):


        h = shot.last_img.height
        links = []
        for f, gl in full_text_links(shot.canvas, shot.lines):
            fl = next((x for x in shot.last_lines if _norm_text(x["text"]) == "全文"
                       and abs(x["y0"] + shot.offset - gl["y0"]) < 8 and abs(x["x0"] - gl["x0"]) < 10), None)
            if (fl and fl["y0"] > FULL_TEXT_TOP and fl["y1"] < h - 8
                    and round((shot.offset + fl["y0"]) / 16) not in shot.tried):
                links.append((f, fl))
        if not links:
            return
        friend, l = links[0]
        shot.tried.add(round((shot.offset + l["y0"]) / 16))
        old = shot.last_img
        post_click(hwnd, int((l["x0"] + l["x1"]) / 2), int((l["y0"] + l["y1"]) / 2))
        time.sleep(0.6)
        new = repaint_until_full(hwnd, wait_stable(hwnd, capture(hwnd)))
        check_size(new, hwnd)
        new_lines = ocr_lines(new)
        if not on_moments_page(new_lines, new.height, new):
            raise UserActive("微信已不在朋友圈页面")
        y_from = max(FULL_TEXT_TOP, int(l["y0"]) - 4)
        # 「全文」上面的文字应该一行都没挪（按文字比，不按像素比：上面要是有视频/动图在播，像素本来就在变）
        above = [x for x in shot.last_lines if FULL_TEXT_TOP < x["y0"] and x["y1"] < y_from and x["score"] >= OCR_MIN_SCORE]

        # 其余行前后两次 OCR 读得有一两个字不一样（表情、漏字）也算没挪：同一高度、八成相同就行
        if above:
            last_y = max(x["y0"] for x in above)
            above = [x for x in above if x["y0"] < last_y - 4]

        def _same_line(x, y):
            if abs(y["y0"] - x["y0"]) >= 6:
                return False
            a, b = _norm_text(x["text"]), _norm_text(y["text"])
            return a == b or difflib.SequenceMatcher(None, a, b).ratio() >= 0.8

        same = sum(any(_same_line(x, y) for y in new_lines) for x in above)
        moved = bool(above) and same < 0.7 * len(above)
        still = any(_norm_text(x["text"]) == "全文" and abs(x["y0"] - l["y0"]) < 8 and abs(x["x0"] - l["x0"]) < 10
                    for x in new_lines)
        if moved:
            # 「全文」上面的画面也变了：不是在原地展开（画面被滚动了 / 打开了别的东西），不换长图
            _expand_off = True
            try:
                save_debug(old, "调试文件/debug_fulltext_before.png")
                save_debug(new, "调试文件/debug_fulltext_after.png")
            except Exception:
                pass
            log(f"警告：点了{friend}动态里的「全文」后，上面的画面也变了（不是原地展开），这一轮先不再点"
                "")
            return
        if still:
            _expand_off = True
            try:
                save_debug(old, "调试文件/debug_fulltext_before.png")
                save_debug(new, "调试文件/debug_fulltext_after.png")
            except Exception:
                pass
            log(f"警告：点了{friend}动态里的「全文」没展开，这一轮先不再点"
                "")
            return
        shot.replace_last(new, new_lines, y_from)
        log(f"  └ 点开了{friend}动态里的「全文」")


# ---------------- 拼接长图 ----------------
def content_bottom(a, b):
    """两帧底部完全相同的行是窗口边框等固定区域，返回内容区下边界"""
    A = np.asarray(a.convert("L"), dtype=np.int16)
    B = np.asarray(b.convert("L"), dtype=np.int16)
    x0 = feed_x0(A.shape[1])
    same = np.all(np.abs(A[:, x0:] - B[:, x0:]) <= 2, axis=1)
    bot = len(same)
    while bot > 0 and same[bot - 1]:
        bot -= 1
    return bot


def scroll_offset(prev_img, prev_lines, new_img, new_lines, bot, expected=None, MA=None, MB=None):
    """算出这一步内容实际向上移动了多少像素。
    先用两帧里相同的文字行对齐；没有文字时用像素块匹配兜底。失败返回 None"""
    votes = {}
    for a in prev_lines:
        ta = _norm_text(a["text"])
        if len(ta) < 2 or a["y1"] > bot - 4 or a["x0"] < feed_x0(prev_img.width) * 0.85:
            continue
        for b in new_lines:
            if _norm_text(b["text"]) == ta and abs(a["x0"] - b["x0"]) <= 4:
                d = int(round(a["y0"] - b["y0"]))
                if d > 5:
                    key = min(votes, key=lambda k: abs(k - d), default=None)
                    if key is not None and abs(key - d) <= 3:
                        votes[key] += 1
                    else:
                        votes[d] = 1
    A = np.asarray(prev_img.convert("L"), dtype=np.int16)
    B = np.asarray(new_img.convert("L"), dtype=np.int16)
    x0 = feed_x0(A.shape[1])
    cands = set(votes)
    if expected:
        cands.add(int(expected))
    # 像素候选：拿上一帧下部一段，在新帧里找所有吻合的位置（重复文字时可能有好几个）
    for band_h in (150, 80):
        band = A[max(0, bot - band_h - 10):max(0, bot - 10), x0:]
        if band.shape[0] < band_h or band.std() < 6:
            continue
        ds = list(range(10, bot - band_h - 10 - 70))
        diffs = [np.abs(B[bot - band_h - 10 - d:bot - 10 - d, x0:] - band).mean() for d in ds]
        for i in np.argsort(diffs)[:8]:
            if diffs[i] < 3:
                cands.add(ds[i])
    # 所有候选统一用【整段】重叠区的像素验证；重复文字会让几个候选都差不多吻合，这时取最接近平常每步滚动量的
    scroll_offset.robust = False
    scored = []
    for c in cands:
        d, diff = refine_offset(prev_img, new_img, bot, c, A=A, B=B, with_diff=True, MA=MA, MB=MB)
        if diff is not None:
            scored.append((diff, d))
    scroll_offset.best = None
    best = min(x[0] for x in scored) if scored else None
    if best is not None:
        scroll_offset.best = round(float(best), 2)
    if best is None or best > 4:
        bases = [int(expected)] if expected else []
        if scored:
            # 字很密的地方（比如一大片评论）微信可能滚到半像素位置，文字抗锯齿和上一帧略有不同，
            # 对准了也会有几的平均差。只要这个位置明显比左右偏几像素都吻合（尖锐的最低点），就算对上
            bd = min(scored)[1]
            nb = [v for v in (_overlap_diff(A, B, bot, x0, bd + k, MA, MB) for k in (-3, -2, 2, 3)) if v is not None]
            if best <= 15 and nb and min(nb) >= best * 1.6:
                return bd
            bases.append(bd)
        # 文字对出来的偏移也当候选：视频前后画面不一样时，上面"整段像素差最小"的位置可能被视频带偏好几像素；
        # 正在播放的视频被当成"在动的区域"排除后，也可能一个位置都没比成
        bases += [v for v in sorted(votes, key=lambda k: -votes[k])[:3] if v not in bases]
        # 重叠区里有一块前后画面不一样（视频滚到窗口边上从播放变成暂停封面、视频正在播放）：排除那块再试
        rc = []
        for base in bases:
            for k in (0, -1, 1, -2, 2, -3, 3):
                if base + k not in rc:
                    rc.append(base + k)
        r = _robust_offset(A, B, bot, x0, rc)
        if r:
            scroll_offset.robust = True
            return r
        return None  # 哪个位置都对不上
    close = sorted({d for diff, d in scored if diff <= best + 0.8})
    if expected and len(close) > 1:
        return min(close, key=lambda d: abs(d - expected))
    return min(scored)[1]


MOTION_BLOCK = 16


def change_mask(a, b):
    """两张同样大小的截图里变了的区域（按 16 像素的块、向四周多扩一块）；完全没变返回 None"""
    return _grow_blocks(np.abs(np.asarray(a.convert("L"), dtype=np.int16) -
                               np.asarray(b.convert("L"), dtype=np.int16)) > 12)


def _robust_offset(A, B, bot, x0, cands):
    """重叠区里有一小块前后画面不一样（视频滚到窗口边上从播放变成暂停封面、动图换帧）时的对齐：
    把变了的块排除后，其余部分在某个偏移逐像素几乎完全一致、而挪动 2~4 像素就明显对不上，才算对上。
    只试"平常每步滚多少"附近的几个偏移；重叠区太小（只剩"X小时前""••"这种每条动态都一样的东西）不算"""
    H = A.shape[0]
    for c in cands:
        y0 = c + 110   # 和 _overlap_diff 一样避开新帧顶部固定标题栏
        if c < 5 or bot - 5 - y0 < max(60, H // 4):
            continue
        a, b = A[y0:bot - 5, x0:], B[y0 - c:bot - 5 - c, x0:]
        m = _grow_blocks(np.abs(a - b) > 12)
        if m is None:
            m = np.zeros(a.shape, bool)
        masks = [(m, 0.35)]
        if m.any():
            # 视频是一整块矩形。只排除"差得多的小块"的话，视频里前后碰巧差不多的地方（比如暗的背景）还留着，
            # 带着一点点差别，会被当成没对准。所以再试一次：把这些小块的外框整个排除
            ys, xs = np.where(m)
            box = np.zeros(a.shape, bool)
            box[ys.min():ys.max() + 1, xs.min():xs.max() + 1] = True
            masks.append((box, 0.5))
        for m, limit in masks:
            if m.mean() > limit:
                continue  # 变的地方太多，不是"一小块"
            good = ~m
            if a[good].std() < 2:
                continue  # 剩下的几乎全是空白背景，比不出位置

            def diff_at(d):
                ya0 = y0 + 4  # 几个偏移都比同一段，结果才可比
                g = good[4:]
                return float(np.abs(A[ya0:bot - 5, x0:] - B[ya0 - d:bot - 5 - d, x0:])[g].mean())

            here = diff_at(c)
            nb = min(diff_at(c + k) for k in (-4, -3, -2, 2, 3, 4))
            if here <= 0.1 and nb >= max(0.25, here * 5):
                return c
    return None


def overlap_usable(img, d):
    """往下滚 d 像素后，这一帧还留在画面里的那一段（下一步要靠它和新画面对齐）里，
    除了正在播放的视频/动图，还有没有别的内容可比。没有的话这一步就该少滚一点。
    只在这一帧测到有东西在动时才判断；视频按整块矩形算（在动的块的外框）"""
    M = img.info.get("motion")
    if M is None:
        return True
    A = np.asarray(img.convert("L"), dtype=np.int16)
    x0 = feed_x0(A.shape[1])
    y0, y1 = int(d) + 110, A.shape[0] - 9
    if y1 - y0 < 40:
        return False
    m = M[y0:y1, x0:]
    if not m.any():
        return True
    ys, xs = np.where(m)
    good = np.ones(m.shape, bool)
    good[ys.min():ys.max() + 1, xs.min():xs.max() + 1] = False
    if good.sum() < good.size * 0.3:
        return False
    return bool(A[y0:y1, x0:][good].std() >= 6)


def _grow_blocks(ch):
    """把逐像素的"变了"标记扩成 16 像素的块、再向四周多扩一块；一个都没变返回 None"""
    if not ch.any():
        return None
    h, w = ch.shape
    s = MOTION_BLOCK
    H, W = -(-h // s), -(-w // s)
    pad = np.zeros((H * s, W * s), bool)
    pad[:h, :w] = ch
    blk = pad.reshape(H, s, W, s).any(axis=(1, 3))
    grow = blk.copy()  # 向四周多扩一块，盖住边缘
    grow[1:] |= blk[:-1]
    grow[:-1] |= blk[1:]
    grow[:, 1:] |= blk[:, :-1]
    grow[:, :-1] |= blk[:, 1:]
    return np.repeat(np.repeat(grow, s, 0), s, 1)[:h, :w]


def motion_mask(img):
    """画面里"自己在动"的区域（自动播放的视频、动图）：同一位置隔 0.4 秒再截一张，变了的块就是。
    结果缓存在 img.info 里；没有在动的区域返回 None"""
    if "motion" in img.info:
        return img.info["motion"]
    m = None
    hwnd = _guard_hwnd
    if hwnd:
        try:
            time.sleep(0.4)
            b = capture(hwnd)
            if b.size == img.size:
                m = change_mask(img, b)
                if m is not None and m.mean() > 0.25:
                    # 变化的面积太大：不是视频/动图，而是画面还在滚动或重画。不能把这些都排除掉——
                    # 否则只剩空白背景可比，哪个位置都"对得上"，反而拼错
                    m = None
        except Exception:
            m = None
    img.info["motion"] = m
    return m


SETTLE_FIRST = 0.35   # 滚动后先等这么久再开始看画面停没停
SETTLE_POLL = 0.2     # 之后每隔这么久截一张比较


def scroll_and_capture(hwnd, prev):
    """往下滚一步并截图。不再固定等 WAIT_AFTER_SCROLL 秒：每隔 0.2 秒截一张，
    连续两张一样（或者只剩一小块视频/动图在动）就说明滚动停稳了，马上用。
    这两张顺便算出"在动的区域"，motion_mask 不用再额外等 0.4 秒。
    最多等 WAIT_AFTER_SCROLL + 0.4 秒（和以前一样），微信没理会滚轮时交给主循环原来的重试逻辑"""
    if SCROLL_METHOD == "key":
        post_key(hwnd, win32con.VK_NEXT)
    else:
        post_wheel(hwnd, -_step_notches)
    t0 = time.time()
    time.sleep(SETTLE_FIRST)
    ensure_restored(hwnd)
    a = capture(hwnd)
    while True:
        time.sleep(SETTLE_POLL)
        ensure_restored(hwnd)
        b = capture(hwnd)
        elapsed = time.time() - t0
        if elapsed >= WAIT_AFTER_SCROLL + 0.4:
            break  # 等够了旧版的时间，照旧处理（motion_mask 之后会自己再测）
        if b.size != a.size or is_blank(b):
            a = b
            continue
        if prev is not None and prev.size == b.size and nearly_same(prev, b):
            a = b
            continue  # 还没开始滚（微信还没处理滚轮消息）：继续等
        if change_mask(a, b) is None:
            b.info["motion"] = None  # 两张完全一样：停稳了，也没有在动的东西
            return b
        # 还有地方在变：可能是新露出来的图片正在加载/淡入，也可能是视频。都继续等，
        # 不能提前把它当"视频"排除——那样下一步正好要靠这块重叠区对齐，会对不上
        a = b
    if is_blank(b) or b.height < 300:
        b = capture_ready(hwnd)
    return b


def _diff_region(A, B, ya0, ya1, d, x0, MA=None, MB=None):
    """上一帧 A 的 [ya0, ya1) 行和新帧 B 偏移 d 后的对应行比较，平均像素差；在动的区域不算"""
    da = np.abs(A[ya0:ya1, x0:] - B[ya0 - d:ya1 - d, x0:])
    if MA is None and MB is None:
        return float(da.mean())
    bad = np.zeros(da.shape, bool)
    if MA is not None:
        bad |= MA[ya0:ya1, x0:]
    if MB is not None:
        bad |= MB[ya0 - d:ya1 - d, x0:]
    good = ~bad
    if good.sum() < good.size * 0.3:
        return None  # 大半都在动，没法比
    if A[ya0:ya1, x0:][good].std() < 6:
        return None  # 剩下能比的几乎全是空白背景，比不出位置
    return float(da[good].mean())


def _overlap_diff(A, B, bot, x0, d, MA=None, MB=None):
    """偏移 d 时两帧重叠区的平均像素差（和 refine_offset 同样的比较范围）"""
    y0 = d + 110
    if d < 1 or bot - 5 - y0 < 40:
        return None
    return _diff_region(A, B, y0, bot - 5, d, x0, MA, MB)


def refine_offset(prev_img, new_img, bot, d0, radius=10, A=None, B=None, with_diff=False, MA=None, MB=None):
    """OCR 文字框的位置有几像素误差，在 d0 附近逐像素比对【整段】重叠区，取最吻合的偏移"""
    if A is None:
        A = np.asarray(prev_img.convert("L"), dtype=np.int16)
    if B is None:
        B = np.asarray(new_img.convert("L"), dtype=np.int16)
    x0 = feed_x0(A.shape[1])
    best, best_d = None, d0
    for d in range(max(1, d0 - radius), d0 + radius + 1):
        y0 = d + 110   # 避开新帧顶部固定标题栏
        if bot - 5 - y0 < 40:
            continue
        diff = _diff_region(A, B, y0, bot - 5, d, x0, MA, MB)
        if diff is not None and (best is None or diff < best):
            best, best_d = diff, d
    return (best_d, best) if with_diff else best_d


class LongShot:
    """把一帧帧截图拼成一张长图，并把每帧的 OCR 结果换算到长图坐标"""

    def __init__(self, img, lines):
        motion_mask(img)  # 趁画面还停在这一帧，先记下哪里在动（之后滚走了就测不了了）
        self.canvas = img.copy()
        self.lines = [dict(l) for l in lines]
        self.last_img, self.last_lines = img, lines
        self.offset = 0          # 当前帧第 0 行在长图里的 y
        self.bottom = img.height  # 长图中已拼好内容的下边界
        self.steps = []          # 之前每步实际滚动的像素，用来判断"平常每步滚多少"
        self.tried = set()       # 这张长图里已经点过的「全文」（按长图 y 记，免得点不开时反复点）

    def replace_last(self, img, lines, y_from):
        """当前这一帧从 y_from 往下变了（点开了「全文」）：长图里这一段换成新画面"""
        y_c = self.offset + y_from
        canvas = Image.new("RGB", (img.width, self.offset + img.height), (250, 250, 250))
        canvas.paste(self.canvas.crop((0, 0, img.width, y_c)), (0, 0))
        canvas.paste(img.crop((0, y_from, img.width, img.height)), (0, y_c))
        self.canvas = canvas
        kept = [l for l in self.lines if l["y1"] < y_c]
        kept += [dict(l, y0=l["y0"] + self.offset, y1=l["y1"] + self.offset) for l in lines if l["y0"] >= y_from]
        kept.sort(key=lambda l: (l["y0"], l["x0"]))
        self.lines = kept
        motion_mask(img)
        self.last_img, self.last_lines = img, lines

    def add(self, img, lines):
        """拼接新的一帧；返回 False 表示到底了或无法对齐"""
        self.at_end = False
        if same_image(img, self.last_img):
            self.at_end = True  # 已经滚到底
            return False
        self.size_change = None
        if img.size != self.last_img.size:
            # 窗口大小变了（调整了窗口、屏幕缩放变了、息屏唤醒后 Windows 重新排了窗口），前后两帧没法拼
            self.size_change = (self.last_img.size, img.size)
            scroll_offset.best = None
            return False
        MA, MB = motion_mask(self.last_img), motion_mask(img)
        if MA is not None or MB is not None:
            A = np.asarray(self.last_img.convert("L"), dtype=np.int16)
            B = np.asarray(img.convert("L"), dtype=np.int16)
            still = _diff_region(A, B, 60, A.shape[0], 0, 0, MA, MB)
            if still is not None and still < 0.5:
                self.at_end = True  # 除了在播放的视频/动图，画面没动 = 这次没滚动（或到底了）
                return False
        bot = content_bottom(self.last_img, img) - 4  # 避开窗口底边的阴影/抗锯齿行
        expected = sorted(self.steps)[len(self.steps) // 2] if self.steps else None
        if getattr(self, "expect", None):
            expected = self.expect  # 主循环按"这一步滚了几格"算好的，比"以前每步的中位数"准（每步格数会变）
        d = scroll_offset(self.last_img, self.last_lines, img, lines, bot, expected, MA, MB)
        if not d:
            return False
        if scroll_offset.robust:
            log(f"  └ 第 {len(self.steps) + 1} 步重叠区里有一块画面前后不一样（多半是视频滚到窗口边上暂停了），"
                f"排除那块后对上了")
        self.steps.append(d)
        prev_bottom = self.offset + bot          # 上一帧有效内容在长图中的下边界
        self.offset += d
        cut = prev_bottom - self.offset          # 新帧中从这一行开始是新内容
        new_h = self.offset + img.height
        canvas = Image.new("RGB", (img.width, new_h), (250, 250, 250))
        canvas.paste(self.canvas.crop((0, 0, img.width, prev_bottom)), (0, 0))
        canvas.paste(img.crop((0, cut, img.width, img.height)), (0, prev_bottom))
        self.canvas = canvas
        # 合并文字行：丢掉旧帧里被底边切到的行，加入新帧中的行（去重）
        kept = [l for l in self.lines if l["y1"] < prev_bottom - 3]
        for l in lines:
            if l["y0"] < cut - 60:
                continue  # 新帧上部（含固定标题栏）早已拼进长图
            g = dict(l, y0=l["y0"] + self.offset, y1=l["y1"] + self.offset)
            t = _norm_text(g["text"])
            if any(_norm_text(k["text"]) == t and abs(k["y0"] - g["y0"]) < 10 and abs(k["x0"] - g["x0"]) < 10
                   for k in kept):
                continue
            if g["y0"] < prev_bottom - 3 and any(abs(k["y0"] - g["y0"]) < 8 and abs(k["x0"] - g["x0"]) < 30
                                                 for k in kept):
                continue  # 重叠区里同一位置已有识别结果
            kept.append(g)
        kept.sort(key=lambda l: (l["y0"], l["x0"]))
        self.lines = kept
        self.last_img, self.last_lines = img, lines
        return True


def locate_in_canvas(canvas, frame):
    """新帧在已拼好的长图里的位置（新帧第 0 行对应长图的 y）；找不到返回 None。
    用来发现「朋友圈自己跳回了上面」"""
    if canvas.width != frame.width:
        return None
    C = np.asarray(canvas.convert("L"), dtype=np.int16)
    F = np.asarray(frame.convert("L"), dtype=np.int16)
    x0 = feed_x0(F.shape[1])
    bh = 120
    found = []
    for top in (200, 350, 500):  # 避开顶部固定标题栏，取新帧中间的几段
        if top + bh > F.shape[0]:
            continue
        band = F[top:top + bh, x0:]
        if band.std() < 6:
            continue  # 一片空白，没法定位
        n = C.shape[0] - bh
        if n <= 0:
            return None
        diffs = np.array([np.abs(C[y:y + bh, x0:] - band).mean() for y in range(n)])
        by = int(diffs.argmin())
        if diffs[by] >= 3:
            continue
        # 必须是唯一吻合的位置：重复的文字（比如一大片一样的评论）会有好几处都差不多吻合，这时不能乱认
        others = np.concatenate((diffs[:max(0, by - 40)], diffs[by + 40:]))
        if others.size and others.min() < diffs[by] + 4:
            continue
        found.append(by - top)
    if not found:
        return None
    # 几段都定位到了的话，位置要一致
    if max(found) - min(found) > 3:
        return None
    return found[0]


def fast_forward(hwnd, shot, pos):
    """朋友圈跳回了上面：一边往下滚一边定位，快到原位置时改成一格一格滚，直到能和上一帧对齐。
    返回是否追回成功"""
    per_notch = (sorted(shot.steps)[len(shot.steps) // 2] / _step_notches) if shot.steps else 90
    misses = 0  # 连续几次定位不到 / 没往下走
    for _ in range(MAX_SCAN_STEPS * 2):
        gap = shot.offset - pos
        # 离原位置还远就大步滚；快到了（或者暂时定位不到）就一格一格滚，免得一下滚过头
        notches = 1 if misses else max(1, min(_step_notches, int(gap / max(per_notch, 1)) - 1))
        post_wheel(hwnd, -notches)
        time.sleep(WAIT_AFTER_SCROLL)
        img = wait_stable(hwnd, capture_ready(hwnd), tries=2, wait=0.5)
        check_size(img, hwnd)
        lines = ocr_lines(img)
        if not on_moments_page(lines, img.height, img):
            raise UserActive("微信已不在朋友圈页面")
        if shot.add(img, lines):
            return True
        if shot.at_end:  # 和上一帧一模一样 = 正好回到了原位置
            shot.at_end = False
            return True
        new_pos = locate_in_canvas(shot.canvas, img)
        if new_pos is None or new_pos <= pos:
            # 定位不到（比如正好在一大片重复评论里）或者没往下走：一格一格再试几次
            misses += 1
            if misses > 6:
                return False
            if new_pos is None:
                pos += int(per_notch)  # 按一格估算当前位置
            continue
        if new_pos > shot.offset + 20:
            return False  # 滚过了原位置（中间没能对齐），放弃快进
        misses = 0
        pos = new_pos
    return False


# ---------------- 主流程 ----------------
def get_window_or_none():
    hwnd = find_window()
    if not hwnd:
        log(f"没找到「{WINDOW_TITLE}」窗口，请在微信里打开朋友圈")
        return None
    return hwnd


def keep_awake(on):
    """阻止 / 恢复系统自动睡眠。只影响"无人操作自动睡眠"，你手动点睡眠、合上笔记本盖子仍会睡眠；
    不阻止屏幕熄灭。脚本进程结束（包括直接关掉窗口）时系统会自动解除"""
    ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
    try:
        flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0)
        ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(flags))
    except Exception:
        pass


def set_priority(low):
    """游戏时把本脚本降到最低 CPU 优先级，平时略低于正常"""
    try:
        cls = win32process.IDLE_PRIORITY_CLASS if low else win32process.BELOW_NORMAL_PRIORITY_CLASS
        win32process.SetPriorityClass(win32api.GetCurrentProcess(), cls)
    except Exception:
        pass


def is_gaming_now(exe=None):
    """前台是不是游戏/全屏程序（锁屏界面、系统截图工具不算）"""
    exe = (foreground_exe() if exe is None else exe or "").lower()
    if exe in LOCK_SCREEN_PROCESSES or exe in NOT_GAME_PROCESSES:
        return False
    return bool(exe and exe in [p.lower() for p in GAME_PROCESSES]) or \
        bool(DETECT_FULLSCREEN and foreground_is_fullscreen())


_last_display = None


def display_info():
    """返回主显示器的缩放、显卡和显示器标识。"""
    try:
        mon = win32api.MonitorFromPoint((0, 0), 1)
        dx, dy = ctypes.c_uint(), ctypes.c_uint()
        ctypes.windll.shcore.GetDpiForMonitor(mon.handle, 0, ctypes.byref(dx), ctypes.byref(dy))
        name = win32api.GetMonitorInfo(mon)["Device"]
        i = 0
        while True:
            d = win32api.EnumDisplayDevices(None, i)
            if d.DeviceName == name:
                try:
                    mid = win32api.EnumDisplayDevices(name, 0).DeviceID
                except Exception:
                    mid = ""
                return round(dx.value * 100 / 96), d.DeviceString, mid
            i += 1
    except Exception:
        return None


def log_display_change():
    """屏幕缩放或驱动显卡变了就记一行，方便查"息屏后缩放会变"的原因"""
    global _last_display
    cur = display_info()
    if cur and _last_display and cur != _last_display:
        log(f"屏幕设置变了：缩放 {_last_display[0]}% → {cur[0]}%，显卡 {_last_display[1]} → {cur[1]}"
            f"（显示器 {cur[2]}）")
    if cur:
        _last_display = cur


ERROR_DETAIL_FILE = "调试文件/出错详情.txt"


def _save_error_detail():
    """把刚出的错的完整出错位置（哪个文件第几行）追加到 调试文件/出错详情.txt；日志里只有一行摘要，不够查原因"""
    try:
        import traceback
        os.makedirs("调试文件", exist_ok=True)
        text = f"===== {datetime.datetime.now():%Y-%m-%d %H:%M:%S} =====\n{traceback.format_exc()}\n"
        old = ""
        if os.path.exists(ERROR_DETAIL_FILE):
            with open(ERROR_DETAIL_FILE, "r", encoding="utf-8", errors="replace") as f:
                old = f.read()[-100000:]  # 只留最近的一部分，文件不会越积越大
        with open(ERROR_DETAIL_FILE, "w", encoding="utf-8") as f:
            f.write(old + text)
    except Exception:
        pass


def check_once(state, save_existing=False):
    """检查一轮。出了意料之外的错：先把完整的出错位置记下来，再照常往上抛（由调用的地方记日志、下轮重试）"""
    try:
        _check_once(state, save_existing)
    except Exception:
        _save_error_detail()
        raise


def _check_once(state, save_existing=False):
    log_display_change()
    hwnd = get_window_or_none()
    if not hwnd:
        return
    global _guard_hwnd, _user_active
    fg = win32gui.GetForegroundWindow()
    fg_pid = window_pid(fg) if fg and win32gui.IsWindowVisible(fg) else 0
    if fg == hwnd or (fg_pid and fg_pid == window_pid(hwnd)):
        log("你正在使用微信，本轮跳过")
        return
    exe = foreground_exe()
    locked = bool(exe and exe.lower() in LOCK_SCREEN_PROCESSES)
    gaming = is_gaming_now(exe)
    if gaming and not GAME_MODE:
        log(f"游戏/全屏程序（{exe or '未知'}）在前台，本轮跳过")
        return
    global _elevated_skip
    if foreground_elevated():


        if _elevated_skip != exe:
            log(f"最前面是以管理员身份运行的程序（{exe or '未知'}），点刷新后微信要是跳出来焦点切不回去，"
                "先不查；它不在最前面了就自动恢复")
            _elevated_skip = exe
        time.sleep(ELEVATED_WAIT_SEC)
        return
    if _elevated_skip is not None:
        log("管理员程序不在最前面了，恢复检查")
        _elevated_skip = None
    if locked:
        log("电脑处于锁屏状态，照常检查")
    if gaming and not refresh_click_safe(state):
        # 在挪动 / 还原窗口之前就判断，避免无效轮次也打断游戏。
        log("游戏期间刷新有抢焦点风险，保持微信窗口原状，退出全屏后重试")
        return
    if gaming:
        log(f"游戏/全屏程序（{exe or '未知'}）在前台，静默检查：不切换页面、低优先级运行")
    # 微信不是最前面的窗口 = 你没在用它（最小化或被其他窗口挡在后面都算），允许自动切换页面
    idle = not gaming
    global _watcher
    _guard_hwnd = hwnd
    _user_active = False
    watcher = _watcher = FocusWatcher(hwnd)
    watcher.gaming = gaming
    watcher.start()
    try:
        set_priority(low=gaming)
        set_ocr_speed(fast=not gaming)
        guard()
        with renderable(hwnd):
            _check(hwnd, state, save_existing, idle, quiet=gaming)
    except UserActive as e:
        log(f"{e}，本轮中止（已停止所有滚动/点击）")
        save_state(state)
    except RoundAbort as e:
        log(str(e))
    finally:
        watcher.stop_evt.set()
        watcher.join(1)
        _watcher = None
        set_priority(low=False)
        _guard_hwnd = None
        _user_active = False
        if watcher.steals:
            log(f"本轮微信自行激活 {watcher.steals} 次，未能切回 {watcher.fails} 次")
        if watcher.user_opens:
            log("检测到你打开微信，已让出操作")


def _check(hwnd, state, save_existing, idle=False, quiet=False):
    # 安全检查：主窗口不在朋友圈页面（比如你正在聊天）就跳过本轮，避免误点
    probe = capture(hwnd)
    for _ in range(3):  # 刚从最小化还原时界面可能还没画好，稍等重截
        if not is_blank(probe):
            break
        time.sleep(2)
        probe = capture(hwnd)
    refreshed = False
    if is_blank(probe):
        # 只在独立朋友圈窗口里盲点刷新：主窗口画面空白时看不出它是不是停在朋友圈页面
        status, img = recover_blank(hwnd, state, quiet, allow_refresh=_standalone)
        if status == "fail":
            log("截图是空白（微信界面没画出来；重新还原窗口、多等一会儿、点刷新都没用），本轮跳过" + blank_failed())
            return
        probe, refreshed = img, status == "refreshed"
        log(f"开始时朋友圈画面是空白（屏幕关着时微信偶尔不画界面），"
            f"{'点了刷新后' if refreshed else '多等了一会儿'}画面恢复了")
    if probe.width < 300 or probe.height < 300:
        log(f"朋友圈窗口没能从最小化还原（截图只有 {probe.width}x{probe.height}），本轮跳过。"
            "可以点一下任务栏里的朋友圈窗口再最小化，或者让它放在其他窗口后面而不是最小化")
        return
    # 独立朋友圈窗口永远是朋友圈页面，不用为了判断这个把整张图识别一遍（省 1 秒）
    if not _standalone and not on_moments_page(ocr_lines(probe), probe.height, probe):
        if not AUTO_SWITCH:
            log("微信当前不在朋友圈页面，本轮跳过（点开左侧「朋友圈」后放着即可）")
            return
        if SWITCH_ONLY_WHEN_IDLE and not idle:
            log("微信不在朋友圈页面，游戏期间不自动切换，本轮跳过（玩游戏前把微信停在朋友圈即可）")
            return
        if not switch_to_moments(hwnd):
            return
    if not refreshed and not refresh(hwnd, state, quiet=quiet):
        need = refresh_clicks_needed(state)
        if (state.get(rk("refresh_stats")) or [0, 0])[1]:
            log("游戏期间：最近点刷新时微信跳到过最前面，为了不打扰游戏先不查，本轮跳过"
                f"（不在游戏时再顺利查 {need} 轮就自动恢复；想马上恢复可运行一次 --test-focus）")
        else:
            log("游戏期间：还没确认点刷新是否安全（会不会让微信跳出来），本轮跳过"
                f"（不在游戏时再查 {need} 轮就能确认；也可运行一次 --test-focus）")
        return

    first_run = not state["initialized"]
    new_count = 0
    # 先往下看约 SCROLL_PAGES 屏，拼成长图；如果底部还有名单好友的动态（或评论区）没显示完整，
    # 再继续往下追，最多 FOLLOW_MAX_STEPS 步
    img = capture_ready(hwnd, need_post=True)  # 刷新后朋友圈要重新加载，等它加载出来
    check_size(img, hwnd)
    # 第一屏常常被一条多图动态占满、看不到「••」按钮，这是正常的。
    # 不要用滚轮"催"它：在顶部往上滚会触发下拉刷新，后面会把画面拽回顶部
    if is_blank(img):
        img = capture_ready(hwnd, tries=6, wait=2)
    if is_blank(img):
        try:
            save_debug(img, "调试文件/debug_blank.png")
        except Exception:
            pass
        log(f"刷新后朋友圈一直是空白（截图 {img.width}x{img.height}），本轮跳过"
            + blank_failed())
        return
    shot = LongShot(img, ocr_lines(img))
    base_steps = max(1, int(SCROLL_PAGES * 1.8))
    steps = 0
    restarts = 0
    scale_restarts = 0   # 本轮因为屏幕缩放变了、从头重新拼的次数（最多两次）
    blank_refreshes = 0  # 本轮因为画面空白点刷新、从头重看的次数（最多一次）
    global _step_notches
    _step_notches = WHEEL_NOTCHES  # 每轮从默认格数开始，上一轮偶尔对不齐不会让以后一直慢慢滚
    scan_t0 = time.time()
    streak = 0  # 连续顺利拼上的步数
    notch_px = []  # 实测每滚一格画面走多少像素
    # 这一轮要看到多早：隔一阵完整看一遍（WATCH_HOURS 小时），其余是快查（只看到还在跟踪的动态那么早）
    target = WATCH_HOURS * 60 if first_run else scan_target(state, now_minutes())
    quick = target < WATCH_HOURS * 60
    min_steps = min(base_steps, QUICK_MIN_STEPS) if quick else base_steps
    global _expand_off
    _expand_off = False
    while True:
        expand_full_text(hwnd, shot)  # 名单好友的动态有「全文」就先点开，截图里是完整的
        posts = find_posts(shot.canvas, shot.lines)
        if steps >= MAX_SCAN_STEPS:
            break
        if steps >= min_steps:
            oldest = oldest_age(shot.canvas, shot.lines)
            old_enough = oldest is not None and oldest >= WATCH_HOURS * 60
            if quick and not old_enough:
                # 快查：最下面三条动态都比 target 早才算看够了（和 mark_missing 判断"还在不在"用的是同一个量）
                cov = coverage_age(shot.canvas, shot.lines)
                old_enough = cov is not None and cov >= target
            if old_enough and (find_posts.incomplete == 0 or steps >= min_steps + FOLLOW_MAX_STEPS):
                break
        wait_refresh_quiet()
        # 这一帧下半截如果只有一条正在播放的视频：按平常的格数滚，留在画面里用来对齐的那段就全是视频
        # （下一帧里它多半变成了暂停的封面，对不上）。这种时候这一步少滚几格，让重叠区里带上视频上面的内容
        eased = None
        per = sorted(notch_px)[len(notch_px) // 2] if notch_px and SCROLL_METHOD == "wheel" else None
        if per and _step_notches > 1:
            n = next((k for k in range(_step_notches, 0, -1) if overlap_usable(shot.last_img, k * per)),
                     _step_notches)
            if n < _step_notches:
                log(f"  └ 第 {steps + 1} 步：照常滚 {_step_notches} 格的话，用来对齐的那段画面里只有正在播放的视频，"
                    f"这一步改滚 {n} 格")
                eased, _step_notches = _step_notches, n
        # 告诉拼接：这一步大概会走多少像素（滚的格数 × 实测每格像素），对齐时拿它当候选位置
        shot.expect = int(round(per * _step_notches)) if per else None
        img = scroll_and_capture(hwnd, shot.last_img)  # 画面一停稳就截；空白（在加载更多）会多等一下
        check_size(img, hwnd)
        if not is_blank(img) and blank_tail(img) >= PARTIAL_TAIL:
            img = repaint_until_full(hwnd, img)
        if is_blank(img):
            # 屏幕外的朋友圈窗口偶尔会整个停止绘制（一直是纯色；实测只在电脑待机、屏幕关着时出现）：
            # 先最小化再在屏幕外还原、多等一会儿；还原后滚动位置可能跳回上面，下面的对齐补救会快进追回原位置。
            # 还不行就点刷新、从头重新看（每轮最多一次）
            try:
                save_debug(img, "调试文件/debug_blank_scroll.png")
            except Exception:
                pass
            status, img = recover_blank(hwnd, state, quiet, allow_refresh=blank_refreshes < 1)
            if status == "ok":
                log(f"  └ 第 {steps + 1} 步滚动后画面空白，重新还原窗口、等了一会儿后画面恢复了")
            elif status == "refreshed":
                blank_refreshes += 1
                log(f"  └ 第 {steps + 1} 步滚动后画面空白（屏幕关着时微信偶尔不画界面），点了刷新、从头重新看，"
                    "画面恢复了")
                check_size(img, hwnd)
                shot = LongShot(img, ocr_lines(img))
                steps = 0
                continue
            else:
                tried = "多等、点刷新" if blank_refreshes < 1 else "多等"
                log(f"往下滚动后画面一直是空白（重新还原窗口也没用，{tried}也不行；"
                    "画面空白），停止往下看" + blank_failed())
                posts = find_posts(shot.canvas, shot.lines)
                break
        lines = ocr_lines(img)
        if not on_moments_page(lines, img.height, img):
            raise UserActive("微信已不在朋友圈页面")
        direct = shot.add(img, lines)
        sc = getattr(shot, "size_change", None) if not direct else None
        if not direct and scale_restarts < 2 and (sc or stale_scale(img) or stale_scale(shot.last_img)):

            # 这不是对不齐，等微信按新比例画好，再回顶部从头拼；不占用下面"对不齐时从头再拼一次"的机会
            scale_restarts += 1
            why = (f"屏幕缩放变了，朋友圈窗口从 {sc[0][0]}x{sc[0][1]} 变成 {sc[1][0]}x{sc[1][1]}" if sc
                   else "截到的画面只画了左上角（屏幕缩放刚变）")
            settle_scale(hwnd, img, why)
            log("  └ 回到顶部按新的屏幕比例从头重新拼")
            if _standalone and not quiet:
                refresh(hwnd, state)
            else:
                scroll_to_top(hwnd)
            img = capture_ready(hwnd, need_post=True)
            check_size(img, hwnd)
            shot = LongShot(img, ocr_lines(img))
            steps = 0
            streak = 0
            continue
        if not direct:
            ok = False
            streak = -1
            # 画面几乎没变（只有动图之类在动）= 这次微信没理会滚轮，不是对不齐：先重滚，别急着回顶部
            if shot.at_end or nearly_same(shot.last_img, img):
                # 画面完全没变：可能真的到底了，也可能微信这次没理会后台滚轮。多等一会儿再滚两次确认
                for _ in range(2):
                    time.sleep(1)
                    img = scroll_and_capture(hwnd, shot.last_img)
                    check_size(img, hwnd)
                    lines = ocr_lines(img)
                    if not on_moments_page(lines, img.height, img):
                        raise UserActive("微信已不在朋友圈页面")
                    if shot.add(img, lines):
                        ok = True
                        break
                    if not (shot.at_end or nearly_same(shot.last_img, img)):
                        break  # 画面动了但对不上，交给下面的对齐补救
                if not ok and (shot.at_end or nearly_same(shot.last_img, img)):
                    shot.at_end = True  # 重滚了还是没动：按"到底/不响应"处理，不回顶部重拼
                    if steps == 0:
                        log("往下滚动画面没有任何变化：微信这次没响应后台滚轮，本轮只检查了第一屏")
                    else:
                        log(f"往下滚动画面不再变化，已经到底（滚了 {steps} 步）")
            if not ok and not shot.at_end:
                fail_img = img
                fail_best = getattr(scroll_offset, "best", None)
                # ⓪ 朋友圈自己跳回了上面（比如微信自己最小化、被重新还原后滚动位置被重置）：往下快进追回去
                pos = locate_in_canvas(shot.canvas, img)
                if pos is not None and pos < shot.offset - 20:
                    log(f"朋友圈自己跳回了上面（现在在长图 y={pos}，原来在 y={shot.offset}），往下快进追回原位置")
                    shot.expect = None  # 快进时每次滚的格数不一样，不按固定步长猜
                    ok = fast_forward(hwnd, shot, pos)
                    if ok:
                        log("  └ 已追回原位置，继续往下拼接")
                    img = shot.last_img
                    jumped = True
                else:
                    jumped = False
                    # ① 先不滚动：可能是截图时还在滚动动画/图片加载中，等画面稳定后重截再对一次
                    try:
                        save_debug(shot.last_img, "调试文件/debug_recover_prev.png")
                    except Exception:
                        pass
                    img = repaint_until_full(hwnd, wait_stable(hwnd, capture(hwnd)))
                    lines = ocr_lines(img)
                    if not on_moments_page(lines, img.height, img):
                        raise UserActive("微信已不在朋友圈页面")
                    ok = shot.add(img, lines)
                    if ok:
                        log(f"  └ 第 {steps + 1} 步没直接对上（最佳像素差 {fail_best}），等画面稳定后重截对上了")
                # ② 还不行，多半是一步滚得太多、重叠太少：往回滚一格再试。
                #    最多滚回（刚才往下滚的格数 - 1）格，保证不会退到上一帧上面去
                back = 0
                back_imgs = []
                while not ok and not jumped and back < _step_notches - 1:
                    post_wheel(hwnd, 1)
                    back += 1
                    if per:
                        shot.expect = int(round(per * (_step_notches - back)))  # 现在离上一帧只剩这么多格
                    time.sleep(WAIT_AFTER_SCROLL)
                    img = repaint_until_full(hwnd, wait_stable(hwnd, capture(hwnd), tries=2, wait=0.5))
                    back_imgs.append(img)
                    lines = ocr_lines(img)
                    if not on_moments_page(lines, img.height, img):
                        raise UserActive("微信已不在朋友圈页面")
                    if shot.add(img, lines):
                        ok = True
                        _step_notches = max(1, _step_notches - back)
                        log(f"  └ 第 {steps + 1} 步没直接对上（最佳像素差 {fail_best}），往回滚 {back} 格后对上了"
                            f"（先改成每步 {_step_notches} 格，顺利后逐步加回）")
                        try:
                            save_debug(fail_img, "调试文件/debug_recover_new.png")
                        except Exception:
                            pass
                if not ok:
                    try:
                        save_debug(shot.last_img, "调试文件/debug_align_prev.png")
                        save_debug(fail_img, "调试文件/debug_align_new.png")
                        for bi, b_img in enumerate(back_imgs, 1):  # 往回滚 1、2、3 格时的画面，查原因用
                            save_debug(b_img, f"调试文件/debug_align_back{bi}.png")
                    except Exception:
                        pass
                    sc = getattr(shot, "size_change", None)
                    if sc:
                        log(f"  └ 朋友圈窗口大小变了（{sc[0][0]}x{sc[0][1]} → {sc[1][0]}x{sc[1][1]}），"
                            "前后两帧没法拼")
                    else:
                        log(f"  └ 对齐诊断：每步 {_step_notches} 格，最佳像素差 "
                            f"{getattr(scroll_offset, 'best', None)}（≤4 才算对上）")
                    if restarts < 1:
                        # 多半是第一帧截早了（微信还没加载完），后面画面变了对不上：回到顶部重新拼一次
                        restarts += 1
                        # 重来时每步只滚 2 格：相邻两帧重叠一大半，比一条视频高得多，重叠区不会再被一条视频占满；
                        # 顺利几步后照常逐步加回 4 格
                        _step_notches = min(_step_notches, 2)
                        streak = 0
                        log("无法对齐前后两帧，回到顶部重新拼接"
                            f"（这次先每步滚 {_step_notches} 格）")
                        if _standalone and not quiet:
                            refresh(hwnd, state)  # 用刷新按钮回到顶部，不用滚轮往上滚
                        else:
                            scroll_to_top(hwnd)
                        img = capture_ready(hwnd, need_post=True)
                        check_size(img, hwnd)
                        shot = LongShot(img, ocr_lines(img))
                        steps = 0
                        continue
                    log("无法对齐前后两帧，停止往下拼接")
            if not ok:
                posts = find_posts(shot.canvas, shot.lines)
                break
        if direct and SCROLL_METHOD == "wheel" and shot.steps:
            notch_px.append(shot.steps[-1] / _step_notches)
        if eased is not None and direct:
            _step_notches = eased  # 只是这一步少滚，过了视频就恢复
        steps += 1
        streak += 1
        if streak >= 3 and _step_notches < WHEEL_NOTCHES:
            # 对不齐时减少的每步格数，连续几步顺利后逐步加回来，不然整轮剩下的都一格一格慢慢滚
            _step_notches += 1
            streak = 0
    log(f"扫描了 {steps} 步（{f'快查到 {target} 分钟前，' if quick else ''}长图高 {shot.canvas.height}，"
        f"滚动截图用了 {time.time() - scan_t0:.0f} 秒），认出名单好友的动态 {len(posts)} 条")
    global _last_debug_canvas
    if DEBUG_SCREENSHOTS and not quiet and time.monotonic() - _last_debug_canvas >= DEBUG_CANVAS_INTERVAL:
        try:
            save_debug(shot.canvas, "调试文件/debug_last_canvas.png", compress_level=1)
            _last_debug_canvas = time.monotonic()
        except OSError:
            pass
    if find_posts.incomplete:
        log(f"有 {find_posts.incomplete} 条名单好友的动态超出追踪范围未完整显示，下轮再试"
            f"（滚了 {steps} 步，窗口 {img.width}x{img.height}）")
        for r in find_posts.reasons:
            log("  └ " + r)
        try:
            save_debug(shot.canvas, "调试文件/debug_incomplete.png")
            log("  └ 当时的长图仅在开启调试截图时保存")
        except Exception:
            pass

    now = now_minutes()
    last = state.get("last_round")
    # 第一次见到、且发布时间在"上一轮检查之后"（留 15 分钟余量）的，才算新动态；
    # 很早以前发的、只是这次才滚进扫描范围的旧动态，只记录不截图
    fresh_limit = (now - last + 15) if last else None
    used = set()
    for post in posts:
        friend, box, fp, comments, age = post["friend"], post["box"], post["fp"], post["comments"], post["age"]
        folder = os.path.join(OUT_DIR, friend)
        now_dt = datetime.datetime.now()
        recs = state["posts"].setdefault(fp, [])
        match_fp, match = find_record(state, post, now, used)
        if match is None:
            rec = {"t": (now - age[0]) if age else now, "g": age[1] if age else 1440, "c": comments,
                   "f": friend, "k": post["key"], "fs": now, "ls": now}  # fs/ls = 第一次/最后一次看到
            recs.append(rec)
            used.add((fp, len(recs) - 1))
            is_new = (not first_run) and fresh_limit is not None and \
                ((age[0] <= fresh_limit) if age else len(recs) == 1)
            if first_run and save_existing:
                is_new = True
            if not is_new:
                continue
            os.makedirs(folder, exist_ok=True)
            path = shot_path(folder, now_dt)
            shot.canvas.crop(box).save(path)
            new_count += 1
            log(f"新动态：{friend} → {path}")
            if has_full_text_link(shot.lines, box):
                rec["fold"] = 1  # 截图里还有没点开的「全文」：之后点开了就补拍一张完整的
            continue
        used.add((match_fp, match))
        rec = state["posts"][match_fp][match]
        rec.setdefault("f", friend)
        rec.setdefault("k", post["key"])
        rec["ls"] = now
        rec.pop("miss", None)
        if rec.pop("gone", None):
            log(f"动态又出现了：{friend} {rec_brief(rec)}")
        if age:
            rec["g"] = max(rec["g"], age[1])
        folded = has_full_text_link(shot.lines, box)
        # 已见过的动态：检查是否有新评论
        base = comment_change(rec, comments) if comments is not None else None  # None = 评论区没显示完整
        if base is not None:
            os.makedirs(folder, exist_ok=True)
            path = shot_path(folder, now_dt, "_评论更新")
            shot.canvas.crop(box).save(path)
            new_count += 1
            log(f"评论更新：{friend}（评论 {base} → {comments} 条）→ {path}")
            if folded:
                rec["fold"] = 1
            else:
                rec.pop("fold", None)
        elif rec.get("fold") and not folded and comments is not None:

            os.makedirs(folder, exist_ok=True)
            path = shot_path(folder, now_dt, "_展开全文")
            shot.canvas.crop(box).save(path)
            new_count += 1
            rec.pop("fold", None)
            log(f"补拍完整截图：{friend} {rec_brief(rec)}（上次截图时「全文」还没点开）→ {path}")

    # 之前跟踪着的动态这一轮没找到：连续两轮都没找到、而且它肯定在这次看过的范围里，才算不见了
    if not first_run:
        for rec, dup in mark_missing(state, used, now, coverage_age(shot.canvas, shot.lines)):
            if dup:
                log(f"  └ {rec.get('f')} 有一条旧记录没再对上 {rec_brief(rec)}，"
                    "多半是同一条动态这次文字读得不一样、重新登记了一份，不算消失")
            else:
                how = f"连续 {GONE_ROUNDS} 轮没找到" if GONE_ROUNDS > 1 else "这一轮没找到"
                log(f"动态不见了：{rec.get('f')} {rec_brief(rec)}，{how}，"
                    "可能删了或者设成了不可见")

    state["last_round"] = now
    if not quick:
        state["last_full"] = now  # 这一轮是完整看的；之后 FULL_SCAN_EVERY_MIN 分钟内都只快查
    if first_run:
        state["initialized"] = True
        if not save_existing:
            log("首次运行：已记录当前已有动态，之后只截新发布的")
    save_state(state)
    if not _standalone:
        end_img = capture(hwnd)
        if on_moments_page(ocr_lines(end_img), end_img.height, end_img):
            scroll_to_top(hwnd)  # 只有确认还在朋友圈页面才回到顶部
    # 独立朋友圈窗口不用滚回顶部：下一轮点刷新时会自动回到顶部
    log(f"本轮完成，新截图 {new_count} 张")


def self_test():
    hwnd = get_window_or_none()
    if not hwnd:
        return
    if win32gui.IsIconic(hwnd):
        print("微信当前是最小化的，将在屏幕外临时还原后测试")
    with renderable(hwnd):
        _self_test(hwnd)


def _self_test(hwnd):
    probe = capture(hwnd)
    if not is_blank(probe) and not on_moments_page(ocr_lines(probe), probe.height, probe):
        print("微信当前不在朋友圈页面，测试自动切换…")
        print("✓ 自动切换成功" if switch_to_moments(hwnd) else "✗ 自动切换失败")
    before = capture(hwnd)
    save_debug(before, "调试文件/debug_before.png")
    if is_blank(before):
        print("✗ 后台截图是空白，说明此版本微信不支持后台截图。")
        return
    print("✓ 后台截图正常 → 调试文件/debug_before.png")
    scroll_down_one_page(hwnd)
    after = capture(hwnd)
    save_debug(after, "调试文件/debug_after.png")
    if same_image(before, after):
        other = "key" if SCROLL_METHOD == "wheel" else "wheel"
        print(f"✗ 后台滚动（{SCROLL_METHOD}）没生效。把 SCROLL_METHOD 改成 \"{other}\" 再试。")
    else:
        print(f"✓ 后台滚动（{SCROLL_METHOD}）有效 → 调试文件/debug_after.png")
    scroll_to_top(hwnd)
    lines = ocr_lines(before)
    print(f"OCR 识别到 {len(lines)} 行文字，前 15 行：")
    for l in lines[:15]:
        print("   ", l["text"])


def test_focus(state):
    """确认点击刷新按钮会不会让微信抢焦点（跳到最前面）"""
    global _guard_hwnd, _user_active, _watcher
    hwnd = get_window_or_none()
    if not hwnd:
        return
    print("测试中：请保持当前窗口在最前面，不要点微信（约 30 秒）……")
    _guard_hwnd, _user_active = hwnd, False
    watcher = _watcher = FocusWatcher(hwnd)
    watcher.start()
    try:
        with renderable(hwnd):
            img = capture(hwnd)
            if not on_moments_page(ocr_lines(img), img.height, img):
                print("请先把微信停在朋友圈页面再测试")
                return
            # 重新测试：清掉以前累计的记录（以前偶尔一次抢焦点不该让这次干净的测试也判不安全）
            state[rk("refresh_stats")] = [0, 0]
            state.pop(rk("refresh_last_steal"), None)
            for i in range(3):
                refresh(hwnd, state)
                print(f"  第 {i + 1} 次点刷新：{'微信抢了焦点（已切回）' if watcher.steals else '没有抢焦点'}")
    except UserActive:
        print("检测到你点了微信，测试中止")
        return
    finally:
        watcher.stop_evt.set()
        watcher.join(1)
        _watcher, _guard_hwnd, _user_active = None, None, False
    save_state(state)
    if refresh_click_safe(state):
        print("✓ 点刷新不会让微信跳出来：游戏时会正常静默检查")
    else:
        print("✗ 点刷新会让微信抢焦点：游戏时将跳过检查（避免打扰游戏）")


def calibrate(state):
    hwnd = find_window()
    if not hwnd:
        sys.exit(f"没找到「{WINDOW_TITLE}」窗口，请先在微信里打开朋友圈")
    if win32gui.IsIconic(hwnd):
        sys.exit("校准时请先把微信窗口打开（不要最小化）")
    input("让朋友圈窗口露出来，把鼠标移到顶部【刷新】按钮上（别点击），然后回到这里按回车…")
    sx, sy = win32api.GetCursorPos()
    cx, cy = win32gui.ScreenToClient(hwnd, (sx, sy))
    w, h = client_size(hwnd)
    if not (0 <= cx < w and 0 <= cy < h):
        sys.exit("鼠标不在朋友圈窗口里，请重试")
    state[rk("refresh_client_pos")] = [cx, cy]
    # 按钮在窗口右半边就按"离右边缘多远"定位，左半边就按左边定位（窗口宽度变化时都能点准）
    state[rk("refresh_from_right")] = (w - cx) if cx > w / 2 else None
    state[rk("refresh_stats")] = [0, 0]  # 位置变了，点刷新是否安全需要重新确认
    state.pop(rk("refresh_last_steal"), None)
    save_state(state)
    print(f"已保存刷新按钮位置（窗口内坐标 {cx}, {cy}）。窗口可以移动/被遮挡，但别大幅改变大小。")


def main():
    os.chdir(os.path.dirname(os.path.abspath(sys.executable if FROZEN else __file__)))
    os.makedirs("调试文件", exist_ok=True)  # 排查问题用的截图都放这里，主文件夹保持清爽
    ap = argparse.ArgumentParser(description="微信朋友圈指定好友新动态自动截图（后台版）")
    ap.add_argument("--calibrate", action="store_true", help="校准刷新按钮位置")
    ap.add_argument("--test", action="store_true", help="自检后台截图/滚动/OCR")
    ap.add_argument("--once", action="store_true", help="只检查一次")
    ap.add_argument("--test-focus", action="store_true", help="测试点刷新会不会让微信抢焦点")
    ap.add_argument("--save-existing", action="store_true", help="首次运行时也截取已有动态")
    args = ap.parse_args()

    if not (args.test or args.calibrate or args.test_focus):
        try:
            with open("设置.json", encoding="utf-8-sig") as f:
                config = json.load(f)
            names = config.get("friends") if isinstance(config, dict) else None
            if not isinstance(names, list) or not names or not all(valid_friend(n) for n in names):
                raise ValueError("请在窗口版的设置中添加有效好友")
        except (OSError, ValueError) as exc:
            sys.exit(f"无法加载本地名单，请先运行 moments_app.py 配置好友。{exc}")
        FRIENDS[:] = names
        global INTERVAL_MIN
        interval = config.get("interval_min")
        if type(interval) is int and 1 <= interval <= 60:
            INTERVAL_MIN = interval
    set_dpi_aware()
    state = load_state()

    if args.test:
        global DEBUG_SCREENSHOTS
        DEBUG_SCREENSHOTS = True
        self_test()
        return
    if args.calibrate:
        calibrate(state)
        return
    if args.test_focus:
        test_focus(state)
        return

    # 只允许同时运行一份：两份同时滚动/点击同一个朋友圈窗口会互相干扰（跳回顶部、对不齐）
    global _instance_mutex
    _instance_mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\wechat_moments_watcher")
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        print("朋友圈监控已经在运行了（另一个窗口里），不用再开一份。这个窗口可以关掉。", flush=True)
        if FROZEN or not sys.stdin or not sys.stdin.isatty():
            time.sleep(8)
        return
    pace = f"每 {INTERVAL_MIN} 分钟一次" if INTERVAL_MIN > 0 else f"一轮查完歇 {REST_SEC:g} 秒接着查"
    log(f"低干扰模式：OCR 平时 {OCR_THREADS_FAST} 线程、全屏 {OCR_THREADS} 线程，不模拟系统输入")
    log(f"开始后台监控：{', '.join(FRIENDS)}，{pace}（Ctrl+C 退出）")
    di = display_info()
    if di:
        log(f"当前屏幕：缩放 {di[0]}%，显卡 {di[1]}")
    if KEEP_AWAKE and not args.once:
        keep_awake(True)
        log("运行期间已阻止电脑自动睡眠（屏幕仍会照常熄灭），脚本停止后自动恢复")
    global _blank_fail, _blank_retry_left
    retrying = False  # 这一轮是不是"上一轮画面空白没查完"之后马上补的那一轮
    try:
        while True:
            round_start = time.time()
            _blank_fail = False
            _blank_retry_left = 0 if (retrying or args.once) else 1
            try:
                check_once(state, args.save_existing)
            except KeyboardInterrupt:
                return
            except Exception as e:
                log(f"出错：{e!r}，下轮重试（完整的出错位置记在 {ERROR_DETAIL_FILE}）")
            if args.once:
                return
            try:
                if _blank_fail and _blank_retry_left > 0:
                    retrying = True
                    time.sleep(BLANK_RETRY_SEC)
                    continue
                retrying = False
                # 间隔从【这一轮开始】算起，不是做完再等满：一轮本身要一两分钟，不然实际间隔会变成 3+2 分钟
                time.sleep(max(REST_SEC, round_start + INTERVAL_MIN * 60 - time.time()))
                # 打游戏期间拉长间隔：每 GAME_INTERVAL_MIN 分钟才查一次（游戏关了马上恢复正常间隔）
                while time.time() < round_start + GAME_INTERVAL_MIN * 60 and is_gaming_now():
                    time.sleep(min(30.0, max(1.0, round_start + GAME_INTERVAL_MIN * 60 - time.time())))
            except KeyboardInterrupt:
                return
    finally:
        keep_awake(False)


if __name__ == "__main__":
    main()
