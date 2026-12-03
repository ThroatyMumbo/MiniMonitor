"""Settings files: picture, audio and upload."""

import configparser
import io
import os
import re
from pathlib import Path

from .common import RST, YEL, log, show_path

CONF_DIR = Path.home() / ".config" / "capture-rig"

# name -> (V4L2 control id, min, max, default)
PICTURE_CONTROLS = {
    "brightness": (0x00980900, -128, 127, 0),
    "contrast":   (0x00980901, 0, 255, 128),
    "saturation": (0x00980902, 0, 255, 128),
    "hue":        (0x00980903, -128, 127, 0),
}
PICTURE_DEFAULT = {name: c[3] for name, c in PICTURE_CONTROLS.items()}
# The dongle can't tell what's plugged in, so the user picks. (console, input) -> values, measured with
# tools/picture_cal.py (SNES), tools/nes_picture_cal.py (NES) and tools/n64_picture_cal.py (N64).
PICTURE_PRESETS = {
    ("NES", "composite"):  {"brightness": -6, "contrast": 133, "saturation": 100, "hue": 0},
    ("SNES", "composite"): {"brightness": -6, "contrast": 125, "saturation": 111, "hue": 0},
    ("SNES", "s-video"):   {"brightness": -13, "contrast": 125, "saturation": 99, "hue": -2},
    ("N64", "composite"):  {"brightness": -10, "contrast": 156, "saturation": 98, "hue": 0},
    ("N64", "s-video"):    {"brightness": -10, "contrast": 158, "saturation": 107, "hue": -1},
}
PICTURE_CONSOLES = ("NES", "SNES", "N64")  # then "custom", which uses the sliders
PICTURE_INPUTS = {"composite": "Composite", "s-video": "S-video"}
PICTURE_FALLBACK = {"console": "SNES", "input": "composite", "custom": PICTURE_DEFAULT}  # until something is saved
PICTURE_CONF = CONF_DIR / "picture.conf"

# Both volumes are PipeWire's (the dongle has no gain): recording = its source node,
# playback = the monitor stream. Percent as wpctl shows it (cubic).
AUDIO_CONF = CONF_DIR / "audio.conf"
AUDIO_INPUTS = ("auto", "stereo", "mono")   # left to right on the Audio page
AUDIO_DEFAULTS = {"record_volume": 100, "playback_volume": 100, "input": "auto"}
VOLUME_MAX = 150
VOLUME_KEY_STEP = 5
VOLUME_OSD_SECONDS = 1.5

UPLOAD_CONF = CONF_DIR / "upload.conf"
UPLOAD_CONF_EXAMPLE = """\
# Where the Upload button sends recordings. Also editable in Settings > Upload.
[upload]
# nfs or ftp
method = nfs
# The server's name or address (the same machine for both methods).
host = 192.168.1.10
# Optional: always reach the server through this network interface (e.g. when the
# server only accepts this Pi's Wi-Fi address). Leave empty for the normal route.
interface = wlan0

[nfs]
# The export on the server (see `showmount -e host`).
export = /srv/recordings
# Folder inside the export for the recordings (created if missing).
folder = Videos/OBS
# Mount options. "soft" makes a dead server fail the upload instead of hanging it.
mount_options = soft,timeo=100,retrans=2

[ftp]
# Empty user = anonymous.
user = throaty
password = mumbology
# Folder for the recordings, relative to where the FTP login starts (created if missing).
folder = Videos/OBS
port = 21
"""
UPLOAD_METHODS = ("nfs", "ftp")
# key -> (section, option, default)
UPLOAD_FIELDS = {
    "method":        ("upload", "method", "nfs"),
    "host":          ("upload", "host", ""),
    "interface":     ("upload", "interface", ""),
    "nfs_export":    ("nfs", "export", ""),
    "nfs_folder":    ("nfs", "folder", ""),
    "mount_options": ("nfs", "mount_options", "soft,timeo=100,retrans=2"),
    "ftp_user":      ("ftp", "user", ""),
    "ftp_password":  ("ftp", "password", ""),
    "ftp_folder":    ("ftp", "folder", ""),
    "ftp_port":      ("ftp", "port", "21"),
}


def write_atomic(path, body, mode=None):
    """mode (e.g. 0o600) is forced; otherwise the umask decides. Returns an error or None."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o666 if mode is None else mode)
        if mode is not None:
            os.fchmod(fd, mode)  # an old .tmp may have other permissions
        with os.fdopen(fd, "w") as f:
            f.write(body)
        os.replace(tmp, path)
    except OSError as e:
        return e.strerror or str(e)
    return None


def clamp_picture(name, value):
    _, lo, hi, _ = PICTURE_CONTROLS[name]
    return max(lo, min(hi, int(value)))


def picture_inputs(console):
    """The inputs that console has presets for."""
    return [i for i in PICTURE_INPUTS if (console, i) in PICTURE_PRESETS]


def picture_values(settings):
    """The control values a picture setting (console, input, custom values) comes to."""
    if settings["console"] == "custom":
        return dict(settings["custom"])
    return dict(PICTURE_PRESETS[settings["console"], settings["input"]])


def load_picture_config(path):
    settings = {**PICTURE_FALLBACK, "custom": dict(PICTURE_DEFAULT)}
    cp = configparser.ConfigParser()
    try:
        cp.read(path)
    except (configparser.Error, OSError, UnicodeDecodeError) as e:
        log(f"{YEL}Can't read {path} ({type(e).__name__}); using the fallback picture settings{RST}")
        return settings
    for name in PICTURE_CONTROLS:
        try:
            settings["custom"][name] = clamp_picture(name, cp.get("custom", name))
        except (configparser.Error, ValueError):
            pass
    console = cp.get("picture", "console", fallback="").strip()
    inp = cp.get("picture", "input", fallback="").strip().lower()
    if inp in PICTURE_INPUTS:
        settings["input"] = inp
    if console.lower() == "custom":
        settings["console"] = "custom"
    elif console in PICTURE_CONSOLES:
        settings["console"] = console
        inputs = picture_inputs(console)
        settings["input"] = inp if inp in inputs else inputs[0]
    elif not console and cp.has_section("picture"):  # old format: just the values
        old = dict(PICTURE_FALLBACK["custom"])
        for name in PICTURE_CONTROLS:
            try:
                old[name] = clamp_picture(name, cp.get("picture", name))
            except (configparser.Error, ValueError):
                pass
        key = next((k for k, v in PICTURE_PRESETS.items() if v == old), None)
        if key:
            settings["console"], settings["input"] = key
        else:
            settings["console"], settings["custom"] = "custom", old
    return settings


def save_picture_config(path, settings):
    custom = settings["custom"]
    return write_atomic(path, f"[picture]\nconsole = {settings['console']}\ninput = {settings['input']}\n\n[custom]\n"
                        + "".join(f"{name} = {custom[name]}\n" for name in PICTURE_CONTROLS))


def clamp_volume(value):
    return max(0, min(VOLUME_MAX, int(value)))


def load_audio_config(path):
    values = dict(AUDIO_DEFAULTS)
    cp = configparser.ConfigParser()
    try:
        cp.read(path)
    except (configparser.Error, OSError, UnicodeDecodeError) as e:
        log(f"{YEL}Can't read {path} ({type(e).__name__}); using the default audio settings{RST}")
        return values
    for name in ("record_volume", "playback_volume"):
        try:
            values[name] = clamp_volume(cp.get("audio", name))
        except (configparser.Error, ValueError):
            pass
    value = cp.get("audio", "input", fallback="").strip().lower()
    if value in AUDIO_INPUTS:
        values["input"] = value
    elif not value:
        try:  # old format: mono = yes/no
            values["input"] = "mono" if cp.getboolean("audio", "mono") else "stereo"
        except (configparser.Error, ValueError):
            pass
    return values


def save_audio_config(path, values):
    return write_atomic(path, f"[audio]\nrecord_volume = {values['record_volume']}\n"
                              f"playback_volume = {values['playback_volume']}\ninput = {values['input']}\n")


def default_upload_settings():
    return {key: default for key, (_, _, default) in UPLOAD_FIELDS.items()}


def load_upload_settings(path):
    """(settings, error or None). Also reads the old NFS-only format ([upload] server = host:/export)."""
    s = default_upload_settings()
    cp = configparser.RawConfigParser()  # raw: '%' in a password is literal
    try:
        if not cp.read(path):
            return s, None
    except (configparser.Error, OSError, UnicodeDecodeError) as e:
        return s, f"Can't read {show_path(path)}: {type(e).__name__}"
    for key, (section, option, _) in UPLOAD_FIELDS.items():
        value = cp.get(section, option, fallback=None)
        if value is not None:
            s[key] = value.strip()
    old_server = cp.get("upload", "server", fallback="").strip()
    if old_server and not cp.has_option("upload", "host"):
        host, _, export = old_server.partition(":")
        s["host"], s["nfs_export"] = host, export
        old_folder = cp.get("upload", "folder", fallback="").strip()
        s["nfs_folder"] = s["nfs_folder"] or old_folder
        s["ftp_folder"] = s["ftp_folder"] or old_folder
        s["mount_options"] = cp.get("upload", "mount_options", fallback=s["mount_options"]).strip()
    s["method"] = s["method"].lower()
    for key in ("nfs_folder", "ftp_folder"):
        s[key] = s[key].strip("/")
    return s, None


def check_upload_field(key, text):
    """(value as saved, problem or None) for a typed value; empty is allowed until uploading."""
    value = text.strip()  # the file can't keep outer spaces
    if key.endswith("_folder"):
        value = "/".join(p for p in value.split("/") if p)
    if key == "host" and value and not re.fullmatch(r"[^\s:/]+", value):
        return value, "Host can't contain spaces, : or /"
    if key == "nfs_export" and value and not re.fullmatch(r"/\S*", value):
        return value, "Export must start with / and have no spaces"
    return value, None


def upload_problem(s, path=UPLOAD_CONF):
    """Why these settings can't upload, for the screen; None if they look usable."""
    if s["method"] not in UPLOAD_METHODS:
        return "Choose NFS or FTP in Settings > Upload."
    if not s["host"] or check_upload_field("host", s["host"])[1]:
        return "Set the host in Settings > Upload."
    if s["method"] == "nfs" and (not s["nfs_export"] or check_upload_field("nfs_export", s["nfs_export"])[1]):
        return "Set the export in Settings > Upload."
    if s["method"] == "ftp" and not s["ftp_port"].isdigit():
        return f"The FTP port in {show_path(path)} isn't a number."
    return None


def upload_conf(s):
    """Settings for one upload: the method's folder becomes 'folder'."""
    return {**s, "folder": s[f"{s['method']}_folder"]}


def save_upload_settings(path, s):
    """Atomic and 0600 (it holds the FTP password). Returns an error or None."""
    cp = configparser.RawConfigParser()
    for key, (section, option, _) in UPLOAD_FIELDS.items():
        if not cp.has_section(section):
            cp.add_section(section)
        cp.set(section, option, str(s[key]))
    body = io.StringIO()
    cp.write(body)
    return write_atomic(path, body.getvalue(), 0o600)
