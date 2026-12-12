#!/bin/bash
# Download new versions from GitHub when online (installed later with the Update button).
cd "$(dirname "$0")/.." || exit 0
g() { sudo -u "$(stat -c %U .)" git "$@"; }   # git as the project owner
g remote get-url origin >/dev/null 2>&1 || exit 0
timeout 20 sudo -u "$(stat -c %U .)" git fetch -q origin 2>/dev/null || exit 0
# Only download. The new version is installed when you press "Update" on the control page,
# so the lights never change by themselves during an event.
exit 0
