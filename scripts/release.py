# -*- coding: utf-8 -*-
"""把打包好的两个 exe 发布到 GitHub Releases（v1.0.0）。

注意：GitHub 会改写非 ASCII 的附件名，所以附件用英文名。
"""
import json
import os
import sys
import traceback
import urllib.error
import urllib.parse
import urllib.request

REPO = os.environ.get("GITHUB_REPOSITORY", "")
TOKEN = os.environ.get("GITHUB_TOKEN", "")
TAG = "v1.0.0"
TITLE = "v1.0.0 桌面小工具（程序监控面板 + 剪贴板记录面板）"
BODY = (
    "两个 Windows 小工具的单文件 exe（Windows 10/11 64 位，免装 Python）：\n\n"
    "- monitor-panel.exe —— 程序监控面板：看进程、守程序、跑定时任务、管开机自启，带局域网网页版\n"
    "- clipboard-panel.exe —— 剪贴板记录面板：自动记录复制过的文字、图片、文件路径，关机不丢，窗口可置顶、半透明\n\n"
    "说明见仓库里 monitor-panel/使用说明.md 与 clipboard-panel/使用说明.md。"
    "首次运行如提示未知发布者，点“更多信息 → 仍要运行”。"
)
ASSETS = [
    ("程序监控面板.exe", "monitor-panel.exe"),
    ("剪贴板记录面板.exe", "clipboard-panel.exe"),
]
API = "https://api.github.com"

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def report(title, body):
    """把错误信息发到仓库 Issue，方便在外面排查（没权限就忽略）。"""
    if not TOKEN or not REPO:
        return
    data = json.dumps({"title": title, "body": body[:60000]}).encode("utf-8")
    req = urllib.request.Request(
        f"{API}/repos/{REPO}/issues",
        data=data,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "release-script",
        },
    )
    try:
        urllib.request.urlopen(req, timeout=30).read()
    except Exception:
        pass


def call(method, url, data=None, content_type="application/json"):
    headers = {
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "release-script",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    body = None
    if data is not None:
        if content_type == "application/json":
            body = json.dumps(data).encode("utf-8")
        else:
            body = data
        headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, raw


def main():
    if not TOKEN or not REPO:
        raise RuntimeError("缺少 GITHUB_TOKEN / GITHUB_REPOSITORY 环境变量")
    # 1. 清理同名的旧 Release（包括之前失败留下的草稿）
    st, rels = call("GET", f"{API}/repos/{REPO}/releases?per_page=100")
    if st == 200 and isinstance(rels, list):
        for r in rels:
            if r.get("tag_name") == TAG:
                st2, _ = call("DELETE", f"{API}/repos/{REPO}/releases/{r['id']}")
                print("清理旧 Release:", r["id"], "draft=" + str(r.get("draft")), st2, flush=True)
    st, _ = call("DELETE", f"{API}/repos/{REPO}/git/refs/tags/{TAG}")
    print("清理旧 tag:", st, flush=True)
    # 2. 新建 Release（tag 不存在会自动建）
    st, rel = call("POST", f"{API}/repos/{REPO}/releases", {
        "tag_name": TAG,
        "target_commitish": "main",
        "name": TITLE,
        "body": BODY,
        "draft": False,
        "prerelease": False,
    })
    print("创建 Release:", st, flush=True)
    if st != 201:
        raise RuntimeError(f"创建 Release 失败: {st} {rel}")
    upload_url = rel["upload_url"].split("{")[0]
    # 3. 逐个上传附件
    for local, remote in ASSETS:
        with open(local, "rb") as f:
            data = f.read()
        url = upload_url + "?name=" + urllib.parse.quote(remote)
        st, res = call("POST", url, data, "application/octet-stream")
        got = res.get("name") if isinstance(res, dict) else str(res)[:200]
        print("上传:", remote, "->", st, got, flush=True)
        if st != 201:
            raise RuntimeError(f"上传 {remote} 失败: {st} {res}")
    print("Release 发布完成", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        tb = traceback.format_exc()
        print(tb, flush=True)
        report("构建日志：发布 Release 失败", tb)
        sys.exit(1)
