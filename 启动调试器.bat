@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ==========================================
echo   PhonePad 手柄调试器
echo ==========================================
echo.
echo 正在启动，浏览器会自动打开 http://localhost:8765
echo.
start "" http://localhost:8765
python server.py
pause
