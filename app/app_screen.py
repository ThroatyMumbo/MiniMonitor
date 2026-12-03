"""App: what's on screen, dialogs and toasts."""

import shutil
import time

from .common import H, W, clip, fmt_bytes, fmt_hms, for_screen
from .draw import BAR_SLOTS, Button, Dialog, Toast, ass_rect, ass_text, bar_slot, message_box, volume_osd
from .panels import AudioPanel, PicturePanel, SettingsMenu, UploadPanel

LOW_SPACE_BYTES = 2e9  # free space turns red below this


class ScreenMixin:
    def recording_live(self):
        return self.state == "RECORDING" and self.feed is not None and self.feed.got_frames

    def bar_buttons(self):
        if self.state == "SHUTDOWN" or self.settings_page == "video":  # the Video strip covers the bar
            return []
        settings = Button("settings", "Settings", **bar_slot("settings"),
                          style="selected" if self.settings_page else "normal")
        if self.session:
            settings.x = bar_slot("exit")["x"]
            return [Button("stop", "■ Stop", **bar_slot("record"), style="red"), settings]
        uploading = self.uploads.active
        buttons = {"record": Button("record", "● Record", **bar_slot("record"), style="red",
                                    enabled=self.state == "IDLE"),
                   "upload": Button("upload", "Cancel" if uploading else "Upload", **bar_slot("upload")),
                   "settings": settings,
                   "exit": Button("exit", "Exit", **bar_slot("exit"))}
        return [buttons[name] for name in BAR_SLOTS]

    def active_buttons(self):
        if self.dialog:
            return self.dialog.buttons()
        return self.settings_buttons() + self.bar_buttons()

    def settings_buttons(self):
        page = self.settings_page
        if page == "menu":
            return SettingsMenu.buttons(bool(self.session))
        if page == "video":
            return PicturePanel.buttons(self.picture_settings, self.picture_control)
        if page == "audio":
            return AudioPanel.buttons(self.audio.settings, bool(self.session), self.auto_layout())
        if page == "upload":
            return UploadPanel.buttons(self.uploads.settings, self.editing)
        return []

    def draw_settings(self):
        page = self.settings_page
        if page == "menu":
            return SettingsMenu.draw(self.settings_row, bool(self.session))
        if page == "video":
            return PicturePanel.draw(self.picture_settings, self.settings_row, self.picture_control)
        if page == "audio":
            return AudioPanel.draw(self.audio.settings, self.settings_row, bool(self.session),
                                   self.audio.levels, self.auto_layout())
        if page == "upload":
            return UploadPanel.draw(self.uploads.settings, self.settings_row, self.editing)
        return []

    def auto_layout(self):
        return self.audio.auto_layout(bool(self.session), self.feed)

    def status(self):
        if self.state == "SHUTDOWN":
            return "SHUTTING DOWN", "#ffd60a"
        if self.session:
            if self.recording_live():
                part = f"   part {self.session.part_no}" if self.session.part_no > 1 else ""
                return f"● REC  {fmt_hms(int(self.feed.progress.out_time))}{part}", "#ff453a"
            if self.state == "RECORDING":
                return "STARTING RECORDING…", "#ffd60a"
            return "NOT RECORDING · reconnecting", "#ff453a"
        if self.state == "WAITING":
            return "NO CAPTURE DEVICE", "#ffd60a"
        return "NOT RECORDING", "#ffd60a"

    def message(self):
        """(title, lines, colour) for the middle of the screen when there's no picture."""
        if self.state == "SHUTDOWN":
            return "Shutting down…", [], "#ffffff"
        if self.state == "WAITING":
            lines = ([self.wait["hint"], "Unplug the capture dongle and plug it back in."] if self.wait["hint"]
                     else ["Waiting for the capture dongle…"])
            if self.session:
                return "Capture lost", lines + ["Recording resumes automatically."], "#ff453a"
            return "No capture device", lines, "#ffd60a"
        if self.state == "RECOVERING":
            return "Capture lost", [self.lost_reason, "Reconnecting…"], "#ff453a"
        if self.state == "IDLE" and self.feed is None:
            return "No video", [self.lost_reason, "Retrying…"], "#ffd60a"
        if self.feed and not self.feed.got_frames and time.monotonic() - self.feed.started > 2:
            return "Starting…", ["Waiting for video from the capture device."], "#ffd60a"
        if self.no_signal():
            return "No signal", [], "#ffd60a"
        return None

    def free_space(self):
        now = time.monotonic()
        if now >= self.free_next:
            self.free_next = now + 5
            try:
                self.free_bytes = shutil.disk_usage(self.out_dir).free
            except OSError:
                self.free_bytes = None
        if self.free_bytes is None:
            return "", "#8e8e93"
        return (f"{fmt_bytes(self.free_bytes)} free",
                "#ff453a" if self.free_bytes < LOW_SPACE_BYTES else "#aeaeb2")

    def needs_attention(self):
        """Keeps the controls up."""
        return (self.dialog is not None or self.editing is not None or self.settings_page == "audio"
                or self.state not in ("IDLE", "RECORDING")
                or self.feed is None or not self.feed.got_frames or self.no_signal())

    def ui_visible(self):
        if self.needs_attention():
            return True
        if self.force_hidden:
            return False
        return self.args.hide_after <= 0 or time.monotonic() - self.last_input < self.args.hide_after

    def render(self):
        if not self.ui_visible():
            return "\n".join(self.popups())
        out = [ass_rect(0, 0, W, 44, "#000000", 0x40)]
        status, color = self.status()
        out.append(ass_text(14, 22, status, 24, color, align=4, bold=True))
        free, free_color = self.free_space()
        out.append(ass_text(W - 14, 22, free, 16, free_color, align=6))
        up = self.uploads.status()
        if up:
            text, percent = up
            out.append(ass_rect(0, 44, W, 30, "#000000", 0x60))
            out.append(ass_rect(0, 71, W * percent / 100, 3, "#0a84ff"))
            out.append(ass_text(14, 58, text, 16, "#ffffff", align=4))
        msg = self.message()
        if msg and self.settings_page in (None, "video"):
            out += message_box(*msg)
        out += self.draw_settings()
        if self.settings_page != "video":
            out.append(ass_rect(0, H - 84, W, 84, "#000000", 0x40))
        for b in self.bar_buttons():
            out += b.draw()
        if self.recording_live():  # red tally border
            for x, y, w, h in ((0, 0, W, 6), (0, H - 6, W, 6), (0, 0, 6, H), (W - 6, 0, 6, H)):
                out.append(ass_rect(x, y, w, h, "#ff3b30"))
        out += self.popups()
        if self.dialog:
            out += self.dialog.draw()
        return "\n".join(out)

    def popups(self):
        """Shown even while the controls are hidden."""
        out = self.toast.draw() if self.toast else []
        if time.monotonic() < self.volume_osd_until and self.settings_page != "audio":
            out += volume_osd(self.audio.settings["playback_volume"])
        return out

    def show_toast(self, level, lines, seconds=4):
        self.toast = Toast(level, [clip(for_screen(l), 58) for l in lines], time.monotonic() + seconds)

    def show_dialog(self, level, title, lines):
        self.dialog = Dialog(level, title, lines)

    def ask(self, title, lines, confirm, confirm_label, cancel_label="Cancel"):
        self.dialog = Dialog("ask", title, lines, [(confirm, confirm_label, ("y", "enter"), "red"),
                                                   ("dlg:cancel", cancel_label, ("n", "escape"), "normal")])

    def ask_exit(self):
        """Under kiosk.sh: exit to the desktop or the console."""
        style = "red" if self.session else "normal"
        title = "Stop recording and exit?" if self.session else "Exit to…"
        self.dialog = Dialog("ask", title, [], [("do_exit_desktop", "Desktop", ("d",), style),
                                                   ("do_exit", "Console", ("c",), style),
                                                   ("dlg:cancel", "Cancel", ("n", "escape"), "normal")])

    def draw(self):
        visible = self.ui_visible()
        if visible and not self.ui_shown:
            self.shown_at = time.monotonic()
        if not visible:
            self.open_settings(None)  # a forgotten panel never covers the picture for good
        self.ui_shown = visible
        ass = self.render()
        if ass != self.last_overlay:
            self.preview.overlay(ass)
            self.last_overlay = ass
