@echo off
chcp 65001 >nul
REM ccaudit 启动器（Windows）。双击即可运行。
cd /d "%~dp0"
where python >nul 2>nul && (set PY=python) || (set PY=py)
echo 正在启动 ccaudit 服务...
start "ccaudit server" cmd /k %PY% server.py %*
REM 等服务起来一会儿，再打开浏览器
timeout /t 2 >nul
start "" http://127.0.0.1:7842/
echo.
echo 如果浏览器没有自动打开，请访问: http://127.0.0.1:7842/
echo （服务在另一个窗口运行，关闭那个窗口即可停止。）
