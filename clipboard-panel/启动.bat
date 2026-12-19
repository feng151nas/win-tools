@echo off
chcp 65001 >nul
cd /d "%~dp0"

rem 优先用本机 Python 3.12 的 pythonw（无黑框窗口）
set "PYW=%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe"
if exist "%PYW%" (
    start "" "%PYW%" "%~dp0clipboard_panel.py"
    exit /b 0
)

where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "%~dp0clipboard_panel.py"
    exit /b 0
)

echo 没找到 Python 3（脚本版需要带 tkinter、Pillow 的 Python 3.10+）。
echo 直接双击 剪贴板记录面板.exe 也能用，不需要 Python。
pause
exit /b 1
