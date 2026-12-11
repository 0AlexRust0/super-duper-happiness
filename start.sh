#!/bin/bash
set -Eeuo pipefail

: "${PORT:=8080}"
export DISPLAY=:99

mkdir -p /data/profile

echo "Запускаем виртуальный экран..."
Xvfb :99 -screen 0 1365x768x24 -ac +extension RANDR &
XVFB_PID=$!

sleep 2

echo "Запускаем VNC..."
x11vnc \
    -display :99 \
    -forever \
    -shared \
    -nopw \
    -rfbport 5900 \
    -localhost \
    -quiet &
VNC_PID=$!

echo "Запускаем Chromium и Telegram..."
python /app/main.py &
BROWSER_PID=$!

echo "Запускаем noVNC на порту $PORT..."
websockify \
    --web=/usr/share/novnc \
    "$PORT" \
    127.0.0.1:5900 &
WEB_PID=$!

cleanup() {
    echo "Останавливаем процессы..."
    kill "$WEB_PID" "$BROWSER_PID" "$VNC_PID" "$XVFB_PID" 2>/dev/null || true
    wait 2>/dev/null || true
}

trap cleanup TERM INT

set +e
wait -n "$XVFB_PID" "$VNC_PID" "$BROWSER_PID" "$WEB_PID"
STATUS=$?
set -e

cleanup
exit "$STATUS"
