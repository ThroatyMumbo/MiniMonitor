import sys
import textwrap
from pathlib import Path

# Own build (tools/build_ffmpeg.sh: copies each frame out of the driver's buffer at once) if present.
_OWN_FFMPEG = Path(__file__).resolve().parent.parent / "tools" / "build" / "ffmpeg"
FFMPEG = str(_OWN_FFMPEG) if _OWN_FFMPEG.is_file() else "ffmpeg"
VIDEO_DEV = "/dev/v4l/by-id/usb-MACROSILICON_USB_Video_20200909-video-index0"
AUDIO_SRC = "alsa_input.usb-MACROSILICON_USB_Video_20200909-02.analog-stereo"
MONITOR_NODE = "capture-rig-monitor"  # AudioMonitor's output stream
SAMPLE_MARK = "capture-rig-samples"   # in the sample decoder's argv, so leftovers can be found
WINDOW_TITLE = "Video capture"
W, H = 640, 480                       # UI canvas, matches the panel
EXIT_DESKTOP = 3                      # tells kiosk.sh to start the desktop

RED, YEL, GRN, BOLD, RST = "\033[31m", "\033[33m", "\033[32m", "\033[1m", "\033[0m"


def write_err(text):
    """Never fails: the terminal may have gone away."""
    try:
        sys.stderr.write(text)
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def log(msg=""):
    write_err(f"\r\033[K{msg}\n")


def bell():
    write_err("\a")


def banner(color, title, details=()):
    bar = "!" * 64
    log(f"{color}{BOLD}{bar}\n  {title}\n{bar}{RST}")
    for line in details:
        log(f"{color}  {line}{RST}")
    bell()


def fmt_hms(t):
    return f"{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}"


def fmt_bytes(n):
    return f"{n / 1e9:.0f} GB" if n >= 9.95e9 else f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB"


def fmt_rate(bytes_per_s):
    mb = bytes_per_s / 1e6
    return f"{mb:.1f} MB/s" if mb < 10 else f"{mb:.0f} MB/s"


def for_screen(text):
    """No usernames on screen: home becomes ~."""
    return text.replace(str(Path.home()), "~")


def show_path(path):
    """~/... inside home, otherwise just the file name."""
    p = Path(path).expanduser().absolute()
    try:
        return "~/" + str(p.relative_to(Path.home()))
    except ValueError:
        return p.name


def clip(text, n):
    return text if len(text) <= n else text[:n - 1] + "…"


def wrap(text, width=50, max_lines=4):
    return textwrap.wrap(text, width)[:max_lines] or [""]
