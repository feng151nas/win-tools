# -*- coding: utf-8 -*-
"""还原源码文件：因为 GitHub 接口只能写文本文件，源码打包成 tar.gz 放在中转地址，
首次运行时下载、校验、解压回仓库并提交。"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import traceback
import urllib.request

URL = "https://aka.doubaocdn.com/s/hAUgJ2eT7M"
SHA256 = "0CFB5134727F930D46C06F6C75A39673E5812B8D2E518BAB620948126EBECEAA"
TARGETS = {
    "monitor_app.py": "monitor-panel/monitor_app.py",
    "monitor_使用说明.md": "monitor-panel/使用说明.md",
    "monitor_启动.bat": "monitor-panel/启动.bat",
    "clipboard_panel.py": "clipboard-panel/clipboard_panel.py",
    "clipboard_使用说明.md": "clipboard-panel/使用说明.md",
    "clipboard_启动.bat": "clipboard-panel/启动.bat",
}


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
            "User-Agent": "restore-script",
        },
    )
    try:
        urllib.request.urlopen(req, timeout=30).read()
    except Exception:
        pass


def run(*cmd):
    print("+", " ".join(cmd), flush=True)
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    print(r.stdout, flush=True)
    if r.stderr:
        print(r.stderr, flush=True)
    if r.returncode != 0:
        raise RuntimeError(f"命令失败({r.returncode}): {' '.join(cmd)}")


def main():
    if all(os.path.exists(p) for p in TARGETS.values()):
        print("源码已存在，跳过", flush=True)
        return
    pkg_dir = "_pkg"
    shutil.rmtree(pkg_dir, ignore_errors=True)
    os.makedirs(pkg_dir, exist_ok=True)
    pkg = os.path.join(pkg_dir, "payload.tar.gz")
    print("下载发布包...", flush=True)
    req = urllib.request.Request(URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(pkg, "wb") as f:
        shutil.copyfileobj(resp, f)
    h = hashlib.sha256(open(pkg, "rb").read()).hexdigest().upper()
    print("sha256:", h, "大小:", os.path.getsize(pkg), flush=True)
    if h != SHA256:
        raise RuntimeError(f"源码包校验失败: {h}")
    with tarfile.open(pkg, "r:gz") as tf:
        print("包内文件:", tf.getnames(), flush=True)
        tf.extractall(pkg_dir)
    for src, dst in TARGETS.items():
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copyfile(os.path.join(pkg_dir, src), dst)
    shutil.rmtree(pkg_dir, ignore_errors=True)
    run("git", "config", "user.name", "github-actions[bot]")
    run("git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    run("git", "add", "-A")
    run("git", "commit", "-m", "docs: 补充源码与使用说明")
    run("git", "push")
    print("源码已还原并提交", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        tb = traceback.format_exc()
        print(tb, flush=True)
        report("构建日志：还原源码失败", tb)
        sys.exit(1)
