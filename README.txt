razer-keyd-tools 1.3
====================

What this is
  keyd-gui   A point-and-click editor for keyd key remaps (Tartarus Pro
             Hypershift layer, etc.) plus a "Mouse DPI" tab.
  razer-dpi  A small command that steps your Razer mouse's DPI up or down.
             Bind it to keys (for example F22 = up, F23 = down) in
             KDE System Settings > Keyboard > Shortcuts > Add New >
             Command or Script:
                 /usr/local/bin/razer-dpi up
                 /usr/local/bin/razer-dpi down

Install / update (do this from inside this folder)
  bash install.sh
  Run it again whenever you get a newer folder. It replaces the old
  version and keeps all your settings.

The Keypad view (Bindings page)
  The Bindings page now shows a picture of your Tartarus Pro. Keys with a
  remap light up green and show what they do. Use the NORMAL / HYPERSHIFT
  tabs to see each layer. Click any key to change it, right-click for more.
  The "List" tab has the old table view.
  The picture starts with a best guess of what each key sends. Click
  "Teach it my keys..." and press each key on your keypad once so it matches
  your hardware exactly. (Saved in ~/.config/keyd-gui/tartarus-layout.json)

First time only
  Open keyd GUI > Mouse DPI tab, type your DPI steps (e.g. 800, 1600,
  2400, 3200) and click "Save steps". razer-dpi uses that same list.

Which version do I have?
  The keyd-gui title bar shows it.   razer-dpi --version

Where your settings live (never touched by install or uninstall)
  keyd remaps   /etc/keyd/*.conf  (a .bak copy is made on every save)
  DPI steps     ~/.config/razer-dpi/stages.json

Uninstall
  bash uninstall.sh

What's new in 1.3
  New Mouse DPI page in the same dark style as the Bindings page:
  - a picture of your mouse showing what the DPI up/down buttons and the
    clutch do (click them to use them, or to change what the clutch does)
  - the current speed in big numbers, with Slower / Faster buttons
  - a slider to try any speed, and "Add this speed as a step"
  - your DPI steps as cards: click one to switch to it, type a new number
    to change it, x to remove it, "+ Add a step" for more. Saved instantly.
  - it follows changes you make with the mouse's own DPI buttons

What's new in 1.2
  Capture, "Teach it my keys" and the Hypershift wizard now hear the
  Tartarus and mouse. keyd holds those devices exclusively, so while you
  capture or teach, keyd-gui pauses keyd (your remaps stop for a moment)
  and starts it again as soon as you finish, cancel or close the app.
  The key monitor's root helper now exits immediately when stopped.
  The thumbpad picture has 4 directions only (the real pad has no diagonals).
  Background picture: the "Miki" button at the top shows or hides it. Its
  small arrow lets you pick another picture or make it more see-through.
1.1: Keypad picture view on the Bindings page, with a "teach it my keys" mode.
1.0: keyd GUI, Mouse DPI tab, razer-dpi command, installer.

Needs: keyd, python-pyqt6, polkit, and (for DPI) python-openrazer.
