# win-tools · Windows 桌面小工具

两个自用的 Windows 小工具：源码 + 打包好的单文件 exe。exe 免装 Python 环境，双击即用（Windows 10/11 64 位）。

## 下载

到 [Releases](https://github.com/feng151nas/win-tools/releases/latest) 下载最新版 exe：

| 下载文件 | 对应程序 | 大小 |
| --- | --- | --- |
| `monitor-panel.exe` | 程序监控面板：看进程、守程序、跑定时任务、管开机自启 + 局域网网页版 | 约 12 MB |
| `clipboard-panel.exe` | 剪贴板记录面板：自动记录复制过的文字、图片、文件路径，关机不丢 | 约 29 MB |

> 附件名是英文的（GitHub 会掉中文附件名），下载后改名成 `程序监控面板.exe` / `剪贴板记录面板.exe` 不影响使用。
> 首次运行 Windows 可能提示“未知发布者”，点“更多信息 → 仍要运行”即可。

## 1. 程序监控面板

一个 Windows 桌面小工具，做四件事：看进程、守程序、跑定时任务、管开机自启，另外带一个局域网网页版。

- 源码：[monitor-panel/monitor_app.py](monitor-panel/monitor_app.py)
- 说明：[monitor-panel/使用说明.md](monitor-panel/使用说明.md)
- 启动：双击 exe；或 `启动.bat` + `monitor_app.py`（需 Python 3 + psutil）
- 数据：`config.json`、`运行日志.log` 生成在 exe 同目录

## 2. 剪贴板记录面板

常驻后台的剪贴板小工具：复制过的文字、图片、文件路径自动记下来存到硬盘，关程序、关机都不丢，只能手动清除。

- 源码：[clipboard-panel/clipboard_panel.py](clipboard-panel/clipboard_panel.py)
- 说明：[clipboard-panel/使用说明.md](clipboard-panel/使用说明.md)
- 启动：双击 exe；或 `启动.bat` + `clipboard_panel.py`（需 Python 3 + Pillow）
- 数据：`剪贴板记录.jsonl`、`剪贴板图片\` 生成在 exe 同目录

## 从源码打包

```
pip install pyinstaller psutil pillow
cd monitor-panel && pyinstaller --noconfirm --clean --onefile --windowed --name "程序监控面板" monitor_app.py
cd clipboard-panel && pyinstaller --noconfirm --clean --onefile --windowed --name "剪贴板记录面板" clipboard_panel.py
```

推送到 main 分支后，GitHub Actions 会自动打包并发布到 Releases。

## 许可

[MIT](LICENSE)
