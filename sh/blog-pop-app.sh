#!/usr/bin/env bash
# BLOG POP 桌面入口：自动启动本地服务，并以独立应用窗口打开。
set -euo pipefail

cd "$(dirname "$0")/.."
root_dir="$(pwd)"
url="http://127.0.0.1:${BLOG_STUDIO_PORT:-8790}"
log_file="${XDG_RUNTIME_DIR:-/tmp}/blog-pop-studio.log"
pid_file="${XDG_RUNTIME_DIR:-/tmp}/blog-pop-studio.pid"

server_ready() {
  curl -fsS --max-time 1 "$url/api/state" >/dev/null 2>&1
}

if ! server_ready; then
  # setsid 让服务不依赖启动器终端；应用页面关闭后，服务自己的 watchdog 会退出。
  setsid python3 "$root_dir/scripts/blog_studio.py" >>"$log_file" 2>&1 < /dev/null &
  server_pid=$!
  printf '%s\n' "$server_pid" >"$pid_file"

  ready=0
  for _ in {1..40}; do
    if server_ready; then
      ready=1
      break
    fi
    sleep 0.1
  done
  if [ "$ready" -ne 1 ]; then
    echo "BLOG POP 启动失败，请查看日志：$log_file" >&2
    exit 1
  fi
fi

if [ "${BLOG_POP_NO_OPEN:-0}" = "1" ]; then
  exit 0
fi

if command -v flatpak >/dev/null 2>&1 && flatpak info com.google.Chrome >/dev/null 2>&1; then
  exec flatpak run com.google.Chrome --app="$url" --class=BlogPop
fi

if [ -x /usr/lib/firefox/firefox ]; then
  exec /usr/lib/firefox/firefox --new-window "$url"
fi

exec xdg-open "$url"
