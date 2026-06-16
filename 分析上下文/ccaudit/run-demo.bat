@echo off
chcp 65001 >nul
REM ccaudit 启动器（样例数据）。双击即可用样例会话试用。
cd /d "%~dp0"
where python >nul 2>nul && (set PY=python) || (set PY=py)
start "ccaudit server (demo)" cmd /k %PY% server.py --demo
timeout /t 2 >nul
start "" http://127.0.0.1:7842/
echo 如果浏览器没有自动打开，请访问: http://127.0.0.1:7842/
