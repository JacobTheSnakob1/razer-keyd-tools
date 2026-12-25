# razer-keyd-tools

A friendly desktop app for remapping a **Razer Tartarus Pro** keypad (and the buttons of a Razer mouse) on Linux with [keyd](https://github.com/rvaiya/keyd), plus a small DPI tool for Razer mice through [OpenRazer](https://openrazer.github.io/).

It's meant for people who don't want to edit config files by hand: click a key on a picture of your keypad, choose what it should do from plain-English options, and press **Save & Apply**.

> Not affiliated with or endorsed by Razer Inc. "Razer", "Tartarus" and "Basilisk" are Razer's trademarks and are used here only to say which devices the tools work with.

## What's included

| File | What it is |
|---|---|
| `keyd-gui.py` | The app (installed as `keyd-gui`). PyQt6. |
| `razer-dpi` | Command-line DPI stepper: `razer-dpi up`, `razer-dpi down`, `razer-dpi popup on\|off`, `razer-dpi --version`. Shows a small popup with the new DPI. |
| `install.sh` / `uninstall.sh` | Install, update or remove. Your keyd config and DPI steps are never touched. |
| `keyd-gui.desktop` | App-menu entry. |
| `mascot.png` | Background picture for the app's optional "Miki" theme. |

## Features

**Easy to find your way around**
- **Is everything working?** checks keyd, your devices, the mouse profile, Hypershift and the DPI popup, and offers a fix where it can.
- A bar shows changes you haven't saved yet, with Undo/Redo (Ctrl+Z, Ctrl+Shift+Z) and Save (Ctrl+S).
- **Presets**: save your keypad remaps under a name and switch between them. The device list stays as it is.
- **Back up everything** to one file (remaps, taught keys, presets, and the Basilisk V3's buttons and DPI steps) and restore it later. Only restore backups you trust: a keyd config can contain `command()`, which runs programs as root. The app warns you if a backup has any.

**Keypad page**
- A drawing of the Tartarus Pro with one tab per layer (NORMAL, HYPERSHIFT, ...). Remapped keys light up and show what they do. Click a key to edit it, right-click to clear it, hover for a summary.
- **Teach it my keys**: press each pictured key once so the drawing matches what your keypad really sends.
- **Light up keys I press**: see each key light up in the picture as you press it. Remaps are paused while it's on.
- A remap editor that asks one thing: "What should it do?" (press a key or shortcut, act as Ctrl/Shift/Alt/Meta, hold for a layer, tap/hold, toggle, macro, or raw keyd text). Each choice is shown in plain English, with a preview of the config line it will write.
- A Hypershift wizard, a device list for the `[ids]` section, and, in the Advanced menu, a live key monitor, the config as text and keyd service controls.
- **Save & Apply** checks the config with `keyd check`, writes it with a polkit password prompt, keeps a `.bak` copy and reloads keyd.

**Mouse page**
- A picture of the mouse showing what the DPI up/down and clutch buttons do. Click them to use them, or to change what the clutch does.
- The current DPI, Slower/Faster buttons, and a slider to try any speed.
- Your DPI steps shown as cards: click one to switch to it, type to change it, add or remove steps. They are saved instantly and shared with `razer-dpi`.
- **Basilisk V3 only:** reads the mouse's own memory. It shows the onboard profile in use, polling rate, and whether Polychromatic and keyd Hypershift will work, and saves DPI steps on the mouse.
- **Basilisk V3 only:** an optional popup with the new DPI whenever it changes, even when the mouse does it by itself. Turn it on here or with `razer-dpi popup on`.
- **Basilisk V3 only:** a **Buttons** view that shows what every button does on each onboard profile. Click one to change it: send a key, mouse click, DPI step, sniper, media key and more. Green buttons send a key to Linux; grey ones are handled inside the mouse.

**Capturing keys while keyd is running.** keyd takes exclusive control of the devices it remaps, so no other program can see their real key presses. When you Capture or Teach, the app pauses keyd for a moment (you'll see an orange bar) and starts it again as soon as you finish, cancel or close the app, or after 15 minutes at the latest.

## Requirements

- Linux with **keyd**, **python-pyqt6** and **polkit** (`pkexec`)
- For the DPI features: the **OpenRazer** daemon and its Python bindings (`python-openrazer`)
- `notify-send` (optional) for the `razer-dpi` popup

On Arch-based systems:

```
sudo pacman -S --needed keyd python-pyqt6 polkit
```

`openrazer-daemon` and `python-openrazer` are packaged in the AUR. Add yourself to the `openrazer` group and reboot.

## Install

```
git clone https://github.com/JacobTheSnakob1/razer-keyd-tools.git && cd razer-keyd-tools && bash install.sh
```

Run it as your normal user, not with sudo; it asks for your password only when it needs it. Running it again updates an existing install. To remove: `bash uninstall.sh`.

## Using mouse buttons for DPI

Many Razer mice change DPI in firmware, so Linux never sees those buttons. That's fine: they keep working by themselves. For a popup with the new DPI, run `razer-dpi popup on` (Basilisk V3). You only need the steps below if you want to use the buttons for something else.

1. Make the DPI up/down buttons send **F22** and **F23**. On a Basilisk V3, use Mouse → Buttons; on other mice, use Synapse on Windows.
2. Add desktop shortcuts: F22 runs `razer-dpi up`, F23 runs `razer-dpi down`. In KDE this is System Settings → Keyboard → Shortcuts → Add New → Command or Script.

**Hypershift on the DPI clutch:** make the clutch send **F24**, add the mouse's ID to the same keyd config as the keypad and bind `f24 = layer(hypershift)`. `keyd monitor` won't show F24 while keyd is running, because keyd catches it.

## Onboard profiles

The Basilisk V3 stores up to five profiles, and the button underneath switches between them. OpenRazer (and so Polychromatic) only writes to profile 1. If the mouse is on another profile, their DPI and lighting changes appear to do nothing. The Mouse page warns you when that's the case.

Button changes are saved on the mouse, so they also apply in Windows, and Synapse may overwrite them. The left button is locked, and the original assignments are kept in `~/.config/keyd-gui/mouse-buttons-backup.json`.

## Files the tools use

- keyd config: `/etc/keyd/*.conf`
- DPI steps: `~/.config/razer-dpi/stages.json` (and on the mouse itself for the Basilisk V3)
- Taught keypad layout and app settings: `~/.config/keyd-gui/`
- Background picture: `~/.local/share/keyd-gui/mascot.png`

## Limits

- keyd can't remap the scroll wheel; it's drawn only for reference.
- The Tartarus Pro's analog features (actuation point, analog mode) aren't supported by any Linux tool.
- Mouse profiles and button changes only work on the Basilisk V3 (`1532:0099`). Other mice get DPI control through OpenRazer.

## Credits

The Basilisk V3 button command was worked out by [razerqdhid](https://github.com/geezmolycos/razerqdhid) (MIT). No code from it is used here.

## License

GPL-3.0. See [LICENSE](LICENSE).
