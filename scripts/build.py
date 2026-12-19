# -*- coding: utf-8 -*-
"""用 PyInstaller 把两个小工具打包成单文件 exe（输出到仓库根目录）。"""
import json
import os
import shutil
import subprocess
import sys
import traceback
import urllib.request

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def report(title, body):
    """把错误信息发到仓库 Issue，方便在外面排查（没权限就忽略）。"""
    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        return
    data = json.dumps({"title": title, "body": body[:60000]}).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/issues",
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "build-script",
        },
    )
    try:
        urllib.request.urlopen(req, timeout=30).read()
    except Exception:
        pass


def run(*cmd, cwd=None):
    print("+", " ".join(cmd), flush=True)
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    print(r.stdout[-4000:], flush=True)
    if r.stderr:
        print(r.stderr[-2000:], flush=True)
    if r.returncode != 0:
        raise RuntimeError(f"命令失败({r.returncode}): {' '.join(cmd)}")


def build(folder, script, name):
    run(sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", name, script, cwd=folder)
    src = os.path.join(folder, "dist", name + ".exe")
    shutil.copyfile(src, name + ".exe")
    print(f"已生成 {name}.exe（{os.path.getsize(name + '.exe')} 字节）", flush=True)


def main():
    run(sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "pyinstaller", "psutil", "pillow")
    build("monitor-panel", "monitor_app.py", "程序监控面板")
    build("clipboard-panel", "clipboard_panel.py", "剪贴板记录面板")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        tb = traceback.format_exc()
        print(tb, flush=True)
        report("构建日志：打包失败", tb)
        sys.exit(1)
