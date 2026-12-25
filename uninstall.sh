#!/usr/bin/env bash
# Removes keyd-gui and razer-dpi. Your keyd config (/etc/keyd) and your DPI
# steps (~/.config/razer-dpi) are left alone.
set -e
BINDIR="${BINDIR:-/usr/local/bin}"
APPDIR="${APPDIR:-$HOME/.local/share/applications}"
razer-dpi popup off >/dev/null 2>&1 || true
if [ -w "$BINDIR" ]; then SUDO=""; else SUDO="sudo"; fi
$SUDO rm -f "$BINDIR/keyd-gui" "$BINDIR/razer-dpi"
rm -f "$APPDIR/keyd-gui.desktop"
echo "Removed keyd-gui and razer-dpi."
