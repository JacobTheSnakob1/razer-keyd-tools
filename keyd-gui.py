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
from PyQt6.QtGui import QFontDatabase
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QCompleter, QDialog,
    QDialogButtonBox, QDockWidget, QFormLayout, QGroupBox, QHBoxLayout,
    QHeaderView, QInputDialog, QLabel, QLineEdit, QListWidget, QMainWindow,
    QMenu, QMessageBox, QPlainTextEdit, QPushButton, QStackedWidget,
    QTabWidget, QTableWidget, QTableWidgetItem, QToolButton, QVBoxLayout,
    QWidget,
)

from PyQt6.QtCore import QPointF, QRectF
from PyQt6.QtGui import (QColor, QBrush, QFont, QFontMetricsF, QImage,
                         QPainterPathStroker,
                         QPainter, QPainterPath, QPen, QPixmap, QPolygonF)
from PyQt6.QtWidgets import (QButtonGroup, QFileDialog, QFrame,
                             QListWidgetItem, QSlider, QSpinBox)

APP_VERSION = "1.4"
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
                    f"Switches to the '{name}' layer while you hold it")
        if kind == "toggle":
            return f"Turns the '{name}' layer on or off each time you press it"
        return f"Applies '{name}' to the next key you press only"
    m = re.match(r"^overload\(\s*([^,]+?)\s*,\s*(.+?)\s*\)$", a)
    if m:
        hold, tap = m.groups()
        h = (f"acts as {LAYER_LABEL[hold]}" if hold in LAYER_LABEL
             else f"switches to the '{hold}' layer")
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
                 allowed=None, option_mode=False):
        super().__init__(parent)
        self._ready = False
        self.monitor = monitor
        self.option_mode = option_mode
        self.setWindowTitle("Edit setting" if option_mode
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

        # step 2
        g = QGroupBox("2.  What should that key do?")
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
        self.warn.setText(prob)
        self.ok_btn.setEnabled(not prob)
        if prob or self.option_mode:
            self.plain.setText("")
            self.line.setText("")
            return
        k, a = self.values()
        self.plain.setText(
            f"<b>Result:</b> when you press <b>{html.escape(k)}</b> -> "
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

KP_W, KP_H = 650, 720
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
    palm.cubicTo(480, 520, 470, 690, 300, 705)
    palm.cubicTo(140, 712, 92, 660, 96, 560)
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
#kp { background: #0e0e0e; }
#kp QLabel { color: #9a9a9a; }
#kp QLabel#kptitle { color: #ffffff; font-weight: bold; letter-spacing: 3px; }
#kp QPushButton { background: #1b1b1b; color: #dddddd; border: 1px solid #333;
                  padding: 5px 12px; border-radius: 4px; }
#kp QPushButton:hover { border-color: #44d62c; }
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
        self.setMinimumSize(480, 450)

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
        p.fillRect(self.rect(), C_BG)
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
        cushion.addRoundedRect(QRectF(130, 560, 310, 130), 50, 50)
        cushion = cushion.intersected(palm)
        p.setBrush(QBrush(QColor("#121212")))
        p.drawPath(cushion)
        p.setPen(QPen(QColor("#2a2a2a"), 1.2, Qt.PenStyle.DashLine))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(QRectF(142, 572, 286, 106), 40, 40)
        f = QFont(p.font())
        f.setPointSizeF(8.0)
        f.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 3)
        p.setFont(f)
        p.setPen(QColor("#3a3a3a"))
        p.drawText(QRectF(150, 470, 290, 30),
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

        if hover or learning:
            glow = QColor(C_GREEN)
            glow.setAlpha(60)
            p.setPen(QPen(glow, 7))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPath(slot.path)
        fill = QColor(C_BOUND) if bound else QColor(C_KEY)
        if learning:
            fill = QColor(30, 70, 30)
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
        if slot.num:
            f = QFont(p.font())
            f.setPointSizeF(6.5)
            p.setFont(f)
            p.setPen(QColor("#5a5a5a"))
            p.drawText(QRectF(r.x() + 4, r.y() + 3, r.width() - 9, 12),
                       Qt.AlignmentFlag.AlignRight.value
                       | Qt.AlignmentFlag.AlignTop.value, slot.num)
        if key is None:
            self._draw_fit(p, r, "?", C_DIM, True, 16)
            return
        if bound:
            f = QFont(p.font())
            f.setPointSizeF(7.0)
            f.setBold(True)
            p.setFont(f)
            p.setPen(C_DIM)
            p.drawText(QRectF(r.x() + 8, r.y() + 4, r.width() - 16, 14),
                       Qt.AlignmentFlag.AlignLeft.value
                       | Qt.AlignmentFlag.AlignTop.value, short_key_name(key))
            self._draw_fit(p, r.adjusted(5, 17, -5, -6),
                           short_action(action), C_TEXT, True, 11, 6)
        else:
            self._draw_fit(p, r.adjusted(4, 4, -4, -4), short_key_name(key),
                           C_DIM, False, 15, 8)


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
        for b in (self.skip_btn, self.stop_btn):
            b.hide()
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
        self.other_list.setMaximumHeight(96)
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
            btn = QPushButton("NORMAL" if name == "main" else name.upper())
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
#dpi { background: #0e0e0e; }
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
        p.fillRect(self.rect(), C_BG)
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
        p.fillRect(self.rect(), C_BG)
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
            return f"keyd: {m.group(1)} layer while held"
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
        t = QLabel("MOUSE DPI")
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


class MascotOverlay(QWidget):
    """Draws the picture in the bottom-right corner over the whole window,
    see-through, and lets every click pass through to the app."""
    MAX_H = 1400   # keep a smaller copy in memory, not the full-size file

    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.opacity = 0.3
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

    def paintEvent(self, _ev):
        if self.img is None:
            return
        h = int(self.height() * 0.92)
        if self._cache is None or self._cache.height() != h:
            self._cache = QPixmap.fromImage(self.img.scaledToHeight(
                max(h, 1), Qt.TransformationMode.SmoothTransformation))
        pm = self._cache
        p = QPainter(self)
        p.setOpacity(self.opacity)
        p.drawPixmap(self.width() - pm.width(), self.height() - pm.height(), pm)
        p.end()


# --------------------------------------------------------------------------
# Main window
# --------------------------------------------------------------------------

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.resize(1050, 760)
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

        self._build_ui()
        self._build_monitor_dock()
        self.refresh_files()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.update_service_status)
        self.timer.start(3000)
        self.update_service_status()

        self.settings = load_settings()
        self.mascot = MascotOverlay(self)
        self.mascot.opacity = float(self.settings.get("mascot_opacity", 0.3))
        has_pic = self.mascot.load(mascot_path())
        show = has_pic and self.settings.get("mascot", True)
        self.mascot_btn.setChecked(bool(show))
        self.mascot.setVisible(bool(show))

    # ---- background picture ------------------------------------------------

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        if hasattr(self, "mascot"):
            self.mascot.setGeometry(self.rect())
            self.mascot.raise_()

    def set_mascot_visible(self, on):
        if not hasattr(self, "mascot"):
            return
        if on and self.mascot.img is None:
            if not self.choose_mascot():
                self.mascot_btn.setChecked(False)
                return
        self.mascot.setGeometry(self.rect())
        self.mascot.raise_()
        self.mascot.setVisible(on)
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
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)

        self.pause_banner = QWidget()
        self.pause_banner.setStyleSheet(
            "background:#e67e22; color:black; border-radius:4px;")
        bl = QHBoxLayout(self.pause_banner)
        bl.setContentsMargins(10, 6, 10, 6)
        lab = QLabel("<b>Your remaps are paused</b> so keyd-gui can hear "
                     "the real keys on your device. They turn back on by "
                     "themselves when you finish.")
        lab.setWordWrap(True)
        bl.addWidget(lab, 1)
        b = QPushButton("Turn remaps back on now")
        b.setStyleSheet("background:#fff; color:black; padding:4px 10px;")
        b.clicked.connect(lambda: self.monitor.resume_remaps())
        bl.addWidget(b)
        self.pause_banner.hide()
        root.addWidget(self.pause_banner)

        top = QHBoxLayout()
        top.addWidget(QLabel("Config file:"))
        self.file_combo = QComboBox()
        self.file_combo.setMinimumWidth(180)
        self.file_combo.activated.connect(self.on_file_chosen)
        top.addWidget(self.file_combo)
        b = QPushButton("New file...")
        b.clicked.connect(self.new_file)
        top.addWidget(b)
        b = QPushButton("Reload from disk")
        b.clicked.connect(self.reload_from_disk)
        top.addWidget(b)
        b = QPushButton("Hypershift wizard...")
        b.clicked.connect(self.hypershift_wizard)
        top.addWidget(b)
        top.addStretch(1)

        self.service_label = QLabel()
        top.addWidget(self.service_label)
        sb = QToolButton()
        sb.setText("keyd service")
        sb.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(sb)
        for text, fn in (
            ("Start", lambda: self.service("start")),
            ("Stop", lambda: self.service("stop")),
            ("Restart", lambda: self.service("restart")),
            ("Enable at boot and start", lambda: self.service("enable")),
            ("Reload config", self.reload_keyd),
        ):
            menu.addAction(text, fn)
        sb.setMenu(menu)
        top.addWidget(sb)

        self.mascot_btn = QToolButton()
        self.mascot_btn.setText("\U0001F431 Miki")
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

        self.save_btn = QPushButton("Save && Apply")
        self.save_btn.clicked.connect(self.save)
        top.addWidget(self.save_btn)
        root.addLayout(top)

        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)

        # bindings tab
        page = QWidget()
        h = QHBoxLayout(page)
        lw = QWidget()
        lw.setFixedWidth(270)
        left = QVBoxLayout(lw)
        left.setContentsMargins(0, 0, 0, 0)
        h.addWidget(lw)

        g = QGroupBox("Devices this file applies to")
        v = QVBoxLayout(g)
        self.ids_list = QListWidget()
        v.addWidget(self.ids_list)
        hint = QLabel("* = all keyboards. Use the monitor below to find "
                      "a device ID.")
        hint.setWordWrap(True)
        v.addWidget(hint)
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
        self.layer_list.currentTextChanged.connect(self.on_layer_changed)
        v.addWidget(self.layer_list)
        hint = QLabel("'main' is what happens normally. Extra layers are "
                      "sets of remaps that only apply while you hold a key "
                      "(like Hypershift).")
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
        self.view_tabs.addTab(self.keypad, "Keypad")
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
        h.addLayout(outer, 1)
        self.tabs.addTab(page, "Bindings")

        # raw tab
        self.raw = QPlainTextEdit()
        self.raw.setFont(mono_font())
        self.raw.textChanged.connect(self._raw_changed)
        self.tabs.addTab(self.raw, "Raw text")
        self.dpi_tab = DpiTab(get_bind=self.main_bind,
                              edit_key=self.edit_main_key,
                              get_ids=lambda: allowed_ids(self.sections))
        self.tabs.addTab(self.dpi_tab, "Mouse DPI")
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

        self.monitor.line.connect(self.mon_log.appendPlainText)
        self.monitor.device.connect(self.on_device_seen)
        self.monitor.stateChanged.connect(
            lambda on: self.mon_btn.setText(
                "Stop monitor" if on else "Start monitor"))
        self.monitor.pausedChanged.connect(self.on_paused_changed)
        self.monitor.problem.connect(
            lambda msg: QMessageBox.information(self, "keyd-gui", msg))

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
        if files:
            default = CONFIG_DIR / "default.conf"
            target = select or str(default if default in files else files[0])
            self.file_combo.setCurrentIndex(max(self.file_combo.findData(target), 0))
            self.load_file(self.file_combo.currentData())
        else:
            self.path = None
            self.sections = parse_config(DEFAULT_TEMPLATE)
            self.dirty = False
            self.refresh_all()
            self.statusBar().showMessage(
                "No config files in /etc/keyd yet. Use New file...")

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
        self.dirty = False
        self.current_layer = "main"
        self.refresh_all()
        self.update_title()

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
        self.path = path
        self.sections = parse_config(DEFAULT_TEMPLATE)
        self.current_layer = "main"
        self.refresh_all()
        self.mark_dirty()

    def confirm_discard(self):
        if not self.dirty:
            return True
        r = QMessageBox.question(self, "Unsaved changes",
                                 "Discard your unsaved changes?")
        return r == QMessageBox.StandardButton.Yes

    # ---- refreshing views ------------------------------------------------

    def layer_names(self):
        return [s.name for s in self.sections
                if s.name not in (None, "ids", "main", "global")]

    def refresh_all(self):
        self.refresh_ids()
        self.refresh_layers()
        self.refresh_table()
        if self.tabs.currentIndex() == 1:
            self._set_raw_from_model()

    def refresh_ids(self):
        self.ids_list.clear()
        sec = find_section(self.sections, "ids")
        if sec:
            for l in sec.lines:
                if l[0] == "id":
                    self.ids_list.addItem(l[1])

    def refresh_layers(self):
        names = ["main"] + [s.name for s in self.sections
                            if s.name not in (None, "ids", "main")]
        self.layer_list.blockSignals(True)
        self.layer_list.clear()
        self.layer_list.addItems(names)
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
            else ["Key on device", "keyd action", "What it does"])
        self.layer_title.setText(
            f"<b>[{self.current_layer}]</b>"
            + ("  (global options)" if opts else ""))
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
        dlg = self._dialog(key, line[2] if line else "")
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

    def mark_dirty(self):
        self.dirty = True
        self.update_title()

    def update_title(self):
        name = Path(self.path).name if self.path else "(no file)"
        self.setWindowTitle(
            f"keyd-gui {APP_VERSION} - {name}{' *' if self.dirty else ''}")

    # ---- editing: devices & layers ---------------------------------------

    def add_id(self):
        text, ok = QInputDialog.getText(
            self, "Add device", "Device ID (e.g. 1532:0244) or *")
        if ok and text.strip():
            self.add_device_id(text.strip())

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
            if l[0] == "id" and l[1] == item.text():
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
                                    f"[{name}] can't be removed here.")
            return
        r = QMessageBox.question(
            self, "keyd-gui",
            f"Remove layer [{name}] and all its bindings?\n"
            "Bindings that reference it will need updating.")
        if r != QMessageBox.StandardButton.Yes:
            return
        self.sections = [s for s in self.sections if s.name != name]
        self.current_layer = "main"
        self.mark_dirty()
        self.refresh_all()

    # ---- editing: bindings -----------------------------------------------

    def _dialog(self, key="", action=""):
        return BindingDialog(
            self, self.monitor, self.key_names, self.layer_names(), key,
            action, allowed_ids(self.sections),
            option_mode=(self.current_layer == "global"))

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
        self.mark_dirty()

    def on_tab_changed(self, idx):
        if idx == 1:
            self._set_raw_from_model()
        elif self.raw_edited:
            self.sections = parse_config(self.raw.toPlainText())
            self.raw_edited = False
            self.refresh_all()
        if idx == 2:
            self.dpi_tab.refresh()

    # ---- saving ----------------------------------------------------------

    def save(self):
        if self.tabs.currentIndex() == 1 and self.raw_edited:
            self.sections = parse_config(self.raw.toPlainText())
            self.raw_edited = False
        if not self.path:
            QMessageBox.information(self, "keyd-gui",
                                    "Create a file first with New file...")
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
                      lambda code, out: self._saved(code, out, tmp))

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

    def _saved(self, code, out, tmp):
        try:
            os.unlink(tmp)
        except OSError:
            pass
        self.save_btn.setEnabled(True)
        if code == 0:
            self.statusBar().showMessage(
                "Saved and applied." + (f"  {out}" if out else ""), 8000)
            self.refresh_files(select=self.path)
            self.update_service_status()
        elif code in (126, 127):
            self.statusBar().showMessage("Cancelled (not authorised).", 5000)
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

    def service(self, action):
        args = ["systemctl"]
        args += ["enable", "--now"] if action == "enable" else [action]
        args.append("keyd")

        def done(code, out):
            self.update_service_status()
            if code == 0:
                self.statusBar().showMessage(f"keyd: {action} OK", 5000)
            elif code not in (126, 127):
                QMessageBox.warning(self, "keyd-gui", out or f"Exit {code}")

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
