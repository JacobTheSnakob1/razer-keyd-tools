#!/usr/bin/env python3
"""keyd-gui: a small Qt front end for editing and applying keyd configs.

Requires: keyd, python-pyqt6, polkit (pkexec).
Edits /etc/keyd/*.conf, validates with `keyd check`, installs with pkexec and
reloads keyd. Includes a live key monitor so you can capture key names and
device IDs by pressing keys instead of typing them.
"""

import fcntl
import html
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from PyQt6.QtCore import QObject, QProcess, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QFontDatabase, QKeySequence, QPalette, QShortcut
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QCompleter, QDialog,
    QDialogButtonBox, QDockWidget, QFormLayout, QGroupBox, QHBoxLayout,
    QHeaderView, QInputDialog, QLabel, QLineEdit, QListWidget, QMainWindow,
    QMenu, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea,
    QStackedWidget,
    QTabWidget, QTableWidget, QTableWidgetItem, QToolButton, QVBoxLayout,
    QWidget,
)

from PyQt6.QtCore import QEvent, QPointF, QRectF
from PyQt6.QtGui import (QColor, QBrush, QFont, QFontMetricsF, QImage,
                         QPainterPathStroker,
                         QPainter, QPainterPath, QPen, QPixmap, QPolygonF)
from PyQt6.QtWidgets import (QButtonGroup, QFileDialog, QFrame,
                             QListWidgetItem, QSlider, QSpinBox)

APP_VERSION = "1.6"
CONFIG_DIR = Path("/etc/keyd")
DEFAULT_TEMPLATE = "[ids]\n*\n\n[main]\n"

FALLBACK_KEYS = (
    [chr(c) for c in range(ord("a"), ord("z") + 1)]
    + [str(n) for n in range(10)]
    + [f"f{n}" for n in range(1, 25)]
    + ["esc", "tab", "space", "enter", "backspace", "capslock", "leftshift",
       "rightshift", "leftcontrol", "rightcontrol", "leftalt", "rightalt",
       "leftmeta", "rightmeta", "up", "down", "left", "right", "home", "end",
       "pageup", "pagedown", "insert", "delete", "minus", "equal", "grave",
       "leftbrace", "rightbrace", "semicolon", "apostrophe", "comma", "dot",
       "slash", "backslash", "mute", "volumeup", "volumedown", "playpause"]
)

# Runs as root via pkexec: $1 = temp file, $2 = target path.
SAVE_SCRIPT = (
    'mkdir -p "$(dirname "$2")" && '
    '{ [ ! -f "$2" ] || cp -a "$2" "$2.bak"; } && '
    'install -m 644 "$1" "$2" && '
    '{ keyd reload || echo "Saved, but keyd reload failed. '
    'Is the keyd service running?" >&2; }'
)


def mono_font():
    return QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)


# --------------------------------------------------------------------------
# Config model
# --------------------------------------------------------------------------

class Section:
    """A [section] of a keyd config. lines: [kind, a, b] with kind in
    'bind' (key, value), 'id' (device id line), 'raw' (comment/blank/other)."""

    def __init__(self, name):
        self.name = name
        self.lines = []


def parse_config(text):
    sections = [Section(None)]  # preamble (anything before the first header)
    cur = sections[0]
    for raw in text.splitlines():
        s = raw.strip()
        m = re.match(r"^\[(.+)\]$", s)
        if m:
            cur = Section(m.group(1).strip())
            sections.append(cur)
            continue
        if not s or s.startswith("#"):
            cur.lines.append(["raw", raw, ""])
        elif cur.name == "ids":
            cur.lines.append(["id", s, ""])
        elif cur.name is not None and "=" in s:
            k, v = s.split("=", 1)
            cur.lines.append(["bind", k.strip(), v.strip()])
        else:
            cur.lines.append(["raw", raw, ""])
    return sections


def serialize(sections):
    out = []
    for sec in sections:
        lines = list(sec.lines)
        while lines and lines[-1][0] == "raw" and not lines[-1][1].strip():
            lines.pop()
        if sec.name is None:
            if not lines:
                continue
        else:
            out.append(f"[{sec.name}]")
        for kind, a, b in lines:
            out.append(f"{a} = {b}" if kind == "bind" else a)
        out.append("")
    return "\n".join(out).rstrip("\n") + "\n"


def find_section(sections, name):
    for s in sections:
        if s.name == name:
            return s
    return None


def ensure_section(sections, name):
    s = find_section(sections, name)
    if s is None:
        s = Section(name)
        sections.append(s)
    return s


def ensure_ids(sections):
    s = find_section(sections, "ids")
    if s is None:
        s = Section("ids")
        sections.insert(1, s)
    return s


def append_line(section, line):
    idx = len(section.lines)
    while idx > 0 and section.lines[idx - 1][0] == "raw" \
            and not section.lines[idx - 1][1].strip():
        idx -= 1
    section.lines.insert(idx, line)


def set_bind(section, key, value):
    for line in section.lines:
        if line[0] == "bind" and line[1] == key:
            line[2] = value
            return
    append_line(section, ["bind", key, value])


def allowed_ids(sections):
    """Device IDs this config is limited to, or None if it matches anything."""
    sec = find_section(sections, "ids")
    if not sec:
        return None
    ids = [l[1] for l in sec.lines if l[0] == "id"]
    if not ids or "*" in ids:
        return None
    out = set()
    for i in ids:
        if i.startswith("-"):
            continue
        m = re.search(r"([0-9a-fA-F]{4}:[0-9a-fA-F]{4})", i)
        if m:
            out.add(m.group(1).lower())
    return out or None


def load_key_names():
    try:
        out = subprocess.run(["keyd", "list-keys"], capture_output=True,
                             text=True, timeout=3).stdout
        names = [l.split()[0] for l in out.splitlines() if l.strip()]
    except Exception:
        names = []
    return names or FALLBACK_KEYS


def make_completer(names, parent):
    c = QCompleter(names, parent)
    c.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
    return c


# --------------------------------------------------------------------------
# Live monitor (wraps `keyd monitor`)
# --------------------------------------------------------------------------

# Runs as root via pkexec: $1 = 1 to pause keyd while listening, 0 not to.
# keyd grabs the devices it manages (EVIOCGRAB), so `keyd monitor` can only
# see them while the keyd service is stopped. The helper stops keyd, listens,
# and starts keyd again when keyd-gui closes our stdin (Stop, Cancel, quit,
# or a crash all close it) or after 15 minutes at the latest.
MONITOR_HELPER = r'''
was=
if [ "$1" = 1 ] && systemctl is-active --quiet keyd; then
  systemctl stop keyd || { echo "@@pause-failed"; exit 3; }
  was=1
  echo "@@keyd-paused"
fi
stdbuf -oL keyd monitor </dev/null &
m=$!
cleanup() {
  kill "$m" 2>/dev/null
  wait "$m" 2>/dev/null
  if [ -n "$was" ]; then systemctl start keyd; fi
}
trap cleanup EXIT
trap 'exit 0' HUP INT TERM
trap '' PIPE
timeout 900 cat >/dev/null
'''

# How long to keep keyd paused after a capture, in case another follows
# (e.g. the second Capture button in the same dialog).
RESUME_DELAY_MS = 15000
VIRTUAL_VENDOR = "0fac"   # keyd's own virtual keyboard / pointer


def keyd_active():
    try:
        return subprocess.run(["systemctl", "is-active", "--quiet", "keyd"],
                              timeout=2).returncode == 0
    except Exception:
        return False


class Monitor(QObject):
    line = pyqtSignal(str)
    # NB: must not be named "event" - that shadows QObject.event()
    keyEvent = pyqtSignal(str, str, str, str)  # device name, id, key, state
    device = pyqtSignal(str, str)           # device name, id
    stateChanged = pyqtSignal(bool)
    pausedChanged = pyqtSignal(bool)        # keyd paused for capturing
    problem = pyqtSignal(str)               # capture could not go ahead

    ID_RE = re.compile(r"\b([0-9a-fA-F]{4}:[0-9a-fA-F]{4})\b")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.proc = None
        self.buf = ""
        self.privileged = False
        self.pause_mode = False   # this helper was asked to pause keyd
        self.paused = False       # ...and has confirmed it did
        self.restart_after = False
        self.got_events = False
        self.stopping = False
        self.capture_cb = None
        self.capture_ids = None
        self.virtual_hint_shown = False
        self.switching = False    # restarting to pause keyd, not stopping
        self.resume_timer = QTimer(self)
        self.resume_timer.setSingleShot(True)
        self.resume_timer.timeout.connect(self._resume_if_idle)

    def running(self):
        return self.proc is not None and \
            self.proc.state() != QProcess.ProcessState.NotRunning

    def start(self, privileged=False, pause=False):
        """Try without root first (works if you're in the keyd group); the
        caller falls back to pkexec automatically if that fails. With
        pause=True keyd is stopped while listening, so the devices it
        manages can be heard."""
        if self.running():
            return
        self.privileged = privileged or pause
        self.pause_mode = pause
        self.paused = False
        self.buf = ""
        self.got_events = False
        self.stopping = False
        p = QProcess(self)
        p.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        p.readyRead.connect(self._read)
        p.finished.connect(self._finished)
        p.errorOccurred.connect(self._error)
        self.proc = p
        if self.privileged:
            p.start("pkexec", ["sh", "-c", MONITOR_HELPER, "keyd-gui-monitor",
                               "1" if pause else "0"])
        else:
            p.start("stdbuf", ["-oL", "keyd", "monitor"])
        self.stateChanged.emit(True)

    def stop(self, keep_capture=False):
        if not keep_capture:
            self.end_capture(schedule_resume=False)
        self.resume_timer.stop()
        p = self.proc
        if not p:
            return
        self.stopping = True
        for sig, slot in ((p.readyRead, self._read),
                          (p.finished, self._finished),
                          (p.errorOccurred, self._error)):
            try:
                sig.disconnect(slot)
            except TypeError:
                pass
        p.finished.connect(p.deleteLater)
        # The root helper can't be signalled by us, but it exits (and
        # starts keyd again if it paused it) as soon as its input closes.
        p.closeWriteChannel()
        p.terminate()
        self.proc = None
        self.buf = ""
        was_paused, self.paused, self.pause_mode = self.paused, False, False
        self.stateChanged.emit(False)
        if was_paused:
            self.pausedChanged.emit(False)
            self.line.emit("Turning keyd back on - your remaps are active "
                           "again.")

    # ---- capturing ---------------------------------------------------------

    def begin_capture(self, callback, ids=None):
        """Call callback(key) on the next key press from one of ids (or any
        real device). Pauses keyd first if it's running, because keyd hides
        the devices it manages from everyone else."""
        self.resume_timer.stop()
        self.capture_cb = callback
        self.capture_ids = ids
        if self.running() and self.pause_mode:
            return                      # already paused (or asking)
        if keyd_active():
            was_running = self.running()
            self.restart_after = was_running and not self.privileged
            if was_running:
                self.stop(keep_capture=True)
            self.line.emit("Pausing keyd so it can hear your device. Your "
                           "remaps are off until you finish.")
            self.start(pause=True)
        elif not self.running():
            self.start()

    def start_live(self):
        """Listen to every key until stop_live(), with keyd paused."""
        self.resume_timer.stop()
        if self.running() and self.pause_mode:
            return
        pause = keyd_active()
        if self.running():
            if not pause:
                return
            self.restart_after = not self.privileged
            self.switching = True
            self.stop()
            self.switching = False
        self.start(pause=pause)

    def stop_live(self):
        if self.pause_mode:
            self.resume_remaps()
        else:
            self.stop()

    def end_capture(self, schedule_resume=True):
        self.capture_cb = None
        if schedule_resume:
            self._schedule_resume()

    def resume_remaps(self):
        """Stop listening and start keyd again now, if we paused it."""
        self.capture_cb = None
        self.resume_timer.stop()
        if not (self.pause_mode and self.proc):
            return
        restart = self.restart_after
        self.restart_after = False
        self.stop()
        if restart:
            self.start()

    def _schedule_resume(self):
        if self.pause_mode and self.proc:
            self.resume_timer.start(RESUME_DELAY_MS)

    def _resume_if_idle(self):
        if self.capture_cb is None:
            self.resume_remaps()

    # ---- output ------------------------------------------------------------

    def _read(self):
        if not self.proc:
            return
        data = bytes(self.proc.readAll()).decode(errors="replace")
        self.buf += data
        while "\n" in self.buf:
            ln, self.buf = self.buf.split("\n", 1)
            ln = ln.rstrip("\r")
            if ln.strip():
                self._handle(ln)

    def _handle(self, ln):
        if ln.startswith("@@"):
            if ln == "@@keyd-paused":
                self.paused = True
                self.pausedChanged.emit(True)
                self.line.emit("keyd is paused. Remaps are off while you "
                               "capture or teach keys, and come back on "
                               "automatically.")
            elif ln == "@@pause-failed":
                self.line.emit("Could not pause keyd.")
            return
        self.line.emit(ln)
        parts = ln.split("\t")
        if len(parts) >= 3:
            mm = re.match(r"^(\S+)\s+(down|up|repeat)$", parts[-1].strip())
            idm = self.ID_RE.search(parts[1])
            if mm and idm:
                name, did = parts[0].strip(), idm.group(1).lower()
                key, st = mm.group(1), mm.group(2)
                self.got_events = True
                self.device.emit(name, did)
                self.keyEvent.emit(name, did, key, st)
                if did.startswith(VIRTUAL_VENDOR + ":"):
                    # Output of keyd itself, i.e. already remapped: never
                    # use it for capturing, but say why nothing happens.
                    if not self.virtual_hint_shown:
                        self.virtual_hint_shown = True
                        self.line.emit(
                            "(Note: \"keyd virtual keyboard/pointer\" lines "
                            "are keys AFTER keyd remapped them. While keyd "
                            "is running, the devices it manages - like your "
                            "Tartarus and mouse - only show up this way. "
                            "Capture and Teach pause keyd briefly so they "
                            "can hear the real keys.)")
                    return
                if st == "down" and self.capture_cb and (
                        not self.capture_ids or did in self.capture_ids):
                    cb, self.capture_cb = self.capture_cb, None
                    cb(key)
                    if self.capture_cb is None:
                        self._schedule_resume()
                return
        mm = re.match(r"^device added:\s*(\S+)\s+(.*?)(?:\s+\(.*\))?$", ln)
        if mm:
            idm = self.ID_RE.match(mm.group(1))
            if idm:
                # keyd may append a hash after vendor:product; keep only
                # the 4:4 hex ID and drop it from the device name.
                name = re.sub(r"^[0-9a-fA-F]{8}\s+", "", mm.group(2).strip())
                self.device.emit(name, idm.group(1).lower())

    def _finished(self, code, _status):
        if self.pause_mode:
            was_paused = self.paused
            waiting = self.capture_cb is not None
            self.capture_cb = None
            self.resume_timer.stop()
            self.proc = None
            self.paused = self.pause_mode = False
            self.stateChanged.emit(False)
            if was_paused:
                self.pausedChanged.emit(False)
                self.line.emit("keyd is running again - your remaps are "
                               "back on.")
            if waiting and code in (126, 127):
                self.problem.emit(
                    "keyd-gui needs your password to pause keyd for a "
                    "moment. While keyd is running, it keeps the Tartarus "
                    "and mouse to itself, so nothing else can hear their "
                    "keys.\n\nNothing was changed. Try again and enter "
                    "your password when asked.")
            elif waiting and code == 3:
                self.problem.emit("Could not pause keyd, so the keypress "
                                  "can't be heard. Nothing was changed.")
            elif waiting:
                self.problem.emit("Stopped listening (no key was pressed "
                                  "for 15 minutes). Your remaps are back on.")
            return
        failed_unprivileged = (code != 0 and not self.privileged
                               and not self.stopping and not self.got_events)
        self.proc = None
        self.stateChanged.emit(False)
        if failed_unprivileged:
            self.line.emit("Monitor needs elevated access; asking for "
                           "permission...")
            self.start(privileged=True)

    def _error(self, err):
        if err == QProcess.ProcessError.FailedToStart:
            pause = self.pause_mode
            waiting = self.capture_cb is not None
            self.proc = None
            self.pause_mode = self.paused = False
            self.stateChanged.emit(False)
            self.line.emit("Could not start the monitor (is keyd, "
                           "coreutils or polkit missing?).")
            if pause:
                self.capture_cb = None
                if waiting:
                    self.problem.emit("Could not start pkexec (polkit), so "
                                      "keyd can't be paused for capturing.")
            elif not self.privileged:
                self.start(privileged=True)


# --------------------------------------------------------------------------
# Dialogs
# --------------------------------------------------------------------------

class CaptureButton(QPushButton):
    """Toggle button: press it, then press a key on the physical device."""
    captured = pyqtSignal(str)

    def __init__(self, monitor, allowed=None, parent=None):
        super().__init__("Capture", parent)
        self.monitor = monitor
        self.allowed = allowed
        self.setCheckable(True)
        self.setToolTip("Click, then press the key on your device. "
                        "Your remaps pause for a moment while it listens.")
        self.toggled.connect(self._toggled)
        monitor.problem.connect(self._problem)

    def _problem(self, _msg):
        if self.isChecked():
            self.setChecked(False)

    def _toggled(self, on):
        if on:
            self.setText("Press a key...")
            self.monitor.begin_capture(self._got, self.allowed)
        else:
            self.setText("Capture")
            self.monitor.end_capture()

    def _got(self, key):
        self.captured.emit(key)
        self.setChecked(False)


# ---- plain-English helpers -------------------------------------------------

MOD_LAYERS = [("control", "Ctrl"), ("shift", "Shift"), ("alt", "Alt"),
              ("meta", "Meta (Windows / Super key)"), ("altgr", "AltGr")]
LAYER_LABEL = dict(MOD_LAYERS)
LABEL_TO_LAYER = {label: name for name, label in MOD_LAYERS}
MOD_KEY_TO_LAYER = {
    "leftcontrol": "control", "rightcontrol": "control",
    "leftshift": "shift", "rightshift": "shift",
    "leftalt": "alt", "rightalt": "altgr",
    "leftmeta": "meta", "rightmeta": "meta",
}
MOD_PREFIX = {"C": "Ctrl", "A": "Alt", "S": "Shift", "M": "Meta", "G": "AltGr"}


def describe_action(a):
    """Plain-English description of a keyd action."""
    a = a.strip()
    if not a:
        return ""
    m = re.match(r"^(layer|toggle|oneshot)\(\s*([^),]+?)\s*\)$", a)
    if m:
        kind, name = m.groups()
        label = LAYER_LABEL.get(name)
        if kind == "layer":
            return (f"Acts as {label} while you hold it" if label else
                    f"Switches to the {layer_label(name)} layer while you "
                    "hold it")
        if kind == "toggle":
            return (f"Turns the {layer_label(name)} layer on or off each time "
                    "you press it")
        return f"Applies '{name}' to the next key you press only"
    m = re.match(r"^overload\(\s*([^,]+?)\s*,\s*(.+?)\s*\)$", a)
    if m:
        hold, tap = m.groups()
        h = (f"acts as {LAYER_LABEL[hold]}" if hold in LAYER_LABEL
             else f"switches to the {layer_label(hold)} layer")
        return f"Tap it: presses {tap}.  Hold it: {h}"
    m = re.match(r"^macro\((.*)\)$", a)
    if m:
        return f"Types this sequence: {m.group(1)}"
    if a in MOD_KEY_TO_LAYER:
        return f"Acts as {LAYER_LABEL[MOD_KEY_TO_LAYER[a]]} while you hold it"
    m = re.match(r"^((?:[CMASG]-)*)([A-Za-z0-9_]+)$", a)
    if m:
        mods = [MOD_PREFIX[x[0]] for x in re.findall(r"[CMASG]-", m.group(1))]
        return "Presses " + "+".join(mods + [m.group(2)])
    return "Custom keyd action"


def referenced_layers(a):
    """Names of non-built-in layers an action points at."""
    a = a.strip()
    names = []
    m = re.match(r"^(?:layer|toggle|oneshot)\(\s*([^),]+?)\s*\)$", a)
    if m:
        names.append(m.group(1))
    m = re.match(r"^overload\(\s*([^,]+?)\s*,", a)
    if m:
        names.append(m.group(1))
    return [n for n in names if n not in LAYER_LABEL and n != "main"]


# --------------------------------------------------------------------------
# Friendly names, change list, theme
# --------------------------------------------------------------------------

TARTARUS_ID = "1532:0244"
KNOWN_DEVICES = {TARTARUS_ID: "Tartarus Pro", "1532:0099": "Basilisk V3",
                 "1532:0203": "BlackWidow Chroma"}


def connected_devices():
    """{usb id: name} of the keyboards, keypads and mice plugged in now."""
    try:
        text = Path("/proc/bus/input/devices").read_text(errors="replace")
    except OSError:
        return {}
    out = {}
    for block in text.split("\n\n"):
        i = re.search(r"Vendor=([0-9a-f]{4}) Product=([0-9a-f]{4})", block)
        n = re.search(r'N: Name="(.*)"', block)
        h = re.search(r"H: Handlers=(.*)", block)
        if not (i and n and h) or not re.search(r"\bkbd\b|\bmouse\d", h[1]):
            continue
        did = f"{i[1]}:{i[2]}"
        if i[1] in ("0000", "001f", VIRTUAL_VENDOR):  # 001f: PC speaker
            continue
        name = KNOWN_DEVICES.get(did) or re.sub(r"^(\w+) \1\b", r"\1", n[1])
        if did not in out or len(name) < len(out[did]):
            out[did] = name     # one device shows up several times
    return out


def device_label(did, connected=None):
    if did == "*":
        return "All keyboards"
    if did.startswith("-"):
        return "Not: " + device_label(did[1:], connected)
    m = re.search(r"[0-9a-f]{4}:[0-9a-f]{4}", did.lower())
    key = m.group(0) if m else did
    return (KNOWN_DEVICES.get(key) or (connected or {}).get(key)
            or f"Unknown device ({did})")


def layer_label(name):
    if name == "main":
        return "Normal"
    if name == "global":
        return "Options"
    return name[:1].upper() + name[1:]


def config_changes(old, new):
    """Plain-English list of what differs between two configs."""
    def read(text):
        binds, ids, layers = {}, [], []
        for s in parse_config(text):
            if s.name not in (None, "ids"):
                layers.append(s.name)
            for kind, a, b in s.lines:
                if kind == "bind":
                    binds[s.name, a] = b
                elif kind == "id":
                    ids.append(a)
        return binds, ids, layers
    (ob, oi, ol), (nb, ni, nl) = read(old), read(new)
    out = [f"Layer added: {layer_label(n)}" for n in nl if n not in ol]
    out += [f"Layer removed: {layer_label(n)}" for n in ol if n not in nl]
    out += [f"Device added: {device_label(i)}" for i in ni if i not in oi]
    out += [f"Device removed: {device_label(i)}" for i in oi if i not in ni]
    for (layer, key), act in nb.items():
        if ob.get((layer, key)) != act:
            what = act if layer == "global" else describe_action(act)
            out.append(f"{layer_label(layer)}, {key}: {what}")
    out += [f"{layer_label(layer)}, {key}: cleared"
            for layer, key in ob if (layer, key) not in nb and layer in nl]
    return out or (["Comments or spacing"] if old != new else [])


APP_QSS = """
QToolTip { background: #1b1b1b; color: #eeeeee; border: 1px solid #444; }
QPushButton, QToolButton { background: #1f1f1f; color: #dddddd;
    border: 1px solid #3a3a3a; padding: 6px 12px; border-radius: 4px; }
QPushButton:hover, QToolButton:hover { border-color: #44d62c; }
QPushButton:checked, QToolButton:checked { border-color: #44d62c;
    background: #12301a; }
QPushButton:disabled, QToolButton:disabled { color: #5a5a5a;
    border-color: #2a2a2a; }
QPushButton:default { border-color: #2f7d22; }
QPushButton::menu-indicator { image: none; width: 0; }
QToolButton#miki { padding: 5px 8px; }
QCheckBox { spacing: 8px; }
QCheckBox::indicator { width: 14px; height: 14px; border: 1px solid #777;
    border-radius: 3px; background: #1b1b1b; }
QCheckBox::indicator:hover { border-color: #44d62c; }
QCheckBox::indicator:checked { background: #44d62c; border-color: #44d62c; }
QCheckBox::indicator:disabled { border-color: #3a3a3a; }
QCheckBox:disabled { color: #5a5a5a; }
QLineEdit, QPlainTextEdit, QListWidget, QTableWidget {
    background: rgba(17, 17, 17, 215); color: #e6e6e6;
    border: 1px solid #333; border-radius: 4px;
    selection-background-color: #2f7d22; selection-color: #ffffff; }
QLineEdit { padding: 5px; }
QLineEdit:focus { border-color: #44d62c; }
QListWidget::item { padding: 4px; }
QListWidget::item:hover { background: #1f2f1f; }
QListWidget::item:selected { background: #1d4a18; color: #ffffff; }
QTableWidget { gridline-color: #2a2a2a; }
QHeaderView::section { background: #1b1b1b; color: #aaaaaa; border: none;
    border-bottom: 1px solid #333; padding: 5px; }
QGroupBox { border: 1px solid #2f2f2f; border-radius: 6px;
    margin-top: 20px; padding-top: 6px; }
QGroupBox::title { subcontrol-origin: margin; subcontrol-position: top left;
    padding: 2px 4px; color: #cfcfcf; font-weight: bold; }
QTabWidget::pane { border: none; border-top: 1px solid #2f2f2f;
    background: transparent; }
QTabBar { background: transparent; }
QTabBar::tab { background: transparent; color: #8a8a8a; font-weight: bold;
    padding: 8px 18px; border-bottom: 2px solid transparent; }
QTabBar::tab:hover { color: #dddddd; }
QTabBar::tab:selected { color: #ffffff; border-bottom: 2px solid #44d62c; }
QMenu { background: #1b1b1b; color: #dddddd; border: 1px solid #3a3a3a; }
QMenu::item { padding: 6px 26px 6px 22px; }
QMenu::item:selected { background: #1d4a18; }
QMenu::item:disabled { color: #666; }
QMenu::separator { height: 1px; background: #333; margin: 4px 8px; }
#savebar { background: #33230d; border: 1px solid #7a5316;
    border-radius: 6px; }
#savebar QLabel { color: #f0b35a; font-weight: bold; }
#savebar QPushButton#save { background: #2f7d22; color: #ffffff;
    border-color: #44d62c; font-weight: bold; }
"""


def apply_theme(app):
    """The same dark look everywhere, whatever the desktop theme is."""
    app.setStyle("Fusion")
    pal = QPalette()
    role = QPalette.ColorRole
    for r, c in ((role.Window, "#121212"), (role.WindowText, "#dddddd"),
                 (role.Base, "#141414"), (role.AlternateBase, "#1b1b1b"),
                 (role.Text, "#e6e6e6"), (role.Button, "#1f1f1f"),
                 (role.ButtonText, "#dddddd"), (role.BrightText, "#ffffff"),
                 (role.ToolTipBase, "#1b1b1b"), (role.ToolTipText, "#eeeeee"),
                 (role.PlaceholderText, "#777777"), (role.Link, "#44d62c"),
                 (role.Highlight, "#2f7d22"),
                 (role.HighlightedText, "#ffffff")):
        pal.setColor(r, QColor(c))
    for r in (role.Text, role.ButtonText, role.WindowText):
        pal.setColor(QPalette.ColorGroup.Disabled, r, QColor("#5a5a5a"))
    app.setPalette(pal)
    app.setStyleSheet(APP_QSS)


class BindingDialog(QDialog):
    CHOICES = [
        ("key", "Press a different key"),
        ("shortcut", "Press a shortcut (like Ctrl+C)"),
        ("modifier", "Act as Ctrl / Shift / Alt / Meta while I hold it"),
        ("layer", "Switch to another layer while I hold it"),
        ("overload", "Tap = press a key, Hold = act as Ctrl/Shift/Alt/... "
                     "or a layer"),
        ("macro", "Type a sequence of keys (macro)"),
        ("advanced", "Advanced (toggle, one-shot, or raw keyd text)"),
    ]
    MODS = [("C", "Ctrl"), ("A", "Alt"), ("S", "Shift"), ("M", "Meta"),
            ("G", "AltGr")]

    def __init__(self, parent, monitor, key_names, layers, key="", action="",
                 allowed=None, option_mode=False, layer="main",
                 key_known=False):
        super().__init__(parent)
        self._ready = False
        self.layer = layer
        self.key_known = key_known and bool(key)
        self.key_title = short_key_name(key) if key else ""
        self.monitor = monitor
        self.option_mode = option_mode
        self.setWindowTitle("Edit setting" if option_mode
                            else f"Change {self.key_title}" if self.key_known
                            else "Edit key remap")
        self.setMinimumWidth(620)
        layout = QVBoxLayout(self)

        self.warn = QLabel()
        self.warn.setWordWrap(True)
        self.warn.setStyleSheet("color: #e67e22;")
        self.warn.setMinimumHeight(58)
        self.warn.setAlignment(Qt.AlignmentFlag.AlignTop
                               | Qt.AlignmentFlag.AlignLeft)
        self.plain = QLabel()
        self.plain.setWordWrap(True)
        self.plain.setMinimumHeight(22)
        self.line = QLabel()
        self.line.setFont(mono_font())
        self.line.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)

        if option_mode:
            form = QFormLayout()
            layout.addLayout(form)
            self.key_edit = QLineEdit(key)
            self.custom = QLineEdit(action)
            form.addRow("Setting name:", self.key_edit)
            form.addRow("Value:", self.custom)
            self.key_edit.textChanged.connect(self.refresh)
            self.custom.textChanged.connect(self.refresh)
            layout.addWidget(self.warn)
        else:
            self._build_remap_ui(layout, key_names, layers, allowed)
            layout.addWidget(self.plain)
            layout.addWidget(self.warn)
            adv = QCheckBox("Show the config line (advanced)")
            adv.toggled.connect(self.line.setVisible)
            self.line.hide()
            layout.addWidget(adv)
            layout.addWidget(self.line)

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                              | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        self.ok_btn = bb.button(QDialogButtonBox.StandardButton.Ok)
        layout.addWidget(bb)

        if not option_mode:
            self.key_edit.setText(key)
            self.load_action(action)
        self._ready = True
        self.refresh()
        if self.key_known and self.choice() == "key":
            self.key_out.setFocus()
            self.key_out.selectAll()

    # ---- UI --------------------------------------------------------------

    def _help(self, text):
        lab = QLabel(text)
        lab.setWordWrap(True)
        lab.setStyleSheet("color: gray;")
        return lab

    def _key_row(self, edit, key_names, allowed, placeholder):
        edit.setPlaceholderText(placeholder)
        edit.setCompleter(make_completer(key_names, self))
        cap = CaptureButton(self.monitor, allowed)
        cap.captured.connect(edit.setText)
        row = QHBoxLayout()
        row.addWidget(edit, 1)
        row.addWidget(cap)
        return row

    def _build_remap_ui(self, layout, key_names, layers, allowed):
        # step 1
        g = QGroupBox("1.  Which key on your device do you want to change?")
        v = QVBoxLayout(g)
        self.key_edit = QLineEdit()
        v.addLayout(self._key_row(
            self.key_edit, key_names, allowed,
            "Click Capture, then press the key on your device"))
        v.addWidget(self._help(
            "Tip: Capture reads the key from the keyboard/mouse you're "
            "limiting this file to, so you don't have to know its name."))
        layout.addWidget(g)
        g.setVisible(not self.key_known)

        # step 2
        where = ("" if self.layer == "main"
                 else f" in {layer_label(self.layer)}")
        g = QGroupBox(f"What should  {self.key_title}  do{where}?"
                      if self.key_known else "2.  What should that key do?")
        v = QVBoxLayout(g)
        self.type = QComboBox()
        for _id, label in self.CHOICES:
            self.type.addItem(label)
        v.addWidget(self.type)
        self.stack = QStackedWidget()
        v.addWidget(self.stack)
        layout.addWidget(g)

        # page: key
        p = QWidget()
        pv = QVBoxLayout(p)
        pv.setContentsMargins(0, 8, 0, 0)
        pv.addWidget(QLabel("The computer will press this key instead:"))
        self.key_out = QLineEdit()
        pv.addLayout(self._key_row(self.key_out, key_names, allowed,
                                   "e.g. f13   (click Capture and press it)"))
        pv.addWidget(self._help(
            "Example: pressing 1 on your device sends F13. F13-F24 are handy "
            "because you can assign them to anything in games or KDE "
            "shortcuts."))
        self.stack.addWidget(p)

        # page: shortcut
        p = QWidget()
        pv = QVBoxLayout(p)
        pv.setContentsMargins(0, 8, 0, 0)
        pv.addWidget(QLabel("Tick the modifier keys to hold, then choose the "
                            "key to press with them:"))
        mr = QHBoxLayout()
        self.mod_boxes = []
        for sym, label in self.MODS:
            cb = QCheckBox(label)
            cb.toggled.connect(self.refresh)
            self.mod_boxes.append((sym, cb))
            mr.addWidget(cb)
        mr.addStretch(1)
        pv.addLayout(mr)
        self.sc_key = QLineEdit()
        pv.addLayout(self._key_row(self.sc_key, key_names, allowed,
                                   "the key, e.g. c   (not a modifier)"))
        pv.addWidget(self._help(
            "Example: tick Ctrl and type c to send Ctrl+C. To make a key "
            "act as Ctrl all by itself, use \"Act as Ctrl / Shift / Alt / "
            "Meta\" from the list above instead."))
        self.stack.addWidget(p)

        # page: modifier
        p = QWidget()
        pv = QVBoxLayout(p)
        pv.setContentsMargins(0, 8, 0, 0)
        pv.addWidget(QLabel("While you hold the key, it counts as:"))
        self.mod_combo = QComboBox()
        for name, label in MOD_LAYERS:
            self.mod_combo.addItem(label, name)
        self.mod_combo.currentIndexChanged.connect(self.refresh)
        pv.addWidget(self.mod_combo)
        pv.addWidget(self._help(
            "Good for turning a spare key into an extra Ctrl, Shift, Alt "
            "or Meta key."))
        self.stack.addWidget(p)

        # page: layer
        p = QWidget()
        pv = QVBoxLayout(p)
        pv.setContentsMargins(0, 8, 0, 0)
        pv.addWidget(QLabel("While you hold the key, switch to this layer:"))
        self.layer_a = QComboBox()
        self.layer_a.setEditable(True)
        self.layer_a.addItems(layers)
        self.layer_a.setCurrentText("")
        self.layer_a.currentTextChanged.connect(self.refresh)
        pv.addWidget(self.layer_a)
        pv.addWidget(self._help(
            "A layer is a second set of key remaps (this is how Hypershift "
            "works). Pick an existing one, or type a new name and it will be "
            "created for you."))
        self.stack.addWidget(p)

        # page: overload
        p = QWidget()
        pv = QVBoxLayout(p)
        pv.setContentsMargins(0, 8, 0, 0)
        pv.addWidget(QLabel("When you TAP it, press this key:"))
        self.tap_key = QLineEdit()
        pv.addLayout(self._key_row(self.tap_key, key_names, allowed,
                                   "e.g. esc"))
        pv.addWidget(QLabel("When you HOLD it, it should:"))
        self.hold_combo = QComboBox()
        self.hold_combo.setEditable(True)
        self.hold_combo.addItems([label for _n, label in MOD_LAYERS] + layers)
        self.hold_combo.setCurrentText("")
        self.hold_combo.currentTextChanged.connect(self.refresh)
        pv.addWidget(self.hold_combo)
        pv.addWidget(self._help(
            "Example: tap = Esc, hold = Ctrl turns a key into Esc/Ctrl."))
        self.stack.addWidget(p)

        # page: macro
        p = QWidget()
        pv = QVBoxLayout(p)
        pv.setContentsMargins(0, 8, 0, 0)
        pv.addWidget(QLabel("Keys to press, in order (separated by spaces):"))
        self.macro = QLineEdit()
        self.macro.setPlaceholderText("e.g.  C-a 100ms C-c")
        pv.addWidget(self.macro)
        pv.addWidget(self._help(
            "C-a means Ctrl+A. A number like 100ms adds a pause. See "
            "`man keyd` for more."))
        self.stack.addWidget(p)

        # page: advanced
        p = QWidget()
        pv = QVBoxLayout(p)
        pv.setContentsMargins(0, 8, 0, 0)
        pv.addWidget(QLabel("Type the keyd action exactly as it should "
                            "appear in the config:"))
        self.custom = QLineEdit()
        self.custom.setPlaceholderText("e.g.  toggle(gaming)   or   "
                                       "oneshot(shift)")
        pv.addWidget(self.custom)
        self.stack.addWidget(p)

        for w in (self.key_edit, self.key_out, self.sc_key, self.tap_key,
                  self.macro, self.custom):
            w.textChanged.connect(self.refresh)
        self.type.currentIndexChanged.connect(self.on_type_changed)

    def on_type_changed(self, idx):
        self.stack.setCurrentIndex(idx)
        self.refresh()

    # ---- reading / writing the action -----------------------------------

    def choice(self):
        return self.CHOICES[self.type.currentIndex()][0]

    def hold_value(self):
        txt = self.hold_combo.currentText().strip()
        return LABEL_TO_LAYER.get(txt, txt)

    def load_action(self, a):
        a = a.strip()
        if not a:
            return
        m = re.match(r"^layer\(\s*([^),]+?)\s*\)$", a)
        if m:
            if m.group(1) in LAYER_LABEL:
                self.type.setCurrentIndex(2)
                self.mod_combo.setCurrentIndex(
                    self.mod_combo.findData(m.group(1)))
            else:
                self.type.setCurrentIndex(3)
                self.layer_a.setCurrentText(m.group(1))
            return
        m = re.match(r"^overload\(\s*([^,]+?)\s*,\s*(.+?)\s*\)$", a)
        if m:
            self.type.setCurrentIndex(4)
            self.hold_combo.setCurrentText(
                LAYER_LABEL.get(m.group(1), m.group(1)))
            self.tap_key.setText(m.group(2))
            return
        m = re.match(r"^macro\((.*)\)$", a)
        if m:
            self.type.setCurrentIndex(5)
            self.macro.setText(m.group(1))
            return
        if a in MOD_KEY_TO_LAYER:
            self.type.setCurrentIndex(2)
            self.mod_combo.setCurrentIndex(
                self.mod_combo.findData(MOD_KEY_TO_LAYER[a]))
            return
        m = re.match(r"^((?:[CMASG]-)*)([A-Za-z0-9_]+)$", a)
        if m:
            if m.group(1):
                self.type.setCurrentIndex(1)
                for sym, cb in self.mod_boxes:
                    cb.setChecked(sym + "-" in m.group(1))
                self.sc_key.setText(m.group(2))
            else:
                self.type.setCurrentIndex(0)
                self.key_out.setText(m.group(2))
            return
        self.type.setCurrentIndex(6)
        self.custom.setText(a)

    def action(self):
        if self.option_mode:
            return self.custom.text().strip()
        t = self.choice()
        if t == "key":
            return self.key_out.text().strip()
        if t == "shortcut":
            mods = "".join(sym + "-" for sym, cb in self.mod_boxes
                           if cb.isChecked())
            k = self.sc_key.text().strip()
            return mods + k if k else ""
        if t == "modifier":
            return f"layer({self.mod_combo.currentData()})"
        if t == "layer":
            n = self.layer_a.currentText().strip()
            return f"layer({n})" if n else ""
        if t == "overload":
            hold, tap = self.hold_value(), self.tap_key.text().strip()
            return f"overload({hold}, {tap})" if hold and tap else ""
        if t == "macro":
            txt = self.macro.text().strip()
            return f"macro({txt})" if txt else ""
        return self.custom.text().strip()

    def values(self):
        return self.key_edit.text().strip(), self.action()

    # ---- live feedback ---------------------------------------------------

    def problem(self):
        """Plain-English reason the form isn't complete yet ('' if fine)."""
        if self.option_mode:
            return "" if (self.key_edit.text().strip()
                          and self.custom.text().strip()) \
                else "Fill in both boxes."
        if not self.key_edit.text().strip():
            return ("Step 1: click Capture and press the key on your device "
                    "(or type its name).")
        if self.action():
            return ""
        t = self.choice()
        if t == "key":
            return "Step 2: choose which key to press (try Capture)."
        if t == "shortcut":
            if any(cb.isChecked() for _s, cb in self.mod_boxes):
                return ("Pick the key to press with the ticked box, e.g.  c  "
                        "for Ctrl+C.  To make this key act as Ctrl/Shift/"
                        "Alt/Meta by itself, choose that option in the list "
                        "above instead.")
            return ("Step 2: tick the modifier(s) and choose a key, or pick "
                    "a different option from the list above.")
        if t == "layer":
            return "Step 2: choose or type a layer name."
        if t == "overload":
            return "Step 2: fill in both the tap key and what holding does."
        if t == "macro":
            return "Step 2: type the keys to press, e.g.  C-a C-c"
        return "Step 2: type the action."

    def refresh(self, *_):
        if not self._ready:
            return
        prob = self.problem()
        if self.key_known:
            prob = prob.replace("Step 2: ", "")
            prob = prob[:1].upper() + prob[1:]
        self.warn.setText(prob)
        self.ok_btn.setEnabled(not prob)
        if prob or self.option_mode:
            self.plain.setText("")
            self.line.setText("")
            return
        k, a = self.values()
        self.plain.setText(
            f"<b>Result:</b> <b>{html.escape(short_key_name(k))}</b> \u2192 "
            f"{html.escape(describe_action(a))}.")
        self.line.setText(f"Config line:  {k} = {a}")

    def done(self, r):
        self.monitor.resume_remaps()
        super().done(r)


class HypershiftDialog(QDialog):
    def __init__(self, parent, monitor, key_names, allowed=None):
        super().__init__(parent)
        self.monitor = monitor
        self.setWindowTitle("Hypershift wizard")
        self.setMinimumWidth(480)
        layout = QVBoxLayout(self)
        info = QLabel(
            "Pick the key that should act as your Hypershift key. While it "
            "is held, every other key uses the bindings from a separate "
            "layer (a second set of bindings you can edit afterwards).")
        info.setWordWrap(True)
        layout.addWidget(info)
        form = QFormLayout()
        layout.addLayout(form)

        row = QHBoxLayout()
        self.key_edit = QLineEdit()
        self.key_edit.setCompleter(make_completer(key_names, self))
        row.addWidget(self.key_edit)
        cap = CaptureButton(monitor, allowed)
        cap.captured.connect(self.key_edit.setText)
        row.addWidget(cap)
        form.addRow("Hypershift key:", row)

        self.layer_edit = QLineEdit("hypershift")
        form.addRow("Layer name:", self.layer_edit)
        self.starter = QCheckBox("Add starter bindings (1-5 -> F13-F17)")
        self.starter.setChecked(True)
        layout.addWidget(self.starter)

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                              | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.validate)
        bb.rejected.connect(self.reject)
        layout.addWidget(bb)

    def validate(self):
        name = self.layer_edit.text().strip()
        if not self.key_edit.text().strip() or \
                not re.match(r"^[A-Za-z0-9_]+$", name):
            QMessageBox.warning(self, "keyd-gui",
                                "Enter a key and a simple layer name "
                                "(letters, digits, underscore).")
            return
        self.accept()

    def values(self):
        return (self.key_edit.text().strip(), self.layer_edit.text().strip(),
                self.starter.isChecked())

    def done(self, r):
        self.monitor.resume_remaps()
        super().done(r)


# --------------------------------------------------------------------------
# Mouse DPI (via OpenRazer)
# --------------------------------------------------------------------------

DEFAULT_STAGES = [400, 800, 1600, 3200, 6400]


def dpi_config_path():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(base) / "razer-dpi" / "stages.json"


def load_stages():
    try:
        data = json.loads(dpi_config_path().read_text())
        stages = sorted({int(x) for x in data["stages"] if int(x) > 0})
        return stages or list(DEFAULT_STAGES)
    except Exception:
        return list(DEFAULT_STAGES)


def save_stages(stages):
    p = dpi_config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"stages": stages}) + "\n")


def parse_stages(text, limit=None):
    """'800, 1600 3200' -> [800, 1600, 3200]; ValueError with a plain message."""
    parts = [p for p in re.split(r"[,\s]+", text.strip()) if p]
    if not parts:
        raise ValueError("Enter at least one DPI value, e.g.  800, 1600, 3200")
    out = []
    for p in parts:
        if not p.isdigit():
            raise ValueError(f"'{p}' isn't a number.")
        n = int(p)
        if n < 100:
            raise ValueError(f"{n} is too low (the minimum is 100).")
        if limit and n > limit:
            raise ValueError(f"{n} is higher than this mouse supports "
                             f"({limit}).")
        out.append(n)
    return sorted(set(out))


def next_stage(stages, current, direction):
    if direction == "up":
        higher = [s for s in stages if s > current]
        return higher[0] if higher else stages[-1]
    lower = [s for s in stages if s < current]
    return lower[-1] if lower else stages[0]


# --------------------------------------------------------------------------
# Keypad view (Tartarus Pro, Synapse-style)
# --------------------------------------------------------------------------

KP_W, KP_H = 650, 634
C_BG = QColor("#0e0e0e")
C_BODY = QColor("#161616")
C_DECK = QColor("#101010")
C_PALM = QColor("#1a1a1a")
C_BODY_EDGE = QColor("#1f1f1f")
C_KEY = QColor("#242424")
C_KEY_EDGE = QColor("#3a3a3a")
C_GREEN = QColor("#44d62c")
C_BOUND = QColor("#12301a")
C_TEXT = QColor("#f2f2f2")
C_DIM = QColor("#8a8a8a")

KEY_LABELS = {
    "leftshift": "SHIFT", "rightshift": "SHIFT", "capslock": "CAPS",
    "leftalt": "ALT", "rightalt": "ALT GR", "leftcontrol": "CTRL",
    "rightcontrol": "CTRL", "leftmeta": "META", "rightmeta": "META",
    "space": "SPACE", "tab": "TAB", "enter": "ENTER", "esc": "ESC",
    "backspace": "BKSP", "up": "\u2191", "down": "\u2193",
    "left": "\u2190", "right": "\u2192",
}
PAD_GLYPH = {"up": "\u2191", "up-right": "\u2197", "right": "\u2192",
             "down-right": "\u2198", "down": "\u2193", "down-left": "\u2199",
             "left": "\u2190", "up-left": "\u2196"}


def short_key_name(k):
    return KEY_LABELS.get(k, k.upper())


def short_action(a):
    """Very short label for an action, to fit inside a key."""
    a = a.strip()
    m = re.match(r"^(layer|toggle|oneshot)\(\s*([^),]+?)\s*\)$", a)
    if m:
        kind, name = m.groups()
        if kind == "layer":
            return (f"Hold {LAYER_LABEL[name].split(' ')[0]}"
                    if name in LAYER_LABEL else f"Layer: {name}")
        return f"{'Toggle' if kind == 'toggle' else 'Next'}: {name}"
    m = re.match(r"^overload\(\s*([^,]+?)\s*,\s*(.+?)\s*\)$", a)
    if m:
        hold, tap = m.groups()
        return (f"{short_key_name(tap)} / "
                f"{LAYER_LABEL.get(hold, hold).split(' ')[0]}")
    if a.startswith("macro("):
        return "Macro"
    if a in MOD_KEY_TO_LAYER:
        return f"Hold {LAYER_LABEL[MOD_KEY_TO_LAYER[a]].split(' ')[0]}"
    m = re.match(r"^((?:[CMASG]-)*)([A-Za-z0-9_]+)$", a)
    if m:
        mods = [MOD_PREFIX[x[0]] for x in re.findall(r"[CMASG]-", m.group(1))]
        return "+".join(mods + [short_key_name(m.group(2))])
    return a


def kp_layout_path():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(base) / "keyd-gui" / "tartarus-layout.json"


class Slot:
    def __init__(self, sid, path, default_key, name, kind="key", num=""):
        self.sid, self.path, self.default_key = sid, path, default_key
        self.name, self.kind, self.num = name, kind, num
        self.rect = path.boundingRect()
        if sid == "space":
            self.rect = self.rect.adjusted(22, 22, -22, -22)


def _rect_path(x, y, w, h, r=9):
    p = QPainterPath()
    p.addRoundedRect(QRectF(x, y, w, h), r, r)
    return p


def _wedge_path(cx, cy, r_in, r_out, a0, a1):
    """Ring segment; angles in degrees, clockwise from 'up'."""
    steps = 8
    pts = []
    for i in range(steps + 1):
        a = math.radians(a0 + (a1 - a0) * i / steps)
        pts.append(QPointF(cx + r_out * math.sin(a), cy - r_out * math.cos(a)))
    for i in range(steps, -1, -1):
        a = math.radians(a0 + (a1 - a0) * i / steps)
        pts.append(QPointF(cx + r_in * math.sin(a), cy - r_in * math.cos(a)))
    p = QPainterPath()
    p.addPolygon(QPolygonF(pts))
    p.closeSubpath()
    return p


# Layout of the Tartarus Pro seen from above (left-hand keypad): keys 01-19
# in four rows, the pinky column a little lower than the rest; the scroll
# wheel in the gap right of key 19; on the right a narrow thumb module with
# the profile lights, a small round button, the 4-way thumbpad and the angled
# key 20 paddle; the palm rest below. Slot ids never change, so keys you
# taught are kept.
KEY_W, KEY_H, KEY_X0, KEY_Y0, COL_STEP, ROW_STEP = 68, 64, 50, 56, 80, 76
COL_DROP = [40, 14, 4, 0, 0]           # how far each column sits lower
THUMBPAD_C, THUMBPAD_R = (556, 440), (14, 50)
WHEEL_RECT = QRectF(386, 290, 40, 94)


def key_rect(r, c):
    return QRectF(KEY_X0 + c * COL_STEP, KEY_Y0 + COL_DROP[c] + r * ROW_STEP,
                  KEY_W, KEY_H)


def _poly_path(pts, radius=0):
    p = QPainterPath()
    p.addPolygon(QPolygonF([QPointF(x, y) for x, y in pts]))
    p.closeSubpath()
    if radius:
        st = QPainterPathStroker()
        st.setWidth(radius * 2)
        st.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p = p.united(st.createStroke(p)).simplified()
    return p


def build_tartarus_slots():
    slots = []
    rows = [["1", "2", "3", "4", "5"],
            ["tab", "q", "w", "e", "r"],
            ["capslock", "a", "s", "d", "f"],
            ["leftshift", "z", "x", "c"]]
    n = 0
    for r, row in enumerate(rows):
        for c, k in enumerate(row):
            n += 1
            p = QPainterPath()
            p.addRoundedRect(key_rect(r, c), 8, 8)
            slots.append(Slot(f"k{r}{c}", p, k, f"Key {n:02d}",
                              num=f"{n:02d}"))
    btn = QPainterPath()
    btn.addEllipse(QPointF(518, 366), 22, 22)
    slots.append(Slot("thumb", btn, "leftalt",
                      "Small round thumb button (above the thumbpad)"))
    cx, cy = THUMBPAD_C
    r_in, r_out = THUMBPAD_R
    # The thumbpad has four directions only (no diagonals).
    for i, d in enumerate(["up", "right", "down", "left"]):
        c = i * 90
        slots.append(Slot(f"pad_{d}",
                          _wedge_path(cx, cy, r_in, r_out, c - 43, c + 43), d,
                          f"Thumbpad {d}", kind="pad"))
    paddle = _poly_path([(478, 532), (604, 512), (626, 590), (500, 616)], 8)
    slots.append(Slot("space", paddle, "space",
                      "Key 20 (the angled thumb paddle at the bottom)",
                      num="20"))
    return slots


def tartarus_body():
    """Outline pieces: (key deck, thumb module, palm rest)."""
    deck = _poly_path([(30, 64), (452, 28), (462, 404), (74, 420)], 18)
    thumb = _poly_path([(462, 170), (590, 196), (610, 500), (470, 520)], 20)
    palm = QPainterPath()
    palm.moveTo(96, 430)
    palm.cubicTo(150, 400, 400, 395, 452, 420)
    palm.cubicTo(480, 490, 470, 612, 300, 620)
    palm.cubicTo(140, 625, 92, 590, 96, 520)
    palm.closeSubpath()
    return deck, thumb, palm


def load_kp_layout(slots=None):
    slots = slots or build_tartarus_slots()
    m = {s.sid: s.default_key for s in slots}
    try:
        data = json.loads(kp_layout_path().read_text())
        for sid, key in data.items():
            if sid in m:
                m[sid] = key or None
    except Exception:
        pass
    return m


def save_kp_layout(m):
    p = kp_layout_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(m, indent=1) + "\n")


KP_QSS = """
#kp { background: transparent; }
#kp QLabel { color: #9a9a9a; }
#kp QLabel#kptitle { color: #ffffff; font-weight: bold; letter-spacing: 3px; }
#kp QPushButton { background: #1b1b1b; color: #dddddd; border: 1px solid #333;
                  padding: 5px 12px; border-radius: 4px; }
#kp QPushButton:hover { border-color: #44d62c; }
#kp QPushButton:checked { background: #1d4a18; border-color: #44d62c;
    color: #ffffff; }
#kp QPushButton:disabled { color: #666; }
#kp QPushButton[tab="true"] { background: transparent; border: none;
    border-bottom: 2px solid transparent; border-radius: 0; color: #888;
    font-weight: bold; padding: 6px 14px; letter-spacing: 1px; }
#kp QPushButton[tab="true"]:checked { color: #ffffff;
    border-bottom: 2px solid #44d62c; }
#kp QListWidget { background: #151515; color: #dddddd;
    border: 1px solid #2a2a2a; }
#kp QListWidget::item:hover { background: #1f2f1f; }
"""


class KeypadCanvas(QWidget):
    slotClicked = pyqtSignal(str)
    slotContext = pyqtSignal(str, object)

    def __init__(self, key_map, parent=None):
        super().__init__(parent)
        self.slots = build_tartarus_slots()
        self.key_map = key_map
        self.binds = {}
        self.hover = None
        self.learn_sid = None
        self._xf = (0.0, 0.0, 1.0)
        self.setMouseTracking(True)
        self.setMinimumSize(420, 330)
        self.pressed = set()    # keys held right now (live view)

    def slot_by_id(self, sid):
        return next((s for s in self.slots if s.sid == sid), None)

    def set_binds(self, binds):
        self.binds = binds
        self.update()

    # ---- geometry ---------------------------------------------------------

    def _to_canvas(self, pos):
        ox, oy, s = self._xf
        return QPointF((pos.x() - ox) / s, (pos.y() - oy) / s)

    def slot_at(self, pos):
        pt = self._to_canvas(pos)
        for s in reversed(self.slots):
            if s.path.contains(pt):
                return s
        return None

    # ---- events -----------------------------------------------------------

    def mouseMoveEvent(self, ev):
        s = self.slot_at(ev.position())
        sid = s.sid if s else None
        if sid != self.hover:
            self.hover = sid
            self.setToolTip(self._tip(s) if s else "")
            self.setCursor(Qt.CursorShape.PointingHandCursor if s
                           else Qt.CursorShape.ArrowCursor)
            self.update()

    def leaveEvent(self, _ev):
        self.hover = None
        self.update()

    def mousePressEvent(self, ev):
        s = self.slot_at(ev.position())
        if not s or not self.isEnabled():
            return
        if ev.button() == Qt.MouseButton.RightButton:
            self.slotContext.emit(s.sid, ev.globalPosition().toPoint())
        elif ev.button() == Qt.MouseButton.LeftButton:
            self.slotClicked.emit(s.sid)

    def _tip(self, s):
        key = self.key_map.get(s.sid)
        if not key:
            return (f"<b>{s.name}</b><br>Not taught yet - click it, then "
                    "press that key on your device.")
        act = self.binds.get(key)
        if act:
            return (f"<b>{s.name}</b> (sends <code>{html.escape(key)}</code>)"
                    f"<br>{html.escape(describe_action(act))}<br>"
                    "<i>Click to change - right-click for more</i>")
        return (f"<b>{s.name}</b> (sends <code>{html.escape(key)}</code>)"
                "<br>Not remapped.<br><i>Click to add a remap</i>")

    # ---- painting ---------------------------------------------------------

    @staticmethod
    def _draw_fit(p, rect, text, color, bold, max_pt, min_pt=6):
        flags = (Qt.AlignmentFlag.AlignCenter.value
                 | Qt.TextFlag.TextWordWrap.value)
        f = QFont(p.font())
        for pt in range(max_pt, min_pt - 1, -1):
            f = QFont(p.font())
            f.setPointSizeF(float(pt))
            f.setBold(bold)
            br = QFontMetricsF(f).boundingRect(rect, flags, text)
            if br.height() <= rect.height() + 0.5 and \
                    br.width() <= rect.width() + 0.5:
                break
        p.setFont(f)
        p.setPen(color)
        p.drawText(rect, flags, text)

    def paintEvent(self, _ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        s = min(self.width() / KP_W, self.height() / KP_H)
        ox = (self.width() - KP_W * s) / 2
        oy = (self.height() - KP_H * s) / 2
        self._xf = (ox, oy, s)
        p.translate(ox, oy)
        p.scale(s, s)
        if not self.isEnabled():
            p.setOpacity(0.35)

        deck, thumb, palm = tartarus_body()
        edge = QPen(C_BODY_EDGE, 2)
        # palm rest: hard upper part plus a padded cushion with stitching
        p.setPen(edge)
        p.setBrush(QBrush(C_PALM))
        p.drawPath(palm)
        cushion = QPainterPath()
        cushion.addRoundedRect(QRectF(130, 512, 310, 92), 40, 40)
        cushion = cushion.intersected(palm)
        p.setBrush(QBrush(QColor("#121212")))
        p.drawPath(cushion)
        p.setPen(QPen(QColor("#2a2a2a"), 1.2, Qt.PenStyle.DashLine))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(QRectF(142, 522, 286, 72), 32, 32)
        f = QFont(p.font())
        f.setPointSizeF(8.0)
        f.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 3)
        p.setFont(f)
        p.setPen(QColor("#3a3a3a"))
        p.drawText(QRectF(150, 456, 290, 30),
                   Qt.AlignmentFlag.AlignCenter.value, "PALM REST")
        # key deck and thumb module
        glow = QColor(C_GREEN)
        glow.setAlpha(60)
        for part in (thumb, deck):
            p.setPen(QPen(glow, 5))
            p.setBrush(QBrush(C_BODY))
            p.drawPath(part)
            p.setPen(edge)
            p.drawPath(part)
        inner = _poly_path([(46, 78), (440, 44), (448, 392), (84, 404)], 10)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(C_DECK))
        p.drawPath(inner)
        # profile indicator lights on the thumb module
        for i in range(3):
            p.setBrush(QBrush(QColor("#2f2f2f")))
            p.drawEllipse(QPointF(560, 236 + i * 26), 5, 5)
        p.setBrush(QBrush(C_DECK))
        p.drawEllipse(QPointF(*THUMBPAD_C), THUMBPAD_R[1] + 8,
                      THUMBPAD_R[1] + 8)
        self._paint_wheel(p)
        for slot in self.slots:
            self._paint_slot(p, slot)

    def _paint_wheel(self, p):
        # scroll wheel (not remappable by keyd - drawn for reference)
        wheel = WHEEL_RECT
        p.setPen(QPen(C_KEY_EDGE, 1.2))
        p.setBrush(QBrush(QColor("#1c1c1c")))
        p.drawRoundedRect(wheel, 16, 16)
        p.setPen(QPen(QColor("#333333"), 1.4))
        for i in range(8):
            y = wheel.top() + 14 + i * 9.5
            p.drawLine(QPointF(wheel.left() + 9, y),
                       QPointF(wheel.right() - 9, y))
        f = QFont(p.font())
        f.setPointSizeF(6.5)
        p.setFont(f)
        p.setPen(C_DIM)
        p.drawText(QRectF(wheel.center().x() - 50, wheel.bottom() + 2,
                          100, 14),
                   Qt.AlignmentFlag.AlignCenter.value, "scroll wheel")

    def _paint_slot(self, p, slot):
        key = self.key_map.get(slot.sid)
        action = self.binds.get(key) if key else None
        bound = bool(action)
        learning = slot.sid == self.learn_sid
        hover = slot.sid == self.hover and self.isEnabled()
        down = slot.sid in self.pressed

        if hover or learning or down:
            glow = QColor(C_GREEN)
            glow.setAlpha(60)
            p.setPen(QPen(glow, 7))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPath(slot.path)
        fill = QColor(C_BOUND) if bound else QColor(C_KEY)
        if learning:
            fill = QColor(30, 70, 30)
        if down:
            fill = QColor("#2f9d20")
        edge = QPen(C_GREEN if (bound or learning or hover) else C_KEY_EDGE,
                    1.8 if bound else 1.2)
        if key is None and not learning:
            edge.setStyle(Qt.PenStyle.DashLine)
        p.setPen(edge)
        p.setBrush(QBrush(fill))
        p.drawPath(slot.path)

        r = slot.rect
        if slot.kind == "pad":
            c = r.center()
            tr = QRectF(c.x() - 25, c.y() - 15, 50, 30)
            suffix = slot.sid[4:]
            if bound:
                self._draw_fit(p, tr, short_action(action), C_TEXT, True, 8, 5)
            else:
                self._draw_fit(p, tr, PAD_GLYPH.get(suffix, "?") if key
                               else "?", C_DIM, False, 12, 8)
            return
        if slot.num and not bound:
            f = QFont(p.font())
            f.setPointSizeF(7.5)
            p.setFont(f)
            p.setPen(QColor("#6f6f6f"))
            p.drawText(QRectF(r.x() + 4, r.y() + 3, r.width() - 9, 12),
                       Qt.AlignmentFlag.AlignRight.value
                       | Qt.AlignmentFlag.AlignTop.value, slot.num)
        if key is None:
            self._draw_fit(p, r, "?", C_DIM, True, 16)
            return
        if bound:
            f = QFont(p.font())
            f.setPointSizeF(9.0)
            f.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 0)
            f.setBold(True)
            p.setFont(f)
            p.setPen(QColor("#b5b5b5"))
            p.drawText(QRectF(r.x() + 7, r.y() + 3, r.width() - 10, 16),
                       Qt.AlignmentFlag.AlignLeft.value
                       | Qt.AlignmentFlag.AlignTop.value, short_key_name(key))
            self._draw_fit(p, r.adjusted(5, 17, -5, -6),
                           short_action(action), C_TEXT, True, 13, 7)
        else:
            self._draw_fit(p, r.adjusted(4, 8, -4, -4), short_key_name(key),
                           QColor("#b5b5b5"), False, 16, 9)


class KeypadPanel(QWidget):
    layerChanged = pyqtSignal(str)
    editRequested = pyqtSignal(str)
    clearRequested = pyqtSignal(str)

    def __init__(self, monitor, get_allowed, parent=None):
        super().__init__(parent)
        self.monitor = monitor
        self.get_allowed = get_allowed
        self.layers = []
        self.current = None
        self.binds = {}
        self.learn_queue = []
        self.learn_single = None
        self.learn_then_edit = False
        self.tab_buttons = []

        self.setObjectName("kp")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(KP_QSS)

        v = QVBoxLayout(self)
        head = QHBoxLayout()
        title = QLabel("TARTARUS PRO")
        title.setObjectName("kptitle")
        head.addWidget(title)
        head.addSpacing(18)
        self.tab_row = QHBoxLayout()
        self.tab_group = QButtonGroup(self)
        self.tab_group.setExclusive(True)
        head.addLayout(self.tab_row)
        head.addStretch(1)
        v.addLayout(head)

        self.slots_probe = build_tartarus_slots()
        self.key_map = load_kp_layout(self.slots_probe)
        self.canvas = KeypadCanvas(self.key_map)
        self.canvas.slotClicked.connect(self.on_slot_clicked)
        self.canvas.slotContext.connect(self.on_slot_context)
        v.addWidget(self.canvas, 1)

        bar = QHBoxLayout()
        self.learn_btn = QPushButton("Teach it my keys...")
        self.learn_btn.setToolTip(
            "Press each key on your device once so this picture matches "
            "what your keypad really sends.")
        self.learn_btn.clicked.connect(self.learn_all)
        monitor.problem.connect(self._learn_problem)
        self.skip_btn = QPushButton("Skip this key")
        self.skip_btn.clicked.connect(self._learn_skip)
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.clicked.connect(self._learn_stop)
        self.reset_btn = QPushButton("Reset layout")
        self.reset_btn.clicked.connect(self.reset_layout)
        self.live_btn = QPushButton("Light up keys I press")
        self.live_btn.setCheckable(True)
        self.live_btn.setToolTip(
            "Press keys on your keypad and see them light up here. Your "
            "remaps are paused while this is on.")
        self.live_btn.clicked.connect(self.set_live)
        self.live_layer = None      # layer shown before Hypershift was held
        monitor.keyEvent.connect(self._live_key)
        monitor.stateChanged.connect(self._live_state)
        for b in (self.skip_btn, self.stop_btn):
            b.hide()
        bar.addWidget(self.live_btn)
        bar.addWidget(self.learn_btn)
        bar.addWidget(self.skip_btn)
        bar.addWidget(self.stop_btn)
        bar.addWidget(self.reset_btn)
        bar.addStretch(1)
        v.addLayout(bar)

        self.status = QLabel("Click a key to choose what it does.")
        self.status.setWordWrap(True)
        v.addWidget(self.status)

        self.other_label = QLabel(
            "Other remaps in this layer (keys that aren't on the keypad, "
            "like mouse buttons) - click one to change it:")
        self.other_label.setWordWrap(True)
        self.other_list = QListWidget()
        self.other_list.setMaximumHeight(62)
        self.other_list.itemClicked.connect(
            lambda it: self.editRequested.emit(it.data(Qt.ItemDataRole.UserRole)))
        v.addWidget(self.other_label)
        v.addWidget(self.other_list)

    # ---- data from the main window ---------------------------------------

    def set_data(self, layers, current, binds):
        if list(layers) != self.layers:
            self._rebuild_tabs(layers)
        self.layers = list(layers)
        self.current = current
        self.binds = dict(binds)
        for name, btn in zip(self.layers, self.tab_buttons):
            btn.setChecked(name == current)
        self.canvas.setEnabled(current is not None)
        self.canvas.set_binds(self.binds)
        if current is None:
            self.status.setText("These are global settings - edit them in "
                                "the List tab.")
        elif not self.learn_queue and self.learn_single is None:
            msg = ("Click a key to choose what it does. "
                   "Right-click for more options.")
            if any(v is None for v in self.key_map.values()):
                msg += ("  Keys marked ? aren't set up yet - click one, "
                        "then press it on your device.")
            self.status.setText(msg)
        self._rebuild_other()

    def _rebuild_tabs(self, layers):
        for b in self.tab_buttons:
            self.tab_group.removeButton(b)
            b.hide()
            b.setParent(None)
            b.deleteLater()
        self.tab_buttons = []
        for name in layers:
            btn = QPushButton(layer_label(name).upper())
            btn.setCheckable(True)
            btn.setProperty("tab", True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _c=False, n=name:
                                self.layerChanged.emit(n))
            self.tab_group.addButton(btn)
            self.tab_row.addWidget(btn)
            self.tab_buttons.append(btn)

    def _rebuild_other(self):
        self.other_list.clear()
        on_pad = {k for k in self.key_map.values() if k}
        extras = [(k, a) for k, a in self.binds.items() if k not in on_pad]
        for k, a in extras:
            it = QListWidgetItem(f"{k}   \u2192   {describe_action(a)}")
            it.setData(Qt.ItemDataRole.UserRole, k)
            self.other_list.addItem(it)
        show = bool(extras)
        self.other_label.setVisible(show)
        self.other_list.setVisible(show)

    # ---- clicks -----------------------------------------------------------

    def on_slot_clicked(self, sid):
        if self.learn_queue or self.learn_single:
            return
        key = self.key_map.get(sid)
        if key is None:
            self.learn_one(sid, then_edit=True)
        else:
            self.editRequested.emit(key)

    def on_slot_context(self, sid, gpos):
        if self.learn_queue or self.learn_single:
            return
        key = self.key_map.get(sid)
        menu = QMenu(self)
        if key:
            menu.addAction("Change what this key does...",
                           lambda: self.editRequested.emit(key))
            if key in self.binds:
                menu.addAction("Clear this remap",
                               lambda: self.clearRequested.emit(key))
            menu.addSeparator()
        menu.addAction("Teach it this key (press it on your device)...",
                       lambda: self.learn_one(sid, then_edit=False))
        menu.exec(gpos)

    # ---- live view ---------------------------------------------------------

    def set_live(self, on):
        if on:
            self.status.setText(
                "Press keys on your keypad to see them light up. Your remaps "
                "are paused until you click the button again (you may be "
                "asked for your password).")
            self.monitor.start_live()
        else:
            self.monitor.stop_live()
            self._live_off()

    def _live_off(self):
        self.live_btn.setChecked(False)
        self.canvas.pressed.clear()
        self.canvas.update()
        if self.live_layer is not None:
            back, self.live_layer = self.live_layer, None
            self.layerChanged.emit(back[1])
        if not self.learn_queue and self.learn_single is None:
            self.status.setText("Click a key to choose what it does. "
                                "Right-click for more options.")

    def _live_state(self, running):
        if not running and self.live_btn.isChecked() \
                and not self.monitor.switching:
            self._live_off()        # stopped, cancelled or timed out

    def _live_key(self, _name, did, key, state):
        if not self.live_btn.isChecked() \
                or did.startswith(VIRTUAL_VENDOR + ":"):
            return
        allowed = self.get_allowed()
        if allowed and did not in allowed:
            return
        sids = {s for s, k in self.key_map.items() if k == key}
        if state == "up":
            self.canvas.pressed -= sids
            if self.live_layer and self.live_layer[0] == key:
                back, self.live_layer = self.live_layer, None
                self.layerChanged.emit(back[1])
        else:
            self.canvas.pressed |= sids
            if self.live_layer is None and self.current == "main":
                # holding the Hypershift key shows that layer
                m = re.match(r"^layer\((\w+)\)$", self.binds.get(key, ""))
                if m and m.group(1) in self.layers:
                    self.live_layer = (key, "main")
                    self.layerChanged.emit(m.group(1))
            act = self.binds.get(key)
            self.status.setText(
                f"You pressed <b>{html.escape(short_key_name(key))}</b>: "
                + html.escape(describe_action(act) if act else "not remapped")
                + ("" if sids else " (not on this picture)"))
        self.canvas.update()

    # ---- teaching the layout ---------------------------------------------

    def learn_all(self):
        self.learn_queue = [s.sid for s in self.canvas.slots]
        self.learn_single = None
        self.learn_then_edit = False
        self._learn_next()

    def learn_one(self, sid, then_edit):
        self.learn_queue = []
        self.learn_single = sid
        self.learn_then_edit = then_edit
        self._learn_begin(sid)

    def _learn_next(self):
        if not self.learn_queue:
            self._learn_end("All done - the picture now matches your device.")
            return
        self._learn_begin(self.learn_queue.pop(0))

    def _learn_begin(self, sid):
        slot = self.canvas.slot_by_id(sid)
        self.canvas.learn_sid = sid
        self.canvas.update()
        more = len(self.learn_queue)
        self.status.setText(
            f"Press the highlighted key on your device: <b>{slot.name}</b>"
            + (f"   ({more} more after this one)" if more else "")
            + "<br><span style='color:gray'>Your remaps are paused while "
              "you teach keys (you may be asked for your password once). "
              "They turn back on by themselves when you finish.</span>")
        self.learn_btn.setEnabled(False)
        self.reset_btn.setEnabled(False)
        self.skip_btn.show()
        self.stop_btn.show()
        self.monitor.begin_capture(self._learned, self.get_allowed())

    def _learned(self, key):
        sid = self.canvas.learn_sid
        if sid is None:
            return
        for other, k in list(self.key_map.items()):
            if k == key and other != sid:
                self.key_map[other] = None
        self.key_map[sid] = key
        try:
            save_kp_layout(self.key_map)
        except OSError:
            pass
        if self.learn_single is not None:
            single_edit = self.learn_then_edit
            self._learn_end(f"Learned: {short_key_name(key)}.")
            if single_edit:
                self.editRequested.emit(key)
        else:
            self._learn_next()

    def _learn_skip(self):
        self.monitor.end_capture()
        if self.learn_single is not None:
            self._learn_end("Skipped.")
        else:
            self._learn_next()

    def _learn_stop(self):
        self.monitor.end_capture()
        self.learn_queue = []
        self._learn_end("Stopped. What you taught so far is saved.")

    def _learn_problem(self, msg):
        if self.canvas.learn_sid is not None:
            self._learn_end("Teaching stopped: " + msg.split("\n")[0])

    def _learn_end(self, msg):
        self.monitor.resume_remaps()
        self.learn_queue = []
        self.learn_single = None
        self.canvas.learn_sid = None
        self.learn_btn.setEnabled(True)
        self.reset_btn.setEnabled(True)
        self.skip_btn.hide()
        self.stop_btn.hide()
        self.status.setText(msg)
        self.canvas.update()
        self._rebuild_other()

    def reset_layout(self):
        r = QMessageBox.question(
            self, "Reset layout",
            "Forget the keys you taught it and go back to the built-in "
            "guesses? Your remaps are not affected.")
        if r != QMessageBox.StandardButton.Yes:
            return
        try:
            kp_layout_path().unlink()
        except OSError:
            pass
        fresh = load_kp_layout(self.slots_probe)
        self.key_map.clear()
        self.key_map.update(fresh)
        self.canvas.update()
        self._rebuild_other()
        self.status.setText("Layout reset.")



# --------------------------------------------------------------------------
# Mouse DPI page
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# The mouse's own memory (Basilisk V3)
#
# The mouse keeps up to five "onboard profiles", each with its own button
# assignments and DPI steps. OpenRazer / Polychromatic only write to profile
# 1, so when the mouse is on another profile their changes don't show up.
# Here we talk to the mouse itself. The button command was worked out by the
# razerqdhid project (https://github.com/geezmolycos/razerqdhid).
# --------------------------------------------------------------------------

PROFILE_COLOR = {1: "white", 2: "red", 3: "green", 4: "blue", 5: "cyan"}

# button number in the mouse -> name
MOUSE_BUTTONS = {
    0x01: "Left button", 0x02: "Right button", 0x03: "Wheel click",
    0x34: "Wheel tilt left", 0x35: "Wheel tilt right",
    0x09: "Wheel up", 0x0a: "Wheel down",
    0x6a: "DPI up button", 0x60: "DPI down button",
    0x0f: "DPI shift (clutch)", 0x05: "Side button, front",
    0x04: "Side button, back", 0x0e: "Button underneath",
}
FN_MOUSE = {1: "Left click", 2: "Right click", 3: "Middle click", 4: "Back",
            5: "Forward", 9: "Scroll up", 10: "Scroll down",
            0x68: "Scroll left", 0x69: "Scroll right"}
FN_DPI = {1: "Next DPI step", 2: "Previous DPI step",
          6: "Next DPI step (loops round)",
          7: "Previous DPI step (loops round)"}
FN_PROFILE = {4: "Next profile (loops round)",
              5: "Previous profile (loops round)",
              1: "Next profile", 2: "Previous profile"}
FN_MEDIA = {0xe9: "Volume up", 0xea: "Volume down", 0xe2: "Mute",
            0xcd: "Play / pause", 0xb5: "Next track",
            0xb6: "Previous track", 0xb7: "Stop"}
FN_MODS = [(1, "Ctrl"), (2, "Shift"), (4, "Alt"), (8, "Meta"),
           (0x10, "Right Ctrl"), (0x20, "Right Shift"), (0x40, "AltGr"),
           (0x80, "Right Meta")]


def _hid_keys():
    """keyd key name -> USB keyboard code."""
    k = {chr(97 + i): 4 + i for i in range(26)}
    k.update({str(i): 0x1d + i for i in range(1, 10)})
    k["0"] = 0x27
    names = ("enter esc backspace tab space - = [ ] \\ _ ; ' ` , . / "
             "capslock").split()
    k.update({n: 0x28 + i for i, n in enumerate(names) if n != "_"})
    k.update({f"f{i}": 0x39 + i for i in range(1, 13)})
    k.update({f"f{i}": 0x5b + i for i in range(13, 25)})
    names = ("sysrq scrolllock pause insert home pageup delete end pagedown "
             "right left down up numlock kpslash kpasterisk kpminus kpplus "
             "kpenter kp1 kp2 kp3 kp4 kp5 kp6 kp7 kp8 kp9 kp0 kpdot").split()
    k.update({n: 0x46 + i for i, n in enumerate(names)})
    return k


HID_KEYS = _hid_keys()
HID_NAMES = {v: k for k, v in HID_KEYS.items()}


def fn_bytes(cls, *data):
    """A button assignment as the 7 bytes the mouse stores."""
    return bytes([cls, len(data), *data]).ljust(7, b"\0")


def fn_clean(raw):
    n = min(raw[1], 5)
    return bytes(raw[:2 + n]).ljust(7, b"\0")


def fn_key(raw):
    """keyd's name for the key a button sends, or None if it isn't a plain
    key."""
    if raw[0] == 2 and raw[2] == 0:
        return HID_NAMES.get(raw[3])
    return None


def fn_sends_key(raw):
    return raw[0] in (2, 0x0d)


def fn_text(raw):
    """Plain-English description of a button assignment."""
    cls, d = raw[0], raw[2:]
    if cls == 0:
        return "Does nothing"
    if cls == 1:
        return FN_MOUSE.get(d[0], "Mouse click")
    if cls == 0x0b:
        return "Double click: " + FN_MOUSE.get(d[0], "mouse").lower()
    if cls == 0x0e:
        return (FN_MOUSE.get(d[0], "Mouse click")
                + f", repeating every {d[1] << 8 | d[2]} ms")
    if cls in (2, 0x0d):
        parts = [n for bit, n in FN_MODS if d[0] & bit]
        if d[1]:
            name = HID_NAMES.get(d[1], f"key {d[1]:#04x}")
            parts.append(name.upper() if len(name) < 4 else name)
        text = "Sends " + ("+".join(parts) or "nothing")
        if cls == 0x0d:
            text += f", repeating every {d[2] << 8 | d[3]} ms"
        return text
    if cls in (3, 4, 5, 0x0f):
        return "Plays a macro saved on the mouse"
    if cls == 6:
        if d[0] == 3:
            return f"Goes to DPI step {d[1]}"
        if d[0] == 5:
            return f"{d[1] << 8 | d[2]} DPI while held"
        return FN_DPI.get(d[0], "Changes the DPI")
    if cls == 7:
        if d[0] == 3:
            return f"Goes to profile {d[1]}"
        return FN_PROFILE.get(d[0], "Changes the profile")
    if cls == 9:
        return {1: "Power off", 2: "Sleep", 4: "Wake up"}.get(
            d[0], "System power")
    if cls == 0x0a:
        return FN_MEDIA.get(d[0] << 8 | d[1], "Media key")
    if cls == 0x0c:
        return "Razer's own Hypershift"
    if cls == 0x12:
        return "Wheel: clicky / free-spin"
    return "Something this app doesn't know"


class MouseHid:
    """Reads and changes the mouse's own settings through /dev/hidraw*."""
    name = "Razer Basilisk V3"
    usb_id = "1532:0099"        # the only model this has been tested on
    max_dpi = 26000
    MAX_STAGES = 5

    def __init__(self, path):
        self.path = str(path)
        self.fd = os.open(self.path, os.O_RDWR | os.O_CLOEXEC)

    @classmethod
    def find(cls):
        """The /dev path of the mouse's settings interface, or None."""
        want = ":" + cls.usb_id.upper() + "."
        try:
            for h in sorted(Path("/sys/class/hidraw").iterdir()):
                dev = Path(os.path.realpath(h / "device"))
                if want in dev.name.upper() \
                        and dev.parent.name.endswith(":1.3"):
                    return "/dev/" + h.name
        except OSError:
            pass
        return None

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    # ---- talking to the mouse --------------------------------------------

    def _send(self, report):
        if self.fd is None:
            raise OSError("the mouse isn't connected")
        fcntl.ioctl(self.fd, 0xC0004806 | 91 << 16, b"\0" + report)

    def _receive(self):
        buf = bytearray(91)
        fcntl.ioctl(self.fd, 0xC0004807 | 91 << 16, buf)
        return bytes(buf[1:])

    def _command(self, cls, cmd, size, args=b"", echo=0):
        """Send one command and return its answer. OpenRazer uses the same
        channel, so answers that belong to someone else are thrown away and
        the command is sent again."""
        r = bytearray(90)
        r[1], r[5], r[6], r[7] = 0x1f, size, cls, cmd
        r[8:8 + len(args)] = args
        crc = 0
        for b in r[2:88]:
            crc ^= b
        r[88] = crc
        for _attempt in range(8):
            self._send(bytes(r))
            for _wait in range(15):
                time.sleep(0.002)
                a = self._receive()
                if a[0] != 1:       # 1 = still busy
                    break
            if a[6] == cls and a[7] == cmd \
                    and a[8:8 + echo] == bytes(args[:echo]):
                if a[0] == 2:
                    return a[8:8 + max(size, 1)]
                if a[0] in (3, 5):
                    raise OSError("the mouse refused the command")
        raise OSError("the mouse didn't answer")

    # ---- reading ----------------------------------------------------------

    def firmware(self):
        a = self._command(0, 0x81, 2)
        return f"{a[0]}.{a[1]}"

    def poll_rate(self):
        ms = self._command(0, 0x85, 1)[0]
        return {1: 1000, 2: 500, 8: 125}.get(ms)

    def active_profile(self):
        return self._command(5, 0x84, 1)[0]

    def profiles(self):
        n = self._command(5, 0x80, 1)[0]
        a = self._command(5, 0x81, 0x10)
        return sorted(p for p in a[1:1 + n] if 1 <= p <= 5) or [1]

    def button(self, profile, button):
        a = self._command(2, 0x8c, 10, bytes([profile, button, 0]), echo=2)
        return fn_clean(a[3:10])

    def buttons(self, profile):
        return {b: self.button(profile, b) for b in MOUSE_BUTTONS}

    def stages(self, profile):
        a = self._command(4, 0x86, 0x26, bytes([profile]), echo=1)
        return [a[4 + i * 7] << 8 | a[5 + i * 7]
                for i in range(min(a[2], self.MAX_STAGES))]

    @property
    def dpi(self):
        a = self._command(4, 0x85, 7, b"\0", echo=1)
        return a[1] << 8 | a[2], a[3] << 8 | a[4]

    # ---- changing ---------------------------------------------------------

    def set_button(self, profile, button, raw):
        """Save an assignment on the mouse, then read it back to be sure."""
        if button == 0x01:
            raise ValueError("the left button is locked")
        raw = fn_clean(raw)
        self._command(2, 0x0c, 10, bytes([profile, button, 0]) + raw)
        time.sleep(0.05)
        if self.button(profile, button) != raw:
            raise OSError("the mouse didn't keep the change")

    def _write_stages(self, profile, stages, active):
        a = bytes([profile, active, len(stages)])
        for i in range(self.MAX_STAGES):
            n = stages[i] if i < len(stages) else 0
            a += struct.pack(">BHHH", i + 1 if n else 0, n, n, 0)
        self._command(4, 0x06, 0x26, a)

    def set_stages(self, profile, stages):
        """Save the DPI steps in a profile without changing the speed the
        mouse is using now."""
        stages = list(stages)[:self.MAX_STAGES]
        now = self.dpi[0]
        near = min(range(len(stages)), key=lambda i: abs(stages[i] - now))
        self._write_stages(profile, stages, near + 1)
        time.sleep(0.05)
        if self.stages(profile) != stages:
            raise OSError("the mouse didn't keep the steps")
        if self.dpi[0] != now:
            self.dpi = (now, now)

    @dpi.setter
    def dpi(self, value):
        """Change the speed right now, on whichever profile is in use.
        Slot 0 is the live setting, so nothing is saved to a profile."""
        n = int(value[0])
        stages = self.stages(0)
        if n in stages:     # so the mouse's own DPI buttons carry on here
            self._write_stages(0, stages, stages.index(n) + 1)
        self._command(4, 0x05, 7, struct.pack(">BHHH", 0, n, n, 0))
        time.sleep(0.02)
        got = self.dpi[0]
        if got != n:
            raise OSError(f"asked for {n} DPI but the mouse still says {got}")


DPI_QSS = """
#dpi { background: transparent; }
#dpi QLabel { color: #9a9a9a; }
#dpi QLabel[role="title"] { color: #ffffff; font-weight: bold;
    letter-spacing: 3px; }
#dpi QLabel[role="section"] { color: #cfcfcf; font-weight: bold;
    letter-spacing: 2px; }
#dpi QLabel[role="big"] { color: #44d62c; font-weight: bold; }
#dpi QLabel[role="hint"] { color: #777777; }
#dpi QPushButton, #dpi QToolButton { background: #1b1b1b; color: #dddddd;
    border: 1px solid #333; padding: 6px 12px; border-radius: 4px; }
#dpi QPushButton:hover, #dpi QToolButton:hover { border-color: #44d62c; }
#dpi QPushButton:disabled { color: #555; }
#dpi QComboBox { background: #1b1b1b; color: #dddddd; border: 1px solid #333;
    padding: 4px 8px; border-radius: 4px; }
#dpi QComboBox QAbstractItemView { background: #1b1b1b; color: #dddddd; }
#dpi QFrame[role="card"] { background: #1a1a1a; border: 1px solid #333;
    border-radius: 8px; }
#dpi QFrame[role="card"][current="true"] { background: #12301a;
    border: 2px solid #44d62c; }
#dpi QFrame[role="card"]:hover { border-color: #44d62c; }
#dpi QSpinBox { background: #111; color: #f2f2f2; border: 1px solid #333;
    border-radius: 4px; padding: 3px; font-weight: bold; }
#dpi QSlider::groove:horizontal { height: 6px; background: #2a2a2a;
    border-radius: 3px; }
#dpi QSlider::sub-page:horizontal { background: #2f7d22; border-radius: 3px; }
#dpi QSlider::handle:horizontal { background: #44d62c; width: 16px;
    margin: -6px 0; border-radius: 8px; }
#dpi QPushButton[tab="true"] { background: transparent; border: none;
    border-bottom: 2px solid transparent; border-radius: 0; color: #888;
    font-weight: bold; padding: 6px 14px; letter-spacing: 1px; }
#dpi QPushButton[tab="true"]:checked { color: #ffffff;
    border-bottom: 2px solid #44d62c; }
#dpi QFrame[role="info"] { background: #151515; border: 1px solid #2a2a2a;
    border-radius: 8px; }
#dpi QFrame[role="info"] QLabel { color: #888888; }
#dpi QFrame[role="info"] QLabel[role="value"] { color: #f2f2f2;
    font-weight: bold; }
#dpi QLabel[role="banner"] { background: #33230d; color: #f0b35a;
    border: 1px solid #7a5316; border-radius: 6px; padding: 8px; }
"""

MS_W, MS_H = 600, 440


class MouseCanvas(QWidget):
    """Simple top-down drawing of the mouse with the buttons that matter
    here, each with a label saying what it does. Click a button to use or
    change it."""
    clicked = pyqtSignal(str)

    # id: (hot zone, anchor point, label y)
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setMinimumSize(420, 290)
        self.hover = None
        self.info = {}
        self._xf = (0.0, 0.0, 1.0)
        self.zones = {
            "dpi_up": (_rect_path(115, 118, 30, 22, 5), QPointF(145, 129), 60),
            "dpi_down": (_rect_path(115, 144, 30, 22, 5), QPointF(145, 155),
                         170),
            "clutch": (_rect_path(22, 150, 20, 40, 6), QPointF(32, 170), 270),
        }

    def set_info(self, info):
        """info: id -> (title, description)"""
        self.info = info
        self.update()

    def _to_canvas(self, pos):
        ox, oy, s = self._xf
        return QPointF((pos.x() - ox) / s, (pos.y() - oy) / s)

    def zone_at(self, pos):
        pt = self._to_canvas(pos)
        for zid, (path, _a, ly) in self.zones.items():
            if path.contains(pt) or QRectF(300, ly - 4, 295, 96).contains(pt):
                return zid
        return None

    def mouseMoveEvent(self, ev):
        z = self.zone_at(ev.position())
        if z != self.hover:
            self.hover = z
            self.setCursor(Qt.CursorShape.PointingHandCursor if z
                           else Qt.CursorShape.ArrowCursor)
            self.update()

    def leaveEvent(self, _ev):
        self.hover = None
        self.update()

    def mousePressEvent(self, ev):
        z = self.zone_at(ev.position())
        if z and ev.button() == Qt.MouseButton.LeftButton and self.isEnabled():
            self.clicked.emit(z)

    @staticmethod
    def body_path():
        p = QPainterPath()
        p.moveTo(130, 18)
        p.cubicTo(205, 18, 236, 110, 234, 215)
        p.cubicTo(232, 340, 196, 425, 130, 425)
        p.cubicTo(64, 425, 28, 340, 26, 215)
        p.cubicTo(24, 110, 55, 18, 130, 18)
        return p

    def paintEvent(self, _ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        s = min(self.width() / MS_W, self.height() / MS_H)
        ox = (self.width() - MS_W * s) / 2
        oy = (self.height() - MS_H * s) / 2
        self._xf = (ox, oy, s)
        p.translate(ox, oy)
        p.scale(s, s)

        self.paint_mouse(p)
        glow = QColor(C_GREEN)
        glow.setAlpha(60)
        f = QFont(p.font())
        f.setPointSizeF(8.0)
        f.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 2)
        p.setFont(f)
        p.setPen(QColor("#3a3a3a"))
        p.drawText(QRectF(60, 330, 140, 20),
                   Qt.AlignmentFlag.AlignCenter.value, "YOUR MOUSE")

        for n, (zid, (path, anchor, ly)) in enumerate(self.zones.items(), 1):
            hot = zid == self.hover
            if hot:
                p.setPen(QPen(glow, 7))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawPath(path)
            p.setPen(QPen(C_GREEN, 1.6))
            p.setBrush(QBrush(C_BOUND if not hot else QColor(30, 70, 30)))
            p.drawPath(path)
            # numbered badge on the button and next to its label
            r = path.boundingRect()
            self._badge(p, QPointF(r.right() + 12, r.center().y()), n, hot)
            self._badge(p, QPointF(312, ly + 12), n, hot)
            title, desc = self.info.get(zid, ("", ""))
            f = QFont(p.font())
            f.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 0)
            f.setPointSizeF(11.0)
            f.setBold(True)
            p.setFont(f)
            p.setPen(C_GREEN if hot else C_TEXT)
            p.drawText(QRectF(332, ly, 260, 24),
                       Qt.AlignmentFlag.AlignLeft.value
                       | Qt.AlignmentFlag.AlignVCenter.value, title)
            f.setBold(False)
            f.setPointSizeF(9.0)
            p.setFont(f)
            p.setPen(QColor("#bbbbbb") if hot else C_DIM)
            p.drawText(QRectF(332, ly + 26, 262, 70),
                       Qt.AlignmentFlag.AlignLeft.value
                       | Qt.AlignmentFlag.AlignTop.value
                       | Qt.TextFlag.TextWordWrap.value, desc)
        f = QFont(p.font())
        f.setBold(False)
        f.setPointSizeF(8.0)
        p.setFont(f)
        p.setPen(QColor("#555555"))
        p.drawText(QRectF(300, 390, 290, 40),
                   Qt.AlignmentFlag.AlignLeft.value
                   | Qt.TextFlag.TextWordWrap.value,
                   "Click a green button (on the mouse or here) to use or "
                   "change it.")

    @staticmethod
    def paint_mouse(p):
        """The mouse itself, without labels."""
        body = MouseCanvas.body_path()
        glow = QColor(C_GREEN)
        glow.setAlpha(60)
        p.setPen(QPen(glow, 5))
        p.setBrush(QBrush(C_BODY))
        p.drawPath(body)
        p.setPen(QPen(C_KEY_EDGE, 1.5))
        p.drawPath(body)
        # left / right button split and palm line
        p.drawLine(QPointF(130, 20), QPointF(130, 176))
        split = QPainterPath()
        split.moveTo(34, 172)
        split.quadTo(130, 196, 226, 172)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(split)
        # scroll wheel
        p.setBrush(QBrush(QColor("#1c1c1c")))
        p.drawRoundedRect(QRectF(118, 50, 24, 60), 10, 10)
        p.setPen(QPen(QColor("#333333"), 1.2))
        for i in range(5):
            y = 60 + i * 10
            p.drawLine(QPointF(122, y), QPointF(138, y))
        # side buttons (for reference)
        p.setPen(QPen(C_KEY_EDGE, 1.2))
        p.setBrush(QBrush(C_KEY))
        for y in (200, 240):
            p.drawRoundedRect(QRectF(24, y, 14, 34), 5, 5)

    @staticmethod
    def _badge(p, c, n, hot):
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(C_GREEN if hot else QColor("#2f7d22")))
        p.drawEllipse(c, 9, 9)
        f = QFont(p.font())
        f.setPointSizeF(8.0)
        f.setBold(True)
        p.setFont(f)
        p.setPen(QColor("#0e0e0e"))
        p.drawText(QRectF(c.x() - 9, c.y() - 9, 18, 18),
                   Qt.AlignmentFlag.AlignCenter.value, str(n))


MB_W, MB_H = 900, 500


class ButtonsCanvas(QWidget):
    """Picture of the mouse with a card for every button. Green = the button
    sends a key to Linux, grey = the mouse handles it by itself."""
    clicked = pyqtSignal(int)
    context = pyqtSignal(int, object)

    LEFT = [(0x01, 80, 70), (0x34, 116, 84), (0x0f, 32, 170),
            (0x05, 31, 217), (0x04, 31, 257), (0x0e, 130, 290)]
    RIGHT = [(0x02, 185, 60), (0x09, 134, 58), (0x35, 144, 72),
             (0x03, 134, 82), (0x0a, 134, 104), (0x6a, 145, 129),
             (0x60, 145, 155)]
    MX, MY = 320, 30            # where the mouse sits in the picture

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setMinimumSize(600, 320)
        self.hover = None
        self.binds = {}
        self.notes = {}
        self._xf = (0.0, 0.0, 1.0)
        self.cards = {}
        for x, col in ((4, self.LEFT), (636, self.RIGHT)):
            step = MB_H / len(col)
            for i, (b, ax, ay) in enumerate(col):
                self.cards[b] = (QRectF(x, i * step + (step - 60) / 2,
                                        260, 60),
                                 QPointF(self.MX + ax, self.MY + ay))

    def set_binds(self, binds, notes):
        self.binds, self.notes = binds, notes
        self.update()

    def button_at(self, pos):
        ox, oy, s = self._xf
        pt = QPointF((pos.x() - ox) / s, (pos.y() - oy) / s)
        for b, (r, a) in self.cards.items():
            if r.contains(pt) or math.hypot(pt.x() - a.x(),
                                            pt.y() - a.y()) < 9:
                return b
        return None

    def mouseMoveEvent(self, ev):
        b = self.button_at(ev.position())
        if b != self.hover:
            self.hover = b
            self.setCursor(Qt.CursorShape.PointingHandCursor
                           if b is not None else Qt.CursorShape.ArrowCursor)
            self.update()

    def leaveEvent(self, _ev):
        self.hover = None
        self.update()

    def mousePressEvent(self, ev):
        b = self.button_at(ev.position())
        if b is None or not self.binds:
            return
        if ev.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(b)
        elif ev.button() == Qt.MouseButton.RightButton:
            self.context.emit(b, ev.globalPosition().toPoint())

    def paintEvent(self, _ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        s = min(self.width() / MB_W, self.height() / MB_H)
        self._xf = ((self.width() - MB_W * s) / 2,
                    (self.height() - MB_H * s) / 2, s)
        p.translate(self._xf[0], self._xf[1])
        p.scale(s, s)
        p.save()
        p.translate(self.MX, self.MY)
        MouseCanvas.paint_mouse(p)
        p.setPen(QPen(C_KEY_EDGE, 1.2, Qt.PenStyle.DashLine))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(QRectF(114, 278, 32, 24), 8, 8)
        for r in (QRectF(115, 118, 30, 22), QRectF(115, 144, 30, 22),
                  QRectF(22, 150, 20, 40)):
            p.setPen(QPen(C_KEY_EDGE, 1.2))
            p.setBrush(QBrush(C_KEY))
            p.drawRoundedRect(r, 5, 5)
        p.restore()

        for b, (r, a) in self.cards.items():
            raw = self.binds.get(b)
            key = raw is not None and fn_sends_key(raw)
            hot = b == self.hover
            line = C_GREEN if hot else (QColor("#2f7d22") if key
                                        else QColor("#444444"))
            edge = QPointF(r.right() if r.left() < 300 else r.left(),
                           r.center().y())
            p.setPen(QPen(line, 2 if hot else 1.2))
            p.drawLine(edge, a)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(line))
            p.drawEllipse(a, 5, 5)
        for b, (r, _a) in self.cards.items():
            raw = self.binds.get(b)
            key = raw is not None and fn_sends_key(raw)
            hot = b == self.hover
            p.setPen(QPen(C_GREEN if key or hot else C_KEY_EDGE,
                          2 if hot else 1.2))
            p.setBrush(QBrush(C_BOUND if key else C_KEY))
            p.drawRoundedRect(r, 8, 8)
            self._line(p, r.adjusted(10, 5, -8, -38), MOUSE_BUTTONS[b],
                       C_DIM, 8.5, False)
            self._line(p, r.adjusted(10, 20, -8, -19),
                       fn_text(raw) if raw else "\u2014", C_TEXT, 10.5, True)
            self._line(p, r.adjusted(10, 40, -8, -4), self.notes.get(b, ""),
                       C_GREEN if key else C_DIM, 8.5, False)

    @staticmethod
    def _line(p, rect, text, color, pt, bold):
        f = QFont(p.font())
        f.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 0)
        f.setPointSizeF(pt)
        f.setBold(bold)
        p.setFont(f)
        p.setPen(color)
        text = QFontMetricsF(f).elidedText(
            text, Qt.TextElideMode.ElideRight, rect.width())
        p.drawText(rect, Qt.AlignmentFlag.AlignLeft.value
                   | Qt.AlignmentFlag.AlignVCenter.value, text)


class MouseButtonDialog(QDialog):
    """Choose what one mouse button does. The answer is saved on the mouse."""
    CHOICES = [
        ("keep", "Keep it as it is"),
        ("shift", "Hypershift for keyd (sends F24)"),
        ("key", "Press a key or shortcut"),
        ("mouse", "Mouse click or scroll"),
        ("dpi", "Change the DPI"),
        ("sniper", "Slow down (or speed up) while I hold it"),
        ("media", "Media key (volume, play, ...)"),
        ("profile", "Change the mouse's profile"),
        ("wheel", "Switch the wheel between clicky and free-spin"),
        ("rzshift", "Razer's own Hypershift (keyd can't see it)"),
        ("off", "Nothing (turn the button off)"),
    ]

    def __init__(self, parent, name, profile, raw, keyd_says):
        super().__init__(parent)
        self.raw = raw
        self.name = name
        self.keyd_says = keyd_says
        self.setWindowTitle(f"{name} - profile {profile}")
        self.setMinimumWidth(560)
        v = QVBoxLayout(self)
        g = QGroupBox(f"What should \"{name}\" do on profile {profile}?")
        gv = QVBoxLayout(g)
        self.type = QComboBox()
        for _id, label in self.CHOICES:
            self.type.addItem(label)
        self.type.setItemText(0, f"Keep it as it is ({fn_text(raw)})")
        self.type.setMaxVisibleItems(len(self.CHOICES))
        gv.addWidget(self.type)
        self.stack = QStackedWidget()
        gv.addWidget(self.stack)
        v.addWidget(g)

        self._page("Nothing will change.")
        self._page("While you hold the button, keyd switches to your "
                   "Hypershift layer. Your keyd config needs the line  "
                   "f24 = layer(hypershift)  for this.")
        pv = self._page("The mouse will act like a keyboard and press this. "
                        "F13-F24 are handy because nothing else uses them: "
                        "keyd or a KDE shortcut can then do anything you "
                        "like with them.")
        r = QHBoxLayout()
        self.mods = []
        for bit, label in FN_MODS[:4]:
            cb = QCheckBox(label)
            cb.toggled.connect(self.refresh)
            self.mods.append((bit, cb))
            r.addWidget(cb)
        self.key = QComboBox()
        self.key.setEditable(True)
        self.key.addItems(sorted(HID_KEYS, key=HID_KEYS.get))
        self.key.setCurrentText("")
        self.key.lineEdit().setPlaceholderText("key, e.g. f13")
        self.key.setCompleter(make_completer(sorted(HID_KEYS), self))
        self.key.currentTextChanged.connect(self.refresh)
        r.addWidget(self.key, 1)
        pv.insertLayout(0, r)
        self.mouse = self._combo_page(FN_MOUSE, "")
        self.dpi = self._combo_page(
            FN_DPI, "The mouse does this by itself, so it works without "
                    "Linux. It moves through the steps on the Speed page.")
        pv = self._page("Often called a sniper button. The speed goes back "
                        "to normal when you let go.")
        self.sniper = QSpinBox()
        self.sniper.setRange(100, MouseHid.max_dpi)
        self.sniper.setSingleStep(50)
        self.sniper.setValue(400)
        self.sniper.setSuffix(" DPI")
        self.sniper.valueChanged.connect(self.refresh)
        pv.insertWidget(0, self.sniper)
        self.media = self._combo_page(FN_MEDIA, "")
        self.profile = self._combo_page(
            FN_PROFILE, "Remember: Polychromatic only works on profile 1.")
        self._page("")
        self._page("The mouse only changes its own buttons with this. It "
                   "won't switch your keypad or keyboard layers in Linux.")
        self._page("The button will do nothing at all.")

        self.plain = QLabel()
        self.plain.setWordWrap(True)
        self.plain.setMinimumHeight(40)
        v.addWidget(self.plain)
        self.warn = QLabel()
        self.warn.setWordWrap(True)
        self.warn.setStyleSheet("color: #e67e22;")
        v.addWidget(self.warn)
        lab = QLabel("This is saved on the mouse itself, so it also applies "
                     "in Windows. Synapse may change it back when it syncs.")
        lab.setWordWrap(True)
        lab.setStyleSheet("color: gray;")
        v.addWidget(lab)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                              | QDialogButtonBox.StandardButton.Cancel)
        self.ok_btn = bb.button(QDialogButtonBox.StandardButton.Ok)
        self.ok_btn.setText("Save to the mouse")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)
        self.type.currentIndexChanged.connect(self.stack.setCurrentIndex)
        self.type.currentIndexChanged.connect(self.refresh)
        self._load(raw)
        self.refresh()

    def _page(self, text):
        w = QWidget()
        pv = QVBoxLayout(w)
        pv.setContentsMargins(0, 8, 0, 0)
        lab = QLabel(text)
        lab.setWordWrap(True)
        lab.setStyleSheet("color: gray;")
        pv.addWidget(lab)
        pv.addStretch(1)
        self.stack.addWidget(w)
        return pv

    def _combo_page(self, table, text):
        c = QComboBox()
        for value, label in table.items():
            c.addItem(label, value)
        c.currentIndexChanged.connect(self.refresh)
        self._page(text).insertWidget(0, c)
        return c

    def _load(self, raw):
        """Pre-fill the pages with what the button does now."""
        if raw[0] == 2:
            for bit, cb in self.mods:
                cb.setChecked(bool(raw[2] & bit))
            self.key.setCurrentText(HID_NAMES.get(raw[3], ""))
        for cls, combo, value in ((1, self.mouse, raw[2]),
                                  (6, self.dpi, raw[2]),
                                  (7, self.profile, raw[2]),
                                  (0x0a, self.media, raw[2] << 8 | raw[3])):
            if raw[0] == cls and combo.findData(value) >= 0:
                combo.setCurrentIndex(combo.findData(value))
        if raw[0] == 6 and raw[2] == 5:
            self.sniper.setValue(raw[3] << 8 | raw[4])

    def value(self):
        """The new assignment, or None if the form isn't finished."""
        t = self.CHOICES[self.type.currentIndex()][0]
        if t == "keep":
            return self.raw
        if t == "shift":
            return fn_bytes(2, 0, HID_KEYS["f24"])
        if t == "key":
            code = HID_KEYS.get(self.key.currentText().strip().lower())
            mods = sum(bit for bit, cb in self.mods if cb.isChecked())
            return fn_bytes(2, mods, code) if code else None
        if t == "mouse":
            return fn_bytes(1, self.mouse.currentData())
        if t == "dpi":
            return fn_bytes(6, self.dpi.currentData())
        if t == "sniper":
            n = self.sniper.value()
            return fn_bytes(6, 5, n >> 8, n & 255, n >> 8, n & 255)
        if t == "media":
            n = self.media.currentData()
            return fn_bytes(0x0a, n >> 8, n & 255)
        if t == "profile":
            return fn_bytes(7, self.profile.currentData())
        if t == "wheel":
            return fn_bytes(0x12, 1)
        if t == "rzshift":
            return fn_bytes(0x0c, 1)
        return fn_bytes(0)

    def refresh(self, *_):
        if not hasattr(self, "ok_btn"):
            return
        raw = self.value()
        self.ok_btn.setEnabled(raw is not None and raw != self.raw)
        self.warn.setText("")
        if raw is None:
            self.plain.setText("Choose which key to press, e.g.  f13")
            return
        says = self.keyd_says(raw)
        self.plain.setText(
            f"<b>Result:</b> {html.escape(self.name)} \u2192 "
            f"{html.escape(fn_text(raw))}."
            + (f"<br>{html.escape(says)}." if says else ""))
        if self.name == "Right button" and raw != self.raw:
            self.warn.setText("Careful: you will lose the normal right click "
                              "unless another button does it.")


def mouse_backup_path():
    return _xdg("XDG_CONFIG_HOME", "~/.config") / "keyd-gui" \
        / "mouse-buttons-backup.json"


def load_mouse_backup():
    """{profile: {button: assignment}} as it was before our first change."""
    try:
        data = json.loads(mouse_backup_path().read_text())
        return {int(p): {int(b): bytes.fromhex(r) for b, r in d.items()}
                for p, d in data.items()}
    except Exception:
        return {}


def save_mouse_backup(profile, binds):
    """Remember a profile's buttons, once, before we first change them."""
    data = load_mouse_backup()
    if profile in data:
        return
    data[profile] = binds
    p = mouse_backup_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(
        {str(k): {str(b): r.hex() for b, r in d.items()}
         for k, d in data.items()}, indent=2) + "\n")


class ButtonsPanel(QWidget):
    """The Buttons half of the Mouse page: one tab per profile, a picture,
    and click-to-change, like the Keypad view."""
    changed = pyqtSignal()

    def __init__(self, get_bind, edit_key, listening, say, parent=None):
        super().__init__(parent)
        self.get_bind, self.edit_key = get_bind, edit_key
        self.listening, self.say = listening, say
        self.hid = None
        self.profile = None
        self.active = None
        self.binds = {}
        self.undo = None
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        self.tab_row = QHBoxLayout()
        self.tab_group = QButtonGroup(self)
        self.tab_buttons = {}
        v.addLayout(self.tab_row)
        self.canvas = ButtonsCanvas()
        self.canvas.clicked.connect(self.edit)
        self.canvas.context.connect(self.menu)
        v.addWidget(self.canvas, 1)
        r = QHBoxLayout()
        h = QLabel(
            "<span style='color:#44d62c'>\u25A0</span> Green sends a key to "
            "Linux, so keyd or a KDE shortcut decides what happens. &nbsp; "
            "\u25A0 Grey is handled inside the mouse, so Linux never sees it. "
            "&nbsp; Click a button to change it, right-click for more.")
        h.setWordWrap(True)
        h.setProperty("role", "hint")
        r.addWidget(h, 1)
        self.undo_btn = QPushButton("Undo last change")
        self.undo_btn.setEnabled(False)
        self.undo_btn.clicked.connect(self.undo_last)
        r.addWidget(self.undo_btn)
        v.addLayout(r)

    def set_mouse(self, hid, profiles, active):
        """Show the mouse's profiles; follows the active one when it
        changes."""
        if hid is not self.hid:
            self.undo = None
            self.undo_btn.setEnabled(False)
        if hid is not self.hid or active != self.active \
                or self.profile not in profiles:
            self.profile = active if active in profiles else \
                (profiles[0] if profiles else None)
        self.hid, self.active = hid, active
        if list(self.tab_buttons) != list(profiles):
            for b in self.tab_buttons.values():
                self.tab_group.removeButton(b)
                b.hide()
                b.deleteLater()
            while self.tab_row.count():
                self.tab_row.takeAt(0)
            self.tab_buttons = {}
            for n in profiles:
                b = QPushButton()
                b.setCheckable(True)
                b.setProperty("tab", True)
                b.setCursor(Qt.CursorShape.PointingHandCursor)
                b.clicked.connect(lambda _c=False, n=n: self.show_profile(n))
                self.tab_group.addButton(b)
                self.tab_row.addWidget(b)
                self.tab_buttons[n] = b
            self.tab_row.addStretch(1)
        for n, b in self.tab_buttons.items():
            b.setText(f"PROFILE {n}"
                      + ("  \u2022 IN USE" if n == active else ""))
            b.setChecked(n == self.profile)
        self.reload()

    def show_profile(self, n):
        self.profile = n
        if n in self.tab_buttons:
            self.tab_buttons[n].setChecked(True)
        self.reload()

    def reload(self):
        self.binds = {}
        if self.hid and self.profile:
            try:
                self.binds = self.hid.buttons(self.profile)
            except OSError as exc:
                self.say(f"Couldn't read the mouse's buttons: {exc}",
                         error=True)
        self.update_notes()

    def update_notes(self):
        self.canvas.set_binds(self.binds, {
            b: self.keyd_says(raw) for b, raw in self.binds.items()})

    def keyd_says(self, raw):
        """What happens in Linux to a key the button sends ('' if none)."""
        if not fn_sends_key(raw):
            return ""
        key = fn_key(raw)
        act = self.get_bind(key) if key else None
        if not self.listening():
            return "keyd isn't listening to this mouse"
        m = re.match(r"^layer\(\s*([^),]+?)\s*\)$", act or "")
        if m:
            return f"keyd: {layer_label(m.group(1))} while held"
        if act:
            return "keyd: " + describe_action(act)
        return "No keyd rule: apps and KDE shortcuts get it"

    # ---- changing ---------------------------------------------------------

    def edit(self, button):
        raw = self.binds.get(button)
        if raw is None:
            return
        if button == 0x01:
            self.say("The left button is locked, so you can't lose your "
                     "normal click by accident.")
            return
        dlg = MouseButtonDialog(self.window(), MOUSE_BUTTONS[button],
                                self.profile, raw, self.keyd_says)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.value():
            self.write(self.profile, button, dlg.value())

    def write(self, profile, button, raw, undoing=False):
        try:
            before = self.hid.buttons(profile)
            save_mouse_backup(profile, before)
            self.hid.set_button(profile, button, raw)
        except (OSError, AttributeError) as exc:
            self.say(f"Couldn't change the button: {exc}", error=True)
            self.reload()
            return
        self.undo = None if undoing else (profile, button, before[button])
        self.undo_btn.setEnabled(self.undo is not None)
        self.reload()
        msg = (f"{MOUSE_BUTTONS[button]} on profile {profile} is now: "
               f"{fn_text(raw)}. Saved on the mouse.")
        if profile != self.active:
            msg += (f" You'll notice it when the mouse is on profile "
                    f"{profile}.")
        if fn_key(raw) and self.listening() \
                and not self.get_bind(fn_key(raw)):
            msg += (f" keyd has no rule for {fn_key(raw).upper()} yet - "
                    "right-click the button to add one.")
        self.say(msg)
        self.changed.emit()

    def undo_last(self):
        if self.undo:
            self.write(*self.undo, undoing=True)

    def menu(self, button, gpos):
        raw = self.binds.get(button)
        if raw is None:
            return
        m = QMenu(self)
        if button != 0x01:
            m.addAction("Change what this button does...",
                        lambda: self.edit(button))
        key = fn_key(raw)
        if key and self.edit_key:
            m.addAction(f"Change what keyd does with {key.upper()}...",
                        lambda: self.edit_key(key))
        old = load_mouse_backup().get(self.profile, {}).get(button)
        if old and old != raw and button != 0x01:
            m.addAction(f"Put back the original ({fn_text(old)})",
                        lambda: self.write(self.profile, button, old))
        if not m.isEmpty():
            m.exec(gpos)


class StageCard(QFrame):
    """One DPI step: click to switch to it, edit the number, or remove it."""
    chosen = pyqtSignal(int)
    edited = pyqtSignal(int, int)      # index, new value
    removed = pyqtSignal(int)

    def __init__(self, index, value, limit, current, can_remove, parent=None):
        super().__init__(parent)
        self.index, self.value = index, value
        self.setProperty("role", "card")
        self.setProperty("current", "true" if current else "false")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Click to switch to this DPI. Change the number to "
                        "edit this step.")
        v = QVBoxLayout(self)
        v.setContentsMargins(8, 6, 8, 8)
        top = QHBoxLayout()
        lab = QLabel(f"STEP {index + 1}" + ("  \u2022 NOW" if current else ""))
        lab.setStyleSheet("color: %s; font-weight: bold; font-size: 8pt;"
                          % ("#44d62c" if current else "#888"))
        top.addWidget(lab)
        top.addStretch(1)
        x = QToolButton()
        x.setText("\u2715")
        x.setToolTip("Remove this step")
        x.setStyleSheet("padding: 0 4px; border: none; background: none;")
        x.setEnabled(can_remove)
        x.clicked.connect(lambda: self.removed.emit(self.index))
        top.addWidget(x)
        v.addLayout(top)
        self.spin = QSpinBox()
        self.spin.setRange(100, limit or 30000)
        self.spin.setSingleStep(50)
        self.spin.setValue(value)
        self.spin.setSuffix(" DPI")
        self.spin.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self.spin.setKeyboardTracking(False)
        self.spin.editingFinished.connect(self._done)
        v.addWidget(self.spin)

    def _done(self):
        if self.spin.value() != self.value:
            self.edited.emit(self.index, self.spin.value())

    def mousePressEvent(self, ev):
        if ev.button() == Qt.MouseButton.LeftButton:
            self.chosen.emit(self.value)


class DpiTab(QWidget):
    MAX_STEPS = 8

    def __init__(self, get_bind=None, edit_key=None, get_ids=None,
                 parent=None):
        super().__init__(parent)
        self.devs = []
        self.hid = None             # the mouse's own memory, if supported
        self.active = None          # onboard profile in use
        self.get_ids = get_ids or (lambda: None)
        self.get_bind = get_bind or (lambda _k: None)
        self.edit_key = edit_key
        self.stage_list = load_stages()
        self.profiles, self.firmware, self.rate = [], "", None
        self.had_hid = False
        self.setObjectName("dpi")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(DPI_QSS)
        v = QVBoxLayout(self)

        head = QHBoxLayout()
        t = QLabel("MOUSE")
        t.setProperty("role", "title")
        head.addWidget(t)
        head.addSpacing(18)
        self.dev_combo = QComboBox()
        self.dev_combo.setMinimumWidth(240)
        self.dev_combo.currentIndexChanged.connect(
            lambda _i: self.show_current())
        head.addWidget(self.dev_combo)
        b = QPushButton("Refresh")
        b.setToolTip("Look for your mouse again")
        b.clicked.connect(self.refresh)
        head.addWidget(b)
        head.addStretch(1)
        lab = QLabel("Changes on this page are saved straight away")
        lab.setProperty("role", "hint")
        head.addWidget(lab)
        self.help_btn = QPushButton("How does this work?")
        self.help_btn.setCheckable(True)
        head.addWidget(self.help_btn)
        v.addLayout(head)

        self.help = QLabel(
            "<b>DPI</b> is how fast the pointer moves when you move the "
            "mouse: higher = faster. <b>Steps</b> are the speeds the DPI "
            "buttons jump between.<br>"
            "<b>Profiles</b> are complete setups saved inside the mouse, "
            "each with its own buttons and steps. The button underneath the "
            "mouse switches between them. Polychromatic and OpenRazer only "
            "change profile 1.<br>"
            "<b>Buttons</b> work in one of two ways. Some are handled "
            "<b>inside the mouse</b> (like \"Next DPI step\"): they always "
            "work, but Linux and <i>keyd monitor</i> never see them. Others "
            "<b>send a key</b> (like F24): then keyd or a KDE shortcut "
            "decides what happens.<br>"
            "<b>F24 and keyd monitor:</b> while keyd is running it catches "
            "F24 to switch layers, so the monitor shows nothing. That's "
            "normal.<br>"
            "<b>razer-dpi</b> is only needed if a DPI button sends a key "
            "(F22 / F23) and a KDE shortcut runs it.")
        self.help.setWordWrap(True)
        self.help.setProperty("role", "hint")
        self.help.setStyleSheet("background:#151515; border:1px solid #2a2a2a;"
                                " border-radius:6px; padding:8px; "
                                "color:#aaaaaa;")
        self.help.hide()
        self.help_btn.toggled.connect(self.help.setVisible)
        v.addWidget(self.help)

        self.banner = QLabel()
        self.banner.setWordWrap(True)
        self.banner.setProperty("role", "banner")
        self.banner.hide()
        v.addWidget(self.banner)
        self.info = QFrame()
        self.info.setProperty("role", "info")
        r = QHBoxLayout(self.info)
        self.facts = {}
        for key, label in (("profile", "PROFILE IN USE"),
                           ("speed", "SPEED"), ("rate", "POLLING RATE"),
                           ("poly", "POLYCHROMATIC"),
                           ("shift", "KEYD HYPERSHIFT"),
                           ("fw", "FIRMWARE")):
            c = QVBoxLayout()
            c.setSpacing(1)
            lab = QLabel(label)
            lab.setStyleSheet("font-size: 7pt; letter-spacing: 1px;")
            c.addWidget(lab)
            val = QLabel("\u2014")
            val.setProperty("role", "value")
            c.addWidget(val)
            r.addLayout(c)
            r.addStretch(1)
            self.facts[key] = val
        self.info.hide()
        v.addWidget(self.info)

        r = QHBoxLayout()
        self.page_tabs = []
        group = QButtonGroup(self)
        for i, label in enumerate(("SPEED (DPI)", "BUTTONS")):
            b = QPushButton(label)
            b.setCheckable(True)
            b.setChecked(i == 0)
            b.setProperty("tab", True)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _c=False, i=i: self.show_page(i))
            group.addButton(b)
            r.addWidget(b)
            self.page_tabs.append(b)
        r.addStretch(1)
        v.addLayout(r)
        self.pages = QStackedWidget()
        v.addWidget(self.pages, 1)
        outer = v
        speed = QWidget()
        v = QVBoxLayout(speed)
        v.setContentsMargins(0, 0, 0, 0)
        self.pages.addWidget(speed)
        self.buttons = ButtonsPanel(self.get_bind, edit_key, self.listening,
                                    self.say)
        self.buttons.changed.connect(self.update_callouts)
        self.buttons.changed.connect(
            lambda: getattr(self.window(), "update_undo", lambda: None)())
        self.pages.addWidget(self.buttons)

        body = QHBoxLayout()
        self.canvas = MouseCanvas()
        self.canvas.clicked.connect(self.on_mouse_clicked)
        body.addWidget(self.canvas, 3)

        right = QVBoxLayout()
        lab = QLabel("RIGHT NOW")
        lab.setProperty("role", "section")
        right.addWidget(lab)
        self.current = QLabel("\u2014")
        self.current.setMinimumWidth(10)
        self.current.setProperty("role", "big")
        f = self.current.font()
        f.setPointSize(f.pointSize() + 22)
        f.setBold(True)
        self.current.setFont(f)
        right.addWidget(self.current)
        r = QHBoxLayout()
        self.down_btn = QPushButton("\u25C0  Slower")
        self.up_btn = QPushButton("Faster  \u25B6")
        self.down_btn.setToolTip("Go to the next lower step")
        self.up_btn.setToolTip("Go to the next higher step")
        self.down_btn.clicked.connect(lambda: self.step("down"))
        self.up_btn.clicked.connect(lambda: self.step("up"))
        r.addWidget(self.down_btn)
        r.addWidget(self.up_btn)
        r.addStretch(1)
        right.addLayout(r)

        right.addSpacing(14)
        lab = QLabel("TRY ANY SPEED")
        lab.setProperty("role", "section")
        right.addWidget(lab)
        r = QHBoxLayout()
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(100, 26000)
        self.slider.setSingleStep(50)
        self.slider.setPageStep(400)
        self.slider.valueChanged.connect(
            lambda n: self.slider_label.setText(f"{self._snap(n)} DPI"))
        self.slider.sliderReleased.connect(
            lambda: self.set_dpi(self._snap(self.slider.value())))
        r.addWidget(self.slider, 1)
        self.slider_label = QLabel()
        self.slider_label.setMinimumWidth(80)
        r.addWidget(self.slider_label)
        right.addLayout(r)
        h = QLabel("Drag and let go to try a speed. This doesn't change "
                   "your steps - use \"Add this speed as a step\" for that.")
        h.setWordWrap(True)
        h.setProperty("role", "hint")
        right.addWidget(h)
        self.keep_btn = QPushButton("Add this speed as a step")
        self.keep_btn.clicked.connect(
            lambda: self.add_step(self._snap(self.slider.value())))
        right.addWidget(self.keep_btn, 0, Qt.AlignmentFlag.AlignLeft)
        right.addSpacing(14)
        self.popup_box = QCheckBox("Show a popup when the DPI changes")
        self.popup_box.setStyleSheet("color: #dddddd;")
        self.popup_box.setToolTip(
            "Shows the new speed on screen, also when this app is closed. "
            "Starts by itself when you log in.")
        self.popup_box.clicked.connect(self.set_popup)
        right.addWidget(self.popup_box)
        right.addStretch(1)
        body.addLayout(right, 2)
        v.addLayout(body, 1)

        lab = QLabel("YOUR DPI STEPS")
        lab.setProperty("role", "section")
        v.addWidget(lab)
        self.cards_row = QHBoxLayout()
        v.addLayout(self.cards_row)
        h = QLabel("Your mouse's DPI buttons move left and right through "
                   "these. Click a step to switch to it, type a new number "
                   "to change it, or \u2715 to remove it.")
        self.steps_hint = h
        h.setWordWrap(True)
        h.setProperty("role", "hint")
        v.addWidget(h)
        v = outer

        self.status = QLabel()
        self.status.setWordWrap(True)
        v.addWidget(self.status)
        self.script_note = QLabel()
        self.script_note.setWordWrap(True)
        self.script_note.setProperty("role", "hint")
        v.addWidget(self.script_note)

        # follow changes made with the mouse's own buttons
        self.poll = QTimer(self)
        self.poll.timeout.connect(self._poll)
        self.update_callouts()
        self.rebuild_cards()

    # ---- helpers ----------------------------------------------------------

    @staticmethod
    def _snap(n):
        return max(100, int(round(n / 50.0)) * 50)

    def showEvent(self, ev):
        super().showEvent(ev)
        self.update_callouts()
        self.poll.start(1500)

    def hideEvent(self, ev):
        super().hideEvent(ev)
        self.poll.stop()

    def _poll(self):
        if self.hid:
            try:
                if self.hid.active_profile() != self.active:
                    self.say("")
                    self.load_mouse()   # the button underneath was pressed
                    return
            except OSError:
                if MouseHid.find() != self.hid.path:
                    self.refresh()      # unplugged, or plugged in again
                return
        elif self.had_hid and MouseHid.find():
            self.refresh()
            return
        cur = self.current_dpi()
        if cur != getattr(self, "_last_seen", None):
            self.show_current()

    def show_page(self, i):
        self.pages.setCurrentIndex(i)
        self.page_tabs[i].setChecked(True)

    def listening(self):
        """Is the open keyd config set up to handle this mouse?"""
        ids = self.get_ids()
        return ids is None or MouseHid.usb_id in ids

    def fn(self, button):
        """What a button does on the profile in use (None if unknown)."""
        try:
            return self.hid.button(self.active, button) if self.hid else None
        except OSError:
            return None

    def update_callouts(self):
        if self.hid:
            self.buttons.update_notes()
            info = {}
            for zid, b, tip in (
                    ("dpi_up", 0x6a, "Click to go faster now."),
                    ("dpi_down", 0x60, "Click to go slower now."),
                    ("clutch", 0x0f, "Click to change what it does.")):
                raw = self.fn(b)
                if raw is None:
                    text = ""
                elif fn_sends_key(raw):
                    text = f"{fn_text(raw)}. {self.buttons.keyd_says(raw)}."
                else:
                    text = f"{fn_text(raw)}. Handled inside the mouse."
                info[zid] = (MOUSE_BUTTONS[b], f"{text}  {tip}")
            self.canvas.set_info(info)
            self.show_facts()
            return

        def what(key, fallback):
            act = self.get_bind(key)
            text = describe_action(act) if act else fallback
            return text if text.endswith(".") else text + "."
        self.canvas.set_info({
            "dpi_up": ("DPI up button",
                       "If it sends F22: " + what(
                           "f22", "your shortcut goes to the next faster "
                                  "step.")
                       + "  Click to go faster now."),
            "dpi_down": ("DPI down button",
                         "If it sends F23: " + what(
                             "f23", "your shortcut goes to the next slower "
                                    "step.")
                         + "  Click to go slower now."),
            "clutch": ("Clutch (thumb button on the side)",
                       "If it sends F24: " + what("f24", "not remapped yet.")
                       + "  Click to change what keyd does with it."),
        })

    def on_mouse_clicked(self, zid):
        if zid == "dpi_up":
            self.step("up")
        elif zid == "dpi_down":
            self.step("down")
        elif zid == "clutch" and self.hid:
            self.show_page(1)
            self.buttons.show_profile(self.active)
            self.buttons.set_mouse(self.hid, self.profiles, self.active)
            self.buttons.edit(0x0f)
        elif zid == "clutch" and self.edit_key:
            self.edit_key("f24")
            self.update_callouts()

    # ---- the mouse's own memory -------------------------------------------

    def open_hid(self):
        if self.hid:
            self.hid.close()
        self.hid = None
        path = MouseHid.find()
        if not path:
            return "No supported mouse"
        try:
            self.hid = MouseHid(path)
            self.hid.active_profile()
            self.had_hid = True
            return ""
        except OSError as exc:
            if self.hid:
                self.hid.close()
            self.hid = None
            return str(exc)

    def load_mouse(self):
        """Read everything about the profile in use and show it."""
        self.profiles = []
        self.active = None
        if self.hid:
            try:
                self.active = self.hid.active_profile()
                self.profiles = self.hid.profiles()
                self.stage_list = self.hid.stages(self.active) \
                    or load_stages()
                self.firmware = self.hid.firmware()
                self.rate = self.hid.poll_rate()
            except OSError as exc:
                self.say(f"Couldn't read the mouse: {exc}", error=True)
        else:
            self.stage_list = load_stages()
        on = self.active is not None
        self.info.setVisible(on)
        self.page_tabs[1].setVisible(on)
        if not on:
            self.show_page(0)
        self.steps_hint.setText(
            (f"These steps are saved on the mouse, in profile {self.active} "
             "(up to 5). " if on else "")
            + "The DPI buttons move left and right through them. Click a "
            "step to switch to it, type a new number to change it, or "
            "\u2715 to remove it.")
        self.buttons.set_mouse(self.hid if on else None, self.profiles,
                               self.active)
        self.banner.setVisible(on and self.active != 1)
        if on and self.active != 1:
            self.banner.setText(
                f"<b>Your mouse is on profile {self.active} "
                f"({PROFILE_COLOR.get(self.active, '?')}).</b> Polychromatic "
                "and OpenRazer only change profile 1, so what you set there "
                "won't show up. Press the button underneath the mouse until "
                "this message goes away. Everything on this page still "
                "works.")
        self.show_current()
        self.update_callouts()

    def popup_command(self, what):
        """Run 'razer-dpi popup ...'. Returns (worked, what it said)."""
        try:
            r = subprocess.run(["razer-dpi", "popup", what], timeout=15,
                               capture_output=True, text=True)
            return r.returncode == 0, (r.stdout + r.stderr).strip()
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, str(exc)

    def refresh_popup(self):
        ok, text = self.popup_command("status") if self.hid else (False, "")
        self.popup_box.setVisible(ok)
        self.popup_box.setChecked(text == "on")

    def set_popup(self, on):
        ok, text = self.popup_command("on" if on else "off")
        self.say(text, error=not ok)
        self.refresh_popup()

    def show_facts(self):
        if self.active is None:
            return
        f = self.facts
        f["profile"].setText(f"{self.active} "
                             f"({PROFILE_COLOR.get(self.active, '?')}) of "
                             f"{len(self.profiles)}")
        cur = getattr(self, "_last_seen", None)
        f["speed"].setText(f"{cur} DPI" if cur else "\u2014")
        f["rate"].setText(f"{self.rate} Hz" if self.rate else "\u2014")
        ok, bad = "color: #44d62c;", "color: #f0b35a;"
        f["poly"].setText("Works here" if self.active == 1
                          else "Needs profile 1")
        f["poly"].setStyleSheet(ok if self.active == 1 else bad)
        # a button whose key switches to a keyd layer while held
        found = None
        for b, raw in (self.buttons.binds.items()
                       if self.buttons.profile == self.active else
                       ((b, self.fn(b)) for b in MOUSE_BUTTONS)):
            key = fn_key(raw) if raw else None
            act = self.get_bind(key) if key else None
            if act and re.match(r"(layer|toggle|oneshot)\(", act):
                found = (b, key)
                break
        if found and self.listening():
            f["shift"].setText(f"On ({found[1].upper()})")
            f["shift"].setToolTip(MOUSE_BUTTONS[found[0]])
            f["shift"].setStyleSheet(ok)
        else:
            f["shift"].setText("Not set up")
            f["shift"].setToolTip(
                "Make a button send F24 on the Buttons page, and add  "
                "f24 = layer(hypershift)  to a config that includes this "
                "mouse.")
            f["shift"].setStyleSheet(bad)
        f["fw"].setText(self.firmware)

    # ---- device handling ------------------------------------------------

    def refresh(self):
        self.devs = []
        self.dev_combo.blockSignals(True)
        self.dev_combo.clear()
        self.dev_combo.blockSignals(False)
        if shutil.which("razer-dpi"):
            self.script_note.setText("")
        else:
            self.script_note.setText(
                "The razer-dpi command isn't installed, so your mouse's DPI "
                "buttons can't use these steps yet (this page still works).")
        why = self.open_hid()
        if self.hid:
            self.devs = [self.hid]
            self.say("")
        else:
            self.find_openrazer(why)
        self.dev_combo.blockSignals(True)
        for d in self.devs:
            self.dev_combo.addItem(d.name)
        self.dev_combo.blockSignals(False)
        self.load_mouse()
        self.refresh_popup()

    def find_openrazer(self, why):
        """Other Razer mice: DPI only, through the OpenRazer service."""
        try:
            from openrazer.client import DeviceManager
            self.devs = [d for d in DeviceManager().devices
                         if d.type == "mouse" and d.has("dpi")]
        except ImportError:
            self.say("OpenRazer's Python bindings aren't installed "
                     "(package: python-openrazer).", error=True)
            return
        except Exception as exc:
            self.say(f"Can't reach the OpenRazer service: {exc}\n"
                     "Check:  systemctl --user status openrazer-daemon",
                     error=True)
            return
        if not self.devs:
            self.say("No Razer mouse with DPI control was found. Is it "
                     "plugged in?", error=True)
        elif MouseHid.find():
            self.say("Profiles and buttons can't be shown because the mouse "
                     f"couldn't be opened directly: {why}", error=True)
        else:
            self.say("")

    def dev(self):
        i = self.dev_combo.currentIndex()
        return self.devs[i] if 0 <= i < len(self.devs) else None

    def limit(self):
        d = self.dev()
        return (getattr(d, "max_dpi", None) or None) if d else None

    def stages(self):
        lim = self.limit()
        return [s for s in self.stage_list if not lim or s <= lim] \
            or self.stage_list

    def current_dpi(self):
        d = self.dev()
        for _try in range(4 if d else 0):
            try:
                n = int(d.dpi[0])
            except Exception:
                return None
            if n:               # OpenRazer sometimes answers 0 by mistake
                return n
        return None

    def show_current(self, *_):
        cur = self.current_dpi()
        self._last_seen = cur
        self.current.setText(f"{cur} DPI" if cur else "\u2014")
        on = self.dev() is not None
        for w in (self.up_btn, self.down_btn, self.slider, self.keep_btn):
            w.setEnabled(on)
        lim = self.limit() or 26000
        self.slider.blockSignals(True)
        self.slider.setRange(100, lim)
        if cur:
            self.slider.setValue(cur)
        self.slider.blockSignals(False)
        self.slider_label.setText(f"{self._snap(self.slider.value())} DPI")
        self.rebuild_cards()
        self.show_facts()

    def max_steps(self):
        return MouseHid.MAX_STAGES if self.hid else self.MAX_STEPS

    def rebuild_cards(self):
        while self.cards_row.count():
            item = self.cards_row.takeAt(0)
            w = item.widget()
            if w:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        cur = getattr(self, "_last_seen", None)
        st = self.stages()
        for i, s in enumerate(st):
            card = StageCard(i, s, self.limit(), s == cur, len(st) > 1)
            card.chosen.connect(self.set_dpi)
            card.edited.connect(self.edit_step)
            card.removed.connect(self.remove_step)
            self.cards_row.addWidget(card)
        add = QPushButton("+  Add a step")
        add.setMinimumHeight(56)
        add.setEnabled(len(st) < self.max_steps())
        add.clicked.connect(lambda: self.add_step(None))
        self.cards_row.addWidget(add)
        self.cards_row.addStretch(1)

    # ---- actions ----------------------------------------------------------

    def set_dpi(self, n):
        d = self.dev()
        if not d:
            self.say("No mouse found - click Refresh.", error=True)
            return
        try:
            d.dpi = (n, n)
            now = self.current_dpi()
            if now != n:
                self.say(f"The mouse didn't change: asked for {n} DPI, it "
                         f"still says {now}.", error=True)
            else:
                self.say(f"Pointer speed set to {n} DPI."
                         + (" (Until you unplug it or switch profile.)"
                            if self.hid else ""))
        except Exception as exc:
            self.say(f"Couldn't change the DPI: {exc}", error=True)
        self.show_current()

    def step(self, direction):
        cur = self.current_dpi()
        if cur is None:
            self.say("Couldn't read the current DPI - is the mouse plugged "
                     "in?", error=True)
            return
        target = next_stage(self.stages(), cur, direction)
        if target == cur:
            self.say("Already at your "
                     + ("fastest" if direction == "up" else "slowest")
                     + f" step ({cur} DPI).")
        else:
            self.set_dpi(target)

    def _store(self, stages, msg):
        stages = sorted(set(stages))
        try:
            if self.hid:
                self.hid.set_stages(self.active, stages)
            save_stages(stages)     # razer-dpi's list
        except OSError as exc:
            self.say(f"Couldn't save the steps: {exc}", error=True)
            self.rebuild_cards()
            return
        self.stage_list = stages
        self.say(msg)
        self.rebuild_cards()

    def edit_step(self, index, value):
        st = list(self.stages())
        if value in st:
            self.say(f"You already have a {value} DPI step.", error=True)
            self.rebuild_cards()
            return
        old = st[index]
        st[index] = value
        self._store(st, f"Step changed from {old} to {value} DPI. Saved.")

    def remove_step(self, index):
        st = list(self.stages())
        if len(st) <= 1:
            return
        gone = st.pop(index)
        self._store(st, f"Removed the {gone} DPI step. Saved.")

    def add_step(self, value):
        st = list(self.stages())
        if len(st) >= self.max_steps():
            self.say(f"You can have up to {self.max_steps()} steps.",
                     error=True)
            return
        lim = self.limit() or 26000
        if value is None:
            value = min((st[-1] + 400) if st else 800, lim)
            while value in st and value > 100:
                value -= 50
        if value in st:
            self.say(f"You already have a {value} DPI step.", error=True)
            return
        st.append(value)
        self._store(st, f"Added a {value} DPI step. Saved - change the "
                        "number on its card if you like.")

    def say(self, text, error=False):
        self.status.setStyleSheet("color: #e74c3c;" if error
                                  else "color: #44d62c;")
        self.status.setText(text)



# --------------------------------------------------------------------------
# Background picture (toggle it like the cat in Prism Launcher)
# --------------------------------------------------------------------------

def _xdg(var, default):
    return Path(os.environ.get(var) or os.path.expanduser(default))


def settings_path():
    return _xdg("XDG_CONFIG_HOME", "~/.config") / "keyd-gui" / "settings.json"


def mascot_path():
    return _xdg("XDG_DATA_HOME", "~/.local/share") / "keyd-gui" / "mascot.png"


def load_settings():
    try:
        return json.loads(settings_path().read_text())
    except Exception:
        return {}


def save_settings(d):
    try:
        p = settings_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(d, indent=2))
    except OSError:
        pass


class Backdrop(QWidget):
    """The window's background, with the picture in the bottom-right corner.
    Everything else is drawn on top of it, so it never covers any text."""
    MAX_H = 1400   # keep a smaller copy in memory, not the full-size file

    def __init__(self, parent=None):
        super().__init__(parent)
        self.opacity = 0.3
        self.shown = False
        self.img = None
        self._cache = None

    def load(self, path):
        img = QImage(str(path))
        if img.isNull():
            self.img = None
            return False
        if img.height() > self.MAX_H:
            img = img.scaledToHeight(self.MAX_H,
                                     Qt.TransformationMode.SmoothTransformation)
        self.img = img
        self._cache = None
        self.update()
        return True

    def show_picture(self, on):
        self.shown = on
        self.update()

    def paintEvent(self, _ev):
        p = QPainter(self)
        p.fillRect(self.rect(), C_BG)
        if not self.shown or self.img is None:
            return
        h = max(int(self.height() * 0.92), 1)
        if self._cache is None or self._cache.height() != h:
            self._cache = QPixmap.fromImage(self.img.scaledToHeight(
                h, Qt.TransformationMode.SmoothTransformation))
        pm = self._cache
        p.setOpacity(self.opacity)
        p.drawPixmap(self.width() - pm.width(), self.height() - pm.height(),
                     pm)


# --------------------------------------------------------------------------
# Presets, backup and "Is everything working?"
# --------------------------------------------------------------------------

def presets_path():
    return settings_path().with_name("presets.json")


def load_presets():
    """{name: config text}"""
    try:
        data = json.loads(presets_path().read_text())
        return {str(k): v for k, v in data.items() if isinstance(v, str)}
    except Exception:
        return {}


def save_presets(presets):
    p = presets_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(presets, indent=2) + "\n")


def with_devices_of(text, sections):
    """A preset's remaps, but keeping the current file's device list."""
    new = [s for s in parse_config(text) if s.name != "ids"]
    ids = find_section(sections, "ids")
    if ids:
        new.insert(1, ids)
    return new


def runs_commands(text):
    """keyd's command() runs programs as root: worth a warning when a config
    comes from a file."""
    return bool(re.search(r"command\s*\(", text))


BACKUP_FORMAT = "keyd-gui-backup"


def make_backup(config_name, config_text, hid):
    data = {"format": BACKUP_FORMAT, "version": 1, "app": APP_VERSION,
            "config": {"name": config_name, "text": config_text},
            "taught_keys": load_kp_layout(), "presets": load_presets(),
            "dpi_steps": load_stages(), "mouse": {}}
    if hid:
        for n in hid.profiles():
            data["mouse"][str(n)] = {
                "buttons": {str(b): raw.hex()
                            for b, raw in hid.buttons(n).items()},
                "steps": hid.stages(n)}
    return data


def read_backup(path):
    """Load and check a backup file; ValueError with a plain message."""
    try:
        if Path(path).stat().st_size > 5_000_000:
            raise ValueError("That file is too big to be a backup.")
        data = json.loads(Path(path).read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError("That file can't be read as a backup.") from None
    if not isinstance(data, dict) or data.get("format") != BACKUP_FORMAT:
        raise ValueError("That isn't a keyd GUI backup.")
    if data.get("version") != 1:
        raise ValueError("That backup was made by a newer version of this "
                         "app.")
    try:
        slots = {s.sid for s in build_tartarus_slots()}
        out = {"text": str(data["config"]["text"]),
               "taught": {k: (str(v) if v else None)
                          for k, v in data["taught_keys"].items()
                          if k in slots},
               "presets": {str(k): str(v)
                           for k, v in data["presets"].items()},
               "mouse": {}}
        for n, d in data["mouse"].items():
            buttons = {int(b): bytes.fromhex(r)
                       for b, r in d["buttons"].items()}
            steps = [int(x) for x in d["steps"]]
            if not 1 <= int(n) <= 5 \
                    or any(b not in MOUSE_BUTTONS or len(r) != 7 or r[1] > 5
                           for b, r in buttons.items()) \
                    or not 1 <= len(steps) <= MouseHid.MAX_STAGES \
                    or any(not 100 <= x <= MouseHid.max_dpi for x in steps):
                raise ValueError
            out["mouse"][int(n)] = (buttons, steps)
        return out
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ValueError("That backup is damaged, so nothing was changed.") \
            from None


def restore_mouse(hid, saved):
    """Write a backup's buttons and steps to the mouse. Only touches what is
    different. Returns the number of changes."""
    count = 0
    have = hid.profiles()
    for n, (buttons, steps) in saved.items():
        if n not in have:
            continue
        now = hid.buttons(n)
        todo = {b: r for b, r in buttons.items()
                if b != 0x01 and fn_clean(r) != now[b]}
        if todo:
            save_mouse_backup(n, now)
        for b, raw in todo.items():
            hid.set_button(n, b, raw)
            count += 1
        if hid.stages(n) != steps:
            hid.set_stages(n, steps)
            count += 1
    return count


class RestoreDialog(QDialog):
    def __init__(self, parent, data, has_mouse):
        super().__init__(parent)
        self.setWindowTitle("Restore a backup")
        self.setMinimumWidth(460)
        v = QVBoxLayout(self)
        v.addWidget(QLabel("<b>What should be put back?</b>"))
        self.boxes = {}
        n = len(config_changes("", data["text"]))
        for key, label, on in (
                ("config", f"Keypad remaps ({n} settings) - you still press "
                           "Save afterwards", True),
                ("mouse", "Mouse buttons and DPI steps - saved on the mouse "
                          "straight away", bool(data["mouse"]) and has_mouse),
                ("taught", "The keys you taught the keypad picture",
                 bool(data["taught"])),
                ("presets", f"Presets ({len(data['presets'])}) - ones with "
                            "the same name are replaced",
                 bool(data["presets"]))):
            cb = QCheckBox(label)
            cb.setChecked(on)
            cb.setEnabled(on)
            self.boxes[key] = cb
            v.addWidget(cb)
        if data["mouse"] and not has_mouse:
            v.addWidget(QLabel("Plug in the Basilisk V3 to restore the "
                               "mouse part."))
        if any(map(runs_commands, [data["text"],
                                   *data["presets"].values()])):
            w = QLabel("Careful: this backup contains keyd command() "
                       "entries. They run programs as administrator. Only "
                       "continue if you made this backup yourself.")
            w.setWordWrap(True)
            w.setStyleSheet("color: #f0b35a;")
            v.addWidget(w)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                              | QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Ok).setText("Restore")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)

    def wants(self, key):
        return self.boxes[key].isChecked()


def systemctl_says(*args):
    try:
        return subprocess.run(["systemctl", *args], capture_output=True,
                              text=True, timeout=3).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"


def dpi_shortcut_exists(direction):
    """Does a desktop shortcut run 'razer-dpi up' (or down)?"""
    folder = _xdg("XDG_DATA_HOME", "~/.local/share") / "applications"
    try:
        return any(re.search(rf"^Exec=.*razer-dpi\"? {direction}\b",
                             f.read_text(errors="replace"), re.M)
                   for f in folder.glob("*.desktop"))
    except OSError:
        return False


class HealthDialog(QDialog):
    """Checks the whole chain and offers a fix for whatever is wrong."""

    def __init__(self, win):
        super().__init__(win)
        self.win = win
        self.setWindowTitle("Is everything working?")
        self.resize(640, 520)
        v = QVBoxLayout(self)
        self.summary = QLabel()
        f = self.summary.font()
        f.setPointSize(f.pointSize() + 4)
        f.setBold(True)
        self.summary.setFont(f)
        v.addWidget(self.summary)
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        v.addWidget(area, 1)
        self.area = area
        r = QHBoxLayout()
        b = QPushButton("Check again")
        b.clicked.connect(self.check)
        r.addWidget(b)
        r.addStretch(1)
        b = QPushButton("Close")
        b.clicked.connect(self.accept)
        r.addWidget(b)
        v.addLayout(r)
        self.check()

    def results(self):
        """[(state, title, explanation, button text, fix)], where state is
        "ok", "warn" or "bad"."""
        win, out = self.win, []

        def add(state, title, text="", label="", fix=None):
            out.append((state, title, text, label, fix))
        # keyd
        if systemctl_says("is-active", "keyd") == "active":
            add("ok", "keyd is running")
        else:
            add("bad", "keyd isn't running",
                "None of your remaps work until it is.", "Start it",
                lambda: win.service("start", self.check))
        if systemctl_says("is-enabled", "keyd") != "enabled":
            add("warn", "keyd doesn't start with the computer",
                "Your remaps will be gone after a restart.",
                "Start it at boot", lambda: win.service("enable", self.check))
        if win.dirty:
            add("warn", "You have changes that aren't saved",
                "They don't work until you save them.", "Save them",
                lambda: (self.accept(), win.save()))
        problem = win.check_config(win.path) if win.path else None
        if not win.path or not Path(win.path).exists():
            add("bad", "There's no saved config yet",
                "Set up some remaps and press Save & Apply.")
        elif problem:
            add("bad", "keyd found a problem in your saved config", problem)
        else:
            add("ok", "Your saved config is valid")
        # devices
        here, ids = connected_devices(), allowed_ids(win.sections)
        for did in (TARTARUS_ID, MouseHid.usb_id):
            name = KNOWN_DEVICES[did]
            if did not in here:
                add("warn", f"{name} isn't plugged in",
                    "Skip this if you're not using it right now.")
            elif ids is not None and did not in ids:
                add("bad", f"keyd isn't set up for the {name}",
                    "It's plugged in, but not in the device list, so its "
                    "remaps won't work.", "Add it",
                    lambda did=did: (win.add_device_id(did), self.check()))
            else:
                add("ok", f"{name} is plugged in and set up in keyd")
        # the mouse's own settings
        self.check_mouse(add, MouseHid.usb_id in here)
        if systemctl_says("--user", "is-active",
                          "openrazer-daemon") == "active":
            add("ok", "OpenRazer is running (used by Polychromatic)")
        else:
            add("warn", "OpenRazer isn't running",
                "Polychromatic needs it for lighting. Your remaps and DPI "
                "don't.")
        return out

    def check_mouse(self, add, plugged_in):
        win = self.win
        main = find_section(win.sections, "main")
        layer_keys = {l[1] for l in (main.lines if main else [])
                      if l[0] == "bind" and referenced_layers(l[2])}
        path = MouseHid.find()
        buttons = {}
        hid = None
        if path:
            try:
                hid = MouseHid(path)
                n = hid.active_profile()
                buttons = hid.buttons(n)
                if n == 1:
                    add("ok", "The mouse is on profile 1")
                else:
                    add("bad", f"The mouse is on profile {n} "
                               f"({PROFILE_COLOR.get(n, '?')})",
                        "Polychromatic only works on profile 1. Press the "
                        "button underneath the mouse, then Check again.")
            except OSError as exc:
                add("bad", "The mouse's own settings can't be read",
                    f"{exc}. Try unplugging it and plugging it back in.")
            finally:
                if hid:
                    hid.close()
        elif plugged_in:
            add("bad", "The mouse's own settings can't be found",
                "Try unplugging it and plugging it back in.")
        on_mouse = [MOUSE_BUTTONS[b] for b, raw in buttons.items()
                    if fn_key(raw) in layer_keys]
        on_pad = layer_keys & {k for k in win.keypad.key_map.values() if k}
        if on_mouse or on_pad:
            add("ok", "Hypershift is set up", "Hold: "
                + ", ".join(on_mouse + sorted(on_pad)))
        else:
            add("warn", "Hypershift isn't set up",
                "No button or key switches to another layer while you hold "
                "it.", "Set it up",
                lambda: (self.accept(), win.hypershift_wizard()))
        for b, direction in ((0x6a, "up"), (0x60, "down")):
            raw = buttons.get(b)
            if not raw or not fn_sends_key(raw):
                continue
            key = (fn_key(raw) or "a key").upper()
            if dpi_shortcut_exists(direction):
                add("ok", f"{MOUSE_BUTTONS[b]} sends {key}, and there's a "
                          f"shortcut for \"razer-dpi {direction}\"")
            else:
                add("warn", f"{MOUSE_BUTTONS[b]} sends {key}, but nothing "
                            "uses it",
                    "Add a KDE shortcut for that key which runs:  "
                    f"/usr/local/bin/razer-dpi {direction}")
        if buttons:
            ok, text = win.dpi_tab.popup_command("status")
            if ok and text == "on":
                add("ok", "The DPI popup is on")
            elif ok:
                add("warn", "The DPI popup is off",
                    "Turn it on to see the new DPI when it changes.",
                    "Turn it on",
                    lambda: (win.dpi_tab.set_popup(True), self.check()))

    def check(self):
        rows = self.results()
        w = QWidget()
        v = QVBoxLayout(w)
        order = {"bad": 0, "warn": 1, "ok": 2}
        look = {"ok": ("\u2714", "#44d62c"), "warn": ("!", "#f0b35a"),
                "bad": ("\u2716", "#e74c3c")}
        for state, title, text, label, fix in sorted(
                rows, key=lambda r: order[r[0]]):
            r = QHBoxLayout()
            mark = QLabel(look[state][0])
            mark.setFixedWidth(24)
            mark.setStyleSheet(f"color: {look[state][1]}; font-weight: bold;"
                               " font-size: 14pt;")
            r.addWidget(mark, 0, Qt.AlignmentFlag.AlignTop)
            lab = QLabel(f"<b>{html.escape(title)}</b>"
                         + (f"<br><span style='color:#999'>"
                            f"{html.escape(text)}</span>" if text else ""))
            lab.setWordWrap(True)
            r.addWidget(lab, 1)
            if fix:
                b = QPushButton(label)
                # later, because checking again replaces this very button
                b.clicked.connect(
                    lambda _c=False, fix=fix: QTimer.singleShot(0, fix))
                r.addWidget(b)
            v.addLayout(r)
        v.addStretch(1)
        self.area.setWidget(w)
        bad = sum(r[0] == "bad" for r in rows)
        warn = sum(r[0] == "warn" for r in rows)
        if bad:
            text = f"{bad} problem{'s' * (bad > 1)} found"
        elif warn:
            text = (f"Working, with {warn} thing{'s' * (warn > 1)} to look "
                    "at")
        else:
            text = "Everything is working"
        self.summary.setText(text)
        self.summary.setStyleSheet(
            "color: " + look["bad" if bad else "warn" if warn else "ok"][1])


# --------------------------------------------------------------------------
# Main window
# --------------------------------------------------------------------------

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.resize(1100, 780)
        self.monitor = Monitor(self)
        self.key_names = load_key_names()
        self.sections = parse_config(DEFAULT_TEMPLATE)
        self.path = None
        self.dirty = False
        self.current_layer = "main"
        self.row_lines = []
        self.devices = {}
        self._procs = []
        self._loading_raw = False
        self.raw_edited = False
        self.saved_text = None      # what's on disk (None = nothing yet)
        self.snap = ("", "main")    # config text and layer, for undo
        self.undo_stack, self.redo_stack = [], []
        self.settings = load_settings()

        self._build_ui()
        self._build_monitor_dock()
        self.refresh_files()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.update_service_status)
        self.timer.start(3000)
        self.update_service_status()

        self.mascot.opacity = float(self.settings.get("mascot_opacity", 0.3))
        has_pic = self.mascot.load(mascot_path())
        show = bool(has_pic and self.settings.get("mascot", True))
        self.mascot_btn.setChecked(show)
        self.mascot.show_picture(show)

    # ---- background picture ------------------------------------------------

    def set_mascot_visible(self, on):
        if on and self.mascot.img is None:
            if not self.choose_mascot():
                self.mascot_btn.setChecked(False)
                return
        self.mascot.show_picture(on)
        self.settings["mascot"] = on
        save_settings(self.settings)

    def set_mascot_opacity(self, op):
        self.mascot.opacity = op
        self.mascot.update()
        self.settings["mascot_opacity"] = op
        save_settings(self.settings)
        if not self.mascot_btn.isChecked():
            self.mascot_btn.setChecked(True)

    def choose_mascot(self):
        fn, _ = QFileDialog.getOpenFileName(
            self, "Choose a background picture", str(Path.home()),
            "Pictures (*.png *.jpg *.jpeg *.webp)")
        if not fn:
            return False
        if not self.mascot.load(fn):
            QMessageBox.warning(self, "keyd-gui", "Couldn't open that picture.")
            return False
        try:
            dst = mascot_path()
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(fn, dst)
        except OSError:
            pass
        if not self.mascot_btn.isChecked():
            self.mascot_btn.setChecked(True)
        return True

    # ---- UI construction -------------------------------------------------

    def _build_ui(self):
        central = self.mascot = Backdrop()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)

        self.pause_banner = QWidget()
        self.pause_banner.setStyleSheet(
            "background:#e67e22; color:black; border-radius:4px;")
        bl = QHBoxLayout(self.pause_banner)
        bl.setContentsMargins(10, 6, 10, 6)
        lab = QLabel("<b>Your remaps are paused</b> so keyd-gui can hear "
                     "the real keys on your device. They turn back on when "
                     "you finish.")
        lab.setWordWrap(True)
        bl.addWidget(lab, 1)
        b = QPushButton("Turn remaps back on now")
        b.setStyleSheet("background:#fff; color:black; padding:4px 10px;")
        b.clicked.connect(lambda: self.monitor.resume_remaps())
        bl.addWidget(b)
        self.pause_banner.hide()
        root.addWidget(self.pause_banner)

        top = QHBoxLayout()
        self.file_label = QLabel("Config file:")
        top.addWidget(self.file_label)
        self.file_combo = QComboBox()
        self.file_combo.setMinimumWidth(150)
        self.file_combo.activated.connect(self.on_file_chosen)
        top.addWidget(self.file_combo)
        self.undo_btn = QPushButton("\u21B6 Undo")
        self.undo_btn.setToolTip("Undo the last change (Ctrl+Z)")
        self.undo_btn.clicked.connect(self.undo)
        top.addWidget(self.undo_btn)
        self.redo_btn = QPushButton("\u21B7 Redo")
        self.redo_btn.setToolTip("Do it again (Ctrl+Shift+Z)")
        self.redo_btn.clicked.connect(self.redo)
        top.addWidget(self.redo_btn)
        for keys, fn in (("Ctrl+Z", self.undo), ("Ctrl+Shift+Z", self.redo),
                         ("Ctrl+S", self.save)):
            QShortcut(QKeySequence(keys), self, activated=fn)
        b = QPushButton("Set up Hypershift...")
        b.clicked.connect(self.hypershift_wizard)
        top.addWidget(b)
        b = QPushButton("Presets \u25BE")
        b.setToolTip("Save your keypad remaps under a name and switch "
                     "between them")
        self.preset_menu = QMenu(b)
        self.preset_menu.aboutToShow.connect(self.fill_preset_menu)
        b.setMenu(self.preset_menu)
        top.addWidget(b)
        top.addStretch(1)

        self.service_label = QLabel()
        top.addWidget(self.service_label)
        b = QPushButton("Is everything working?")
        b.setToolTip("Checks keyd, your devices, the mouse and Hypershift, "
                     "and helps fix problems")
        b.clicked.connect(self.health_check)
        top.addWidget(b)

        self.mascot_btn = QToolButton()
        self.mascot_btn.setText("\U0001F431 Miki")
        self.mascot_btn.setObjectName("miki")
        self.mascot_btn.setCheckable(True)
        self.mascot_btn.setToolTip(
            "Show or hide the background picture.\n"
            "Click the small arrow to pick another picture or change how "
            "see-through it is.")
        self.mascot_btn.setPopupMode(
            QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        mm = QMenu(self.mascot_btn)
        mm.addAction("Choose a different picture...", self.choose_mascot)
        mm.addSeparator()
        for label, op in (("Faint", 0.15), ("Medium", 0.3), ("Strong", 0.55),
                          ("Solid", 1.0)):
            mm.addAction(label, lambda o=op: self.set_mascot_opacity(o))
        self.mascot_btn.setMenu(mm)
        self.mascot_btn.toggled.connect(self.set_mascot_visible)
        top.addWidget(self.mascot_btn)

        b = QPushButton("Advanced \u25BE")
        menu = QMenu(b)
        menu.addAction("Back up everything to a file...", self.backup)
        menu.addAction("Restore a backup...", self.restore)
        menu.addSeparator()
        self.monitor_act = menu.addAction("Show the key monitor")
        self.monitor_act.setCheckable(True)
        self.raw_act = menu.addAction("Edit the config as text")
        self.raw_act.setCheckable(True)
        self.raw_act.toggled.connect(self.show_raw)
        menu.addSeparator()
        menu.addAction("New config file...", self.new_file)
        menu.addAction("Load the config file again", self.reload_from_disk)
        sm = menu.addMenu("keyd service")
        for text, fn in (
            ("Start", lambda: self.service("start")),
            ("Stop", lambda: self.service("stop")),
            ("Restart", lambda: self.service("restart")),
            ("Start it at boot", lambda: self.service("enable")),
            ("Reload config", self.reload_keyd),
        ):
            sm.addAction(text, fn)
        b.setMenu(menu)
        top.addWidget(b)
        root.addLayout(top)

        # only there while something isn't saved
        self.save_bar = QFrame()
        self.save_bar.setObjectName("savebar")
        r = QHBoxLayout(self.save_bar)
        r.setContentsMargins(12, 6, 8, 6)
        self.save_text = QLabel()
        r.addWidget(self.save_text, 1)
        b = QPushButton("Discard")
        b.setToolTip("Go back to what's saved (you can undo this)")
        b.clicked.connect(self.discard)
        r.addWidget(b)
        self.save_btn = QPushButton("Save && Apply")
        self.save_btn.setObjectName("save")
        self.save_btn.setToolTip("Ctrl+S")
        self.save_btn.clicked.connect(self.save)
        r.addWidget(self.save_btn)
        self.save_bar.hide()
        root.addWidget(self.save_bar)

        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)

        # bindings tab
        page = QWidget()
        h = QHBoxLayout(page)
        lw = QWidget()
        lw.setFixedWidth(230)
        left = QVBoxLayout(lw)
        left.setContentsMargins(0, 0, 0, 0)
        h.addWidget(lw)

        g = QGroupBox("Works on these devices")
        v = QVBoxLayout(g)
        self.ids_list = QListWidget()
        v.addWidget(self.ids_list)
        r = QHBoxLayout()
        for text, fn in (("Add...", self.add_id), ("Remove", self.remove_id)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            r.addWidget(b)
        v.addLayout(r)
        left.addWidget(g)

        g = QGroupBox("Layers")
        v = QVBoxLayout(g)
        self.layer_list = QListWidget()
        self.layer_list.currentItemChanged.connect(
            lambda it, _old: self.on_layer_changed(
                it.data(Qt.ItemDataRole.UserRole) if it else None))
        v.addWidget(self.layer_list)
        hint = QLabel("Normal is what your keys do by themselves. Other "
                      "layers only work while you hold a key.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray;")
        v.addWidget(hint)
        r = QHBoxLayout()
        for text, fn in (("Add...", self.add_layer),
                         ("Remove", self.remove_layer)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            r.addWidget(b)
        v.addLayout(r)
        left.addWidget(g, 1)


        outer = QVBoxLayout()
        self.layer_title = QLabel()
        outer.addWidget(self.layer_title)
        self.view_tabs = QTabWidget()
        outer.addWidget(self.view_tabs, 1)
        self.keypad = KeypadPanel(self.monitor,
                                  lambda: allowed_ids(self.sections))
        self.keypad.layerChanged.connect(self.on_keypad_layer)
        self.keypad.editRequested.connect(self.edit_key)
        self.keypad.clearRequested.connect(self.clear_key)
        self.view_tabs.addTab(self.keypad, "Picture")
        list_page = QWidget()
        right = QVBoxLayout(list_page)
        right.setContentsMargins(0, 6, 0, 0)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(
            ["Key on device", "keyd action", "What it does"])
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.doubleClicked.connect(lambda *_: self.edit_binding())
        right.addWidget(self.table, 1)
        r = QHBoxLayout()
        for text, fn in (("Add a key remap...", self.add_binding),
                         ("Change...", self.edit_binding),
                         ("Delete", self.remove_binding)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            r.addWidget(b)
        r.addStretch(1)
        right.addLayout(r)
        self.view_tabs.addTab(list_page, "List")
        # the picture has its own layer tabs, so only the list needs a title
        self.layer_title.hide()
        self.view_tabs.currentChanged.connect(
            lambda i: self.layer_title.setVisible(i == 1))
        h.addLayout(outer, 1)
        self.tabs.addTab(page, "Keypad")

        # raw tab
        self.raw = QPlainTextEdit()
        self.raw.setFont(mono_font())
        self.raw.textChanged.connect(self._raw_changed)
        self.dpi_tab = DpiTab(get_bind=self.main_bind,
                              edit_key=self.edit_main_key,
                              get_ids=lambda: allowed_ids(self.sections))
        self.tabs.addTab(self.dpi_tab, "Mouse")
        self.tabs.addTab(self.raw, "Config text")
        self.tabs.setTabVisible(self.tabs.indexOf(self.raw), False)
        self.tabs.currentChanged.connect(self.on_tab_changed)

    def _build_monitor_dock(self):
        dock = QDockWidget("Key monitor", self)
        dock.setAllowedAreas(Qt.DockWidgetArea.BottomDockWidgetArea)
        w = QWidget()
        v = QVBoxLayout(w)
        r = QHBoxLayout()
        self.mon_btn = QPushButton("Start monitor")
        self.mon_btn.clicked.connect(self.toggle_monitor)
        r.addWidget(self.mon_btn)
        b = QPushButton("Clear")
        b.clicked.connect(lambda: self.mon_log.clear())
        r.addWidget(b)
        r.addWidget(QLabel("Press keys on your device to see names and "
                           "device IDs."))
        r.addStretch(1)
        v.addLayout(r)

        h = QHBoxLayout()
        self.mon_log = QPlainTextEdit()
        self.mon_log.setReadOnly(True)
        self.mon_log.setMaximumBlockCount(400)
        self.mon_log.setFont(mono_font())
        h.addWidget(self.mon_log, 3)

        dv = QVBoxLayout()
        self.dev_table = QTableWidget(0, 2)
        self.dev_table.setHorizontalHeaderLabels(["Device", "ID"])
        self.dev_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch)
        self.dev_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        self.dev_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        self.dev_table.verticalHeader().setVisible(False)
        dv.addWidget(self.dev_table)
        b = QPushButton("Add selected device to this file")
        b.clicked.connect(self.add_selected_device)
        dv.addWidget(b)
        h.addLayout(dv, 2)
        v.addLayout(h)

        dock.setWidget(w)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, dock)
        dock.setVisible(bool(self.settings.get("monitor", False)))
        self.monitor_act.setChecked(dock.isVisibleTo(self))
        self.monitor_act.toggled.connect(self.show_monitor)
        self.monitor_dock = dock
        dock.installEventFilter(self)

        self.monitor.line.connect(self.mon_log.appendPlainText)
        self.monitor.device.connect(self.on_device_seen)
        self.monitor.stateChanged.connect(
            lambda on: self.mon_btn.setText(
                "Stop monitor" if on else "Start monitor"))
        self.monitor.pausedChanged.connect(self.on_paused_changed)
        self.monitor.problem.connect(
            lambda msg: QMessageBox.information(self, "keyd-gui", msg))

    def eventFilter(self, obj, ev):
        # the dock's own close button
        if obj is self.monitor_dock and ev.type() == QEvent.Type.Close:
            self.monitor_act.setChecked(False)
        return super().eventFilter(obj, ev)

    def show_monitor(self, on):
        self.monitor_dock.setVisible(on)
        self.settings["monitor"] = on
        save_settings(self.settings)

    def show_raw(self, on):
        i = self.tabs.indexOf(self.raw)
        if not on and self.tabs.currentIndex() == i:
            self.tabs.setCurrentIndex(0)
        self.tabs.setTabVisible(i, on)
        if on:
            self.tabs.setCurrentIndex(i)

    def on_paused_changed(self, paused):
        self.pause_banner.setVisible(paused)
        self.update_service_status()
        QTimer.singleShot(1500, self.update_service_status)

    # ---- files -----------------------------------------------------------

    def refresh_files(self, select=None):
        self.file_combo.blockSignals(True)
        self.file_combo.clear()
        files = sorted(CONFIG_DIR.glob("*.conf")) if CONFIG_DIR.is_dir() else []
        for f in files:
            self.file_combo.addItem(f.name, str(f))
        self.file_combo.blockSignals(False)
        self.show_file_combo()
        if files:
            default = CONFIG_DIR / "default.conf"
            target = select or str(default if default in files else files[0])
            self.file_combo.setCurrentIndex(max(self.file_combo.findData(target), 0))
            self.load_file(self.file_combo.currentData())
        else:
            # nothing there yet: start one, so Save & Apply just works
            path = str(CONFIG_DIR / "default.conf")
            self.file_combo.addItem("default.conf", path)
            self.start_new(path)

    def show_file_combo(self):
        many = self.file_combo.count() > 1
        self.file_combo.setVisible(many)
        self.file_label.setVisible(many)

    def start_new(self, path):
        self.path = path
        self.sections = parse_config(DEFAULT_TEMPLATE)
        self.current_layer = "main"
        self.set_saved(None, forget_undo=True)
        self.refresh_all()

    def load_file(self, path):
        self.path = path
        try:
            text = Path(path).read_text()
        except FileNotFoundError:
            text = DEFAULT_TEMPLATE
        except PermissionError:
            r = subprocess.run(["pkexec", "cat", path], capture_output=True,
                               text=True)
            if r.returncode != 0:
                QMessageBox.warning(self, "keyd-gui",
                                    f"Could not read {path}.")
                return
            text = r.stdout
        self.sections = parse_config(text)
        self.raw_edited = False
        self.current_layer = "main"
        self.set_saved(serialize(self.sections), forget_undo=True)
        self.refresh_all()

    def on_file_chosen(self, _index):
        new_path = self.file_combo.currentData()
        if new_path == self.path:
            return
        if not self.confirm_discard():
            self.file_combo.setCurrentIndex(
                max(self.file_combo.findData(self.path), 0))
            return
        self.load_file(new_path)

    def reload_from_disk(self):
        if self.path and self.confirm_discard():
            self.load_file(self.path)

    def new_file(self):
        if not self.confirm_discard():
            return
        name, ok = QInputDialog.getText(self, "New config file",
                                        "File name:", text="default.conf")
        name = name.strip()
        if not ok or not name:
            return
        if not name.endswith(".conf"):
            name += ".conf"
        if "/" in name:
            QMessageBox.warning(self, "keyd-gui", "Use a plain file name.")
            return
        path = str(CONFIG_DIR / name)
        idx = self.file_combo.findData(path)
        if idx >= 0:
            self.file_combo.setCurrentIndex(idx)
            self.load_file(path)
            return
        self.file_combo.addItem(name, path)
        self.file_combo.setCurrentIndex(self.file_combo.count() - 1)
        self.show_file_combo()
        self.start_new(path)

    def confirm_discard(self):
        if not self.dirty:
            return True
        r = QMessageBox.question(self, "Unsaved changes",
                                 "You have changes that aren't saved. Throw "
                                 "them away?")
        return r == QMessageBox.StandardButton.Yes

    # ---- refreshing views ------------------------------------------------

    def layer_names(self):
        return [s.name for s in self.sections
                if s.name not in (None, "ids", "main", "global")]

    def refresh_all(self):
        self.refresh_ids()
        self.refresh_layers()
        self.refresh_table()
        if self.tabs.currentWidget() is self.raw:
            self._set_raw_from_model()

    def refresh_ids(self):
        self.ids_list.clear()
        here = connected_devices()
        sec = find_section(self.sections, "ids")
        if sec:
            for l in sec.lines:
                if l[0] == "id":
                    it = QListWidgetItem(device_label(l[1], here))
                    it.setData(Qt.ItemDataRole.UserRole, l[1])
                    it.setToolTip(f"ID: {l[1]}")
                    self.ids_list.addItem(it)

    def refresh_layers(self):
        names = ["main"] + [s.name for s in self.sections
                            if s.name not in (None, "ids", "main")]
        self.layer_list.blockSignals(True)
        self.layer_list.clear()
        for n in names:
            it = QListWidgetItem(layer_label(n))
            it.setData(Qt.ItemDataRole.UserRole, n)
            self.layer_list.addItem(it)
        if self.current_layer not in names:
            self.current_layer = "main"
        self.layer_list.setCurrentRow(names.index(self.current_layer))
        self.layer_list.blockSignals(False)

    def refresh_table(self):
        sec = find_section(self.sections, self.current_layer)
        self.row_lines = []
        self.table.setRowCount(0)
        if sec:
            for i, line in enumerate(sec.lines):
                if line[0] == "bind":
                    r = self.table.rowCount()
                    self.table.insertRow(r)
                    self.table.setItem(r, 0, QTableWidgetItem(line[1]))
                    self.table.setItem(r, 1, QTableWidgetItem(line[2]))
                    self.table.setItem(r, 2, QTableWidgetItem(
                        "" if self.current_layer == "global"
                        else describe_action(line[2])))
                    self.row_lines.append(i)
        opts = self.current_layer == "global"
        self.table.setHorizontalHeaderLabels(
            ["Setting", "Value", ""] if opts
            else ["Key", "In the config", "What it does"])
        self.layer_title.setText(
            f"<b>{html.escape(layer_label(self.current_layer))}</b>"
            + ("  (keyd's own settings)" if opts else ""))
        self.refresh_keypad()

    def refresh_keypad(self):
        if not hasattr(self, "keypad"):
            return
        names = ["main"] + [s.name for s in self.sections
                            if s.name not in (None, "ids", "main", "global")]
        if self.current_layer == "global":
            self.keypad.set_data(names, None, {})
            return
        sec = find_section(self.sections, self.current_layer)
        binds = ({l[1]: l[2] for l in sec.lines if l[0] == "bind"}
                 if sec else {})
        self.keypad.set_data(names, self.current_layer, binds)

    def on_keypad_layer(self, name):
        self.current_layer = name
        self.refresh_layers()
        self.refresh_table()

    def main_bind(self, key):
        sec = find_section(self.sections, "main")
        return next((l[2] for l in (sec.lines if sec else [])
                     if l[0] == "bind" and l[1] == key), None)

    def edit_main_key(self, key):
        """Edit a remap in the normal layer (used by the Mouse DPI page)."""
        self.on_keypad_layer("main")
        self.edit_key(key)
        self.dpi_tab.update_callouts()

    def edit_key(self, key):
        sec = find_section(self.sections, self.current_layer)
        line = next((l for l in (sec.lines if sec else [])
                     if l[0] == "bind" and l[1] == key), None)
        dlg = self._dialog(key, line[2] if line else "", key_known=True)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        new_key, action = dlg.values()
        sec = ensure_section(self.sections, self.current_layer)
        if line is not None and new_key != key:
            sec.lines.remove(line)
            line = None
        if line is not None:
            line[2] = action
        else:
            set_bind(sec, new_key, action)
        self.create_referenced_layers(action)
        self.mark_dirty()
        self.refresh_all()

    def clear_key(self, key):
        sec = find_section(self.sections, self.current_layer)
        if not sec:
            return
        sec.lines = [l for l in sec.lines
                     if not (l[0] == "bind" and l[1] == key)]
        self.mark_dirty()
        self.refresh_all()

    def on_layer_changed(self, name):
        if name:
            self.current_layer = name
            self.refresh_table()

    # ---- unsaved changes and undo -----------------------------------------

    def set_saved(self, text, forget_undo=False):
        """text is what's on disk now (None: the file doesn't exist yet)."""
        self.saved_text = text
        if forget_undo:
            self.undo_stack, self.redo_stack = [], []
            self.snap = (serialize(self.sections), self.current_layer)
        self.update_dirty()

    def mark_dirty(self):
        """Call after every change to self.sections."""
        now = (serialize(self.sections), self.current_layer)
        if now[0] != self.snap[0]:
            self.undo_stack.append(self.snap)
            self.redo_stack.clear()
        self.snap = now
        self.update_dirty()

    def update_dirty(self):
        text = serialize(parse_config(self.raw.toPlainText())
                         if self.raw_edited else self.sections)
        self.dirty = text != self.saved_text
        if self.saved_text is None:
            self.save_text.setText("New config, not saved yet")
            self.save_text.setToolTip("")
        elif self.dirty:
            what = config_changes(self.saved_text, text)
            self.save_text.setText(
                "1 change not saved yet" if len(what) == 1
                else f"{len(what)} changes not saved yet")
            self.save_text.setToolTip("\n".join(
                what[:15] + (["..."] if len(what) > 15 else [])))
        self.save_bar.setVisible(self.dirty)
        self.update_undo()
        self.update_title()

    def update_undo(self):
        mouse = self.tabs.currentWidget() is self.dpi_tab
        self.undo_btn.setEnabled(
            self.dpi_tab.buttons.undo is not None if mouse
            else bool(self.undo_stack))
        self.redo_btn.setEnabled(not mouse and bool(self.redo_stack))

    def _go_to(self, source, target):
        if self.raw_edited or not source:
            return
        target.append(self.snap)
        layer = self.snap[1]        # show where the change was
        self.snap = source.pop()
        self.sections = parse_config(self.snap[0])
        self.current_layer = layer
        self.update_dirty()
        self.refresh_all()

    def undo(self):
        if self.tabs.currentWidget() is self.dpi_tab:
            self.dpi_tab.buttons.undo_last()
            self.update_undo()
        else:
            self._go_to(self.undo_stack, self.redo_stack)

    def redo(self):
        if self.tabs.currentWidget() is not self.dpi_tab:
            self._go_to(self.redo_stack, self.undo_stack)

    def replace_config(self, sections):
        """Swap in a whole config as one change that can be undone."""
        self.sections = sections
        self.raw_edited = False
        self.current_layer = "main"
        self.mark_dirty()
        self.refresh_all()

    def discard(self):
        self.replace_config(parse_config(self.saved_text
                                         or DEFAULT_TEMPLATE))

    def update_title(self):
        name = Path(self.path).name if self.path else "(no file)"
        self.setWindowTitle(
            f"keyd-gui {APP_VERSION} - {name}{' *' if self.dirty else ''}")

    # ---- presets, backup, health check ------------------------------------

    def fill_preset_menu(self):
        m, presets = self.preset_menu, load_presets()
        m.clear()
        now = serialize(self.sections)
        for name in sorted(presets, key=str.lower):
            a = m.addAction(name, lambda n=name: self.use_preset(n))
            a.setCheckable(True)
            a.setChecked(serialize(with_devices_of(
                presets[name], self.sections)) == now)
        if not presets:
            m.addAction("No presets yet").setEnabled(False)
        m.addSeparator()
        m.addAction("Save the current remaps as a preset...",
                    self.save_preset)
        if presets:
            dm = m.addMenu("Delete a preset")
            for name in sorted(presets, key=str.lower):
                dm.addAction(name, lambda n=name: self.delete_preset(n))

    def use_preset(self, name):
        text = load_presets().get(name)
        if text is None or not self.confirm_discard():
            return
        self.replace_config(with_devices_of(text, self.sections))
        self.statusBar().showMessage(f"Switched to {name}.", 5000)
        if self.dirty:
            self.save()

    def save_preset(self):
        name, ok = QInputDialog.getText(self, "Save a preset",
                                        "Name (for example Gaming):")
        name = name.strip()
        if not ok or not name:
            return
        presets = load_presets()
        if name in presets and QMessageBox.question(
                self, "Save a preset", f"Replace the preset \"{name}\"?") \
                != QMessageBox.StandardButton.Yes:
            return
        presets[name] = serialize(self.sections)
        try:
            save_presets(presets)
        except OSError as exc:
            QMessageBox.warning(self, "keyd-gui", f"Couldn't save it: {exc}")
            return
        self.statusBar().showMessage(f"Preset \"{name}\" saved.", 5000)

    def delete_preset(self, name):
        if QMessageBox.question(
                self, "Delete a preset", f"Delete the preset \"{name}\"? "
                "Your current remaps stay as they are.") \
                != QMessageBox.StandardButton.Yes:
            return
        presets = load_presets()
        presets.pop(name, None)
        try:
            save_presets(presets)
        except OSError as exc:
            QMessageBox.warning(self, "keyd-gui", f"Couldn't delete it: "
                                                  f"{exc}")

    def health_check(self):
        HealthDialog(self).exec()

    def open_mouse(self):
        """The mouse's own settings, or None. Close it when done."""
        path = MouseHid.find()
        return MouseHid(path) if path else None

    def backup(self):
        fn, _ = QFileDialog.getSaveFileName(
            self, "Back up everything", str(
                Path.home() / time.strftime("keyd-gui-backup-%Y-%m-%d.json")),
            "Backups (*.json)")
        if not fn:
            return
        hid = None
        try:
            hid = self.open_mouse()
            data = make_backup(Path(self.path or "default.conf").name,
                               serialize(self.sections), hid)
            Path(fn).write_text(json.dumps(data, indent=2) + "\n")
        except OSError as exc:
            QMessageBox.warning(self, "keyd-gui",
                                f"The backup wasn't made: {exc}")
            return
        finally:
            if hid:
                hid.close()
        QMessageBox.information(
            self, "Backup made",
            "Saved your keypad remaps, taught keys, presets"
            + (", mouse buttons and DPI steps" if hid else "") + ".\n\n" + fn
            + ("" if hid else "\n\nThe mouse wasn't found, so its buttons "
               "and DPI steps are not in this backup."))

    def restore(self):
        fn, _ = QFileDialog.getOpenFileName(
            self, "Restore a backup", str(Path.home()), "Backups (*.json)")
        if not fn:
            return
        try:
            data = read_backup(fn)
        except ValueError as exc:
            QMessageBox.warning(self, "keyd-gui", str(exc))
            return
        dlg = RestoreDialog(self, data, MouseHid.find() is not None)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.apply_backup(data, dlg.wants)

    def apply_backup(self, data, wants):
        done, failed = [], []
        if wants("config"):
            self.replace_config(parse_config(data["text"]))
            done.append("Keypad remaps" + (" (press Save & Apply to use them)"
                                           if self.dirty else ""))
        try:
            if wants("taught"):
                m = {**load_kp_layout(), **data["taught"]}
                save_kp_layout(m)
                self.keypad.key_map.update(m)
                self.refresh_keypad()
                done.append("Taught keys")
            if wants("presets"):
                save_presets({**load_presets(), **data["presets"]})
                done.append("Presets")
        except OSError as exc:
            failed.append(f"Couldn't save some settings: {exc}")
        if wants("mouse"):
            hid = None
            try:
                hid = self.open_mouse()
                if not hid:
                    raise OSError("the mouse isn't plugged in")
                n = restore_mouse(hid, data["mouse"])
                done.append(f"Mouse ({n} change{'s' * (n != 1)})")
            except OSError as exc:
                failed.append(f"Mouse: {exc}")
            finally:
                if hid:
                    hid.close()
            if self.tabs.currentWidget() is self.dpi_tab:
                self.dpi_tab.refresh()
        text = ("Put back:\n  " + "\n  ".join(done)) if done else ""
        if failed:
            QMessageBox.warning(self, "Restore a backup", "\n\n".join(
                [*failed, *([text] if text else [])]))
        elif done:
            QMessageBox.information(self, "Restore a backup", text)

    # ---- editing: devices & layers ---------------------------------------

    def add_id(self):
        here = connected_devices()
        have = {l[1] for l in ensure_ids(self.sections).lines
                if l[0] == "id"}
        names = {f"{n}  ({d})": d for d, n in sorted(
            here.items(), key=lambda x: x[1].lower()) if d not in have}
        if "*" not in have:
            names["All keyboards"] = "*"
        text, ok = QInputDialog.getItem(
            self, "Add a device", "Pick a device that's plugged in, or type "
            "its ID:", list(names), 0, True)
        text = names.get(text, text.strip())
        if ok and text:
            self.add_device_id(text)

    def add_device_id(self, did):
        sec = ensure_ids(self.sections)
        if any(l[0] == "id" and l[1] == did for l in sec.lines):
            return
        star = [l for l in sec.lines if l[0] == "id" and l[1] == "*"]
        if star and did != "*":
            r = QMessageBox.question(
                self, "keyd-gui",
                "This file currently applies to all keyboards (*).\n"
                "Limit it to this device only?")
            if r == QMessageBox.StandardButton.Yes:
                sec.lines = [l for l in sec.lines if l not in star]
        append_line(sec, ["id", did, ""])
        self.mark_dirty()
        self.refresh_ids()

    def remove_id(self):
        item = self.ids_list.currentItem()
        sec = find_section(self.sections, "ids")
        if not item or not sec:
            return
        for l in sec.lines:
            if l[0] == "id" and l[1] == item.data(Qt.ItemDataRole.UserRole):
                sec.lines.remove(l)
                break
        self.mark_dirty()
        self.refresh_ids()

    def add_layer(self):
        name, ok = QInputDialog.getText(self, "New layer", "Layer name:")
        name = name.strip()
        if not ok or not name:
            return
        if not re.match(r"^[A-Za-z0-9_:]+$", name):
            QMessageBox.warning(self, "keyd-gui",
                                "Use letters, digits and underscores only.")
            return
        ensure_section(self.sections, "main")
        ensure_section(self.sections, name)
        self.current_layer = name
        self.mark_dirty()
        self.refresh_all()

    def remove_layer(self):
        name = self.current_layer
        if name in ("main", "global"):
            QMessageBox.information(self, "keyd-gui",
                                    f"{layer_label(name)} can't be removed.")
            return
        r = QMessageBox.question(
            self, "keyd-gui",
            f"Remove the {layer_label(name)} layer and all its remaps?\n"
            "Keys that switch to it will need changing. (You can undo "
            "this.)")
        if r != QMessageBox.StandardButton.Yes:
            return
        self.sections = [s for s in self.sections if s.name != name]
        self.current_layer = "main"
        self.mark_dirty()
        self.refresh_all()

    # ---- editing: bindings -----------------------------------------------

    def _dialog(self, key="", action="", key_known=False):
        return BindingDialog(
            self, self.monitor, self.key_names, self.layer_names(), key,
            action, allowed_ids(self.sections),
            option_mode=(self.current_layer == "global"),
            layer=self.current_layer, key_known=key_known)

    def add_binding(self):
        dlg = self._dialog()
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        key, action = dlg.values()
        set_bind(ensure_section(self.sections, self.current_layer), key,
                 action)
        self.create_referenced_layers(action)
        self.mark_dirty()
        self.refresh_all()

    def edit_binding(self):
        row = self.table.currentRow()
        sec = find_section(self.sections, self.current_layer)
        if row < 0 or not sec:
            return
        line = sec.lines[self.row_lines[row]]
        dlg = self._dialog(line[1], line[2])
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        key, action = dlg.values()
        # avoid duplicate keys in the same section
        sec.lines = [l for l in sec.lines
                     if l is line or not (l[0] == "bind" and l[1] == key)]
        line[1], line[2] = key, action
        self.create_referenced_layers(action)
        self.mark_dirty()
        self.refresh_all()

    def create_referenced_layers(self, action):
        if self.current_layer == "global":
            return
        for name in referenced_layers(action):
            ensure_section(self.sections, name)

    def remove_binding(self):
        row = self.table.currentRow()
        sec = find_section(self.sections, self.current_layer)
        if row < 0 or not sec:
            return
        del sec.lines[self.row_lines[row]]
        self.mark_dirty()
        self.refresh_table()

    def hypershift_wizard(self):
        dlg = HypershiftDialog(self, self.monitor, self.key_names,
                               allowed_ids(self.sections))
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        key, layer, starter = dlg.values()
        main = ensure_section(self.sections, "main")
        set_bind(main, key, f"layer({layer})")
        lay = ensure_section(self.sections, layer)
        if starter:
            for n in range(1, 6):
                if not any(l[0] == "bind" and l[1] == str(n)
                           for l in lay.lines):
                    set_bind(lay, str(n), f"f{12 + n}")
        self.current_layer = layer
        self.mark_dirty()
        self.refresh_all()

    # ---- monitor ---------------------------------------------------------

    def toggle_monitor(self):
        if self.monitor.running():
            self.monitor.stop()
        else:
            self.monitor.start()

    def on_device_seen(self, name, did):
        if did in self.devices:
            return
        self.devices[did] = name
        r = self.dev_table.rowCount()
        self.dev_table.insertRow(r)
        self.dev_table.setItem(r, 0, QTableWidgetItem(name))
        self.dev_table.setItem(r, 1, QTableWidgetItem(did))

    def add_selected_device(self):
        row = self.dev_table.currentRow()
        if row >= 0:
            self.add_device_id(self.dev_table.item(row, 1).text())

    # ---- raw tab ---------------------------------------------------------

    def _set_raw_from_model(self):
        self._loading_raw = True
        self.raw.setPlainText(serialize(self.sections))
        self._loading_raw = False
        self.raw_edited = False

    def _raw_changed(self):
        if self._loading_raw:
            return
        self.raw_edited = True
        self.update_dirty()

    def on_tab_changed(self, _idx):
        page = self.tabs.currentWidget()
        if page is self.raw:
            self._set_raw_from_model()
        elif self.raw_edited:
            self.take_raw()
            self.refresh_all()
        if page is self.dpi_tab:
            self.dpi_tab.refresh()
        self.update_undo()

    def take_raw(self):
        """Use what was typed on the Config text page."""
        self.sections = parse_config(self.raw.toPlainText())
        self.raw_edited = False
        self.mark_dirty()

    # ---- saving ----------------------------------------------------------

    def save(self):
        if self.raw_edited:
            self.take_raw()
        if not self.dirty or not self.save_btn.isEnabled():
            return
        if not self.offer_modifier_fix():
            return
        text = serialize(self.sections)
        fd, tmp = tempfile.mkstemp(prefix="keyd-gui-", suffix=".conf")
        with os.fdopen(fd, "w") as fh:
            fh.write(text)

        problem = self.check_config(tmp)
        if problem:
            shown = problem.replace(tmp, "your config")
            r = QMessageBox.warning(
                self, "keyd noticed something",
                "keyd flagged this while checking your settings:\n\n"
                f"{shown}\n\n"
                "Warnings are often harmless, but you can click No to go "
                "back and change it.\n\nSave anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if r != QMessageBox.StandardButton.Yes:
                os.unlink(tmp)
                return

        self.save_btn.setEnabled(False)
        self.run_priv(["sh", "-c", SAVE_SCRIPT, "sh", tmp, self.path],
                      lambda code, out: self._saved(code, out, tmp, text))

    def offer_modifier_fix(self):
        """keyd warns when a key is assigned straight to a modifier key
        (e.g. leftcontrol). Offer to switch those to layer(control) etc.
        Returns False if the user cancelled the save."""
        found = []
        for sec in self.sections:
            if sec.name in (None, "ids", "global"):
                continue
            for line in sec.lines:
                if line[0] == "bind" and line[2] in MOD_KEY_TO_LAYER:
                    found.append((sec.name, line))
        if not found:
            return True
        listing = "\n".join(f"   [{n}]  {l[1]} = {l[2]}  ->  "
                            f"{l[1]} = layer({MOD_KEY_TO_LAYER[l[2]]})"
                            for n, l in found)
        r = QMessageBox.question(
            self, "Quick fix",
            "These keys are set to act as a modifier in a way keyd doesn't "
            "recommend:\n\n" + listing + "\n\nI can switch them to the "
            "recommended form. They behave the same, without the warning. "
            "Fix them now?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Yes)
        if r == QMessageBox.StandardButton.Cancel:
            return False
        if r == QMessageBox.StandardButton.Yes:
            for _n, l in found:
                l[2] = f"layer({MOD_KEY_TO_LAYER[l[2]]})"
            self.mark_dirty()
            self.refresh_table()
        return True

    def check_config(self, tmp):
        try:
            r = subprocess.run(["keyd", "check", tmp], capture_output=True,
                               text=True, timeout=5)
        except Exception:
            return None
        out = (r.stdout + r.stderr).strip()
        if r.returncode == 0 or re.search(r"usage", out, re.I):
            return None
        return out or "keyd rejected this config."

    def _saved(self, code, out, tmp, text):
        try:
            os.unlink(tmp)
        except OSError:
            pass
        self.save_btn.setEnabled(True)
        if code == 0:
            self.statusBar().showMessage(
                "Saved and applied." + (f"  {out}" if out else ""), 8000)
            self.set_saved(text)
            self.update_service_status()
        elif code in (126, 127):
            self.statusBar().showMessage(
                "Not saved: the password wasn't entered.", 8000)
        else:
            QMessageBox.critical(self, "Save failed",
                                 out or f"Exit code {code}")

    # ---- privileged helpers & service ------------------------------------

    def run_priv(self, args, on_done=None):
        p = QProcess(self)
        p.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        finished = {"done": False}

        def cleanup(code, out):
            if finished["done"]:
                return
            finished["done"] = True
            if p in self._procs:
                self._procs.remove(p)
            p.deleteLater()
            if on_done:
                on_done(code, out)

        p.finished.connect(lambda code, _s: cleanup(
            code, bytes(p.readAll()).decode(errors="replace").strip()))
        p.errorOccurred.connect(lambda e: cleanup(-1, "Could not run pkexec.")
                                if e == QProcess.ProcessError.FailedToStart
                                else None)
        self._procs.append(p)
        p.start("pkexec", args)

    def service(self, action, then=None):
        args = ["systemctl"]
        args += ["enable", "--now"] if action == "enable" else [action]
        args.append("keyd")

        def done(code, out):
            self.update_service_status()
            if code == 0:
                self.statusBar().showMessage({
                    "start": "keyd is running.", "stop": "keyd is stopped.",
                    "restart": "keyd restarted.",
                    "enable": "keyd will start with the computer.",
                }[action], 5000)
            elif code not in (126, 127):
                QMessageBox.warning(self, "keyd-gui", out or f"Exit {code}")
            if then:
                then()

        self.run_priv(args, done)

    def reload_keyd(self):
        def done(code, out):
            if code == 0:
                self.statusBar().showMessage("keyd reloaded.", 5000)
            elif code not in (126, 127):
                QMessageBox.warning(self, "keyd-gui", out or f"Exit {code}")
        self.run_priv(["keyd", "reload"], done)

    def update_service_status(self):
        try:
            r = subprocess.run(["systemctl", "is-active", "keyd"],
                               capture_output=True, text=True, timeout=2)
            st = r.stdout.strip() or "unknown"
        except Exception:
            st = "unknown"
        color = "#2e9e5b" if st == "active" else "#c0392b"
        self.service_label.setText(
            f"keyd: <span style='color:{color}'><b>{st}</b></span>")

    def closeEvent(self, event):
        if not self.confirm_discard():
            event.ignore()
            return
        self.monitor.stop()
        event.accept()


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("keyd-gui")
    apply_theme(app)
    if not shutil.which("keyd"):
        QMessageBox.critical(None, "keyd-gui",
                             "keyd isn't installed.\n\n"
                             "Install it with:  sudo pacman -S keyd")
        return 1
    win = MainWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
