#!/usr/bin/env bash
# ccaudit 启动器（macOS / Linux）。
#   ./run.sh           针对 ~/.claude 运行
#   ./run.sh --demo    针对自带样例数据运行
cd "$(dirname "$0")" || exit 1
PY=python3; command -v python3 >/dev/null 2>&1 || PY=python
"$PY" server.py "$@" &
SRV=$!
sleep 1.2
URL="http://127.0.0.1:7842/"
if command -v open >/dev/null 2>&1; then open "$URL"
elif command -v xdg-open >/dev/null 2>&1; then xdg-open "$URL"
else echo "请在浏览器中打开 $URL"; fi
wait $SRV
