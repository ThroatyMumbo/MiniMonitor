"""Console-mode input: keyboards, touchscreen and power button, read with evdev."""

import select
import threading
import time
from pathlib import Path

from .common import H, RED, RST, W, log


class _InputDevice:
    def __init__(self, dev, touch=None):
        self.dev = dev
        self.touch = touch      # (xmin, xmax, ymin, ymax) for a touchscreen
        self.x = self.y = 0
        self.btn = None         # BTN_TOUCH since the last SYN_REPORT
        self.down = None        # canvas (x, y) where the touch started
        self.moved = 0.0


class EvdevInput:
    """Rescans every 2s; never grabs (so Ctrl+Alt+Fn works), so input only counts while our VT is shown."""

    def __init__(self, events, vt):
        import evdev
        self.evdev, ec = evdev, evdev.ecodes
        self.ec = ec
        self.keymap = {ec.KEY_ENTER: "enter", ec.KEY_KPENTER: "enter", ec.KEY_UP: "up", ec.KEY_DOWN: "down",
                       ec.KEY_LEFT: "left", ec.KEY_RIGHT: "right", ec.KEY_ESC: "escape", ec.KEY_POWER: "power",
                       ec.KEY_BACKSPACE: "backspace", ec.KEY_TAB: "tab",
                       ec.KEY_VOLUMEUP: "volup", ec.KEY_VOLUMEDOWN: "voldown"}
        self.repeating = {ec.KEY_BACKSPACE, ec.KEY_VOLUMEUP, ec.KEY_VOLUMEDOWN}
        # US layout: code -> (plain, shifted)
        self.chars = {getattr(ec, f"KEY_{c.upper()}"): (c, c.upper()) for c in "abcdefghijklmnopqrstuvwxyz"}
        self.chars.update({getattr(ec, f"KEY_{d}"): (d, s) for d, s in zip("1234567890", "!@#$%^&*()")})
        self.chars.update({getattr(ec, f"KEY_KP{d}"): (d, d) for d in "0123456789"})
        self.chars.update({ec.KEY_SPACE: (" ", " "), ec.KEY_MINUS: ("-", "_"), ec.KEY_EQUAL: ("=", "+"),
                           ec.KEY_LEFTBRACE: ("[", "{"), ec.KEY_RIGHTBRACE: ("]", "}"), ec.KEY_SEMICOLON: (";", ":"),
                           ec.KEY_APOSTROPHE: ("'", '"'), ec.KEY_GRAVE: ("`", "~"), ec.KEY_BACKSLASH: ("\\", "|"),
                           ec.KEY_COMMA: (",", "<"), ec.KEY_DOT: (".", ">"), ec.KEY_SLASH: ("/", "?"),
                           ec.KEY_KPDOT: (".", "."), ec.KEY_KPMINUS: ("-", "-"), ec.KEY_KPPLUS: ("+", "+"),
                           ec.KEY_KPSLASH: ("/", "/"), ec.KEY_KPASTERISK: ("*", "*")})
        self.shift = {ec.KEY_LEFTSHIFT, ec.KEY_RIGHTSHIFT}
        self.modifiers = {ec.KEY_LEFTCTRL, ec.KEY_RIGHTCTRL, ec.KEY_LEFTALT, ec.KEY_RIGHTALT,
                          ec.KEY_LEFTMETA, ec.KEY_RIGHTMETA}
        self.events, self.vt = events, vt
        self.last_activity = 0.0
        self.devices = {}     # path -> _InputDevice
        self.ignored = set()
        threading.Thread(target=self._run, daemon=True).start()

    def _on_screen(self):
        try:
            return Path("/sys/class/tty/tty0/active").read_text().strip() == self.vt
        except OSError:
            return True

    def _scan(self):
        ec = self.ec
        paths = self.evdev.list_devices()
        self.ignored &= set(paths)  # a returning path may be a different device
        for path in paths:
            if path in self.devices or path in self.ignored:
                continue
            try:
                dev = self.evdev.InputDevice(path)
            except OSError:
                continue
            try:
                caps = dev.capabilities(absinfo=False)
                if ec.INPUT_PROP_DIRECT in dev.input_props() and {ec.ABS_X, ec.ABS_Y} <= set(caps.get(ec.EV_ABS, [])):
                    ax, ay = dev.absinfo(ec.ABS_X), dev.absinfo(ec.ABS_Y)
                    self.devices[path] = _InputDevice(dev, (ax.min, ax.max, ay.min, ay.max))
                elif set(caps.get(ec.EV_KEY, [])) & (set(self.keymap) | set(self.chars)):
                    self.devices[path] = _InputDevice(dev)
                else:
                    self.ignored.add(path)
                    dev.close()
                    continue
            except OSError:
                dev.close()
                continue
            log(f"Input: {dev.name}")

    def _run(self):
        next_scan = 0.0
        while True:
            try:
                now = time.monotonic()
                if now >= next_scan:
                    self._scan()
                    next_scan = now + 2
                by_fd = {d.dev.fd: (path, d) for path, d in self.devices.items()}
                if not by_fd:
                    time.sleep(1)
                    continue
                ready, _, _ = select.select(list(by_fd), [], [], 1.0)
                for fd in ready:
                    path, d = by_fd[fd]
                    try:
                        for e in d.dev.read():
                            self._event(d, e)
                    except BlockingIOError:
                        pass
                    except OSError:  # unplugged
                        self.devices.pop(path, None)
                        try:
                            d.dev.close()
                        except OSError:
                            pass
            except Exception as e:  # never let input die silently
                log(f"{RED}Input error: {e!r}{RST}")
                time.sleep(1)

    def _activity(self):
        """Other input: just shows the controls."""
        now = time.monotonic()
        if now - self.last_activity > 0.25 and self._on_screen():
            self.last_activity = now
            self.events.put(("activity",))

    def _caps_lock(self, d):
        try:
            return self.ec.LED_CAPSL in d.dev.leds()
        except OSError:
            return False

    def _event(self, d, e):
        ec = self.ec
        if d.touch is None:
            if e.type == ec.EV_REL:
                self._activity()
            if e.type != ec.EV_KEY or not (e.value == 1 or (e.value == 2 and e.code in self.repeating)):
                return
            held = set(d.dev.active_keys())
            if (e.code not in self.keymap and e.code not in self.chars) or held & self.modifiers:
                self._activity()  # incl. Ctrl+Alt+F2 or Ctrl+C
            elif not self._on_screen():
                pass
            elif e.code in self.keymap:
                name = self.keymap[e.code]
                self.events.put(("key", "backtab" if name == "tab" and held & self.shift else name))
            else:
                plain, shifted = self.chars[e.code]
                c = shifted if held & self.shift else plain
                if plain.isalpha() and self._caps_lock(d):
                    c = c.swapcase()
                self.events.put(("char", c))
        elif e.type == ec.EV_ABS and e.code == ec.ABS_X:
            d.x = e.value
        elif e.type == ec.EV_ABS and e.code == ec.ABS_Y:
            d.y = e.value
        elif e.type == ec.EV_KEY and e.code == ec.BTN_TOUCH:
            d.btn = e.value
        elif e.type == ec.EV_SYN and e.code == ec.SYN_REPORT:
            xmin, xmax, ymin, ymax = d.touch
            x = (d.x - xmin) * W / (xmax - xmin + 1)
            y = (d.y - ymin) * H / (ymax - ymin + 1)
            if d.btn == 1:
                d.down, d.moved = (x, y), 0.0
                self._activity()
            elif d.down is not None:
                d.moved = max(d.moved, abs(x - d.down[0]) + abs(y - d.down[1]))
                if d.btn == 0:
                    # Tap on release, where the finger went down, unless it slid away.
                    if d.moved < 30 and self._on_screen():
                        self.events.put(("tap", d.down[0], d.down[1], W, H))
                    d.down = None
            d.btn = None
