#!/usr/bin/env bash
# Installs (or updates) keyd-gui and razer-dpi. Safe to run again any time.
# Run it from this folder:   bash install.sh
set -e
cd "$(dirname "$0")"

if [ "$(id -u)" -eq 0 ] && [ -z "$ALLOW_ROOT" ]; then
    echo "Please run this as your normal user (not with sudo)."
    echo "It will ask for your password only when it needs it."
    exit 1
fi

BINDIR="${BINDIR:-/usr/local/bin}"
APPDIR="${APPDIR:-$HOME/.local/share/applications}"

echo "Installing razer-keyd-tools $(cat VERSION)"

missing=()
python3 -c "import PyQt6.QtWidgets" 2>/dev/null || missing+=("python-pyqt6")
command -v keyd >/dev/null 2>&1 || missing+=("keyd")
command -v pkexec >/dev/null 2>&1 || missing+=("polkit")
if [ "${#missing[@]}" -gt 0 ]; then
    echo
    echo "Missing required packages: ${missing[*]}"
    echo "Install them with:   sudo pacman -S ${missing[*]}"
    echo "then run this installer again."
    exit 1
fi
python3 -c "import openrazer.client" 2>/dev/null || {
    echo
    echo "Note: python-openrazer isn't installed. The Mouse tab and the"
    echo "razer-dpi command need it (install 'python-openrazer' from the AUR)."
}

if [ -w "$BINDIR" ]; then SUDO=""; else SUDO="sudo"; fi
$SUDO install -m 755 keyd-gui.py "$BINDIR/keyd-gui"
$SUDO install -m 755 razer-dpi "$BINDIR/razer-dpi"
install -Dm 644 keyd-gui.desktop "$APPDIR/keyd-gui.desktop"
DATADIR="${XDG_DATA_HOME:-$HOME/.local/share}/keyd-gui"
# Background picture: only the first time, so a picture you chose yourself
# in the app is never replaced.
if [ -f mascot.png ] && [ ! -f "$DATADIR/mascot.png" ]; then
    install -Dm 644 mascot.png "$DATADIR/mascot.png"
fi
command -v update-desktop-database >/dev/null 2>&1 \
    && update-desktop-database "$APPDIR" 2>/dev/null || true

# If DPI popups are on, restart them so they use the new version.
if [ "$(razer-dpi popup status 2>/dev/null)" = "on" ]; then
    razer-dpi popup on >/dev/null || true
fi

echo
echo "Done. Installed version $(cat VERSION)."
echo "  - Open it from your app menu (search 'keyd GUI') or run: keyd-gui"
echo "  - Check versions any time:  razer-dpi --version   (the app's title bar"
echo "    shows its version too)"
echo "  - Popup when the DPI changes (Basilisk V3):  razer-dpi popup on"
echo "Your keyd config and DPI steps are not touched by installing."
