@echo off
chcp 65001 >nul
cd /d "%~dp0"

rem 优先用 py 启动器（Python 3.12）
where pyw >nul 2>nul
if %errorlevel%==0 (
    start "" pyw -3 "%~dp0main.py"
    exit /b 0
)

rem 回退：pythonw 在 PATH 中
where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "%~dp0main.py"
    exit /b 0
)

echo 未找到 Python，请先安装 Python 3.12 并加入 PATH。
pause
exit /b 1
