#!/bin/bash
# Pull new versions from GitHub when online; restart the engine if anything changed.
cd "$(dirname "$0")/.." || exit 0
g() { sudo -u "$(stat -c %U .)" git "$@"; }   # git as the project owner
g remote get-url origin >/dev/null 2>&1 || exit 0
timeout 20 sudo -u "$(stat -c %U .)" git fetch -q origin 2>/dev/null || exit 0
[ "$(g rev-parse HEAD)" = "$(g rev-parse @{u} 2>/dev/null)" ] && exit 0
OLD=$(g rev-parse HEAD)
if g pull -q --ff-only; then
  echo "updated to $(g rev-parse --short HEAD)"
  systemctl restart lightinstall
  g diff --name-only "$OLD" HEAD | grep -q wifi-switch && systemctl restart wifi-switch
fi
