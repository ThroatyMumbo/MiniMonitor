"""Capture rig: record the USB composite capture dongle, with a fullscreen touch UI.

Desktop mode (DISPLAY/WAYLAND_DISPLAY set) runs as a window; console mode draws straight
to the display and reads the touchscreen, keyboard and power button itself.

Recordings are named by start time ("2026-11-17 09-07-35.mkv"). A dropped connection
resumes into a new part. Upload copies them over NFS or FTP.

Settings (also in ~/.config/capture-rig/): picture.conf, audio.conf, upload.conf.

Keys: R record/stop, U upload, Q exit, P shut down, M settings (arrows, Enter, Tab, Esc),
H hide/show controls, Y/Enter confirm, N/Esc cancel.

Exit codes: 0 deliberate exit, 1 fatal error (kiosk.sh relaunches), 3 start the desktop.
"""

import argparse
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path

from .app import App, stop_requested
from .common import GRN, RED, RST, YEL, banner, log
from .config import AUDIO_CONF, PICTURE_CONF, UPLOAD_CONF, UPLOAD_CONF_EXAMPLE
from .evdev_input import EvdevInput
from .preview import PreviewError, input_conf
from .system import (find_drm_output, hold_power_key, kill_strays, make_tmp_dir, quiet_tty, release_power_key,
                     remove_stale_tmp_dirs, restore_tty, safe_rmtree)
from .upload import unmount_upload_share


def parse_args():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("out_dir", nargs="?", default=".", help="directory for recordings (default: current)")
    p.add_argument("--pal", action="store_true", help="720x576 @ 50fps instead of NTSC 720x480 @ 60fps")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--console", action="store_true",
                      help="draw directly on the display (default when no display server is running)")
    mode.add_argument("--desktop", action="store_true",
                      help="run as a window in the desktop (default when DISPLAY or WAYLAND_DISPLAY is set)")
    p.add_argument("--windowed", action="store_true", help="desktop mode: a 640x480 window instead of fullscreen")
    p.add_argument("--hide-after", type=float, default=5.0, metavar="SECONDS",
                   help="hide the controls after this long without input, leaving just the picture; "
                        "any input shows them again. 0 = never hide (default: 5)")
    p.add_argument("--upload-config", type=Path, default=UPLOAD_CONF, metavar="FILE",
                   help=f"upload settings, also written by Settings > Upload (default: {UPLOAD_CONF}); example below")
    p.epilog = f"Example upload settings file:\n\n{UPLOAD_CONF_EXAMPLE}"
    p.add_argument("--picture-config", type=Path, default=PICTURE_CONF, metavar="FILE",
                   help=f"picture settings, written by the Settings menu (default: {PICTURE_CONF})")
    p.add_argument("--audio-config", type=Path, default=AUDIO_CONF, metavar="FILE",
                   help=f"audio settings, written by the Settings menu (default: {AUDIO_CONF})")
    p.add_argument("--stall-timeout", type=float, default=3.0,
                   help="seconds without new video frames before treating the capture as lost (default: 3)")
    p.add_argument("--mpv-arg", action="append", default=[], metavar="ARG",
                   help="extra option passed to mpv (repeatable)")
    return p.parse_args()


def preflight(console):
    tools = ["ffmpeg", "ffprobe", "mpv", "pactl", "pw-dump", "pw-loopback", "pw-record", "setpriv", "wpctl"]
    if console:
        tools += ["systemd-inhibit", "systemctl"]
    missing = [t for t in tools if not shutil.which(t)]
    if console:
        try:
            import evdev  # noqa: F401
        except ImportError:
            missing.append("python3-evdev")
    if missing:
        banner(RED, "CAPTURE FAILED: required programs not installed", missing)
        sys.exit(1)


def main():
    args = parse_args()
    has_display = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    console = args.console or (not args.desktop and not has_display)
    preflight(console)

    vt, output = "", None
    if console:
        try:
            tty = os.ttyname(sys.stdin.fileno())
        except OSError:
            tty = ""
        if not re.fullmatch(r"/dev/tty[0-9]+", tty):
            banner(RED, "CAPTURE FAILED: console mode must be started from a text console",
                   ["Switch to one with Ctrl+Alt+F3, log in, and run it there.",
                    "(Inside a desktop session, use --desktop.)"])
            return 1
        vt = tty.removeprefix("/dev/")
        output = find_drm_output()
        if not output:
            banner(RED, "CAPTURE FAILED: no connected display found")
            return 1

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: stop_requested.set())

    err = kill_strays()
    if err:
        banner(RED, f"CAPTURE FAILED: {err}")
        return 1
    unmount_upload_share()  # left by a run that died mid-upload
    remove_stale_tmp_dirs()
    if subprocess.run(["pgrep", "-x", "pw-loopback"], capture_output=True).returncode == 0:
        log(f"{YEL}Warning: pw-loopback is already running; you'll hear the audio twice.{RST}")

    out_dir = Path(args.out_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = make_tmp_dir()
    events = queue.Queue()
    saved_tty = inhibitor = app = None
    try:
        if console:
            card, connector = output
            mode_args = ["--gpu-context=drm", f"--drm-device={card}", f"--drm-connector={connector}",
                         "--cursor-autohide=always"]
            saved_tty = quiet_tty()
            EvdevInput(events, vt)
            inhibitor = hold_power_key()
        else:
            conf = tmp / "input.conf"
            conf.write_text(input_conf())
            mode_args = [f"--input-conf={conf}"] + (["--geometry=640x480", "--auto-window-resize=no"]
                                                    if args.windowed else ["--fs"])
        log(f"{GRN}{'Console' if console else 'Desktop'} mode; recordings go to {out_dir}{RST}")
        app = App(args, console, out_dir, tmp, events, mode_args + args.mpv_arg)
        return app.run()
    except PreviewError as e:
        banner(RED, f"CAPTURE FAILED: {e}")
        return 1
    finally:
        if app:
            app.cleanup()
        if inhibitor:
            release_power_key(inhibitor)
        if saved_tty:
            restore_tty(saved_tty)
        safe_rmtree(tmp)
        log()
