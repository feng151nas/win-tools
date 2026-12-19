# -*- coding: utf-8 -*-
"""程序监控面板（单文件桌面程序）

功能：
  1. 进程监控   —— 实时查看进程（内存/CPU/路径），可启动程序、结束进程、打开文件位置
  2. 程序守护   —— 关注列表里的程序没在运行时自动拉起
  3. 定时任务   —— 每天 / 每周 / 每隔 N 分钟 / 一次性，到点启动程序、结束进程或弹窗提醒
  4. 开机自启   —— 查看并开关注册表 Run、启动文件夹、计划任务三类自启项，可给任意程序添加自启
  5. 局域网访问 —— 内置网页面板（0.0.0.0:端口 + 密码），同网段设备浏览器可看状态、启停守护程序

依赖：psutil（tkinter、winreg 为标准库自带）
运行：双击「启动.bat」，或  python monitor_app.py
参数：--minimized 启动后最小化到任务栏；--selftest 只跑后端自检
"""

import collections
import csv
import ctypes
import datetime
import html as html_mod
import http.server
import io
import json
import os
import queue
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse

import tkinter as tk
from tkinter import ttk, filedialog, messagebox, simpledialog
from tkinter import font as tkfont

import psutil

try:
    import winreg
except ImportError:  # 非 Windows 环境仅用于语法检查
    winreg = None

APP_NAME = "程序监控面板"
if getattr(sys, "frozen", False):
    # PyInstaller 打包后：config.json 和日志放 exe 同目录，不放临时解压目录
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
LOG_PATH = os.path.join(BASE_DIR, "运行日志.log")

SELF_RUN_NAME = "程序监控面板"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPROVED_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
APPROVED_FOLDER_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\StartupFolder"

STATE_LOCK = threading.RLock()
LOG_LOCK = threading.Lock()
LOG_BUFFER = collections.deque(maxlen=600)
GUI_EVENTS = queue.Queue(maxsize=2000)
STOP_EVENT = threading.Event()
LAST_LAUNCH = {}  # 守护项 id -> 上次拉起时间戳（冷却用）

WEEKDAY_NAMES = ["一", "二", "三", "四", "五", "六", "日"]
TRIGGER_LABELS = [("每天", "daily"), ("每周", "weekly"), ("间隔(分钟)", "interval"), ("一次性", "once")]
ACTION_LABELS = [("启动程序", "start"), ("结束进程", "stop"), ("弹窗提醒", "message")]


# --------------------------------------------------------------------------
# 通用小工具
# --------------------------------------------------------------------------

def now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def new_id():
    return secrets.token_hex(4)


def decode_bytes(b):
    """解 Windows 命令行输出：UTF-16 BOM / UTF-8 / GBK 依次尝试。"""
    if not b:
        return ""
    if b[:2] in (b"\xff\xfe", b"\xfe\xff"):
        try:
            return b.decode("utf-16")
        except Exception:
            pass
    for enc in ("utf-8", "gbk", "mbcs"):
        try:
            return b.decode(enc)
        except Exception:
            continue
    return b.decode("utf-8", errors="replace")


def _run_hidden(args, timeout=20):
    """不弹黑框地跑一条命令。"""
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    return subprocess.run(args, capture_output=True, timeout=timeout, startupinfo=si)


def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.5)
        s.connect(("223.5.5.5", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _fmt_uptime(seconds):
    try:
        seconds = int(max(0, seconds))
    except Exception:
        return ""
    if seconds < 60:
        return f"{seconds} 秒"
    if seconds < 3600:
        return f"{seconds // 60} 分钟"
    if seconds < 86400:
        return f"{seconds // 3600} 小时 {seconds % 3600 // 60} 分"
    return f"{seconds // 86400} 天 {seconds % 86400 // 3600} 小时"


def _pythonw_exe():
    exe = sys.executable
    w = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return w if os.path.exists(w) else exe


# --------------------------------------------------------------------------
# 配置与日志
# --------------------------------------------------------------------------

def default_config():
    return {
        "watch": [],       # 守护项：{id,name,target,args,auto_restart}
        "schedules": [],   # 定时任务
        "web": {"enabled": True, "port": 8765, "password": secrets.token_hex(3)},
    }


CFG = default_config()


def load_config():
    global CFG
    cfg = None
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            cfg = None
    base = default_config()
    if isinstance(cfg, dict):
        base["watch"] = cfg.get("watch") or []
        base["schedules"] = cfg.get("schedules") or []
        w = cfg.get("web") or {}
        try:
            base["web"]["port"] = int(w.get("port", 8765) or 8765)
        except (TypeError, ValueError):
            base["web"]["port"] = 8765
        base["web"]["enabled"] = bool(w.get("enabled", True))
        base["web"]["password"] = str(w.get("password") or "") or base["web"]["password"]
    CFG = base
    return CFG


def save_config():
    with STATE_LOCK:
        data = json.dumps(CFG, ensure_ascii=False, indent=2)
    try:
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(data)
        os.replace(tmp, CONFIG_PATH)
    except Exception:
        pass


def log(msg):
    line = time.strftime("[%m-%d %H:%M:%S] ") + str(msg)
    with LOG_LOCK:
        LOG_BUFFER.append(line)
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
    try:
        GUI_EVENTS.put_nowait(("log", line))
    except Exception:
        pass


# --------------------------------------------------------------------------
# 进程匹配 / 启动 / 结束
# --------------------------------------------------------------------------

def _is_path_target(t):
    return (os.sep in t) or ("/" in t) or (":" in t)


def _matches_one(item, info):
    """判断一条进程 info（pid/name/exe 的 dict）是否匹配 target。"""
    t = (item.get("target") or "").strip().strip('"')
    if not t:
        return False
    nm = (info.get("name") or "").lower()
    if _is_path_target(t):
        exe = info.get("exe") or ""
        if exe and os.path.normcase(exe) == os.path.normcase(t):
            return True
        # 权限不足拿不到 exe 时，按进程名兜底
        return (not exe) and nm == os.path.basename(t).lower()
    want = t.lower()
    if not want.endswith(".exe"):
        want += ".exe"
    return nm == want


def find_matching_procs(target):
    item = {"target": target}
    res = []
    try:
        for p in psutil.process_iter(["pid", "name", "exe"]):
            if _matches_one(item, p.info):
                res.append(p)
    except Exception:
        pass
    return res


def launch_program(target, args=""):
    t = (target or "").strip().strip('"')
    if not t:
        raise ValueError("目标为空")
    args = (args or "").strip()
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    if os.path.isfile(t):
        cwd = os.path.dirname(t) or None
        cmdline = f'"{t}"' + ((" " + args) if args else "")
        subprocess.Popen(cmdline, cwd=cwd, creationflags=flags, close_fds=True)
    else:
        # 不是文件路径：当作命令名尝试（如 notepad.exe）
        cmdline = f'"{t}"' + ((" " + args) if args else "")
        subprocess.Popen(cmdline, creationflags=flags, close_fds=True)


def kill_target(target):
    """结束匹配 target 的全部进程，返回结束个数。"""
    procs = find_matching_procs(target)
    n = 0
    for p in procs:
        try:
            p.terminate()
            n += 1
        except psutil.NoSuchProcess:
            pass
        except psutil.AccessDenied:
            try:
                p.kill()
                n += 1
            except Exception:
                pass
        except Exception:
            pass
    if procs:
        time.sleep(0.6)
        for p in procs:
            try:
                if p.is_running():
                    p.kill()
            except Exception:
                pass
    return n


# --------------------------------------------------------------------------
# 守护与定时调度（worker 线程里跑）
# --------------------------------------------------------------------------

def check_watchdog():
    with STATE_LOCK:
        items = [dict(x) for x in CFG.get("watch", [])]
    if not items:
        return
    try:
        procs = list(psutil.process_iter(["pid", "name", "exe"]))
    except Exception:
        procs = []
    now = time.time()
    for it in items:
        if not it.get("auto_restart"):
            continue
        t = (it.get("target") or "").strip().strip('"')
        if not t:
            continue
        if any(_matches_one(it, p.info) for p in procs):
            continue
        key = it.get("id", "")
        if now - LAST_LAUNCH.get(key, 0) < 10:
            continue
        LAST_LAUNCH[key] = now
        if not os.path.isfile(t):
            log(f"守护「{it.get('name', '')}」未运行，但目标不是有效路径，无法拉起：{t}")
            continue
        try:
            launch_program(t, it.get("args", ""))
            log(f"守护拉起：{it.get('name', '')} → {t}")
        except Exception as e:
            log(f"守护拉起失败：{it.get('name', '')}：{e}")


def schedule_rule_text(s):
    trig = s.get("trigger")
    if trig == "daily":
        return f"每天 {s.get('time', '')}"
    if trig == "weekly":
        wd = sorted(i for i in (s.get("weekdays") or []) if isinstance(i, int) and 0 <= i < 7)
        names = "、".join("周" + WEEKDAY_NAMES[i] for i in wd)
        return f"每周 {names} {s.get('time', '')}".strip()
    if trig == "interval":
        return f"每 {s.get('interval', 0)} 分钟"
    if trig == "once":
        return f"一次性 {s.get('at', '')}"
    return str(trig)


def schedule_action_text(s):
    act = s.get("action")
    if act == "start":
        return "启动程序"
    if act == "stop":
        return "结束进程"
    if act == "message":
        return "弹窗提醒"
    return str(act)


def schedule_due(s, now=None):
    """判断任务此刻是否到期；就地更新 last_fire / enabled / next_ts。到期返回 True。"""
    if not s.get("enabled"):
        return False
    now = now or datetime.datetime.now()
    trig = s.get("trigger")

    if trig in ("daily", "weekly"):
        hm = now.strftime("%H:%M")
        if hm != (s.get("time") or "").strip():
            return False
        if trig == "weekly" and now.weekday() not in (s.get("weekdays") or []):
            return False
        key = now.strftime("%Y-%m-%d ") + hm
        if s.get("last_fire") == key:
            return False
        s["last_fire"] = key
        return True

    if trig == "once":
        if s.get("last_fire"):
            return False
        try:
            at = datetime.datetime.strptime((s.get("at") or "").strip(), "%Y-%m-%d %H:%M")
        except ValueError:
            return False
        if now >= at:
            s["last_fire"] = now.strftime("%Y-%m-%d %H:%M")
            s["enabled"] = False
            return True
        return False

    if trig == "interval":
        try:
            minutes = int(s.get("interval") or 0)
        except (TypeError, ValueError):
            minutes = 0
        if minutes <= 0:
            return False
        try:
            ts = float(s.get("next_ts") or 0)
        except (TypeError, ValueError):
            ts = 0.0
        if ts <= 0:
            s["next_ts"] = time.time() + minutes * 60
            return False
        if time.time() >= ts:
            s["next_ts"] = time.time() + minutes * 60
            s["last_fire"] = now.strftime("%Y-%m-%d %H:%M")
            return True
        return False

    return False


def run_schedule_action(s):
    act = s.get("action")
    name = s.get("name") or "未命名"
    try:
        if act == "start":
            launch_program(s.get("target", ""), s.get("args", ""))
            log(f"定时任务「{name}」：已启动 {s.get('target', '')}")
        elif act == "stop":
            n = kill_target(s.get("target", ""))
            log(f"定时任务「{name}」：已结束 {s.get('target', '')}（{n} 个进程）")
        elif act == "message":
            try:
                GUI_EVENTS.put_nowait(("alert", s.get("message") or name))
            except Exception:
                pass
            log(f"定时任务「{name}」：弹出提醒")
    except Exception as e:
        log(f"定时任务「{name}」执行失败：{e}")


def check_schedules():
    now = datetime.datetime.now()
    fired = []
    with STATE_LOCK:
        for s in CFG.get("schedules", []):
            try:
                if schedule_due(s, now):
                    fired.append(dict(s))
            except Exception as e:
                log(f"调度判断异常：{e}")
    if fired:
        save_config()
        for s in fired:
            run_schedule_action(s)


def worker_loop():
    last_watch = 0.0
    while not STOP_EVENT.is_set():
        now = time.time()
        if now - last_watch >= 4:
            last_watch = now
            try:
                check_watchdog()
            except Exception:
                log("守护循环异常：" + traceback.format_exc(limit=1))
        try:
            check_schedules()
        except Exception:
            log("调度循环异常：" + traceback.format_exc(limit=1))
        STOP_EVENT.wait(1.0)


# --------------------------------------------------------------------------
# 开机自启：注册表 Run / 启动文件夹 / 计划任务
# --------------------------------------------------------------------------

def _approved_enabled(data):
    """StartupApproved 二进制值：0x02/0x06 开头 = 启用，0x03/0x07 = 禁用。"""
    if not data:
        return True
    try:
        if isinstance(data, str):
            data = data.encode("latin-1", errors="ignore")
        return data[0] in (0x02, 0x06)
    except Exception:
        return True


def _read_approved(hive, keypath):
    res = {}
    try:
        with winreg.OpenKey(hive, keypath) as k:
            i = 0
            while True:
                try:
                    nm, val, _ = winreg.EnumValue(k, i)
                except OSError:
                    break
                res[nm] = val
                i += 1
    except OSError:
        pass
    return res


def _write_approved(hive, keypath, name, enabled):
    try:
        with winreg.CreateKeyEx(hive, keypath, 0, winreg.KEY_SET_VALUE) as k:
            data = bytes([0x02 if enabled else 0x03]) + b"\x00" * 11
            winreg.SetValueEx(k, name, 0, winreg.REG_BINARY, data)
        return True
    except OSError:
        return False


def list_autostart_items():
    """返回注册表 Run（HKCU/HKLM）和启动文件夹（用户/公共）里的全部自启项。"""
    items = []
    # 1) 注册表 Run
    for hive, hive_name, src in (
        (winreg.HKEY_CURRENT_USER, "HKCU", "注册表 HKCU\\Run"),
        (winreg.HKEY_LOCAL_MACHINE, "HKLM", "注册表 HKLM\\Run"),
    ):
        approved = _read_approved(hive, APPROVED_RUN_KEY)
        try:
            with winreg.OpenKey(hive, RUN_KEY) as k:
                i = 0
                while True:
                    try:
                        nm, val, _typ = winreg.EnumValue(k, i)
                    except OSError:
                        break
                    i += 1
                    items.append({
                        "kind": "run", "hive": hive_name, "source": src,
                        "name": nm, "command": str(val),
                        "enabled": _approved_enabled(approved.get(nm)),
                        "can_toggle": True,
                        "can_delete": hive_name == "HKCU",
                    })
        except OSError:
            pass

    # 2) 启动文件夹
    folders = [
        ("用户启动文件夹", os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs\Startup"), True),
        ("公共启动文件夹", os.path.join(os.environ.get("ProgramData", ""), r"Microsoft\Windows\Start Menu\Programs\Startup"), False),
    ]
    for label, path, user_level in folders:
        if not path or not os.path.isdir(path):
            continue
        hive = winreg.HKEY_CURRENT_USER if user_level else winreg.HKEY_LOCAL_MACHINE
        approved = _read_approved(hive, APPROVED_FOLDER_KEY)
        try:
            for fn in os.listdir(path):
                if fn.lower() == "desktop.ini":
                    continue
                items.append({
                    "kind": "folder", "hive": "HKCU" if user_level else "HKLM", "source": label,
                    "name": fn, "command": os.path.join(path, fn),
                    "enabled": _approved_enabled(approved.get(fn)),
                    "can_toggle": user_level,
                    "can_delete": user_level,
                })
        except OSError:
            pass
    return items


def set_autostart_enabled(item, enabled):
    hive = winreg.HKEY_CURRENT_USER if item["hive"] == "HKCU" else winreg.HKEY_LOCAL_MACHINE
    keypath = APPROVED_RUN_KEY if item["kind"] == "run" else APPROVED_FOLDER_KEY
    ok = _write_approved(hive, keypath, item["name"], enabled)
    if ok:
        log(f"开机自启：{'启用' if enabled else '禁用'}「{item['name']}」")
    else:
        log(f"开机自启：修改「{item['name']}」失败（可能需要管理员权限）")
    return ok


def delete_autostart_item(item):
    """删除一条自启项：注册表 Run 值或用户启动文件夹里的文件。"""
    if item["kind"] == "run":
        if item["hive"] != "HKCU":
            return False, "HKLM 项需要管理员权限，本程序不删系统级启动项"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, item["name"])
        except OSError as e:
            return False, f"删除失败：{e}"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, APPROVED_RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, item["name"])
        except OSError:
            pass
        return True, ""
    if item["kind"] == "folder":
        if not item["can_delete"]:
            return False, "公共启动文件夹需要管理员权限"
        try:
            os.remove(item["command"])
        except OSError as e:
            return False, f"删除失败：{e}"
        return True, ""
    return False, "不支持的类型"


def add_run_autostart(name, command):
    """往 HKCU\\Run 写一条开机自启。"""
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_SZ, command)
    _write_approved(winreg.HKEY_CURRENT_USER, APPROVED_RUN_KEY, name, True)


def self_startup_command():
    if getattr(sys, "frozen", False):
        return f'"{os.path.abspath(sys.executable)}" --minimized'
    return f'"{_pythonw_exe()}" "{os.path.abspath(__file__)}" --minimized'


def self_autostart_state():
    """返回 (是否存在本面板自启项, 命令)。"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            val, _typ = winreg.QueryValueEx(k, SELF_RUN_NAME)
            return True, str(val)
    except OSError:
        return False, ""


def set_self_autostart(enable):
    if enable:
        add_run_autostart(SELF_RUN_NAME, self_startup_command())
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


def list_planned_tasks():
    """列出非 Microsoft 的 Windows 计划任务（开机/登录触发的那些也在这里）。"""
    res = []
    try:
        cp = _run_hidden(["schtasks", "/query", "/fo", "csv", "/nh"])
    except Exception:
        return res
    text = decode_bytes(cp.stdout)
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 3:
            continue
        name = row[0].strip()
        if not name or name.lower().startswith("\\microsoft") or name.lower() == "microsoft":
            continue
        status = row[-1].strip()
        low = status.lower()
        enabled = ("disabled" not in low) and ("禁用" not in status)
        res.append({"name": name, "next_run": row[1].strip(), "status": status, "enabled": enabled})
    return res


def _re_first(text, pattern):
    m = re.search(pattern, text, re.S)
    if not m:
        return ""
    v = m.group(1).strip()
    v = re.sub(r"^<!\[CDATA\[(.*)\]\]>$", r"\1", v, flags=re.S)
    return html_mod.unescape(v)


def get_task_detail(task_name):
    try:
        cp = _run_hidden(["schtasks", "/query", "/tn", task_name, "/xml"])
    except Exception as e:
        return f"读取失败：{e}"
    if cp.returncode != 0:
        return "读取失败：" + decode_bytes(cp.stderr or cp.stdout)[:300]
    xml = decode_bytes(cp.stdout)
    cmd = _re_first(xml, r"<Command>(.*?)</Command>")
    args = _re_first(xml, r"<Arguments>(.*?)</Arguments>")
    triggers = []
    for tag, label in (
        ("BootTrigger", "开机启动"), ("LogonTrigger", "登录时"), ("TimeTrigger", "定时"),
        ("CalendarTrigger", "日历"), ("IdleTrigger", "空闲时"), ("EventTrigger", "事件触发"),
    ):
        if f"<{tag}>" in xml or f"<{tag} " in xml:
            triggers.append(label)
    return (
        f"任务名：{task_name}\n"
        f"触发方式：{'、'.join(triggers) or '未知'}\n"
        f"执行命令：{cmd or '（空）'}\n"
        f"命令参数：{args or '（无）'}"
    )


def set_planned_task_enabled(task_name, enabled):
    try:
        cp = _run_hidden(["schtasks", "/change", "/tn", task_name, "/enable" if enabled else "/disable"])
    except Exception as e:
        return False, str(e)
    if cp.returncode == 0:
        log(f"计划任务：{'启用' if enabled else '禁用'} {task_name}")
        return True, ""
    msg = decode_bytes(cp.stderr or cp.stdout)[:300]
    return False, msg or f"返回码 {cp.returncode}"


# --------------------------------------------------------------------------
# 内置网页（局域网访问）
# --------------------------------------------------------------------------

def _esc(x):
    return html_mod.escape(str(x))


def _proc_snapshot():
    try:
        return list(psutil.process_iter(["pid", "name", "exe"]))
    except Exception:
        return []


def render_login(error=""):
    err = f'<div class="err">{_esc(error)}</div>' if error else ""
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>登录 - 程序监控面板</title>
<style>
*{{box-sizing:border-box}}
body{{font-family:"Microsoft YaHei UI","Microsoft YaHei",sans-serif;background:#eef2f6;margin:0;padding:0}}
.login{{max-width:360px;margin:80px auto;background:#fff;border:1px solid #dbe2ea;border-radius:8px;padding:28px}}
h1{{font-size:18px;margin:0 0 18px;color:#223}}
input[type=password]{{width:100%;padding:9px 10px;border:1px solid #c7d1dc;border-radius:4px;font-size:14px;margin-bottom:14px}}
button{{width:100%;padding:9px;border:0;border-radius:4px;background:#2563eb;color:#fff;font-size:14px;cursor:pointer}}
.err{{color:#c0392b;font-size:13px;margin-bottom:10px}}
</style></head>
<body>
<form class="login" method="post" action="/login">
<h1>程序监控面板</h1>
{err}
<input type="password" name="password" placeholder="访问密码" autofocus>
<button type="submit">登 录</button>
</form>
</body></html>"""


def render_web_index():
    procs = _proc_snapshot()
    with STATE_LOCK:
        watch = [dict(x) for x in CFG.get("watch", [])]
        scheds = [dict(x) for x in CFG.get("schedules", [])]

    rows_w = []
    for it in watch:
        pids = [str(p.info.get("pid")) for p in procs if _matches_one(it, p.info)]
        state = '<span class="ok">运行中</span>' if pids else '<span class="no">未运行</span>'
        if pids:
            state += f' <span class="dim">PID {",".join(pids[:4])}</span>'
        iid = _esc(it.get("id", ""))
        rows_w.append(
            "<tr>"
            f"<td>{_esc(it.get('name', ''))}</td>"
            f"<td class=\"mono\">{_esc(it.get('target', ''))}</td>"
            f"<td>{'是' if it.get('auto_restart') else '否'}</td>"
            f"<td>{state}</td>"
            "<td class=\"ops\">"
            f"<form method=\"post\" action=\"/action\"><input type=\"hidden\" name=\"id\" value=\"{iid}\"><input type=\"hidden\" name=\"op\" value=\"start\"><button>启动</button></form>"
            f"<form method=\"post\" action=\"/action\"><input type=\"hidden\" name=\"id\" value=\"{iid}\"><input type=\"hidden\" name=\"op\" value=\"stop\"><button>结束</button></form>"
            f"<form method=\"post\" action=\"/action\"><input type=\"hidden\" name=\"id\" value=\"{iid}\"><input type=\"hidden\" name=\"op\" value=\"toggle_restart\"><button>自动拉起：{'开' if it.get('auto_restart') else '关'}</button></form>"
            "</td></tr>"
        )
    if not rows_w:
        rows_w.append('<tr><td colspan="5" class="dim">还没有守护项，请在电脑端「程序守护」页添加。</td></tr>')

    rows_s = []
    for s in scheds:
        tgt = s.get("message", "") if s.get("action") == "message" else s.get("target", "")
        rows_s.append(
            "<tr>"
            f"<td>{_esc(s.get('name', ''))}</td>"
            f"<td>{_esc(schedule_rule_text(s))}</td>"
            f"<td>{_esc(schedule_action_text(s))}</td>"
            f"<td class=\"mono\">{_esc(tgt)}</td>"
            f"<td>{'在用' if s.get('enabled') else '停用'}</td>"
            f"<td>{_esc(s.get('last_fire') or '—')}</td>"
            "</tr>"
        )
    if not rows_s:
        rows_s.append('<tr><td colspan="6" class="dim">还没有定时任务。</td></tr>')

    with LOG_LOCK:
        logs = list(LOG_BUFFER)[-80:]
    log_text = _esc("\n".join(logs)) or "暂无日志"

    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="5">
<title>程序监控面板</title>
<style>
*{{box-sizing:border-box}}
body{{font-family:"Microsoft YaHei UI","Microsoft YaHei",sans-serif;background:#eef2f6;color:#223;margin:0;padding:22px}}
.wrap{{max-width:1120px;margin:0 auto}}
h1{{font-size:21px;margin:0 0 4px}}
.sub{{color:#8a94a3;font-size:13px;margin-bottom:16px}}
h2{{font-size:15px;margin:24px 0 8px;color:#33415c}}
table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid #dbe2ea}}
th,td{{padding:8px 10px;border-bottom:1px solid #edf1f5;text-align:left;font-size:13px;vertical-align:middle}}
th{{background:#f6f8fb;color:#55617a;font-weight:600}}
.ok{{color:#1a7f37}} .no{{color:#c0392b}} .dim{{color:#98a2b3}}
.mono{{font-family:Consolas,monospace;font-size:12px;color:#445;word-break:break-all}}
.ops form{{display:inline-block;margin:1px 3px 1px 0}}
.ops button{{padding:3px 10px;font-size:12px;border:1px solid #c9d2dd;background:#fff;border-radius:4px;cursor:pointer}}
.ops button:hover{{background:#eef4fb}}
pre{{background:#101820;color:#c8e1cc;padding:12px;border-radius:6px;font-size:12px;line-height:1.55;max-height:340px;overflow:auto;white-space:pre-wrap;word-break:break-all}}
</style></head>
<body><div class="wrap">
<h1>程序监控面板</h1>
<div class="sub">局域网网页端 · 每 5 秒自动刷新 · 本页可启动/结束守护程序、切换自动拉起</div>

<h2>程序守护</h2>
<table>
<tr><th>名称</th><th>目标</th><th>自动拉起</th><th>状态</th><th>操作</th></tr>
{''.join(rows_w)}
</table>

<h2>定时任务</h2>
<table>
<tr><th>名称</th><th>触发规则</th><th>动作</th><th>目标 / 内容</th><th>状态</th><th>上次执行</th></tr>
{''.join(rows_s)}
</table>

<h2>最近日志</h2>
<pre>{log_text}</pre>
</div></body></html>"""


class WebServer:
    """内置 HTTP 服务：0.0.0.0:端口 + 密码登录。"""

    def __init__(self, app):
        self.app = app
        self.httpd = None
        self.thread = None
        self.sessions = set()
        self.lock = threading.Lock()
        self.port = 0
        self.error = ""

    def password(self):
        with STATE_LOCK:
            return str(CFG["web"].get("password", ""))

    def handle_action(self, op, iid):
        with STATE_LOCK:
            item = next((x for x in CFG["watch"] if x.get("id") == iid), None)
            sched = next((x for x in CFG["schedules"] if x.get("id") == iid), None)
        try:
            if item:
                if op == "start":
                    launch_program(item.get("target", ""), item.get("args", ""))
                    log(f"网页端：启动 {item.get('name', '')}")
                elif op == "stop":
                    n = kill_target(item.get("target", ""))
                    log(f"网页端：结束 {item.get('name', '')}（{n} 个进程）")
                elif op == "toggle_restart":
                    with STATE_LOCK:
                        item["auto_restart"] = not item.get("auto_restart", False)
                        save_config()
                    log(f"网页端：{item.get('name', '')} 自动拉起 → {'开' if item['auto_restart'] else '关'}")
            elif sched and op == "run":
                run_schedule_action(sched)
        except Exception as e:
            log(f"网页端操作失败：{e}")

    def start(self):
        self.stop()
        with STATE_LOCK:
            web = dict(CFG.get("web", {}))
        if not web.get("enabled"):
            self.error = ""
            return
        try:
            port = int(web.get("port", 8765))
        except (TypeError, ValueError):
            port = 8765
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            server_version = "ProgramMonitor/1.0"

            def log_message(self, fmt, *args):
                pass

            def _cookie_ok(self):
                cookie = self.headers.get("Cookie", "") or ""
                m = re.search(r"pm_token=([0-9a-f]{16,})", cookie)
                if not m:
                    return False
                with server.lock:
                    return m.group(1) in server.sessions

            def _send(self, code, body, ctype="text/html; charset=utf-8", extra=None):
                data = body.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                if extra:
                    for k, v in extra.items():
                        self.send_header(k, v)
                self.end_headers()
                try:
                    self.wfile.write(data)
                except Exception:
                    pass

            def _redirect(self, loc, extra=None):
                self.send_response(302)
                self.send_header("Location", loc)
                if extra:
                    for k, v in extra.items():
                        self.send_header(k, v)
                self.end_headers()

            def do_GET(self):
                path = urllib.parse.urlparse(self.path).path
                if path == "/login":
                    self._send(200, render_login())
                    return
                if not self._cookie_ok():
                    self._redirect("/login")
                    return
                if path == "/":
                    self._send(200, render_web_index())
                elif path == "/api/status":
                    procs = _proc_snapshot()
                    with STATE_LOCK:
                        watch = [dict(x) for x in CFG.get("watch", [])]
                        scheds = [dict(x) for x in CFG.get("schedules", [])]
                    payload = {
                        "time": now_str(),
                        "watch": [
                            {"name": it.get("name"), "target": it.get("target"),
                             "auto_restart": bool(it.get("auto_restart")),
                             "running": any(_matches_one(it, p.info) for p in procs)}
                            for it in watch
                        ],
                        "schedules": [
                            {"name": s.get("name"), "rule": schedule_rule_text(s),
                             "action": schedule_action_text(s), "enabled": bool(s.get("enabled")),
                             "last_fire": s.get("last_fire", "")}
                            for s in scheds
                        ],
                    }
                    self._send(200, json.dumps(payload, ensure_ascii=False), "application/json; charset=utf-8")
                else:
                    self._send(404, "404 Not Found")

            def do_POST(self):
                path = urllib.parse.urlparse(self.path).path
                try:
                    length = int(self.headers.get("Content-Length", "0") or 0)
                except ValueError:
                    length = 0
                body = self.rfile.read(length).decode("utf-8", errors="replace") if length else ""
                form = urllib.parse.parse_qs(body)
                if path == "/login":
                    pwd = (form.get("password") or [""])[0]
                    if pwd and pwd == server.password():
                        token = secrets.token_hex(16)
                        with server.lock:
                            server.sessions.add(token)
                        self._redirect("/", {"Set-Cookie": f"pm_token={token}; Path=/; HttpOnly; Max-Age=86400"})
                    else:
                        self._send(200, render_login("密码不对，再试一次"))
                    return
                if not self._cookie_ok():
                    self._redirect("/login")
                    return
                if path == "/action":
                    op = (form.get("op") or [""])[0]
                    iid = (form.get("id") or [""])[0]
                    server.handle_action(op, iid)
                    self._redirect("/")
                else:
                    self._send(404, "404 Not Found")

        try:
            self.httpd = http.server.ThreadingHTTPServer(("0.0.0.0", port), Handler)
            self.httpd.daemon_threads = True
            self.port = port
            self.error = ""
            self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
            self.thread.start()
            log(f"局域网访问已开启：http://{get_local_ip()}:{port} （密码在「局域网访问」页）")
        except OSError as e:
            self.httpd = None
            self.port = 0
            self.error = f"端口 {port} 启动失败：{e}"
            log("局域网访问启动失败：" + self.error)

    def stop(self):
        if self.httpd:
            try:
                self.httpd.shutdown()
                self.httpd.server_close()
            except Exception:
                pass
            self.httpd = None
            self.port = 0
            log("局域网访问已关闭")


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------

def _setup_fonts(root):
    for nm, size in (
        ("TkDefaultFont", 10), ("TkTextFont", 10), ("TkMenuFont", 10),
        ("TkHeadingFont", 10), ("TkTooltipFont", 9),
    ):
        try:
            tkfont.nametofont(nm).configure(family="Microsoft YaHei UI", size=size)
        except Exception:
            pass
    try:
        st = ttk.Style(root)
        st.configure("Treeview", rowheight=26)
        st.configure("TNotebook.Tab", padding=(14, 6))
    except Exception:
        pass


def _make_tree(parent, cols):
    """cols: [(key, 标题, 宽度, anchor, stretch)]"""
    tv = ttk.Treeview(parent, columns=[c[0] for c in cols], show="headings", selectmode="browse")
    for key, title, width, anchor, stretch in cols:
        tv.heading(key, text=title)
        tv.column(key, width=width, minwidth=40, anchor=anchor, stretch=stretch)
    sb = ttk.Scrollbar(parent, orient="vertical", command=tv.yview)
    tv.configure(yscrollcommand=sb.set)
    tv.pack(side="left", fill="both", expand=True)
    sb.pack(side="right", fill="y")
    return tv


class WatchDialog(tk.Toplevel):
    """添加 / 编辑 守护项。"""

    def __init__(self, app, item=None):
        super().__init__(app.root)
        self.app = app
        self.item = dict(item) if item else None
        self.title("编辑守护项" if item else "添加守护项")
        self.transient(app.root)
        self.grab_set()
        self.resizable(False, False)

        frm = ttk.Frame(self, padding=14)
        frm.pack(fill="both", expand=True)

        self.var_name = tk.StringVar(value=(item or {}).get("name", ""))
        self.var_target = tk.StringVar(value=(item or {}).get("target", ""))
        self.var_args = tk.StringVar(value=(item or {}).get("args", ""))
        self.var_auto = tk.BooleanVar(value=(item or {}).get("auto_restart", True))

        ttk.Label(frm, text="名称").grid(row=0, column=0, sticky="e", pady=4, padx=(0, 8))
        ttk.Entry(frm, textvariable=self.var_name, width=46).grid(row=0, column=1, columnspan=2, sticky="we", pady=4)
        ttk.Label(frm, text="程序路径").grid(row=1, column=0, sticky="e", pady=4, padx=(0, 8))
        ttk.Entry(frm, textvariable=self.var_target, width=38).grid(row=1, column=1, sticky="we", pady=4)
        ttk.Button(frm, text="浏览…", command=self._browse).grid(row=1, column=2, padx=(6, 0), pady=4)
        ttk.Label(frm, text="启动参数").grid(row=2, column=0, sticky="e", pady=4, padx=(0, 8))
        ttk.Entry(frm, textvariable=self.var_args, width=46).grid(row=2, column=1, columnspan=2, sticky="we", pady=4)
        ttk.Checkbutton(frm, text="未运行自动拉起（守护）", variable=self.var_auto).grid(row=3, column=1, columnspan=2, sticky="w", pady=4)
        ttk.Label(frm, text="路径也可以只填进程名（如 notepad.exe），但只有完整 exe 路径才能自动启动。",
                  foreground="#888").grid(row=4, column=0, columnspan=3, sticky="w", pady=(2, 8))

        btns = ttk.Frame(frm)
        btns.grid(row=5, column=0, columnspan=3, sticky="e")
        ttk.Button(btns, text="确定", command=self._ok).pack(side="left", padx=4)
        ttk.Button(btns, text="取消", command=self.destroy).pack(side="left")

        self.bind("<Return>", lambda e: self._ok())
        self.bind("<Escape>", lambda e: self.destroy())

    def _browse(self):
        path = filedialog.askopenfilename(parent=self, title="选择程序",
                                          filetypes=[("程序", "*.exe"), ("所有文件", "*.*")])
        if path:
            self.var_target.set(path)
            if not self.var_name.get().strip():
                self.var_name.set(os.path.splitext(os.path.basename(path))[0])

    def _ok(self):
        target = self.var_target.get().strip()
        if not target:
            messagebox.showwarning("提示", "请填写程序路径或进程名", parent=self)
            return
        name = self.var_name.get().strip() or os.path.splitext(os.path.basename(target))[0] or target
        data = self.item or {"id": new_id()}
        data.update({
            "name": name, "target": target,
            "args": self.var_args.get().strip(),
            "auto_restart": bool(self.var_auto.get()),
        })
        with STATE_LOCK:
            if self.item:
                CFG["watch"] = [data if x.get("id") == data["id"] else x for x in CFG["watch"]]
            else:
                CFG["watch"].append(data)
            save_config()
        log(f"守护项已保存：{name} → {target}")
        self.app.refresh_watch_status()
        self.app.refresh_header()
        self.destroy()


class ScheduleDialog(tk.Toplevel):
    """新建 / 编辑 定时任务。"""

    def __init__(self, app, sched=None):
        super().__init__(app.root)
        self.app = app
        self.sched = dict(sched) if sched else None
        self.title("编辑定时任务" if sched else "新建定时任务")
        self.transient(app.root)
        self.grab_set()
        self.resizable(False, False)

        frm = ttk.Frame(self, padding=14)
        frm.pack(fill="both", expand=True)
        self.frm = frm

        s = sched or {}
        self.var_name = tk.StringVar(value=s.get("name", ""))
        self.var_trigger = tk.StringVar(value=self._label_of(TRIGGER_LABELS, s.get("trigger", "daily")))
        self.var_action = tk.StringVar(value=self._label_of(ACTION_LABELS, s.get("action", "start")))
        self.var_time = tk.StringVar(value=s.get("time", "08:00"))
        self.var_interval = tk.StringVar(value=str(s.get("interval", 30) or 30))
        self.var_at = tk.StringVar(value=s.get("at", (datetime.datetime.now() + datetime.timedelta(hours=1)).strftime("%Y-%m-%d %H:%M")))
        wd = s.get("weekdays") or []
        self.var_wd = [tk.BooleanVar(value=(i in wd)) for i in range(7)]
        self.var_target = tk.StringVar(value=s.get("target", ""))
        self.var_args = tk.StringVar(value=s.get("args", ""))
        self.var_msg = tk.StringVar(value=s.get("message", ""))

        row = 0
        ttk.Label(frm, text="任务名称").grid(row=row, column=0, sticky="e", pady=4, padx=(0, 8))
        ttk.Entry(frm, textvariable=self.var_name, width=46).grid(row=row, column=1, columnspan=2, sticky="we", pady=4)

        row += 1
        ttk.Label(frm, text="触发方式").grid(row=row, column=0, sticky="e", pady=4, padx=(0, 8))
        cb = ttk.Combobox(frm, textvariable=self.var_trigger, state="readonly",
                          values=[x[0] for x in TRIGGER_LABELS], width=18)
        cb.grid(row=row, column=1, sticky="w", pady=4)
        cb.bind("<<ComboboxSelected>>", self._update_vis)

        row += 1
        self.row_dyn = row

        self.f_time = ttk.Frame(frm)
        ttk.Label(self.f_time, text="时间 (HH:MM)").pack(side="left")
        ttk.Entry(self.f_time, textvariable=self.var_time, width=10).pack(side="left", padx=(6, 0))
        self.f_time.grid(row=row, column=0, columnspan=3, sticky="w", pady=4)

        self.f_week = ttk.Frame(frm)
        for i, nm in enumerate(["周一", "周二", "周三", "周四", "周五", "周六", "周日"]):
            ttk.Checkbutton(self.f_week, text=nm, variable=self.var_wd[i]).pack(side="left", padx=(0, 2))
        self.f_week.grid(row=row, column=0, columnspan=3, sticky="w", pady=4)

        self.f_interval = ttk.Frame(frm)
        ttk.Label(self.f_interval, text="每").pack(side="left")
        ttk.Spinbox(self.f_interval, from_=1, to=1440, textvariable=self.var_interval, width=7).pack(side="left", padx=4)
        ttk.Label(self.f_interval, text="分钟执行一次").pack(side="left")
        self.f_interval.grid(row=row, column=0, columnspan=3, sticky="w", pady=4)

        self.f_once = ttk.Frame(frm)
        ttk.Label(self.f_once, text="执行时间 (YYYY-MM-DD HH:MM)").pack(side="left")
        ttk.Entry(self.f_once, textvariable=self.var_at, width=22).pack(side="left", padx=(6, 0))
        self.f_once.grid(row=row, column=0, columnspan=3, sticky="w", pady=4)

        row += 1
        ttk.Label(frm, text="执行动作").grid(row=row, column=0, sticky="e", pady=4, padx=(0, 8))
        cb2 = ttk.Combobox(frm, textvariable=self.var_action, state="readonly",
                           values=[x[0] for x in ACTION_LABELS], width=18)
        cb2.grid(row=row, column=1, sticky="w", pady=4)
        cb2.bind("<<ComboboxSelected>>", self._update_vis)

        row += 1
        self.row_act = row

        self.f_target = ttk.Frame(frm)
        ttk.Label(self.f_target, text="目标程序路径 / 进程名").pack(side="left")
        ttk.Entry(self.f_target, textvariable=self.var_target, width=36).pack(side="left", padx=(6, 0))
        ttk.Button(self.f_target, text="浏览…", command=self._browse).pack(side="left", padx=(4, 0))
        self.f_target.grid(row=row, column=0, columnspan=3, sticky="w", pady=4)

        self.f_args = ttk.Frame(frm)
        ttk.Label(self.f_args, text="启动参数").pack(side="left")
        ttk.Entry(self.f_args, textvariable=self.var_args, width=42).pack(side="left", padx=(6, 0))
        self.f_args.grid(row=row, column=0, columnspan=3, sticky="w", pady=4)

        self.f_msg = ttk.Frame(frm)
        ttk.Label(self.f_msg, text="提醒内容").pack(side="left")
        ttk.Entry(self.f_msg, textvariable=self.var_msg, width=44).pack(side="left", padx=(6, 0))
        self.f_msg.grid(row=row, column=0, columnspan=3, sticky="w", pady=4)

        row += 1
        btns = ttk.Frame(frm)
        btns.grid(row=row, column=0, columnspan=3, sticky="e", pady=(8, 0))
        ttk.Button(btns, text="确定", command=self._ok).pack(side="left", padx=4)
        ttk.Button(btns, text="取消", command=self.destroy).pack(side="left")

        self._update_vis()
        self.bind("<Return>", lambda e: self._ok())
        self.bind("<Escape>", lambda e: self.destroy())

    @staticmethod
    def _label_of(pairs, key):
        for lb, k in pairs:
            if k == key:
                return lb
        return pairs[0][0]

    @staticmethod
    def _key_of(pairs, label):
        for lb, k in pairs:
            if lb == label:
                return k
        return pairs[0][1]

    def _trig(self):
        return self._key_of(TRIGGER_LABELS, self.var_trigger.get())

    def _act(self):
        return self._key_of(ACTION_LABELS, self.var_action.get())

    def _update_vis(self, *_a):
        trig = self._trig()
        for f in (self.f_time, self.f_week, self.f_interval, self.f_once):
            f.grid_remove()
        if trig == "daily":
            self.f_time.grid()
        elif trig == "weekly":
            self.f_time.grid()
            self.f_week.grid()
        elif trig == "interval":
            self.f_interval.grid()
        elif trig == "once":
            self.f_once.grid()

        act = self._act()
        for f in (self.f_target, self.f_args, self.f_msg):
            f.grid_remove()
        if act == "start":
            self.f_target.grid()
            self.f_args.grid()
        elif act == "stop":
            self.f_target.grid()
        elif act == "message":
            self.f_msg.grid()

    def _browse(self):
        path = filedialog.askopenfilename(parent=self, title="选择程序",
                                          filetypes=[("程序", "*.exe"), ("所有文件", "*.*")])
        if path:
            self.var_target.set(path)

    def _ok(self):
        name = self.var_name.get().strip()
        if not name:
            messagebox.showwarning("提示", "请填写任务名称", parent=self)
            return
        trig = self._trig()
        act = self._act()
        time_s = self.var_time.get().strip()
        weekdays = [i for i in range(7) if self.var_wd[i].get()]
        interval = 0
        at = self.var_at.get().strip()

        if trig in ("daily", "weekly"):
            if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", time_s):
                messagebox.showwarning("提示", "时间格式应为 HH:MM，例如 08:30", parent=self)
                return
        if trig == "weekly" and not weekdays:
            messagebox.showwarning("提示", "每周任务至少要选一天", parent=self)
            return
        if trig == "interval":
            try:
                interval = int(self.var_interval.get())
            except ValueError:
                interval = 0
            if interval < 1:
                messagebox.showwarning("提示", "间隔分钟数必须是正整数", parent=self)
                return
        if trig == "once":
            try:
                datetime.datetime.strptime(at, "%Y-%m-%d %H:%M")
            except ValueError:
                messagebox.showwarning("提示", "一次性任务的时间格式应为 YYYY-MM-DD HH:MM", parent=self)
                return

        target = self.var_target.get().strip()
        if act in ("start", "stop") and not target:
            messagebox.showwarning("提示", "请填写目标程序路径或进程名", parent=self)
            return
        if act == "message" and not self.var_msg.get().strip():
            messagebox.showwarning("提示", "请填写提醒内容", parent=self)
            return

        data = self.sched or {"id": new_id()}
        data.update({
            "name": name, "enabled": True,
            "trigger": trig, "time": time_s, "weekdays": weekdays, "interval": interval, "at": at,
            "action": act, "target": target, "args": self.var_args.get().strip(),
            "message": self.var_msg.get().strip(),
            "last_fire": "", "next_ts": (time.time() + interval * 60) if trig == "interval" else 0,
        })
        with STATE_LOCK:
            if self.sched:
                CFG["schedules"] = [data if x.get("id") == data["id"] else x for x in CFG["schedules"]]
            else:
                CFG["schedules"].append(data)
            save_config()
        log(f"定时任务已保存：{name}（{schedule_rule_text(data)} · {schedule_action_text(data)}）")
        self.app.refresh_schedules()
        self.app.refresh_header()
        self.destroy()


class MonitorApp:
    def __init__(self, root):
        self.root = root
        root.title(APP_NAME)
        root.geometry("1150x760")
        root.minsize(960, 620)
        _setup_fonts(root)

        self.web = WebServer(self)
        self._auto_items = []
        self._task_items = []
        self._watch_ids = []
        self._last_proc_t = 0.0
        self._last_watch_t = 0.0

        self._build_ui()
        self._load_initial_logs()
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        if CFG["web"].get("enabled", True):
            self.web.start()

        self.refresh_header()
        self.refresh_processes()
        self.refresh_schedules()
        self.refresh_watch_status()
        self.refresh_web_status()
        self.root.after(300, self._poll)

    # ---------------- UI 骨架 ----------------

    def _build_ui(self):
        top = ttk.Frame(self.root, padding=(12, 8, 12, 0))
        top.pack(fill="x")
        ttk.Label(top, text=APP_NAME, font=("Microsoft YaHei UI", 13, "bold")).pack(side="left")
        self.lbl_header = ttk.Label(top, text="", foreground="#6b7785")
        self.lbl_header.pack(side="right")

        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill="both", expand=True, padx=10, pady=(6, 0))

        self.tab_proc = ttk.Frame(self.nb, padding=8)
        self.tab_watch = ttk.Frame(self.nb, padding=8)
        self.tab_sched = ttk.Frame(self.nb, padding=8)
        self.tab_auto = ttk.Frame(self.nb, padding=8)
        self.tab_web = ttk.Frame(self.nb, padding=8)
        self.nb.add(self.tab_proc, text=" 进程监控 ")
        self.nb.add(self.tab_watch, text=" 程序守护 ")
        self.nb.add(self.tab_sched, text=" 定时任务 ")
        self.nb.add(self.tab_auto, text=" 开机自启 ")
        self.nb.add(self.tab_web, text=" 局域网访问 ")

        self._build_tab_proc()
        self._build_tab_watch()
        self._build_tab_sched()
        self._build_tab_auto()
        self._build_tab_web()

        bottom = ttk.LabelFrame(self.root, text="运行日志", padding=4)
        bottom.pack(fill="x", padx=10, pady=(4, 8))
        self.txt_log = tk.Text(bottom, height=7, state="disabled", wrap="word",
                               font=("Consolas", 9), relief="flat", bg="#f7f9fb", fg="#223")
        sb = ttk.Scrollbar(bottom, orient="vertical", command=self.txt_log.yview)
        self.txt_log.configure(yscrollcommand=sb.set)
        self.txt_log.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        self.nb.bind("<<NotebookTabChanged>>", self._on_tab_changed)

    # ---------------- Tab1 进程监控 ----------------

    def _build_tab_proc(self):
        f = self.tab_proc
        bar = ttk.Frame(f)
        bar.pack(fill="x", pady=(0, 6))
        ttk.Label(bar, text="搜索").pack(side="left")
        self.var_search = tk.StringVar()
        ent = ttk.Entry(bar, textvariable=self.var_search, width=22)
        ent.pack(side="left", padx=(4, 8))
        ent.bind("<Return>", lambda e: self.refresh_processes())
        self.var_auto = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar, text="自动刷新(3秒)", variable=self.var_auto).pack(side="left")
        ttk.Button(bar, text="刷新", command=self.refresh_processes).pack(side="left", padx=4)
        ttk.Button(bar, text="启动程序…", command=self.cmd_start_program).pack(side="left", padx=4)
        ttk.Button(bar, text="结束选中进程", command=self.cmd_kill_proc).pack(side="left", padx=4)
        ttk.Button(bar, text="打开文件位置", command=self.cmd_open_proc_loc).pack(side="left", padx=4)
        self.lbl_proc_count = ttk.Label(bar, text="")
        self.lbl_proc_count.pack(side="right")

        body = ttk.Frame(f)
        body.pack(fill="both", expand=True)
        self.tree_proc = _make_tree(body, [
            ("name", "进程名", 170, "w", False),
            ("pid", "PID", 64, "center", False),
            ("mem", "内存(MB)", 84, "e", False),
            ("cpu", "CPU%", 64, "e", False),
            ("uptime", "运行时长", 104, "center", False),
            ("path", "路径", 420, "w", True),
        ])

    def refresh_processes(self):
        kw = self.var_search.get().strip().lower()
        rows = []
        try:
            it = psutil.process_iter(
                ["pid", "name", "exe", "create_time", "memory_info", "cpu_percent"], ad_value=None)
            now = time.time()
            for p in it:
                info = p.info
                nm = info.get("name") or ""
                path = info.get("exe") or ""
                if kw and kw not in nm.lower() and kw not in path.lower():
                    continue
                mi = info.get("memory_info")
                mem_mb = (mi.rss / 1048576.0) if mi else 0.0
                cpu = info.get("cpu_percent") or 0.0
                ct = info.get("create_time")
                up = _fmt_uptime(now - ct) if ct else ""
                rows.append((nm, info.get("pid") or 0, mem_mb, cpu, up, path))
        except Exception:
            pass
        rows.sort(key=lambda r: r[2], reverse=True)
        tv = self.tree_proc
        tv.delete(*tv.get_children())
        for nm, pid, mem_mb, cpu, up, path in rows[:400]:
            tv.insert("", "end", values=(nm, pid, f"{mem_mb:.1f}", f"{cpu:.1f}", up, path))
        self.lbl_proc_count.config(text=f"共 {len(rows)} 个进程")
        self._last_proc_t = time.time()

    def _selected_proc(self):
        sel = self.tree_proc.selection()
        if not sel:
            messagebox.showinfo("提示", "先在列表里选中一个进程")
            return None
        return self.tree_proc.item(sel[0], "values")

    def cmd_start_program(self):
        path = filedialog.askopenfilename(title="选择要启动的程序",
                                          filetypes=[("程序", "*.exe"), ("所有文件", "*.*")])
        if not path:
            return
        try:
            launch_program(path)
            log(f"已启动：{path}")
        except Exception as e:
            messagebox.showerror("启动失败", str(e))

    def cmd_kill_proc(self):
        vals = self._selected_proc()
        if not vals:
            return
        name, pid = vals[0], int(vals[1])
        if not messagebox.askyesno("结束进程", f"确定结束进程 {name} (PID {pid})？"):
            return
        try:
            p = psutil.Process(pid)
            p.terminate()
            try:
                p.wait(timeout=2)
            except psutil.TimeoutExpired:
                p.kill()
            log(f"已结束进程：{name} (PID {pid})")
        except Exception as e:
            messagebox.showerror("失败", f"结束进程失败：{e}")
        self.refresh_processes()

    def cmd_open_proc_loc(self):
        vals = self._selected_proc()
        if not vals:
            return
        path = vals[5] if len(vals) > 5 else ""
        if not path:
            messagebox.showinfo("提示", "拿不到这个进程的路径")
            return
        try:
            subprocess.Popen(f'explorer /select,"{path}"')
        except Exception as e:
            messagebox.showerror("失败", str(e))

    # ---------------- Tab2 程序守护 ----------------

    def _build_tab_watch(self):
        f = self.tab_watch
        bar = ttk.Frame(f)
        bar.pack(fill="x", pady=(0, 6))
        ttk.Button(bar, text="添加守护项…", command=self.cmd_watch_add).pack(side="left", padx=(0, 4))
        ttk.Button(bar, text="编辑", command=self.cmd_watch_edit).pack(side="left", padx=4)
        ttk.Button(bar, text="删除", command=self.cmd_watch_del).pack(side="left", padx=4)
        ttk.Button(bar, text="立即启动", command=self.cmd_watch_start).pack(side="left", padx=4)
        ttk.Button(bar, text="结束进程", command=self.cmd_watch_stop).pack(side="left", padx=4)
        ttk.Button(bar, text="刷新", command=self.refresh_watch_status).pack(side="left", padx=4)
        ttk.Label(bar, text="自动拉起：程序退出后 10 秒内自动重新启动", foreground="#888").pack(side="right")

        body = ttk.Frame(f)
        body.pack(fill="both", expand=True)
        self.tree_watch = _make_tree(body, [
            ("name", "名称", 150, "w", False),
            ("target", "程序路径 / 进程名", 400, "w", True),
            ("auto", "自动拉起", 72, "center", False),
            ("state", "当前状态", 130, "center", False),
            ("pid", "PID", 140, "w", False),
        ])

    def refresh_watch_status(self):
        with STATE_LOCK:
            items = [dict(x) for x in CFG.get("watch", [])]
        procs = _proc_snapshot()
        tv = self.tree_watch
        ids = [it.get("id", "") for it in items]
        if ids != self._watch_ids:
            tv.delete(*tv.get_children())
            for it in items:
                tv.insert("", "end", iid=it["id"], values=(
                    it.get("name", ""), it.get("target", ""),
                    "开" if it.get("auto_restart") else "关", "", ""))
            self._watch_ids = ids
        for it in items:
            pids = [p.info.get("pid") for p in procs if _matches_one(it, p.info)]
            try:
                tv.set(it["id"], "state", f"运行中（{len(pids)}）" if pids else "未运行")
                tv.set(it["id"], "pid", ", ".join(str(x) for x in pids[:6]))
            except tk.TclError:
                pass
        self._last_watch_t = time.time()

    def _selected_watch(self):
        sel = self.tree_watch.selection()
        if not sel:
            messagebox.showinfo("提示", "先在列表里选中一项")
            return None
        with STATE_LOCK:
            return next((dict(x) for x in CFG["watch"] if x.get("id") == sel[0]), None)

    def cmd_watch_add(self):
        WatchDialog(self)

    def cmd_watch_edit(self):
        it = self._selected_watch()
        if it:
            WatchDialog(self, it)

    def cmd_watch_del(self):
        it = self._selected_watch()
        if not it:
            return
        if not messagebox.askyesno("删除", f"删除守护项「{it.get('name', '')}」？"):
            return
        with STATE_LOCK:
            CFG["watch"] = [x for x in CFG["watch"] if x.get("id") != it["id"]]
            save_config()
        log(f"已删除守护项：{it.get('name', '')}")
        self._watch_ids = []
        self.refresh_watch_status()
        self.refresh_header()

    def cmd_watch_start(self):
        it = self._selected_watch()
        if not it:
            return
        t = (it.get("target") or "").strip()
        if not os.path.isfile(t):
            messagebox.showwarning("提示", "该目标不是有效的程序路径，无法启动。")
            return
        try:
            launch_program(t, it.get("args", ""))
            LAST_LAUNCH[it["id"]] = time.time()
            log(f"手动启动：{it.get('name', '')} → {t}")
        except Exception as e:
            messagebox.showerror("失败", str(e))
        self.root.after(600, self.refresh_watch_status)

    def cmd_watch_stop(self):
        it = self._selected_watch()
        if not it:
            return
        if not messagebox.askyesno("结束进程", f"结束「{it.get('name', '')}」的所有进程？"):
            return
        n = kill_target(it.get("target", ""))
        log(f"手动结束：{it.get('name', '')}（{n} 个进程）")
        self.refresh_watch_status()

    # ---------------- Tab3 定时任务 ----------------

    def _build_tab_sched(self):
        f = self.tab_sched
        bar = ttk.Frame(f)
        bar.pack(fill="x", pady=(0, 6))
        ttk.Button(bar, text="新建任务…", command=self.cmd_sched_add).pack(side="left", padx=(0, 4))
        ttk.Button(bar, text="编辑", command=self.cmd_sched_edit).pack(side="left", padx=4)
        ttk.Button(bar, text="删除", command=self.cmd_sched_del).pack(side="left", padx=4)
        ttk.Button(bar, text="启用 / 停用", command=self.cmd_sched_toggle).pack(side="left", padx=4)
        ttk.Button(bar, text="立即执行", command=self.cmd_sched_run).pack(side="left", padx=4)
        ttk.Button(bar, text="刷新", command=self.refresh_schedules).pack(side="left", padx=4)

        body = ttk.Frame(f)
        body.pack(fill="both", expand=True)
        self.tree_sched = _make_tree(body, [
            ("name", "名称", 170, "w", False),
            ("rule", "触发规则", 200, "w", False),
            ("action", "动作", 84, "center", False),
            ("target", "目标 / 内容", 320, "w", True),
            ("state", "状态", 60, "center", False),
            ("last", "上次执行", 140, "center", False),
        ])

    def refresh_schedules(self):
        with STATE_LOCK:
            scheds = [dict(x) for x in CFG["schedules"]]
        tv = self.tree_sched
        tv.delete(*tv.get_children())
        for s in scheds:
            tgt = s.get("message", "") if s.get("action") == "message" else s.get("target", "")
            tv.insert("", "end", iid=s["id"], values=(
                s.get("name", ""), schedule_rule_text(s), schedule_action_text(s), tgt,
                "启用" if s.get("enabled") else "停用", s.get("last_fire") or "—"))

    def _selected_sched(self):
        sel = self.tree_sched.selection()
        if not sel:
            messagebox.showinfo("提示", "先在列表里选中一个任务")
            return None
        with STATE_LOCK:
            return next((dict(x) for x in CFG["schedules"] if x.get("id") == sel[0]), None)

    def cmd_sched_add(self):
        ScheduleDialog(self)

    def cmd_sched_edit(self):
        s = self._selected_sched()
        if s:
            ScheduleDialog(self, s)

    def cmd_sched_del(self):
        s = self._selected_sched()
        if not s:
            return
        if not messagebox.askyesno("删除", f"删除定时任务「{s.get('name', '')}」？"):
            return
        with STATE_LOCK:
            CFG["schedules"] = [x for x in CFG["schedules"] if x.get("id") != s["id"]]
            save_config()
        log(f"已删除定时任务：{s.get('name', '')}")
        self.refresh_schedules()
        self.refresh_header()

    def cmd_sched_toggle(self):
        s = self._selected_sched()
        if not s:
            return
        with STATE_LOCK:
            for x in CFG["schedules"]:
                if x.get("id") == s["id"]:
                    x["enabled"] = not x.get("enabled", True)
                    if x["enabled"] and x.get("trigger") == "interval":
                        x["next_ts"] = time.time() + int(x.get("interval") or 30) * 60
                    break
            save_config()
        self.refresh_schedules()
        self.refresh_header()

    def cmd_sched_run(self):
        s = self._selected_sched()
        if not s:
            return
        run_schedule_action(s)
        self.refresh_schedules()

    # ---------------- Tab4 开机自启 ----------------

    def _build_tab_auto(self):
        f = self.tab_auto
        bar = ttk.Frame(f)
        bar.pack(fill="x", pady=(0, 6))
        ttk.Button(bar, text="刷新", command=self.refresh_autostart).pack(side="left", padx=(0, 4))
        ttk.Button(bar, text="启用 / 禁用选中项", command=self.cmd_toggle_auto).pack(side="left", padx=4)
        ttk.Button(bar, text="删除选中项", command=self.cmd_delete_auto).pack(side="left", padx=4)
        ttk.Button(bar, text="添加自启项…", command=self.cmd_add_auto).pack(side="left", padx=4)
        self.btn_self_auto = ttk.Button(bar, text="本面板开机自启：—", command=self.cmd_toggle_self_auto)
        self.btn_self_auto.pack(side="left", padx=(12, 4))
        ttk.Label(bar, text="双击行看详情", foreground="#888").pack(side="right")

        body = ttk.Frame(f)
        body.pack(fill="both", expand=True)
        self.tree_auto = _make_tree(body, [
            ("source", "来源", 130, "w", False),
            ("name", "名称", 220, "w", False),
            ("state", "状态", 64, "center", False),
            ("command", "命令 / 路径", 520, "w", True),
        ])
        self.tree_auto.bind("<Double-1>", self._auto_detail)

    def _refresh_self_btn(self):
        ex, _cmd = self_autostart_state()
        self.btn_self_auto.config(text=f"本面板开机自启：{'已开' if ex else '已关'}")

    def refresh_autostart(self, include_tasks=True):
        try:
            items = list_autostart_items()
        except Exception as e:
            items = []
            log(f"读取自启项失败：{e}")
        tasks = []
        if include_tasks:
            try:
                tasks = list_planned_tasks()
            except Exception as e:
                log(f"读取计划任务失败：{e}")
        self._auto_items = items
        self._task_items = tasks
        tv = self.tree_auto
        tv.delete(*tv.get_children())
        for idx, it in enumerate(items):
            tv.insert("", "end", iid=f"i{idx}", values=(
                it["source"], it["name"], "启用" if it["enabled"] else "禁用", it["command"]))
        for idx, t in enumerate(tasks):
            tv.insert("", "end", iid=f"t{idx}", values=(
                "计划任务", t["name"], "启用" if t["enabled"] else "禁用", "（双击查看命令与触发方式）"))
        self._refresh_self_btn()

    def _auto_detail(self, _e=None):
        sel = self.tree_auto.selection()
        if not sel:
            return
        iid = sel[0]
        try:
            if iid.startswith("i"):
                it = self._auto_items[int(iid[1:])]
                messagebox.showinfo(f"自启项 - {it['name']}",
                                    f"来源：{it['source']}\n状态：{'启用' if it['enabled'] else '禁用'}\n命令：{it['command']}")
            elif iid.startswith("t"):
                t = self._task_items[int(iid[1:])]
                messagebox.showinfo("计划任务详情", get_task_detail(t["name"]))
        except Exception as e:
            messagebox.showerror("失败", str(e))

    def cmd_toggle_auto(self):
        sel = self.tree_auto.selection()
        if not sel:
            messagebox.showinfo("提示", "先在列表里选中一项")
            return
        iid = sel[0]
        try:
            if iid.startswith("i"):
                it = self._auto_items[int(iid[1:])]
                if not it["can_toggle"]:
                    messagebox.showwarning("提示", "该项需要管理员权限才能修改")
                    return
                if not set_autostart_enabled(it, not it["enabled"]):
                    messagebox.showerror("失败", "修改失败，可能需要管理员权限。")
            elif iid.startswith("t"):
                t = self._task_items[int(iid[1:])]
                ok, msg = set_planned_task_enabled(t["name"], not t["enabled"])
                if not ok:
                    messagebox.showerror("失败", f"修改计划任务失败（可能需要管理员权限）：\n{msg}")
        except Exception as e:
            messagebox.showerror("失败", str(e))
        self.refresh_autostart()

    def cmd_delete_auto(self):
        sel = self.tree_auto.selection()
        if not sel:
            messagebox.showinfo("提示", "先在列表里选中一项")
            return
        iid = sel[0]
        if not iid.startswith("i"):
            messagebox.showinfo("提示", "计划任务请在「任务计划程序」里删除，这里只支持启用/禁用。")
            return
        it = self._auto_items[int(iid[1:])]
        if not messagebox.askyesno("删除", f"确定删除这条自启项？\n{it['name']}\n{it['command']}"):
            return
        ok, msg = delete_autostart_item(it)
        if ok:
            log(f"已删除自启项：{it['name']}")
        else:
            messagebox.showerror("失败", msg)
        self.refresh_autostart()

    def cmd_add_auto(self):
        path = filedialog.askopenfilename(title="选择要开机自启的程序",
                                          filetypes=[("程序", "*.exe"), ("所有文件", "*.*")])
        if not path:
            return
        default = os.path.splitext(os.path.basename(path))[0]
        name = simpledialog.askstring("添加自启项", "启动项名称（显示在注册表 Run 里）：",
                                      initialvalue=default, parent=self.root)
        if not name:
            return
        try:
            add_run_autostart(name.strip(), f'"{path}"')
            log(f"已添加开机自启：{name} → {path}")
        except Exception as e:
            messagebox.showerror("失败", str(e))
        self.refresh_autostart()

    def cmd_toggle_self_auto(self):
        ex, _cmd = self_autostart_state()
        try:
            if ex:
                set_self_autostart(False)
                log("已取消本面板开机自启")
            else:
                set_self_autostart(True)
                log("已设置本面板开机自启（最小化启动）")
        except Exception as e:
            messagebox.showerror("失败", str(e))
        self.refresh_autostart()

    # ---------------- Tab5 局域网访问 ----------------

    def _build_tab_web(self):
        f = self.tab_web
        box = ttk.LabelFrame(f, text="局域网网页访问", padding=14)
        box.pack(fill="x", padx=4, pady=4)

        ttk.Label(box, wraplength=860, justify="left", foreground="#556",
                  text="开启后，同一局域网（或经端口映射的外网）的其他设备，用浏览器打开下面的地址、输入密码登录，"
                       "就能看到程序守护状态和定时任务列表，并能启动 / 结束守护程序、切换自动拉起。"
                       "电脑上的程序需要保持运行。").grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 10))

        self.var_web_on = tk.BooleanVar(value=CFG["web"].get("enabled", True))
        ttk.Checkbutton(box, text="启用局域网访问", variable=self.var_web_on).grid(row=1, column=0, sticky="w", pady=4)

        ttk.Label(box, text="端口").grid(row=2, column=0, sticky="w", pady=4)
        self.var_web_port = tk.StringVar(value=str(CFG["web"].get("port", 8765)))
        ttk.Entry(box, textvariable=self.var_web_port, width=10).grid(row=2, column=1, sticky="w", padx=8, pady=4)

        ttk.Label(box, text="访问密码").grid(row=3, column=0, sticky="w", pady=4)
        self.var_web_pwd = tk.StringVar(value=str(CFG["web"].get("password", "")))
        self.ent_web_pwd = ttk.Entry(box, textvariable=self.var_web_pwd, width=20)
        self.ent_web_pwd.grid(row=3, column=1, sticky="w", padx=8, pady=4)

        self.var_web_show = tk.BooleanVar(value=False)

        def _toggle_show():
            self.ent_web_pwd.config(show="" if self.var_web_show.get() else "*")
        ttk.Checkbutton(box, text="显示密码", variable=self.var_web_show, command=_toggle_show).grid(row=3, column=2, sticky="w")
        self.ent_web_pwd.config(show="*")

        ttk.Button(box, text="保存并应用", command=self.apply_web_settings).grid(row=4, column=0, sticky="w", pady=(10, 4))

        self.lbl_web_addr = ttk.Label(box, text="", font=("Microsoft YaHei UI", 11, "bold"))
        self.lbl_web_addr.grid(row=5, column=0, columnspan=4, sticky="w", pady=(8, 2))
        self.lbl_web_status = ttk.Label(box, text="", foreground="#6b7785")
        self.lbl_web_status.grid(row=6, column=0, columnspan=4, sticky="w")
        ttk.Label(box, text="说明：本页只提供查看和启停守护程序；新增/编辑规则请在电脑端窗口里操作。",
                  foreground="#888").grid(row=7, column=0, columnspan=4, sticky="w", pady=(10, 0))

    def refresh_web_status(self):
        if self.web.httpd and self.web.port:
            self.lbl_web_addr.config(text=f"访问地址：http://{get_local_ip()}:{self.web.port}")
            self.lbl_web_status.config(text=f"状态：运行中 · 密码：{self.var_web_pwd.get()}")
        elif self.web.error:
            self.lbl_web_addr.config(text="访问地址：—")
            self.lbl_web_status.config(text=f"状态：启动失败 · {self.web.error}")
        else:
            self.lbl_web_addr.config(text="访问地址：—")
            self.lbl_web_status.config(text="状态：未开启")

    def apply_web_settings(self):
        try:
            port = int(self.var_web_port.get().strip())
        except ValueError:
            messagebox.showerror("错误", "端口必须是数字")
            return
        if not (1 <= port <= 65535):
            messagebox.showerror("错误", "端口范围 1-65535")
            return
        pwd = self.var_web_pwd.get().strip()
        if len(pwd) < 4:
            messagebox.showerror("错误", "访问密码至少 4 位")
            return
        with STATE_LOCK:
            CFG["web"] = {"enabled": bool(self.var_web_on.get()), "port": port, "password": pwd}
            save_config()
        self.web.stop()
        self.web.start()
        self.refresh_web_status()
        self.refresh_header()

    # ---------------- 公共：头部 / 日志 / 轮询 / 关闭 ----------------

    def refresh_header(self):
        with STATE_LOCK:
            nw = len(CFG.get("watch", []))
            ns = sum(1 for s in CFG.get("schedules", []) if s.get("enabled"))
            web_on = bool(CFG["web"].get("enabled"))
            port = CFG["web"].get("port", 8765)
        web_txt = f"局域网 http://{get_local_ip()}:{port}" if (web_on and self.web.httpd) else "局域网 关闭"
        self.lbl_header.config(text=f"守护 {nw} 项 · 启用中的定时任务 {ns} 个 · {web_txt}")

    def _load_initial_logs(self):
        with LOG_LOCK:
            lines = list(LOG_BUFFER)[-100:]
        for ln in lines:
            self._append_log(ln)

    def _append_log(self, line):
        t = self.txt_log
        try:
            t.configure(state="normal")
            t.insert("end", line + "\n")
            if int(t.index("end-1c").split(".")[0]) > 400:
                t.delete("1.0", "100.0")
            t.see("end")
            t.configure(state="disabled")
        except tk.TclError:
            pass

    def _on_tab_changed(self, _e=None):
        try:
            idx = self.nb.index("current")
        except Exception:
            return
        if idx == 0:
            self.refresh_processes()
        elif idx == 1:
            self.refresh_watch_status()
        elif idx == 2:
            self.refresh_schedules()
        elif idx == 3:
            self.refresh_autostart()
        elif idx == 4:
            self.refresh_web_status()

    def _poll(self):
        # 事件队列（日志 / 定时提醒）
        try:
            while True:
                ev = GUI_EVENTS.get_nowait()
                if ev[0] == "log":
                    self._append_log(ev[1])
                elif ev[0] == "alert":
                    self.root.after(0, lambda msg=ev[1]: messagebox.showinfo("定时提醒", msg))
        except queue.Empty:
            pass

        try:
            cur = self.nb.index("current")
        except Exception:
            cur = -1
        now = time.time()
        if cur == 0 and self.var_auto.get() and now - self._last_proc_t >= 3:
            self.refresh_processes()
        if cur == 1 and now - self._last_watch_t >= 2:
            self.refresh_watch_status()
        self.root.after(300, self._poll)

    def on_close(self):
        if not messagebox.askokcancel("退出", "退出后程序守护和定时任务都会停止，确定退出吗？"):
            return
        STOP_EVENT.set()
        try:
            self.web.stop()
        except Exception:
            pass
        try:
            save_config()
        except Exception:
            pass
        self.root.destroy()


# --------------------------------------------------------------------------
# 自检（--selftest，不启动界面）
# --------------------------------------------------------------------------

def run_selftest():
    global CONFIG_PATH, CFG
    ok = True

    def check(cond, msg):
        nonlocal ok
        print(("PASS  " if cond else "FAIL  ") + msg)
        if not cond:
            ok = False

    print("== 1 进程匹配 ==")
    check(_matches_one({"target": r"C:\Tools\demo.exe"}, {"name": "demo.exe", "exe": r"C:\Tools\demo.exe"}), "按 exe 路径匹配")
    check(_matches_one({"target": "notepad"}, {"name": "notepad.exe", "exe": None}), "按进程名匹配（自动补 .exe）")
    check(not _matches_one({"target": "notepad"}, {"name": "notepad++.exe", "exe": None}), "不误匹配相近进程名")
    check(_matches_one({"target": r"C:\Tools\demo.exe"}, {"name": "demo.exe", "exe": None}), "拿不到 exe 时按文件名兜底")

    print("== 2 定时判定 ==")
    now = datetime.datetime(2026, 12, 19, 8, 0, 15)  # 周六
    s = {"id": "a", "enabled": True, "trigger": "daily", "time": "08:00", "last_fire": ""}
    check(schedule_due(s, now) is True, "每天 08:00 到期")
    check(schedule_due(s, now) is False, "同一分钟不重复触发")
    s2 = {"id": "b", "enabled": True, "trigger": "weekly", "time": "08:00", "weekdays": [5], "last_fire": ""}
    check(schedule_due(s2, now) is True, "每周六 08:00 到期")
    s3 = {"id": "c", "enabled": True, "trigger": "weekly", "time": "08:00", "weekdays": [0], "last_fire": ""}
    check(schedule_due(s3, now) is False, "非选定星期不触发")
    s4 = {"id": "d", "enabled": True, "trigger": "once", "at": "2026-12-19 07:59", "last_fire": ""}
    check(schedule_due(s4, now) is True and s4["enabled"] is False, "一次性到期触发并自动停用")
    s5 = {"id": "e", "enabled": True, "trigger": "once", "at": "2026-12-20 07:59", "last_fire": ""}
    check(schedule_due(s5, now) is False, "一次性未到期不触发")
    s6 = {"id": "f", "enabled": True, "trigger": "interval", "interval": 30, "next_ts": 0}
    check(schedule_due(s6, now) is False and s6["next_ts"] > 0, "间隔任务首次只初始化下次时间")
    s6["next_ts"] = time.time() - 1
    check(schedule_due(s6, now) is True, "间隔任务到点触发")
    check(schedule_rule_text(s2) == "每周 周六 08:00", "规则文字：" + schedule_rule_text(s2))

    print("== 3 配置读写 ==")
    old_path = CONFIG_PATH
    tmp_dir = os.path.join(BASE_DIR, "_selftest_tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    CONFIG_PATH = os.path.join(tmp_dir, "config.json")
    CFG = default_config()
    CFG["watch"].append({"id": "w1", "name": "测试", "target": "notepad.exe", "args": "", "auto_restart": False})
    CFG["schedules"].append({"id": "s1", "name": "测试任务", "enabled": True, "trigger": "daily", "time": "09:00"})
    save_config()
    CFG = default_config()
    load_config()
    check(len(CFG["watch"]) == 1 and CFG["schedules"][0]["name"] == "测试任务", "config.json 保存后能读回")
    try:
        os.remove(os.path.join(tmp_dir, "config.json"))
        os.rmdir(tmp_dir)
    except OSError:
        pass
    CONFIG_PATH = old_path
    load_config()

    print("== 4 启动 / 结束进程 ==")
    ping = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "PING.EXE")
    if os.path.isfile(ping) and not find_matching_procs(ping):
        launch_program(ping, "-n 20 127.0.0.1")
        time.sleep(0.8)
        running = len(find_matching_procs(ping)) >= 1
        n = kill_target(ping)
        check(running and n >= 1, f"启动 ping 再结束（结束 {n} 个）")
    else:
        print("SKIP  已有 ping 在运行或无 ping.exe，跳过")

    print("== 5 自启项读取 ==")
    try:
        items = list_autostart_items()
        check(isinstance(items, list), f"读取注册表 Run + 启动文件夹：{len(items)} 条")
    except Exception as e:
        check(False, f"读取自启项异常：{e}")
    try:
        tasks = list_planned_tasks()
        check(isinstance(tasks, list), f"读取非 Microsoft 计划任务：{len(tasks)} 条")
    except Exception as e:
        check(False, f"读取计划任务异常：{e}")

    print("== 6 自启项写入 / 禁用 / 清理 ==")
    tname = "程序监控面板_自检临时项"
    try:
        add_run_autostart(tname, '"C:\\Windows\\System32\\notepad.exe"')
        f1 = [x for x in list_autostart_items() if x["name"] == tname]
        check(bool(f1) and f1[0]["enabled"], "写入 HKCU Run 自启项（启用）")
        if f1:
            set_autostart_enabled(f1[0], False)
            f2 = [x for x in list_autostart_items() if x["name"] == tname]
            check(bool(f2) and not f2[0]["enabled"], "通过 StartupApproved 禁用自启项")
            okd, _m = delete_autostart_item(f2[0] if f2 else f1[0])
            f3 = [x for x in list_autostart_items() if x["name"] == tname]
            check(okd and not f3, "删除自检自启项")
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, APPROVED_RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
                    winreg.DeleteValue(k, tname)
            except OSError:
                pass
    except Exception as e:
        check(False, f"自启项读写异常：{e}")

    print("== 7 自身自启命令 ==")
    cmdline = self_startup_command()
    check("monitor_app.py" in cmdline and "--minimized" in cmdline, "自启命令：" + cmdline)

    print("== 8 网页渲染 ==")
    CFG["watch"].append({"id": "w2", "name": "示例", "target": "notepad.exe", "args": "", "auto_restart": True})
    page = render_web_index()
    check("程序监控面板" in page and "示例" in page and "登录" in render_login(), "网页首页 / 登录页渲染")
    with STATE_LOCK:
        CFG["watch"] = [x for x in CFG["watch"] if x.get("id") != "w2"]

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

    load_config()
    if not os.path.exists(CONFIG_PATH):
        save_config()  # 首次运行落盘，固定随机密码

    # 单实例
    try:
        ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\ProgramMonitorPanel_SingleInstance")
        if ctypes.windll.kernel32.GetLastError() == 183:
            ctypes.windll.user32.MessageBoxW(0, "程序监控面板已经在运行（看任务栏）。", "程序监控面板", 0x40)
            return
    except Exception:
        pass

    STOP_EVENT.clear()
    root = tk.Tk()
    app = MonitorApp(root)

    t = threading.Thread(target=worker_loop, daemon=True, name="pm-worker")
    t.start()

    if "--minimized" in sys.argv:
        root.after(200, root.iconify)

    root.mainloop()
    STOP_EVENT.set()


if __name__ == "__main__":
    main()