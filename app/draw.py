"""ASS drawing on the 640x480 canvas: primitives, buttons, dialogs, toasts."""

from dataclasses import dataclass

from .common import H, W, clip, for_screen
from .config import VOLUME_MAX


def ass_color(rgb):
    """'#rrggbb' -> '&HBBGGRR&'."""
    return f"&H{rgb[5:7]}{rgb[3:5]}{rgb[1:3]}&"


def ass_escape(text):
    return text.replace("\\", "\\\u2060").replace("{", "\\{").replace("\n", " ")


def ass_rect(x, y, w, h, color, alpha=0, radius=0):
    """alpha 0 is opaque, 255 invisible."""
    x, y, w, h, r = (round(v) for v in (x, y, w, h, radius))
    if r:
        path = (f"m {r} 0 l {w - r} 0 b {w} 0 {w} 0 {w} {r} l {w} {h - r} b {w} {h} {w} {h} {w - r} {h} "
                f"l {r} {h} b 0 {h} 0 {h} 0 {h - r} l 0 {r} b 0 0 0 0 {r} 0")
    else:
        path = f"m 0 0 l {w} 0 {w} {h} 0 {h}"
    return (f"{{\\an7\\pos({x},{y})\\bord0\\shad0\\1c{ass_color(color)}\\1a&H{alpha:02X}&\\p1}}"
            f"{path}{{\\p0}}")


def ass_text(x, y, text, size=20, color="#ffffff", align=5, bold=False):
    """align: numpad position of the anchor (5 centre, 4 left, 6 right)."""
    return (f"{{\\an{align}\\pos({round(x)},{round(y)})\\fs{size}\\b{int(bold)}\\q2"
            f"\\bord0\\shad0\\1c{ass_color(color)}}}{ass_escape(text)}")


@dataclass
class Button:
    action: str
    label: str
    x: int
    y: int
    w: int
    h: int
    style: str = "normal"     # normal, red, selected, hint (what Auto picked)
    enabled: bool = True
    size: int = 22
    align: int = 5
    fg: str = "#ffffff"

    def hit(self, x, y):
        return self.enabled and self.x <= x < self.x + self.w and self.y <= y < self.y + self.h

    def draw(self):
        bg = ({"normal": "#3a3a3c", "red": "#c62828", "selected": "#0a84ff", "hint": "#1d4570"}[self.style]
              if self.enabled else "#262628")
        fg = self.fg if self.enabled else "#6e6e73"
        tx = self.x + 14 if self.align == 4 else self.x + self.w / 2
        return [ass_rect(self.x, self.y, self.w, self.h, bg, radius=10),
                ass_text(tx, self.y + self.h / 2, self.label, self.size, fg, align=self.align, bold=True)]


# Bottom bar when idle. While recording, Stop takes Record's slot and Settings moves to Exit's.
BAR_SLOTS = ("record", "upload", "settings", "exit")
BAR_MARGIN, BAR_GAP = 14, 8


def bar_slot(name):
    n = len(BAR_SLOTS)
    w = (W - 2 * BAR_MARGIN - (n - 1) * BAR_GAP) // n
    x0 = (W - n * w - (n - 1) * BAR_GAP) // 2
    return {"x": x0 + BAR_SLOTS.index(name) * (w + BAR_GAP), "y": H - 74, "w": w, "h": 64, "size": 20}


# Settings panels sit between the bars and don't dim the picture, so changes stay visible.
PANEL_TOP, PANEL_BOTTOM = 52, H - 84 - 8


def panel_background():
    return ass_rect(12, PANEL_TOP, W - 24, PANEL_BOTTOM - PANEL_TOP, "#000000", 0x30, radius=14)


def back_button():
    return Button("set:back", "‹", 24, PANEL_TOP + 12, 64, 48, size=28)


def row_highlight(y, h):
    return ass_rect(18, y - 4, W - 36, h + 8, "#ffffff", 0xd8, radius=10)


@dataclass
class Dialog:
    level: str                 # ask, ok, warn, error
    title: str
    lines: list
    choices: list = None       # (action, label, keys, style), left to right; default just OK

    def __post_init__(self):
        self.title = for_screen(self.title)
        lines = [clip(for_screen(l), 50) for l in self.lines]
        if len(lines) > 7:
            lines = lines[:6] + [f"…and {len(lines) - 6} more (see the terminal)"]
        self.lines = lines
        if not self.choices:
            self.choices = [("dlg:ok", "OK", ("enter", "escape", "y", "n"), "normal")]

    def action_for_key(self, key):
        return next((action for action, _, keys, _ in self.choices if key in keys), None)

    def geometry(self):
        h = 24 + 34 + 24 * len(self.lines) + 18 + 56 + 20
        return 50, (H - h) // 2, W - 100, h

    def buttons(self):
        x, y, w, h = self.geometry()
        by = y + h - 20 - 56
        n = len(self.choices)
        bw = 200 if n == 1 else (w - 20 * (n + 1)) // n
        x0 = x + (w - n * bw - (n - 1) * 20) // 2
        return [Button(action, label, x0 + i * (bw + 20), by, bw, 56, style=style)
                for i, (action, label, _keys, style) in enumerate(self.choices)]

    def draw(self):
        x, y, w, h = self.geometry()
        color = {"ask": "#ffffff", "ok": "#30d158", "warn": "#ffd60a", "error": "#ff453a"}[self.level]
        out = [ass_rect(0, 0, W, H, "#000000", 0x60),
               ass_rect(x, y, w, h, "#1c1c1e", radius=14),
               ass_text(x + 24, y + 24 + 17, self.title, 26, color, align=4, bold=True)]
        for i, line in enumerate(self.lines):
            out.append(ass_text(x + 24, y + 24 + 34 + 12 + 24 * i, line, 18, "#e5e5ea", align=4))
        for b in self.buttons():
            out += b.draw()
        return out


@dataclass
class Toast:
    level: str                 # info, ok, warn, error
    lines: list
    until: float

    def draw(self):
        h = 16 + 24 * len(self.lines)
        y = H - 84 - 12 - h
        bg = {"info": "#2c2c2e", "ok": "#1e5631", "warn": "#7a5d00", "error": "#8e1b1b"}[self.level]
        out = [ass_rect(20, y, W - 40, h, bg, 0x10, radius=10)]
        for i, line in enumerate(self.lines):
            out.append(ass_text(36, y + 8 + 12 + 24 * i, line, 18, "#ffffff", align=4))
        return out


def volume_osd(percent):
    w, h = 300, 72
    x, y = (W - w) / 2, (44 + H - 84 - h) / 2
    bx, by, bw, bh = x + 20, y + 46, w - 40, 10
    fill = bw * percent / VOLUME_MAX
    out = [ass_rect(x, y, w, h, "#1c1c1e", 0x10, radius=14),
           ass_text(x + 20, y + 24, "Playback", 20, "#e5e5ea", align=4),
           ass_text(x + w - 20, y + 24, f"{percent}%", 22, "#ffffff", align=6, bold=True),
           ass_rect(bx, by, bw, bh, "#3a3a3c", radius=5)]
    if fill >= 1:
        out.append(ass_rect(bx, by, fill, bh, "#0a84ff", radius=5))
    out.append(ass_rect(bx + bw * 100 / VOLUME_MAX - 1, by - 3, 2, bh + 6, "#8e8e93"))  # 100% mark
    return out


def message_box(title, lines, color):
    """Centred between the bars, for when there's no picture."""
    h = 30 + 34 + 26 * len(lines)
    y = (44 + H - 84 - h) // 2
    out = [ass_rect(40, y, W - 80, h, "#000000", 0x30, radius=14),
           ass_text(W / 2, y + 15 + 17, title, 28, color, bold=True)]
    for i, line in enumerate(lines):
        out.append(ass_text(W / 2, y + 15 + 34 + 13 + 26 * i, clip(for_screen(line), 52), 18, "#e5e5ea"))
    return out
