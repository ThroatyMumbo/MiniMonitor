"""Child processes, leftovers from dead runs, the device, and console-mode plumbing."""

import fcntl
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
from pathlib import Path

from .common import AUDIO_SRC, RST, SAMPLE_MARK, VIDEO_DEV, WINDOW_TITLE, YEL, log
from .config import PICTURE_CONTROLS

VIDIOC_S_CTRL = 0xC008561C  # _IOWR('V', 28, struct v4l2_control)
RUNTIME_DIR = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir())
TMP_PREFIX = "capture-rig-"
TMP_DIR_RE = re.compile(re.escape(TMP_PREFIX) + r"[a-z0-9_]{8}")  # what mkdtemp makes


def spawn(cmd, deathsig, **kw):
    """Child signalled if we die, even by SIGKILL. It fires when the spawning thread exits: that thread must outlive it."""
    return subprocess.Popen(["setpriv", f"--pdeathsig={deathsig}", "--", *cmd], **kw)


def capture_processes():
    """(pid, program, ppid) of this user's capture-related processes, from any run."""
    for d in Path("/proc").iterdir():
        if not d.name.isdigit() or int(d.name) == os.getpid():
            continue
        try:
            if d.stat().st_uid != os.getuid():
                continue
            argv = [a.decode(errors="replace") for a in (d / "cmdline").read_bytes().split(b"\0") if a]
            ppid = int((d / "stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        prog = os.path.basename(argv[0]) if argv else ""
        if ((prog == "ffmpeg" and (VIDEO_DEV in argv or f"comment={SAMPLE_MARK}" in argv)) or (prog in ("pw-loopback", "pw-record") and AUDIO_SRC in argv)
                or (prog == "mpv" and f"--title={WINDOW_TITLE}" in argv)):
            yield int(d.name), prog, ppid


def is_capture_app(pid):
    try:
        return b"capture.py" in Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False


def owned_by_capture_app(ppid):
    """Parent is a running app, or ffmpeg's guard shell whose parent is."""
    if is_capture_app(ppid):
        return True
    try:
        grandparent = int(Path(f"/proc/{ppid}/stat").read_text().rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return False
    return is_capture_app(grandparent)


def has_mounts_under(path):
    """True if anything is mounted at or below path (or it can't be checked)."""
    prefix = str(path).rstrip("/") + "/"
    try:
        with open("/proc/self/mounts") as f:
            return any((line.split()[1] + "/").startswith(prefix) for line in f)
    except OSError:
        return True


def safe_rmtree(path):
    """Never descends into a mount (e.g. the NFS share)."""
    if has_mounts_under(path):
        log(f"{YEL}Not removing {path}: something is mounted inside it{RST}")
        return
    shutil.rmtree(path, ignore_errors=True)


def make_tmp_dir():
    return Path(tempfile.mkdtemp(prefix=TMP_PREFIX, dir=RUNTIME_DIR))


def remove_stale_tmp_dirs():
    """Temp dirs left by runs that died. Call after kill_strays()."""
    for d in RUNTIME_DIR.glob(TMP_PREFIX + "*"):
        try:
            ours = TMP_DIR_RE.fullmatch(d.name) and d.is_dir() and d.lstat().st_uid == os.getuid()
        except OSError:
            continue
        if ours:
            safe_rmtree(d)


def kill_strays():
    """Stop processes left by a dead run (they'd hold the device/display). Returns an error or None."""
    found = list(capture_processes())
    owners = sorted({ppid for _, _, ppid in found if owned_by_capture_app(ppid)})
    if owners:
        return f"another capture app is already running (pid {owners[0]})"
    for pid, prog, _ in found:
        log(f"{YEL}Stopping leftover {prog} (pid {pid}) from a previous run{RST}")
        try:
            os.kill(pid, signal.SIGINT)  # ffmpeg still finalizes its file
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + 5
    for pid, prog, _ in found:
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            if time.monotonic() > deadline:
                log(f"{YEL}Leftover {prog} (pid {pid}) didn't stop; killing it{RST}")
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                break
            time.sleep(0.1)
    return None


def audio_source_present():
    out = subprocess.run(["pactl", "list", "short", "sources"], capture_output=True, text=True).stdout
    return AUDIO_SRC in out


def device_present():
    return os.path.exists(VIDEO_DEV) and audio_source_present()


def network_interfaces():
    try:
        return sorted(n for n in os.listdir("/sys/class/net") if n != "lo")
    except OSError:
        return []


def apply_picture(values):
    """Set the dongle's picture controls (fine while streaming). Returns an error or None."""
    try:
        fd = os.open(VIDEO_DEV, os.O_RDWR | os.O_NONBLOCK)
    except OSError as e:
        return e.strerror or str(e)
    try:
        for name, (cid, *_rest) in PICTURE_CONTROLS.items():
            try:
                fcntl.ioctl(fd, VIDIOC_S_CTRL, struct.pack("Ii", cid, values[name]))
            except OSError as e:
                return f"{name}: {e.strerror or e}"
    finally:
        os.close(fd)
    return None


def usb_enumeration_failed(since_epoch):
    """The kernel gave up on a bad (re)plug; only a physical replug helps then."""
    try:
        out = subprocess.run(["journalctl", "-k", "-q", "--no-pager", "--since", f"@{int(since_epoch)}"],
                             capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "unable to enumerate USB device" in out


def find_drm_output():
    """(card device, connector) of the first connected display, or None."""
    for status in sorted(Path("/sys/class/drm").glob("card*-*/status")):
        card, _, connector = status.parent.name.partition("-")
        if connector.startswith("Writeback"):
            continue
        try:
            if status.read_text().strip() == "connected":
                return f"/dev/dri/{card}", connector
        except OSError:
            pass
    return None


def quiet_tty():
    """Stop key presses meant for the app echoing onto the console."""
    try:
        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
        new = termios.tcgetattr(fd)
        new[3] &= ~termios.ECHO
        termios.tcsetattr(fd, termios.TCSANOW, new)
        return saved
    except (OSError, termios.error):
        return None


def restore_tty(saved):
    try:
        fd = sys.stdin.fileno()
        termios.tcflush(fd, termios.TCIFLUSH)
        termios.tcsetattr(fd, termios.TCSANOW, saved)
    except (OSError, termios.error):
        pass


def hold_power_key():
    """Stop logind powering off on a press. Held while `cat` runs; it exits when we die."""
    p = spawn(["systemd-inhibit", "--what=handle-power-key", "--mode=block", f"--who={WINDOW_TITLE}",
               "--why=The capture app asks before shutting down", "cat"], "TERM",
              stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.3)
    if p.poll() is not None:
        log(f"{YEL}Warning: couldn't take over the power button; pressing it powers off straight away.{RST}")
    return p


def release_power_key(p):
    try:
        p.stdin.close()
        p.wait(2)
    except (OSError, subprocess.TimeoutExpired):
        p.kill()
        p.wait()
