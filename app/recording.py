import subprocess
from dataclasses import dataclass, field
from datetime import datetime

from .common import GRN, RED, RST, YEL, banner, log, wrap


def verify(path):
    """(ok, summary) for a finished file, from ffprobe."""
    if not path.exists() or path.stat().st_size == 0:
        return False, "file is missing or empty"
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type:format=duration",
             "-of", "default=nw=1", str(path)],
            capture_output=True, text=True, timeout=20)
    except subprocess.TimeoutExpired:
        return False, "couldn't be checked (ffprobe timed out)"
    types = [l.split("=", 1)[1] for l in r.stdout.splitlines() if l.startswith("codec_type=")]
    dur = next((l.split("=", 1)[1] for l in r.stdout.splitlines() if l.startswith("duration=")), "N/A")
    if "video" in types and dur in ("N/A", ""):
        fixed = path.with_name(path.stem + " (recovered).mkv")
        return False, (f"not finalized; most of it can usually be recovered with:\n"
                       f"      ffmpeg -i '{path}' -c copy '{fixed}'")
    if r.returncode != 0 or "video" not in types or "audio" not in types:
        return False, f"unreadable ({r.stderr.strip() or 'missing streams'})"
    return True, f"{float(dur):.1f}s, {path.stat().st_size / 1e6:.1f} MB"


@dataclass
class Session:
    """Record to Stop; may span several parts (files)."""
    parts: list = field(default_factory=list)          # (path, ok, summary, dropped)
    interruptions: list = field(default_factory=list)  # (time string, reason)
    failure: tuple = None                              # (reason, ffmpeg messages) if it gave up
    failed_starts: int = 0
    part_no: int = 0
    resumed: bool = True                               # resumed after the last interruption


def session_report(s):
    """Log the summary; return (level, title, lines) for the screen."""
    log()
    lines = []
    for path, ok, summary, dropped in s.parts:
        note = f", ~{dropped} frames dropped" if dropped else ""
        log(f"{GRN if ok else RED}{'Saved' if ok else 'DAMAGED'} {path} ({summary}{note}){RST}")
        first = summary.splitlines()[0]
        lines.append(f"{path.stem}  ({first}{note})" if ok else f"DAMAGED: {path.stem} ({first})")
    events = [f"{t}  {why}" for t, why in s.interruptions]
    n = len(s.interruptions)
    bad = sum(1 for p in s.parts if not p[1])
    if s.failure:
        reason, tail = s.failure
        banner(RED, f"CAPTURE FAILED: {reason}",
               events + (["Last ffmpeg messages:"] + [f"  {l}" for l in tail] if tail else []))
        return "error", "Recording failed", wrap(reason) + lines
    if not s.parts:
        banner(RED, "CAPTURE FAILED: no recording was made", events)
        return "error", "Nothing was recorded", ["No video arrived from the capture device."]
    if n and not s.resumed:
        banner(RED, "RECORDING DID NOT RESUME after the last interruption",
               events + ["Nothing was recorded after that point."])
        return "error", "Recording didn't resume", (
            [f"Interrupted {n} time(s). Nothing was recorded after",
             f"the last interruption ({s.interruptions[-1][0]})."] + lines)
    if bad:
        banner(RED, f"CAPTURE FAILED: {bad} of {len(s.parts)} part(s) damaged (see above)")
        return "error", f"{bad} of {len(s.parts)} part(s) damaged", lines + ["See the terminal for how to recover."]
    if n:
        banner(YEL, f"Recording was interrupted {n} time(s) and resumed", events)
        return "warn", "Recording saved, with gaps", [f"Interrupted {n} time(s); each gap starts a new file."] + lines
    return "ok", "Recording saved", lines


def new_recording_path(out_dir):
    """OBS's default naming, e.g. '2026-11-17 09-07-35.mkv'; never overwrites."""
    stem = f"{datetime.now():%Y-%m-%d %H-%M-%S}"
    path, n = out_dir / f"{stem}.mkv", 2
    while path.exists():
        path, n = out_dir / f"{stem} ({n}).mkv", n + 1
    return path
