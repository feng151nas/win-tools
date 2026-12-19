# -*- coding: utf-8 -*-
"""剪贴板记录面板（单文件桌面程序）

功能：
  1. 常驻后台，每 0.4 秒看一次系统剪贴板，凡是你复制的东西自动记下来：
       - 文字：原样记录
       - 文件（资源管理器里复制的文件/文件夹）：记录成路径文本（一行一个路径）
       - 图片：存成 PNG（放「剪贴板图片」目录），最多保留 30 张，超了自动删最旧的
  2. 记录存在硬盘（剪贴板记录.jsonl），关程序、开关机都不丢；文字/文件路径永不自动清，
     只有你手动「删除选中」或「清空全部」才会删
  3. 面板里可搜索；双击（或 Enter）把那条内容复制回剪贴板，去目标位置 Ctrl+V 粘贴
  4. 默认开启「开机自动启动」（面板右上角勾选框可关）

依赖：Pillow（图片用），其余全是标准库 + Windows 自带 DLL
运行：双击「启动.bat」或「剪贴板记录面板.exe」；--minimized 最小化启动；--selftest 后端自检
"""

import ctypes
import io
import json
import os
import queue
import re
import secrets
import sys
import threading
import time
import traceback
from ctypes import wintypes

import tkinter as tk
from tkinter import ttk, messagebox
from tkinter import font as tkfont

from PIL import Image, ImageGrab

APP_NAME = "剪贴板记录面板"
SELF_RUN_NAME = "剪贴板记录面板"

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DATA_PATH = os.path.join(BASE_DIR, "剪贴板记录.jsonl")
IMG_DIR = os.path.join(BASE_DIR, "剪贴板图片")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPROVED_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"

MAX_IMAGES = 30        # 图片最多保留张数，超了自动删最旧的
MAX_SHOW = 800         # 列表最多显示条数（存储不受限，搜索可找全部）
POLL_INTERVAL = 0.4
GMEM_MOVEABLE = 0x0002

CF_UNICODETEXT = 13
CF_HDROP = 15
CF_DIB = 8
CF_DIBV5 = 17

try:
    import winreg
except ImportError:
    winreg = None

# --------------------------------------------------------------------------
# Win32 剪贴板 API（ctypes，无额外依赖）
# --------------------------------------------------------------------------

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
shell32 = ctypes.windll.shell32

user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL
user32.CloseClipboard.restype = wintypes.BOOL
user32.EmptyClipboard.restype = wintypes.BOOL
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = wintypes.HANDLE
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.SetClipboardData.restype = wintypes.HANDLE
user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HANDLE
kernel32.GlobalLock.argtypes = [wintypes.HANDLE]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wintypes.HANDLE]
kernel32.GlobalUnlock.restype = wintypes.BOOL
shell32.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
shell32.DragQueryFileW.restype = wintypes.UINT


class ClipboardBusy(Exception):
    """剪贴板正被别的程序占用，稍后重试。"""


def _open_clipboard(retries=8, delay=0.03):
    for _ in range(retries):
        if user32.OpenClipboard(None):
            return True
        time.sleep(delay)
    return False


def get_clipboard_text():
    if not _open_clipboard():
        raise ClipboardBusy()
    try:
        h = user32.GetClipboardData(CF_UNICODETEXT)
        if not h:
            return ""
        p = kernel32.GlobalLock(h)
        if not p:
            return ""
        try:
            return ctypes.wstring_at(p)
        finally:
            kernel32.GlobalUnlock(h)
    finally:
        user32.CloseClipboard()


def get_clipboard_files():
    if not _open_clipboard():
        raise ClipboardBusy()
    try:
        h = user32.GetClipboardData(CF_HDROP)
        if not h:
            return []
        count = shell32.DragQueryFileW(h, 0xFFFFFFFF, None, 0)
        files = []
        for i in range(count):
            n = shell32.DragQueryFileW(h, i, None, 0)
            buf = ctypes.create_unicode_buffer(n + 1)
            shell32.DragQueryFileW(h, i, buf, n + 1)
            files.append(buf.value)
        return files
    finally:
        user32.CloseClipboard()


def _set_clipboard_bytes(fmt, data):
    if not _open_clipboard():
        return False
    try:
        user32.EmptyClipboard()
        h = kernel32.GlobalAlloc(GMEM_MOVEABLE, max(1, len(data)))
        if not h:
            return False
        p = kernel32.GlobalLock(h)
        if not p:
            return False
        ctypes.memmove(p, data, len(data))
        kernel32.GlobalUnlock(h)
        if not user32.SetClipboardData(fmt, h):
            return False
        return True
    finally:
        user32.CloseClipboard()


def set_clipboard_text(text):
    if text is None:
        return False
    return _set_clipboard_bytes(CF_UNICODETEXT, (text + "\0").encode("utf-16-le"))


def _image_to_dib(img):
    """PIL Image → CF_DIB 字节流（24bpp BMP 去掉 14 字节文件头）。"""
    if img.mode == "RGBA":
        bg = Image.new("RGB", img.size, (255, 255, 255))
        bg.paste(img, mask=img.split()[3])
        img = bg
    elif img.mode != "RGB":
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, "BMP")
    return buf.getvalue()[14:]


def set_clipboard_image(path):
    try:
        img = Image.open(path)
        img.load()
        return _set_clipboard_bytes(CF_DIB, _image_to_dib(img))
    except Exception:
        return False


def read_clipboard():
    """读当前剪贴板，返回 ("text", str) / ("files", [paths]) / ("image", PIL.Image) / None。
    剪贴板被占用时抛 ClipboardBusy（调用方不要推进序号，下一轮重试）。"""
    try:
        if user32.IsClipboardFormatAvailable(CF_HDROP):
            files = get_clipboard_files()
            return ("files", files) if files else None
        if user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            t = get_clipboard_text()
            if t and t.strip():
                return ("text", t)
            return None
        if user32.IsClipboardFormatAvailable(CF_DIB) or user32.IsClipboardFormatAvailable(CF_DIBV5):
            try:
                got = ImageGrab.grabclipboard()
            except OSError:
                raise ClipboardBusy()
            if isinstance(got, Image.Image):
                return ("image", got)
            if isinstance(got, list):
                return ("files", [str(x) for x in got])
            return None
        return None
    except ClipboardBusy:
        raise
    except Exception:
        return None


# --------------------------------------------------------------------------
# 数据层：记录（最新在前）+ jsonl 落盘
# --------------------------------------------------------------------------

LOCK = threading.RLock()
RECORDS = []          # list[dict]，index 0 是最新
STOP_EVENT = threading.Event()
GUI_EVENTS = queue.Queue(maxsize=2000)
SKIP_SEQ = [0]        # 程序自己写入剪贴板后的序列号，watcher 跳过它
WATCHER_ERROR = [""]


def new_record_id():
    return secrets.token_hex(6)


def load_config():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def load_records():
    global RECORDS
    recs = []
    if os.path.exists(DATA_PATH):
        try:
            with open(DATA_PATH, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    if isinstance(r, dict) and r.get("id") and r.get("type") in ("text", "image"):
                        recs.append(r)
        except Exception:
            pass
    recs.reverse()  # 文件是旧→新，内存里最新在前
    RECORDS = recs


def _write_all_records_unlocked():
    tmp = DATA_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for r in reversed(RECORDS):  # 旧→新
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(tmp, DATA_PATH)


def rewrite_records():
    with LOCK:
        _write_all_records_unlocked()


def _remove_image_file(rec):
    try:
        os.remove(os.path.join(IMG_DIR, rec.get("file", "")))
    except OSError:
        pass


def make_text_record(text, src="text"):
    return {
        "id": new_record_id(), "ts": time.time(),
        "time": time.strftime("%m-%d %H:%M:%S"),
        "type": "text", "src": src, "text": text,
    }


def make_image_record(img):
    os.makedirs(IMG_DIR, exist_ok=True)
    rid = new_record_id()
    fname = f"{time.strftime('%Y%m%d_%H%M%S')}_{rid}.png"
    img.save(os.path.join(IMG_DIR, fname), "PNG")
    return {
        "id": rid, "ts": time.time(),
        "time": time.strftime("%m-%d %H:%M:%S"),
        "type": "image", "file": fname,
        "w": img.width, "h": img.height,
    }


def add_record(rec):
    """插入内存 + 追加落盘；图片超上限自动删最旧的。返回被清掉的图片记录列表。"""
    removed = []
    with LOCK:
        RECORDS.insert(0, rec)
        with open(DATA_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if rec.get("type") == "image":
            imgs = [r for r in RECORDS if r.get("type") == "image"]
            if len(imgs) > MAX_IMAGES:
                for r in imgs[MAX_IMAGES:]:  # 列表尾部是更旧的
                    RECORDS.remove(r)
                    removed.append(r)
                for r in removed:
                    _remove_image_file(r)
                _write_all_records_unlocked()
    return removed


def record_type_text(rec):
    if rec.get("type") == "image":
        return "图片"
    if rec.get("src") == "file":
        return "文件"
    return "文字"


def record_preview(rec):
    if rec.get("type") == "image":
        return f"[图片] {rec.get('w', '?')}×{rec.get('h', '?')}"
    t = rec.get("text", "") or ""
    t = t.replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ⏎ ")
    t = re.sub(r"[ \t\u3000]+", " ", t).strip()
    tag = "[文件] " if rec.get("src") == "file" else ""
    if len(t) > 160:
        t = t[:160] + "…"
    return tag + t


# --------------------------------------------------------------------------
# 开机自启（HKCU\Run）
# --------------------------------------------------------------------------

def _pythonw_exe():
    exe = sys.executable
    w = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return w if os.path.exists(w) else exe


def self_autostart_command():
    if getattr(sys, "frozen", False):
        return f'"{os.path.abspath(sys.executable)}" --minimized'
    return f'"{_pythonw_exe()}" "{os.path.abspath(__file__)}" --minimized'


def self_autostart_exists():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, SELF_RUN_NAME)
        return True
    except OSError:
        return False


def set_self_autostart(enable):
    if enable:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, SELF_RUN_NAME, 0, winreg.REG_SZ, self_autostart_command())
        try:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, APPROVED_RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
                winreg.SetValueEx(k, SELF_RUN_NAME, 0, winreg.REG_BINARY, bytes([0x02]) + b"\x00" * 11)
        except OSError:
            pass
    else:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, SELF_RUN_NAME)
        except OSError:
            pass
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, APPROVED_RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, SELF_RUN_NAME)
        except OSError:
            pass


# --------------------------------------------------------------------------
# 后台监听线程：剪贴板序列号变了才读内容
# --------------------------------------------------------------------------

def watcher_loop():
    last_seq = user32.GetClipboardSequenceNumber()
    while not STOP_EVENT.is_set():
        STOP_EVENT.wait(POLL_INTERVAL)
        if STOP_EVENT.is_set():
            break
        try:
            seq = user32.GetClipboardSequenceNumber()
            if seq == last_seq:
                continue
            if seq == SKIP_SEQ[0]:
                last_seq = seq
                continue
            try:
                got = read_clipboard()
            except ClipboardBusy:
                continue  # 不推进序号，下一轮再读
            last_seq = seq
            if not got:
                continue
            typ, payload = got
            if typ == "text":
                rec = make_text_record(payload, "text")
            elif typ == "files":
                rec = make_text_record("\r\n".join(payload), "file")
            elif typ == "image":
                rec = make_image_record(payload)
            else:
                continue
            removed = add_record(rec)
            try:
                GUI_EVENTS.put_nowait(("new", rec, removed))
            except Exception:
                pass
        except Exception as e:
            WATCHER_ERROR[0] = repr(e)


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------

def _setup_fonts(root):
    for nm, size in (("TkDefaultFont", 10), ("TkTextFont", 10), ("TkHeadingFont", 10)):
        try:
            tkfont.nametofont(nm).configure(family="Microsoft YaHei UI", size=size)
        except Exception:
            pass
    try:
        st = ttk.Style(root)
        st.configure("Treeview", rowheight=26)
    except Exception:
        pass


class ClipboardPanel:
    def __init__(self, root):
        self.root = root
        root.title(APP_NAME)
        root.geometry("700x700")
        root.minsize(340, 230)
        _setup_fonts(root)

        cfg = load_config()
        try:
            alpha = float(cfg.get("alpha", 0.88))
        except (TypeError, ValueError):
            alpha = 0.88
        self.alpha = min(1.0, max(0.35, alpha))
        self.topmost = bool(cfg.get("topmost", True))
        self._alpha_save_job = None
        self._wrap_w = 0
        self._tree_w = 0
        self._search_after = None
        self._flash_job = None

        self._build_ui()
        try:
            self.root.attributes("-alpha", self.alpha)
            self.root.attributes("-topmost", self.topmost)
        except Exception:
            pass
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._refresh_tree()
        self.root.after(200, self._poll)

    # ---------------- 界面 ----------------

    def _build_ui(self):
        top = ttk.Frame(self.root, padding=(12, 8, 12, 0))
        top.pack(fill="x")
        ttk.Label(top, text=APP_NAME, font=("Microsoft YaHei UI", 13, "bold")).pack(side="left")

        # 透明度滑块（右上角）
        self.lbl_alpha = ttk.Label(top, text=f"{int(round(self.alpha * 100))}%", width=4)
        self.lbl_alpha.pack(side="right")
        self.scale_alpha = ttk.Scale(top, from_=35, to=100, orient="horizontal", length=90,
                                     command=self._on_alpha_move)
        self.scale_alpha.set(self.alpha * 100)
        self.scale_alpha.pack(side="right", padx=(4, 2))
        ttk.Label(top, text="透明").pack(side="right")

        bar = ttk.Frame(self.root, padding=(12, 6, 12, 4))
        bar.pack(fill="x")
        ttk.Label(bar, text="搜索").pack(side="left")
        self.var_search = tk.StringVar()
        ent = ttk.Entry(bar, textvariable=self.var_search)
        ent.pack(side="left", fill="x", expand=True, padx=(4, 8))
        self.var_search.trace_add("write", lambda *a: self._schedule_search_refresh())
        self.lbl_count = ttk.Label(bar, text="")
        self.lbl_count.pack(side="right")

        body = ttk.Frame(self.root, padding=(12, 0))
        body.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(body, columns=("time", "type", "content"), show="headings", selectmode="browse")
        self.tree.heading("time", text="时间")
        self.tree.heading("type", text="类型")
        self.tree.heading("content", text="内容（双击 = 复制回剪贴板）")
        self.tree.column("time", width=96, minwidth=84, anchor="center", stretch=False)
        self.tree.column("type", width=44, minwidth=38, anchor="center", stretch=False)
        self.tree.column("content", width=440, minwidth=100, anchor="w", stretch=True)
        sb = ttk.Scrollbar(body, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", lambda e: self.cmd_copy_selected())
        self.tree.bind("<Return>", lambda e: self.cmd_copy_selected())
        self.tree.bind("<Delete>", lambda e: self.cmd_delete_selected())

        btns = ttk.Frame(self.root, padding=(12, 6, 12, 0))
        btns.pack(fill="x")
        ttk.Button(btns, text="复制选中", command=self.cmd_copy_selected).pack(side="left")
        ttk.Button(btns, text="删除选中", command=self.cmd_delete_selected).pack(side="left", padx=6)
        ttk.Button(btns, text="清空全部…", command=self.cmd_clear_all).pack(side="left")

        opts = ttk.Frame(self.root, padding=(12, 6, 12, 0))
        opts.pack(fill="x")
        self.var_topmost = tk.BooleanVar(value=self.topmost)
        ttk.Checkbutton(opts, text="窗口置顶", variable=self.var_topmost,
                        command=self.cmd_toggle_topmost).pack(side="left")
        self.var_autostart = tk.BooleanVar(value=self_autostart_exists())
        ttk.Checkbutton(opts, text="开机自动启动", variable=self.var_autostart,
                        command=self.cmd_toggle_autostart).pack(side="left", padx=(14, 0))

        self.lbl_status = ttk.Label(self.root, text="", padding=(12, 4, 12, 8), foreground="#556",
                                    wraplength=600, justify="left")
        self.lbl_status.pack(fill="x")
        self.root.bind("<Configure>", self._on_root_configure)

    def _on_root_configure(self, e):
        if e.widget is not self.root:
            return
        w = max(120, e.width - 30)
        if abs(w - self._wrap_w) > 4:
            self._wrap_w = w
            try:
                self.lbl_status.configure(wraplength=w)
            except tk.TclError:
                pass
        # 窗口缩小时让「内容」列跟着收窄，避免被裁掉
        tw = self.tree.winfo_width()
        if tw > 60 and abs(tw - self._tree_w) > 4:
            self._tree_w = tw
            try:
                self.tree.column("content", width=max(80, tw - 96 - 44 - 4))
            except tk.TclError:
                pass

    # ---------------- 列表渲染 ----------------

    def _search_blob(self, rec):
        if rec.get("type") == "image":
            return record_preview(rec).lower()
        return (rec.get("text") or "").lower()

    def _schedule_search_refresh(self):
        if self._search_after:
            try:
                self.root.after_cancel(self._search_after)
            except Exception:
                pass
        self._search_after = self.root.after(150, self._refresh_tree)

    def _refresh_tree(self):
        self._search_after = None
        kw = self.var_search.get().strip().lower()
        tv = self.tree
        tv.delete(*tv.get_children())
        with LOCK:
            recs = list(RECORDS)
        shown = 0
        for r in recs:
            if kw and kw not in self._search_blob(r):
                continue
            if shown >= MAX_SHOW:
                break
            tv.insert("", "end", iid=r["id"],
                      values=(r.get("time", ""), record_type_text(r), record_preview(r)))
            shown += 1
        self._update_status()

    def _base_status(self):
        with LOCK:
            total = len(RECORDS)
            n_img = sum(1 for r in RECORDS if r.get("type") == "image")
        shown = len(self.tree.get_children())
        s = f"自动记录中 · 文字/文件 {total - n_img} 条 · 图片 {n_img}/{MAX_IMAGES} 张（超 {MAX_IMAGES} 张自动清最旧）"
        if shown < total:
            s += f" · 当前列表显示 {shown} 条，搜索可找全部"
        return s

    def _update_status(self):
        self.lbl_count.config(text=f"共 {len(RECORDS)} 条")
        if not self._flash_job:
            self.lbl_status.config(text=self._base_status(), foreground="#556")

    def _flash(self, msg, ms=2600):
        self.lbl_status.config(text=msg, foreground="#1a7f37")
        if self._flash_job:
            try:
                self.root.after_cancel(self._flash_job)
            except Exception:
                pass

        def back():
            self._flash_job = None
            self._update_status()

        self._flash_job = self.root.after(ms, back)

    # ---------------- 操作 ----------------

    def _selected_record(self):
        sel = self.tree.selection()
        if not sel:
            self._flash("先在列表里选一条记录")
            return None
        with LOCK:
            return next((r for r in RECORDS if r["id"] == sel[0]), None)

    def cmd_copy_selected(self):
        rec = self._selected_record()
        if not rec:
            return
        if rec.get("type") == "image":
            ok = set_clipboard_image(os.path.join(IMG_DIR, rec.get("file", "")))
            msg = "已把图片复制回剪贴板，去目标位置 Ctrl+V 粘贴" if ok else "图片复制失败（文件可能已被删除）"
        else:
            ok = set_clipboard_text(rec.get("text", ""))
            what = "文件路径" if rec.get("src") == "file" else "文字"
            msg = f"已复制{what}，去目标位置 Ctrl+V 粘贴" if ok else "复制失败"
        if ok:
            SKIP_SEQ[0] = user32.GetClipboardSequenceNumber()
        self._flash(msg)

    def cmd_delete_selected(self):
        rec = self._selected_record()
        if not rec:
            return
        with LOCK:
            RECORDS.remove(rec)
            if rec.get("type") == "image":
                _remove_image_file(rec)
            try:
                _write_all_records_unlocked()
            except Exception as e:
                messagebox.showerror("失败", f"保存记录失败：{e}")
        try:
            self.tree.delete(rec["id"])
        except tk.TclError:
            pass
        self._update_status()
        self._flash("已删除选中记录")

    def cmd_clear_all(self):
        with LOCK:
            total = len(RECORDS)
        if total == 0:
            self._flash("没有记录可清")
            return
        if not messagebox.askyesno("清空全部", f"确定清空全部 {total} 条记录？\n清空后无法恢复。"):
            return
        with LOCK:
            for r in RECORDS:
                if r.get("type") == "image":
                    _remove_image_file(r)
            RECORDS.clear()
            try:
                os.remove(DATA_PATH)
            except OSError:
                pass
        self.tree.delete(*self.tree.get_children())
        self._update_status()
        self._flash("已清空全部记录")

    def cmd_toggle_autostart(self):
        want = bool(self.var_autostart.get())
        try:
            set_self_autostart(want)
            self._flash("已开启开机自动启动" if want else "已取消开机自动启动")
        except Exception as e:
            messagebox.showerror("失败", f"修改开机自启失败：{e}")
            self.var_autostart.set(self_autostart_exists())

    def _on_alpha_move(self, val):
        try:
            v = float(val)
        except (TypeError, ValueError):
            return
        self.alpha = min(1.0, max(0.35, v / 100.0))
        try:
            self.root.attributes("-alpha", self.alpha)
        except Exception:
            pass
        try:
            self.lbl_alpha.config(text=f"{int(round(self.alpha * 100))}%")
        except Exception:
            pass
        if self._alpha_save_job:
            try:
                self.root.after_cancel(self._alpha_save_job)
            except Exception:
                pass
        self._alpha_save_job = self.root.after(500, self._save_prefs)

    def _save_prefs(self):
        self._alpha_save_job = None
        cfg = load_config()
        cfg["alpha"] = round(float(self.alpha), 2)
        cfg["topmost"] = bool(self.topmost)
        save_config(cfg)

    def cmd_toggle_topmost(self):
        self.topmost = bool(self.var_topmost.get())
        try:
            self.root.attributes("-topmost", self.topmost)
        except Exception:
            pass
        self._save_prefs()
        self._flash("窗口置顶：已开" if self.topmost else "窗口置顶：已关")

    # ---------------- 轮询事件 / 关闭 ----------------

    def _poll(self):
        try:
            while True:
                ev = GUI_EVENTS.get_nowait()
                if ev[0] == "new":
                    _tag, rec, removed = ev
                    for r in (removed or []):
                        try:
                            self.tree.delete(r["id"])
                        except tk.TclError:
                            pass
                    kw = self.var_search.get().strip().lower()
                    if not kw or kw in self._search_blob(rec):
                        try:
                            self.tree.insert("", 0, iid=rec["id"],
                                             values=(rec.get("time", ""), record_type_text(rec), record_preview(rec)))
                            self.tree.yview_moveto(0)
                        except tk.TclError:
                            pass
                    self._update_status()
        except queue.Empty:
            pass
        self.root.after(200, self._poll)

    def on_close(self):
        if not messagebox.askokcancel("退出", "退出后将不再记录剪贴板内容。确定退出吗？"):
            return
        STOP_EVENT.set()
        self.root.destroy()


# --------------------------------------------------------------------------
# 自检（--selftest，不启动界面）
# --------------------------------------------------------------------------

def run_selftest():
    global DATA_PATH, IMG_DIR
    ok = True

    def check(cond, msg):
        nonlocal ok
        print(("PASS  " if cond else "FAIL  ") + msg)
        if not cond:
            ok = False

    # 记住原来的剪贴板文字，测完恢复
    orig_text = None
    try:
        if user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            orig_text = get_clipboard_text()
    except Exception:
        pass

    print("== 1 文字剪贴板读写 ==")
    t1 = "剪贴板自检 123 abc ✓\n第二行"
    check(set_clipboard_text(t1), "写入文字到剪贴板")
    check(get_clipboard_text() == t1, "读回文字一致")
    got = read_clipboard()
    check(got is not None and got[0] == "text" and got[1] == t1, "read_clipboard 识别为文字")

    print("== 2 图片写入 / 读回 ==")
    img = Image.new("RGB", (64, 48), (200, 30, 30))
    check(_set_clipboard_bytes(CF_DIB, _image_to_dib(img)), "写入图片到剪贴板")
    got = read_clipboard()
    check(got is not None and got[0] == "image" and got[1].size == (64, 48),
          f"read_clipboard 识别为图片且尺寸正确：{got[1].size if got else None}")
    px = got[1].convert("RGB").getpixel((5, 5)) if got and got[0] == "image" else None
    check(px == (200, 30, 30), f"图片像素颜色一致：{px}")

    print("== 3 存储 / 读回 / 图片上限 30 ==")
    tmp = os.path.join(BASE_DIR, "_selftest_tmp")
    old_data, old_img = DATA_PATH, IMG_DIR
    try:
        os.makedirs(tmp, exist_ok=True)
        DATA_PATH = os.path.join(tmp, "rec.jsonl")
        IMG_DIR = os.path.join(tmp, "img")
        RECORDS.clear()
        add_record(make_text_record("hello 记录", "text"))
        add_record(make_text_record("C:\\a\\b.txt\r\nC:\\c\\d.txt", "file"))
        for i in range(31):
            add_record(make_image_record(Image.new("RGB", (8, 8), (i, i, i))))
        n_img = sum(1 for x in RECORDS if x["type"] == "image")
        check(n_img == MAX_IMAGES, f"连存 31 张图片后剩 {n_img} 张（上限 {MAX_IMAGES}）")
        n_files = len(os.listdir(IMG_DIR))
        check(n_files == MAX_IMAGES, f"图片目录也只剩 {n_files} 个文件")

        RECORDS.clear()
        load_records()
        check(len(RECORDS) == 32 and RECORDS[-1].get("text") == "hello 记录",
              f"重新加载后读回 {len(RECORDS)} 条，顺序正确")
        check(record_preview(RECORDS[0]) == "[图片] 8×8", "图片预览：" + record_preview(RECORDS[0]))
        check(record_preview(RECORDS[-1]) == "hello 记录", "文字预览：" + record_preview(RECORDS[-1]))
        check(record_preview(RECORDS[-2]) == "[文件] C:\\a\\b.txt ⏎ C:\\c\\d.txt",
              "文件路径预览：" + record_preview(RECORDS[-2]))

        png_path = os.path.join(IMG_DIR, RECORDS[0]["file"])
        check(set_clipboard_image(png_path), "按 PNG 文件写回剪贴板")
        got = read_clipboard()
        check(got is not None and got[0] == "image" and got[1].size == (8, 8), "写回后的图片能再读出")
    except Exception as e:
        traceback.print_exc()
        check(False, f"存储测试异常：{e}")
    finally:
        DATA_PATH, IMG_DIR = old_data, old_img
        try:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)
        except Exception:
            pass
        RECORDS.clear()

    print("== 4 自启命令 / 网页无 ==")
    cmd = self_autostart_command()
    check("clipboard_panel.py" in cmd and "--minimized" in cmd, "自启命令：" + cmd)

    if orig_text is not None:
        try:
            set_clipboard_text(orig_text)
        except Exception:
            pass

    print()
    print("全部通过 ✓" if ok else "有失败项 ✗")
    sys.exit(0 if ok else 1)


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------

def main():
    if "--selftest" in sys.argv:
        run_selftest()
        return

    # 单实例
    try:
        ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\ClipboardRecordPanel_SingleInstance")
        if ctypes.windll.kernel32.GetLastError() == 183:
            ctypes.windll.user32.MessageBoxW(0, "剪贴板记录面板已经在运行（看任务栏）。", APP_NAME, 0x40)
            return
    except Exception:
        pass

    # 首次运行：按用户选择，默认开启开机自启
    cfg = load_config()
    if not cfg.get("inited"):
        try:
            set_self_autostart(True)
        except Exception:
            pass
        cfg["inited"] = True
        save_config(cfg)

    load_records()
    STOP_EVENT.clear()
    SKIP_SEQ[0] = user32.GetClipboardSequenceNumber()

    root = tk.Tk()
    app = ClipboardPanel(root)

    t = threading.Thread(target=watcher_loop, daemon=True, name="clip-watcher")
    t.start()

    if "--minimized" in sys.argv:
        root.after(200, root.iconify)

    root.mainloop()
    STOP_EVENT.set()


if __name__ == "__main__":
    main()