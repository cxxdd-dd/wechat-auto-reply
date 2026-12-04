@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在以调试模式启动（会显示控制台窗口和日志）……
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 "%~dp0main.py"
) else (
    python "%~dp0main.py"
)
echo.
echo 程序已退出，按任意键关闭……
pause >nul
