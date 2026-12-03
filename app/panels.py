"""The Settings pages."""

from .common import H, W, clip
from .config import (AUDIO_INPUTS, PICTURE_CONSOLES, PICTURE_CONTROLS, PICTURE_INPUTS, UPLOAD_METHODS, VOLUME_MAX,
                     picture_inputs)
from .draw import PANEL_TOP, Button, ass_rect, ass_text, back_button, panel_background, row_highlight


class SettingsMenu:
    PAGES = (("video", "Video"), ("audio", "Audio"), ("upload", "Upload"))

    @staticmethod
    def pages(recording):
        return [(page, label) for page, label in SettingsMenu.PAGES if not (recording and page == "upload")]

    @staticmethod
    def buttons(recording=False):
        return [Button(f"set:page:{page}", f"{label}  ›", 40, PANEL_TOP + 20 + i * 84, W - 80, 68, size=24)
                for i, (page, label) in enumerate(SettingsMenu.pages(recording))]

    @staticmethod
    def draw(selected_row, recording=False):
        out = [panel_background()]
        for i, b in enumerate(SettingsMenu.buttons(recording)):
            if i == selected_row:
                out.append(ass_rect(b.x - 5, b.y - 5, b.w + 10, b.h + 10, "#ffffff", 0x90, radius=13))
            out += b.draw()
        return out


class PicturePanel:
    """Strip over the bottom bar: row 0 the console (or Custom), row 1 its input or one Custom slider."""
    STEPS = (-10, -1, 1, 10)
    CONSOLES = PICTURE_CONSOLES + ("custom",)
    TOP = H - 130
    X0, X1, GAP = 14, W - 14, 12
    ROW_H = 48

    @staticmethod
    def rows(settings):
        return 1 + (len(PICTURE_CONTROLS) if settings["console"] == "custom" else 1)

    @staticmethod
    def row_y(i):
        return PicturePanel.TOP + 12 + min(i, 1) * (PicturePanel.ROW_H + 10)

    @staticmethod
    def buttons(settings, control=0):
        P = PicturePanel
        x0 = P.X0 + 64 + P.GAP  # after the back button
        bw = (P.X1 - x0 - P.GAP * (len(P.CONSOLES) - 1)) // len(P.CONSOLES)
        out = [Button("set:back", "‹", P.X0, P.row_y(0), 64, P.ROW_H, size=28)] + [
            Button(f"pic:console:{name}", "Custom" if name == "custom" else name, x0 + i * (bw + P.GAP),
                   P.row_y(0), bw, P.ROW_H, size=20, style="selected" if settings["console"] == name else "normal")
            for i, name in enumerate(P.CONSOLES)]
        y = P.row_y(1)
        if settings["console"] != "custom":
            have = picture_inputs(settings["console"])
            bw = (P.X1 - x0 - P.GAP * (len(PICTURE_INPUTS) - 1)) // len(PICTURE_INPUTS)
            for i, (name, label) in enumerate(PICTURE_INPUTS.items()):
                out.append(Button(f"pic:input:{name}", label, x0 + i * (bw + P.GAP), y, bw, P.ROW_H, size=20,
                                  enabled=name in have, style="selected" if settings["input"] == name else "normal"))
            return out
        name = list(PICTURE_CONTROLS)[control]
        _, lo, hi, _ = PICTURE_CONTROLS[name]
        value = settings["custom"][name]
        pw, gap = 200, 8
        sw = (P.X1 - P.X0 - pw - gap * len(P.STEPS)) // len(P.STEPS)
        out.append(Button("pic:next", f"{name.capitalize()} {value}  ›", P.X0, y, pw, P.ROW_H, size=20))
        for j, step in enumerate(P.STEPS):
            at_limit = value <= lo if step < 0 else value >= hi
            out.append(Button(f"pic:{name}:{step}", f"{step:+d}".replace("-", "−"), P.X0 + pw + gap + j * (sw + gap),
                              y, sw, P.ROW_H, size=20, enabled=not at_limit))
        return out

    @staticmethod
    def draw(settings, selected_row, control=0):
        P = PicturePanel
        out = [ass_rect(0, P.TOP, W, H - P.TOP, "#000000", 0x40)]
        if selected_row is not None:
            y = P.row_y(selected_row) - 4
            x = P.X0 + 64 + 4 if selected_row == 0 else P.X0 - 6
            out.append(ass_rect(x, y, P.X1 + 6 - x, P.ROW_H + 8, "#ffffff", 0xd8, radius=10))
        if settings["console"] != "custom":
            out.append(ass_text(P.X0 + 32, P.row_y(1) + P.ROW_H / 2, "Input", 20, "#e5e5ea"))
        for b in P.buttons(settings, control):
            out += b.draw()
        return out


class AudioPanel:
    """Input, volumes and a level meter. The input is locked while recording."""
    VOLUMES = (("record_volume", "rec", "Recording"), ("playback_volume", "play", "Playback"))
    ROWS = 1 + len(VOLUMES)         # row 0 is the input
    BOX_X = 216
    STEPS = (-10, -1, 1, 10)
    METER_DB = -60

    @staticmethod
    def row_y(i):
        return PANEL_TOP + 12 if i == 0 else PANEL_TOP + 12 + 48 + 16 + (i - 1) * 64

    @staticmethod
    def buttons(values, recording, auto_layout=None):
        """auto_layout: what Auto uses now ("stereo"/"mono"), or None."""
        n = len(AUDIO_INPUTS)
        bw = (W - 24 - AudioPanel.BOX_X - 12 * (n - 1)) // n
        out = [back_button()]
        for i, name in enumerate(AUDIO_INPUTS):
            chosen = values["input"] == name
            hint = values["input"] == "auto" and name == auto_layout
            out.append(Button(f"aud:input:{name}", name.capitalize(), AudioPanel.BOX_X + i * (bw + 12),
                              AudioPanel.row_y(0), bw, 48, size=20, enabled=not recording,
                              style="selected" if chosen else "hint" if hint else "normal"))
            if recording and (chosen or hint):  # still show which one is in use
                out[-1].enabled, out[-1].action = True, "aud:locked"
        for i, (key, short, _) in enumerate(AudioPanel.VOLUMES, 1):
            for j, step in enumerate(AudioPanel.STEPS):
                at_limit = values[key] <= 0 if step < 0 else values[key] >= VOLUME_MAX
                out.append(Button(f"aud:{short}:{step}", f"{step:+d}".replace("-", "−"), AudioPanel.BOX_X + j * 104,
                                  AudioPanel.row_y(i), 96, 56, size=20, enabled=not at_limit))
        return out

    @staticmethod
    def meter(snapshot, mono):
        x0, x1 = 64, W - 36
        y = AudioPanel.row_y(AudioPanel.ROWS) + 4
        bar_h, gap = 20, 10
        lo = AudioPanel.METER_DB

        def x_at(db):
            return x0 + (x1 - x0) * (max(lo, min(0.0, db)) - lo) / -lo

        level, hold, clipping = snapshot
        out = []
        for c, name in enumerate(["L"] if mono else ["L", "R"]):
            by = y + c * (bar_h + gap)
            out.append(ass_text(28, by + bar_h / 2, name, 18, "#e5e5ea", align=4, bold=True))
            out.append(ass_rect(x0, by, x1 - x0, bar_h, "#1c1c1e", radius=4))
            for a, b, color in ((lo, -18, "#30d158"), (-18, -6, "#ffd60a"), (-6, 0, "#ff453a")):
                end = min(level[c], b)
                if end > a:
                    out.append(ass_rect(x_at(a), by, x_at(end) - x_at(a), bar_h, color))
            if hold[c] > lo:
                out.append(ass_rect(x_at(hold[c]) - 2, by, 3, bar_h, "#ffffff"))
        ty = y + (1 if mono else 2) * (bar_h + gap) + 6
        for db in (-60, -40, -20, -12, -6, 0):
            out.append(ass_text(x_at(db), ty, str(db), 14, "#8e8e93", align=5))
        if clipping:
            out.append(ass_rect(W - 36 - 76, ty - 2 - 11, 76, 26, "#ff3b30", radius=6))
            out.append(ass_text(W - 36 - 38, ty - 2 + 2, "CLIP", 16, "#ffffff", bold=True))
        return out

    @staticmethod
    def draw(values, selected_row, recording, snapshot, auto_layout=None):
        out = [panel_background()]
        if selected_row == 0:
            out.append(ass_rect(96, AudioPanel.row_y(0) - 4, W - 18 - 96, 56, "#ffffff", 0xd8, radius=10))
        out.append(ass_text(104, AudioPanel.row_y(0) + 24, "Input", 20, "#e5e5ea", align=4))
        for i, (key, _, label) in enumerate(AudioPanel.VOLUMES, 1):
            y = AudioPanel.row_y(i)
            if i == selected_row:
                out.append(ass_rect(18, y - 4, W - 36, 64, "#ffffff", 0xd8, radius=10))
            out.append(ass_text(28, y + 28, label, 20, "#e5e5ea", align=4))
            out.append(ass_text(204, y + 28, f"{values[key]}%", 22, "#ffffff", align=6, bold=True))
        for b in AudioPanel.buttons(values, recording, auto_layout):
            out += b.draw()
        return out + AudioPanel.meter(snapshot, values["input"] == "mono")


class UploadPanel:
    """Row 0 is the method, then that method's fields. Interface cycles on each tap."""
    FIELDS = {"nfs": (("host", "Host"), ("nfs_export", "Export"), ("nfs_folder", "Folder"),
                      ("interface", "Interface")),
              "ftp": (("host", "Host"), ("ftp_user", "User"), ("ftp_password", "Password"),
                      ("ftp_folder", "Folder"), ("interface", "Interface"))}
    BOX_X, ROW_H, ROW_GAP = 216, 44, 8

    @staticmethod
    def fields(settings):
        return UploadPanel.FIELDS.get(settings["method"], UploadPanel.FIELDS["nfs"])

    @staticmethod
    def row_y(i):
        if i == 0:
            return PANEL_TOP + 12
        return PANEL_TOP + 12 + 48 + 14 + (i - 1) * (UploadPanel.ROW_H + UploadPanel.ROW_GAP)

    @staticmethod
    def shown(key, value, editing):
        if editing is not None:
            text = "•" * len(editing) if key == "ftp_password" else editing
            return ("…" + text[-28:] if len(text) > 29 else text) + "▏"
        if key == "interface":
            return value or "Any"
        if not value:
            return "not set"
        return clip("•" * min(len(value), 12) if key == "ftp_password" else value, 30)

    @staticmethod
    def buttons(settings, editing):
        bw = (W - 24 - UploadPanel.BOX_X - 12) // 2
        out = [back_button()]
        for i, method in enumerate(UPLOAD_METHODS):
            out.append(Button(f"up:method:{method}", method.upper(), UploadPanel.BOX_X + i * (bw + 12),
                              UploadPanel.row_y(0), bw, 48, size=20,
                              style="selected" if settings["method"] == method else "normal"))
        for i, (key, _) in enumerate(UploadPanel.fields(settings), 1):
            being_edited = editing is not None and editing["field"] == key
            value = settings[key]
            out.append(Button(f"up:field:{key}",
                              UploadPanel.shown(key, value, editing["text"] if being_edited else None),
                              UploadPanel.BOX_X, UploadPanel.row_y(i), W - 24 - UploadPanel.BOX_X,
                              UploadPanel.ROW_H, size=18, align=4,
                              style="selected" if being_edited else "normal",
                              fg="#ffffff" if (value or key == "interface" or being_edited) else "#8e8e93"))
        return out

    @staticmethod
    def draw(settings, selected_row, editing):
        out = [panel_background()]
        rows = [("", "Method")] + list(UploadPanel.fields(settings))
        for i, (_, label) in enumerate(rows):
            y, h = UploadPanel.row_y(i), (48 if i == 0 else UploadPanel.ROW_H)
            if i == selected_row and editing is None:
                out.append(row_highlight(y, h) if i else
                           ass_rect(96, y - 4, W - 18 - 96, h + 8, "#ffffff", 0xd8, radius=10))
            out.append(ass_text(28 if i else 104, y + h / 2, label, 20, "#e5e5ea", align=4))
        for b in UploadPanel.buttons(settings, editing):
            out += b.draw()
        return out
