@echo off
chcp 65001 >nul
cd /d "%~dp0"

rem 优先用本机 Python 3.12 的 pythonw（无黑框窗口）
set "PYW=%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe"
if exist "%PYW%" (
    start "" "%PYW%" "%~dp0monitor_app.py"
    exit /b 0
)

where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "%~dp0monitor_app.py"
    exit /b 0
)

echo 没找到 Python 3（需要带 tkinter 和 psutil 的 Python 3.10 及以上版本）。
echo 请先安装 Python，或打开本文件把 PYW 改成你电脑上的 pythonw.exe 路径。
pause
exit /b 1
