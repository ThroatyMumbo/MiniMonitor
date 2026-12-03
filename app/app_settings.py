"""App: the Settings pages, their actions, and the picture controls."""

from .common import RED, RST, log
from .config import (AUDIO_INPUTS, PICTURE_CONTROLS, PICTURE_INPUTS, UPLOAD_METHODS, check_upload_field,
                     clamp_picture, clamp_volume, picture_inputs, picture_values, save_picture_config)
from .panels import AudioPanel, PicturePanel, SettingsMenu, UploadPanel
from .system import apply_picture


class SettingsMixin:
    def open_settings(self, page):
        self.settings_page, self.settings_row, self.editing = page, 0, None
        if page == "upload":  # the file may have been edited by hand
            self.uploads.reload()

    def settings_back(self):
        self.open_settings(None if self.settings_page == "menu" else "menu")

    def settings_key(self, key):
        page = self.settings_page
        if key == "escape":
            self.settings_back()
            return
        step = {"up": -1, "down": 1, "tab": 1, "backtab": -1}.get(key)
        if page == "menu":
            pages = SettingsMenu.pages(bool(self.session))
            if step:
                self.settings_row = (self.settings_row + step) % len(pages)
            elif key in ("enter", "right"):
                self.act(f"set:page:{pages[self.settings_row % len(pages)][0]}")
        elif page == "video":
            ps = self.picture_settings
            if step:
                self.settings_row = (self.settings_row + step) % PicturePanel.rows(ps)
                if ps["console"] == "custom" and self.settings_row:  # rows 1-4 are the sliders, one shown at a time
                    self.picture_control = self.settings_row - 1
            elif key in ("left", "right"):
                d = 1 if key == "right" else -1
                if self.settings_row == 0:
                    names = PicturePanel.CONSOLES
                    i = max(0, min(len(names) - 1, names.index(ps["console"]) + d))
                    self.act(f"pic:console:{names[i]}")
                elif ps["console"] == "custom":
                    self.act(f"pic:{list(PICTURE_CONTROLS)[self.picture_control]}:{d}")
                else:
                    names = picture_inputs(ps["console"])
                    i = max(0, min(len(names) - 1, names.index(ps["input"]) + d))
                    self.act(f"pic:input:{names[i]}")
        elif page == "audio":
            if step:
                self.settings_row = (self.settings_row + step) % AudioPanel.ROWS
            elif key in ("left", "right"):
                if self.settings_row == 0:
                    i = AUDIO_INPUTS.index(self.audio.settings["input"]) + (1 if key == "right" else -1)
                    self.act(f"aud:input:{AUDIO_INPUTS[max(0, min(len(AUDIO_INPUTS) - 1, i))]}")
                else:
                    short = AudioPanel.VOLUMES[self.settings_row - 1][1]
                    self.act(f"aud:{short}:{1 if key == 'right' else -1}")
        elif page == "upload":
            fields = UploadPanel.fields(self.uploads.settings)
            if step:
                self.settings_row = (self.settings_row + step) % (len(fields) + 1)
            elif self.settings_row == 0:
                if key in ("left", "right"):
                    self.act(f"up:method:{UPLOAD_METHODS[0 if key == 'left' else 1]}")
            elif key in ("enter", "right"):
                self.act(f"up:field:{fields[self.settings_row - 1][0]}")

    def settings_action(self, rest):
        """set:back, set:page:<page>"""
        if rest == "back":
            self.settings_back()
        elif rest.startswith("page:"):
            page = rest.removeprefix("page:")
            if page in dict(SettingsMenu.pages(bool(self.session))):
                self.open_settings(page)

    def picture_action(self, rest):
        """pic:console:<name>, pic:input:<name>, pic:next, pic:<control>:<step>"""
        ps = self.picture_settings
        kind, _, arg = rest.partition(":")
        if kind == "console":
            if arg in PicturePanel.CONSOLES:
                self.settings_row = 0
                self.change_picture(console=arg)
        elif kind == "input":
            if ps["console"] != "custom" and arg in PICTURE_INPUTS:
                self.settings_row = 1
                if arg in picture_inputs(ps["console"]):
                    self.change_picture(input=arg)
        elif ps["console"] != "custom":
            return
        elif kind == "next":
            self.picture_control = (self.picture_control + 1) % len(PICTURE_CONTROLS)
            self.settings_row = self.picture_control + 1
        elif kind in PICTURE_CONTROLS:
            self.picture_control = list(PICTURE_CONTROLS).index(kind)
            self.settings_row = self.picture_control + 1
            custom = ps["custom"]
            self.change_picture(custom={**custom, kind: clamp_picture(kind, custom[kind] + int(arg))})

    def audio_action(self, rest):
        """aud:input:<name>, aud:rec:<step>, aud:play:<step>, aud:locked"""
        kind, _, arg = rest.partition(":")
        values = self.audio.settings
        if kind == "input":
            self.settings_row = 0
            if not self.session and arg in AUDIO_INPUTS:  # a recording keeps its layout
                self.audio.set({**values, "input": arg}, self.feed is not None)
            return
        row = next((i for i, (_, short, _) in enumerate(AudioPanel.VOLUMES, 1) if short == kind), None)
        if row is not None:
            key = AudioPanel.VOLUMES[row - 1][0]
            self.settings_row = row
            self.audio.set({**values, key: clamp_volume(values[key] + int(arg))}, self.feed is not None)

    def upload_action(self, rest):
        """up:method:<method>, up:field:<key>"""
        kind, _, arg = rest.partition(":")
        settings = self.uploads.settings
        if kind == "method":
            if arg in UPLOAD_METHODS and arg != settings["method"]:
                self.settings_row = 0
                self.uploads.change(method=arg)
        elif kind == "field":
            fields = [k for k, _ in UploadPanel.fields(settings)]
            if arg in fields and self.settings_page == "upload":
                self.settings_row = fields.index(arg) + 1
                if arg == "interface":  # nothing to type: cycle
                    self.uploads.cycle_interface()
                elif not self.editing:
                    self.editing = {"field": arg, "text": settings[arg]}

    def on_edit_key(self, kind, key):
        e = self.editing
        if kind == "char":
            if len(e["text"]) < 200:
                e["text"] += key
        elif key == "backspace":
            e["text"] = e["text"][:-1]
        elif key == "enter":
            self.finish_edit()
        elif key == "escape":
            self.editing = None
        elif key in ("tab", "backtab") and self.finish_edit():
            # Next/previous text field (Interface has nothing to type).
            fields = [k for k, _ in UploadPanel.fields(self.uploads.settings)]
            texts = [k for k in fields if k != "interface"]
            i = texts.index(e["field"]) + (1 if key == "tab" else -1)
            nxt = texts[i % len(texts)]
            self.settings_row = fields.index(nxt) + 1
            self.editing = {"field": nxt, "text": self.uploads.settings[nxt]}

    def finish_edit(self):
        """Validate and save. False (still editing) if invalid."""
        key = self.editing["field"]
        value, problem = check_upload_field(key, self.editing["text"])
        if problem:
            self.show_toast("warn", [problem])
            return False
        self.editing = None
        if value != self.uploads.settings[key]:
            self.uploads.change(**{key: value})
        return True

    @property
    def picture(self):
        """The control values in use."""
        return picture_values(self.picture_settings)

    def apply_picture(self):
        err = apply_picture(self.picture)
        if err:
            log(f"{RED}Couldn't apply picture settings: {err}{RST}")
            self.show_toast("warn", ["Couldn't apply picture settings."])

    def change_picture(self, **changes):
        """Change console, input or custom values; a console without the current input gets its first."""
        new = {**self.picture_settings, **changes}
        if new["console"] != "custom" and new["input"] not in picture_inputs(new["console"]):
            new["input"] = picture_inputs(new["console"])[0]
        if new == self.picture_settings:
            return
        before = self.picture
        self.picture_settings = new
        if self.feed and self.picture != before:  # otherwise applied when the next capture starts
            self.apply_picture()
            self.feed.signal.set_picture(self.picture)
        err = save_picture_config(self.args.picture_config, new)
        if err:
            log(f"{RED}Couldn't save picture settings to {self.args.picture_config}: {err}{RST}")
            self.show_toast("warn", [f"Couldn't save picture settings: {err}"])
