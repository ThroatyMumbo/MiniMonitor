"""The ffmpeg that reads the dongle and stream-copies it to the recording, the preview and the signal check."""

import os
import signal
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from .common import AUDIO_SRC, BOLD, FFMPEG, RST, SAMPLE_MARK, VIDEO_DEV, YEL, log
from .config import PICTURE_DEFAULT
from .system import spawn

STARTUP_TIMEOUT = 10.0          # seconds to wait for a part's first frame
SAMPLE_W, SAMPLE_H, SAMPLE_FPS = 90, 60, 4   # luma samples for SignalWatch (decoded from every Nth packet)
NO_SIGNAL_AFTER = 1.0           # seconds of flat frames before "No signal"
GAP_FRAMES = 2.5                # frame periods between captured frames that count as a gap (some went missing)
# Raw levels of flat frames, before brightness/contrast (out = raw * contrast / 128 + brightness):
NO_SIGNAL_RAW = 16              # nothing on the input
BLACK_RAW = 2                   # real black on composite (SNES 0-2 crush to this, noise-free)

# The panel shows 59.88 fps and mpv never drops, so ~60 fps in would back up.
# Preview only: drop 1 packet in 6 for the first 5 s (clears mpv's startup backlog), then 1 in 150 (~59.6 fps).
PANEL_HZ = 59.88
PREVIEW_THIN = "noise=drop='if(lt(n,300),not(mod(n,6)),not(mod(n,150)))'"

BENIGN = ("Last message repeated", "Guessed Channel Layout", "Some buffers are still owned", "VIDIOC_QBUF",
          "Overriding aspect ratio with stream copy", "deprecated pixel format used",
          "EOI missing, emulating",  # the first MJPEG frame often arrives cut off
          "FIFO queue full")  # a dropping output's reader (mpv, sample decoder) fell behind: by design
FATAL = ("No such device", "Error during demuxing")  # ffmpeg keeps running after these

# Exactly one SIGINT for ffmpeg (a second skips finalizing); the shell ignores INT so the app can signal the group.
FFMPEG_GUARD = 'trap "" INT; setpriv --pdeathsig=INT -- "$@" & wait $!'


def dropping(fmt, queue):
    """Fifo muxer: a slow reader loses packets instead of stalling the capture (and with it the recording)."""
    return ["-f", "fifo", "-fifo_format", fmt, "-drop_pkts_on_overflow", "1", "-attempt_recovery", "0",
            "-queue_size", str(queue)]


class Progress:
    """Parses ffmpeg -progress output in a background thread."""

    def __init__(self, fd):
        self.frame = 0
        self.out_time = 0.0
        self.last_advance = None  # monotonic time the frame count last went up
        self._f = os.fdopen(fd, "r")
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        block = {}
        for line in self._f:
            key, _, val = line.strip().partition("=")
            block[key] = val
            if key != "progress":
                continue
            try:
                frame = int(block.get("frame", self.frame))
                us = block.get("out_time_us", "N/A")
                if us != "N/A":
                    self.out_time = int(us) / 1e6
            except ValueError:
                frame = self.frame
            if frame > self.frame:
                self.frame = frame
                self.last_advance = time.monotonic()
            block = {}


class SignalWatch:
    """No signal is perfectly flat, as is composite black but lower (tools/flat_level.py); flat counts above the midpoint."""

    def __init__(self, fd):
        self.flat_since = None
        self.set_picture(PICTURE_DEFAULT)
        self._f = os.fdopen(fd, "rb")
        threading.Thread(target=self._run, daemon=True).start()

    def set_picture(self, values):
        """Recompute the midpoint for these brightness/contrast values."""
        out = lambda raw: max(0, min(255, raw * values["contrast"] / 128 + values["brightness"]))
        self.threshold = (out(BLACK_RAW) + out(NO_SIGNAL_RAW)) / 2

    def _run(self):
        n = SAMPLE_W * SAMPLE_H
        while len(chunk := self._f.read(n)) == n:
            flat = chunk[0] > self.threshold and chunk.count(chunk[0]) == n
            if not flat:
                self.flat_since = None
            elif self.flat_since is None:
                self.flat_since = time.monotonic()

    @property
    def no_signal(self):
        since = self.flat_since
        return since is not None and time.monotonic() - since >= NO_SIGNAL_AFTER


class GapWatch:
    """Reads per-frame timestamps (ffmpeg framecrc) and queues (position s, gap s) whenever frames go missing."""

    def __init__(self, fd, fps):
        self.min_gap = GAP_FRAMES / fps
        self.gaps = deque()
        self._f = os.fdopen(fd, "r")
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        tb, last = 1e-6, None
        for line in self._f:
            if line.startswith("#tb 0:"):
                num, _, den = line.split(":")[1].strip().partition("/")
                tb = int(num) / int(den)
            elif not line.startswith("#"):
                try:
                    pts = int(line.split(",")[1]) * tb
                except (IndexError, ValueError):
                    continue
                if last is not None and pts - last >= self.min_gap:
                    self.gaps.append((last, pts - last))
                last = pts


def tail_stderr(stream, keep, fatal, benign):
    for raw in stream:
        line = raw.decode(errors="replace").rstrip()
        if line and not any(b in line for b in benign):
            keep.append(line)
            log(f"{YEL}ffmpeg: {line}{RST}")
            if any(f in line for f in FATAL):
                fatal.append(line)


@dataclass
class PartResult:
    path: Path | None
    reason: str = ""
    got_frames: bool = False
    dropped: int = 0
    err_tail: list = field(default_factory=list)


class Feed:
    """One ffmpeg feeding the preview FIFO, and recording one part when given a path."""

    def __init__(self, fifo, size, fps, pal, stall_timeout, path=None, part_no=0, mono=False):
        self.fifo, self.fps, self.stall_timeout = fifo, fps, stall_timeout
        self.path, self.part_no = path, part_no
        self.recording = path is not None
        self.mono = mono
        self.announced = False      # app has reacted to the first frames
        self.warned_deficit = 0
        self.signal_lost = False    # app has reacted to "no signal"
        self.lag_step = 0           # preview lag the app last logged, in LAG_STEPs
        prog_r, prog_w = os.pipe()
        jpeg_r, jpeg_w = os.pipe()      # every Nth MJPEG packet -> sample decoder
        sample_r, sample_w = os.pipe()  # sample decoder -> SignalWatch
        gap_r, gap_w = os.pipe()
        cmd = [
            FFMPEG, "-hide_banner", "-nostdin", "-y", "-loglevel", "warning", "-nostats",
            "-progress", f"pipe:{prog_w}", "-stats_period", "0.5",
            # MJPEG: the only format with every field (60/50 fps), and lower latency than YUYV.
            "-thread_queue_size", "512", "-f", "v4l2", "-input_format", "mjpeg",
            "-video_size", size, "-framerate", str(fps), "-ts", "mono2abs", "-i", VIDEO_DEV,
        ]
        if self.recording:
            cmd += [
                "-thread_queue_size", "512", "-f", "pulse", "-i", AUDIO_SRC,
                "-map", "0:v", "-map", "1:a", "-c:v", "copy",  # stored as received
                "-aspect", "4:3", "-color_range", "pc",
                *(["-colorspace", "bt470bg", "-color_primaries", "bt470bg"] if pal else
                  ["-colorspace", "smpte170m", "-color_primaries", "smpte170m"]),
                "-color_trc", "smpte170m",
                *(["-af", "pan=mono|c0=c0"] if mono else []),
                "-c:a", "flac",
                "-cluster_time_limit", "1000", "-flush_packets", "1",  # a crash loses ~1s at most
                "-thread_queue_size", "1024", str(path),  # ~17 s of packets: slow card writes don't stall capture
            ]
        # ffmpeg decodes nothing: mpv and the sample decoder do, each behind a dropping fifo.
        n = 1 if self.recording else 0
        # Video only, so the muxer never holds frames back for interleaving.
        cmd += ["-map", "0:v", "-c:v", "copy", *(["-bsf:v", PREVIEW_THIN] if fps > PANEL_HZ else []),
                *dropping("nut", 15), fifo]
        cmd += ["-map", "0:v", "-c:v", "copy", "-bsf:v", f"noise=drop='mod(n,{max(1, round(fps / SAMPLE_FPS))})'",
                *dropping("mjpeg", 4), f"pipe:{jpeg_w}"]
        # Every frame's timestamp (same zero as the recording) for GapWatch.
        cmd += ["-map", "0:v", "-c:v", "copy", "-f", "framecrc", f"pipe:{gap_w}"]
        # The preview and sample outputs' errors (a reader went away) don't matter.
        benign = BENIGN + tuple(f"{k}{i}{sep}" for i in (n, n + 1) for k, sep in (("out#", "/"), ("ost#", ":")))

        # Own process group, so Ctrl+C reaches only the app, which stops ffmpeg in order.
        self.ff = spawn(["sh", "-c", FFMPEG_GUARD, "sh", *cmd], "KILL", stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE, pass_fds=(prog_w, jpeg_w, gap_w), process_group=0)
        # Unaveraged luma samples; exits at EOF when the main ffmpeg does.
        self.sampler = spawn([FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error", "-f", "mjpeg", "-i", "pipe:0",
                              "-vf", f"scale={SAMPLE_W}:{SAMPLE_H}:flags=neighbor,format=gray", "-fps_mode", "passthrough",
                              "-metadata", f"comment={SAMPLE_MARK}", "-f", "rawvideo", "pipe:1"],
                             "KILL", stdin=jpeg_r, stdout=sample_w, stderr=subprocess.DEVNULL, process_group=0)
        for fd in (prog_w, jpeg_w, jpeg_r, sample_w, gap_w):
            os.close(fd)
        self.progress = Progress(prog_r)
        self.signal = SignalWatch(sample_r)
        self.gap_watch = GapWatch(gap_r, fps)
        self.err_tail = deque(maxlen=10)
        self.fatal = []
        threading.Thread(target=tail_stderr, args=(self.ff.stderr, self.err_tail, self.fatal, benign),
                         daemon=True).start()
        self.started = time.monotonic()
        self.signal_since = self.started  # when signal_lost last changed

    @property
    def got_frames(self):
        return self.progress.last_advance is not None

    def deficit(self):
        """Frames missing vs. exactly fps; under ~1% is the source's clock (59.94/60.06), real drops are 3-10%."""
        expected = self.progress.out_time * self.fps
        deficit = int(expected) - self.progress.frame
        return deficit if deficit > max(self.fps // 2, expected * 0.01) else 0

    def _signal(self, sig):
        try:
            os.killpg(self.ff.pid, sig)
        except ProcessLookupError:
            pass

    def finish(self, timeout):
        """Ask ffmpeg to finalize; kill it if it doesn't."""
        if self.ff.poll() is None:
            self._signal(signal.SIGINT)
            try:
                self.ff.wait(timeout)
            except subprocess.TimeoutExpired:
                self._signal(signal.SIGKILL)
                self.ff.wait()
        try:
            self.sampler.wait(2)
        except subprocess.TimeoutExpired:
            self.sampler.kill()
            self.sampler.wait()
        # If ffmpeg died before opening the FIFO, mpv is stuck opening it: give it an EOF.
        try:
            os.close(os.open(self.fifo, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass

    def stop(self, timeout=15):
        self.finish(timeout)
        return PartResult(self.path, "", self.got_frames, self.deficit(), list(self.err_tail))

    def _lost(self, reason):
        self.finish(timeout=5)
        return PartResult(self.path, reason, self.got_frames, self.deficit(), list(self.err_tail))

    def poll(self):
        """Returns a PartResult once the capture has been lost."""
        now = time.monotonic()
        if self.ff.poll() is not None:
            return self._lost(f"ffmpeg exited unexpectedly (code {self.ff.returncode})")
        if not os.path.exists(VIDEO_DEV):
            return self._lost("capture device disconnected")
        if self.fatal:
            return self._lost(f"capture device stopped responding ({self.fatal[0]})")
        last = self.progress.last_advance
        if last is None:
            if now - self.started > STARTUP_TIMEOUT:
                return self._lost(f"no video frames within {STARTUP_TIMEOUT:.0f}s of starting")
            return None
        if now - last > self.stall_timeout:
            return self._lost(f"no new video frames for {self.stall_timeout:.0f}s")
        if self.recording:
            deficit = self.deficit()
            if now - last < 1.0 and deficit > self.warned_deficit + self.fps * 5:
                log(f"{YEL}{BOLD}WARNING: ~{deficit} video frames dropped so far in part {self.part_no}{RST}")
                self.warned_deficit = deficit
        return None
