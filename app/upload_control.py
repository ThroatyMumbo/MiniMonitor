"""Upload settings and the upload in progress."""

from .common import GRN, RED, RST, YEL, log, wrap
from .config import load_upload_settings, save_upload_settings, upload_conf, upload_problem
from .system import network_interfaces
from .upload import Upload


class UploadController:
    """toast(level, lines, seconds) and dialog(level, title, lines) show messages."""

    def __init__(self, path, out_dir, toast, dialog):
        self.path, self.out_dir, self.toast, self.dialog = path, out_dir, toast, dialog
        self.upload = None          # in progress or just ended
        self.settings, err = load_upload_settings(path)
        if err:
            log(f"{RED}Upload settings: {err}{RST}")

    @property
    def active(self):
        return self.upload is not None and self.upload.active

    def reload(self):
        """The file may have been edited by hand; a broken one keeps what's loaded."""
        settings, err = load_upload_settings(self.path)
        if err:
            log(f"{RED}Upload settings: {err}{RST}")
        else:
            self.settings = settings

    def change(self, **changes):
        """Saved straight away; a running upload keeps its own copy."""
        self.settings = {**self.settings, **changes}
        err = save_upload_settings(self.path, self.settings)
        if err:
            log(f"{RED}Couldn't save upload settings to {self.path}: {err}{RST}")
            self.toast("warn", [f"Couldn't save upload settings: {err}"])

    def cycle_interface(self):
        options = [""] + network_interfaces()
        current = self.settings["interface"]
        if current not in options:
            options.append(current)
        self.change(interface=options[(options.index(current) + 1) % len(options)])

    def start(self):
        settings, err = load_upload_settings(self.path)
        if not err:
            self.settings = settings
            err = upload_problem(settings, self.path)
        if err:
            log(f"{RED}Upload settings problem ({self.path}): {err}{RST}")
            self.dialog("error", "Upload isn't set up", wrap(err))
            return
        files = sorted(f for f in self.out_dir.glob("*.mkv") if f.is_file())
        if not files:
            self.toast("info", ["No recordings to upload."])
            return
        conf = upload_conf(self.settings)
        where = f"{conf['host']}:{conf['nfs_export']}" if conf["method"] == "nfs" else f"ftp://{conf['host']}"
        log(f"Uploading {len(files)} recording(s) to {where} ({conf['folder'] or '/'})")
        self.upload = Upload(files, conf)

    def cancel(self):
        self.upload.cancel()  # reported once it has stopped

    def poll(self):
        if self.upload and not self.upload.active:
            self.done()

    def done(self):
        u, self.upload = self.upload, None
        if u.status == "finished":
            log(f"{GRN}Upload finished: {'; '.join(u.summary)}{RST}")
            self.toast("ok", u.summary, 6)
        elif u.status == "cancelled":
            log(f"{YEL}Upload cancelled{RST}")
            self.toast("info", ["Upload cancelled.", "Uploading again carries on where it stopped."], 5)
        else:
            log(f"{RED}Upload failed: {' '.join(u.summary)}{RST}")
            self.dialog("error", "Upload failed", u.summary)

    def stop(self):
        if self.upload:
            self.upload.stop_and_wait()
            self.upload = None

    def status(self):
        """(text, percent) for the upload in progress, or None."""
        u = self.upload
        if not u or not u.active:
            return None
        if u.status == "connecting":
            return "Connecting to the server…", 0
        n = len(u.to_send)
        current = min(u.files_done + 1, n)
        return f"Uploading {current} of {n}  ·  {u.percent}%  ·  {u.speed}", u.percent
