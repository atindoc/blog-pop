#!/usr/bin/env bash
# 安装 BLOG POP 到 GNOME 应用列表。
set -euo pipefail
cd "$(dirname "$0")/.."

app_dir="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
desktop_file="$app_dir/blog-pop.desktop"
mkdir -p "$app_dir"

root_dir="$(pwd)"
sed \
  -e "s#^Exec=.*#Exec=$root_dir/sh/blog-pop-app.sh#" \
  -e "s#^Icon=.*#Icon=$root_dir/static/img/blog-pop.png#" \
  desktop/blog-pop.desktop >"$desktop_file"
chmod 755 sh/blog-pop-app.sh
chmod 644 "$desktop_file"

if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "$app_dir" >/dev/null 2>&1 || true
fi

echo "BLOG POP 已安装到应用列表。"
echo "按 Super 键搜索 BLOG POP，即可直接启动。"
