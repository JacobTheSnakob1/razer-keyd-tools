razer-keyd-tools 1.6
====================

What this is
  keyd-gui   A point-and-click editor for keyd key remaps (Tartarus Pro
             Hypershift layer, etc.) plus a "Mouse" tab.
  razer-dpi  A small command that steps your Razer mouse's DPI up or down.
             Only needed if your DPI buttons send keys. Bind it to keys (for example F22 = up, F23 = down) in
             KDE System Settings > Keyboard > Shortcuts > Add New >
             Command or Script:
                 /usr/local/bin/razer-dpi up
                 /usr/local/bin/razer-dpi down

Install / update (do this from inside this folder)
  bash install.sh
  Run it again whenever you get a newer folder. It replaces the old
  version and keeps all your settings.

The Keypad page
  The Keypad page shows a picture of your Tartarus Pro. Keys with a
  remap light up green and show what they do. Use the NORMAL / HYPERSHIFT
  tabs to see each layer. Click any key to change it, right-click for more.
  The "List" tab has the old table view.
  The picture starts with a best guess of what each key sends. Click
  "Teach it my keys..." and press each key on your keypad once so it matches
  your hardware exactly. (Saved in ~/.config/keyd-gui/tartarus-layout.json)

First time only
  Open keyd GUI > Mouse tab and set your DPI steps on the cards at the
  bottom. They are saved straight away.

The mouse's profiles and buttons (Basilisk V3)
  The mouse keeps up to 5 profiles in its own memory. The button underneath
  switches between them. Polychromatic and OpenRazer only change profile 1,
  so if the mouse is on another one, their settings seem to do nothing. The
  Mouse tab shows which profile you're on and warns you about this.
  Mouse tab > BUTTONS shows what every mouse button does and lets you
  change it without Windows:
    green = sends a key to Linux (keyd or a KDE shortcut decides)
    grey  = done inside the mouse (works, but Linux never sees it)
  For Hypershift, set "DPI shift (clutch)" to "Hypershift for keyd (sends
  F24)" and have  f24 = layer(hypershift)  in your keyd config.
  While keyd runs, `keyd monitor` does NOT show F24: keyd catches it to
  switch layers. That's normal.
  Changes are saved on the mouse, so they apply in Windows too, and Synapse
  may overwrite them. The left button is locked for safety. "Undo last
  change" and right-click > "Put back the original" are there if you need
  them.

Which version do I have?
  The keyd-gui title bar shows it.   razer-dpi --version

Where your settings live (never touched by install or uninstall)
  Presets       ~/.config/keyd-gui/presets.json
  keyd remaps   /etc/keyd/*.conf  (a .bak copy is made on every save)
  DPI steps     on the mouse (Basilisk V3) and
                ~/.config/razer-dpi/stages.json
  Mouse buttons on the mouse. How they were before your first change:
                ~/.config/keyd-gui/mouse-buttons-backup.json

Uninstall
  bash uninstall.sh

What's new in 1.6
  Easier to use:
  - one dark look everywhere, and the window fits smaller screens
  - an orange bar shows what isn't saved yet, with Discard and Save & Apply
  - Undo and Redo (Ctrl+Z, Ctrl+Shift+Z), and Ctrl+S to save
  - devices are shown by name instead of by number
  - clicking a key goes straight to "What should it do?"
  - bigger labels on the keypad picture
  - the background picture is now behind the text, not over it
  - rarely needed things moved to the "Advanced" menu: key monitor, config
    text, config files and the keyd service
  New:
  - "Is everything working?" checks keyd, your devices, the mouse profile,
    Hypershift and the popup, and helps fix problems
  - "Light up keys I press" on the keypad picture (pauses your remaps)
  - Presets: save your remaps under a name and switch between them
  - Advanced > Back up everything / Restore a backup, including the mouse's
    buttons and DPI steps

What's new in 1.5
  A popup shows the new speed whenever the DPI changes, even when the mouse
  does it by itself, and tells you when you switch profile (Basilisk V3).
  Turn it on or off on the Mouse page, or with:
      razer-dpi popup on       razer-dpi popup off
  Changing the DPI quickly now updates one popup instead of being blocked.

What's new in 1.4
  The Mouse DPI page now reads the Basilisk V3's own memory:
  - shows the profile in use, speed, polling rate, and whether Polychromatic
    and keyd Hypershift will work, with a warning if you're not on profile 1
  - new BUTTONS view: see and change what every button does, per profile
  - DPI steps are saved on the mouse, so its own DPI buttons use them
  Fixed: DPI changes being ignored when the mouse wasn't on profile 1.
  Fixed: razer-dpi sometimes jumping to the slowest step.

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
