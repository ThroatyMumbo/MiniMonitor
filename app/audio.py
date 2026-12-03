"""Audio monitor, PipeWire volumes, level meter and mono/stereo detection."""

import array
import json
import math
import queue
import subprocess
import threading
import time

from .common import AUDIO_SRC, MONITOR_NODE
from .system import spawn


class AudioMonitor:
    """pw-loopback from the dongle to the default output while frames are coming in."""

    LATENCY_MS = 20

    def __init__(self):
        self.proc = None
        self.last_start = 0.0

    def start(self, mono=False):
        if self.proc and self.proc.poll() is None:
            return
        self.last_start = time.monotonic()
        if mono:  # left channel only, unmixed
            layout = ["-c", "1", "-m", "[ MONO ]",
                      "-i", f"{{ node.name = {MONITOR_NODE}-in audio.position = [ FL ] stream.dont-remix = true }}",
                      "-o", f"{{ node.name = {MONITOR_NODE} audio.position = [ MONO ] }}"]
        else:
            layout = ["-i", f"{{ node.name = {MONITOR_NODE}-in }}", "-o", f"{{ node.name = {MONITOR_NODE} }}"]
        self.proc = spawn(["pw-loopback", "-C", AUDIO_SRC, "-l", str(self.LATENCY_MS), *layout], "TERM",
                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          process_group=0)

    def died(self):
        return self.proc is not None and self.proc.poll() is not None

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()
        self.proc = None


def set_node_volume(name, percent):
    """By node name (wpctl only takes ids). Returns None, "missing" or an error."""
    try:
        r = subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=5)
        node = next((o["id"] for o in json.loads(r.stdout or "[]")
                     if ((o.get("info") or {}).get("props") or {}).get("node.name") == name), None)
        if node is None:
            return "missing"
        r = subprocess.run(["wpctl", "set-volume", str(node), f"{percent / 100:.2f}"],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as e:
        return str(e)
    if r.returncode != 0:  # stderr also carries harmless RTKit warnings
        lines = [l for l in r.stderr.splitlines() if l.strip() and "mod.rt" not in l]
        return lines[-1] if lines else f"wpctl exit {r.returncode}"
    return None


class VolumeSetter:
    """Sets volumes off the main thread; newest value per node wins, missing nodes are retried until a deadline."""

    def __init__(self):
        self.pending = {}           # node -> (percent, retry until)
        self.cond = threading.Condition()
        self.errors = queue.Queue()
        threading.Thread(target=self._run, daemon=True).start()

    def set(self, node, percent, wait=3.0):
        with self.cond:
            self.pending[node] = (percent, time.monotonic() + wait)
            self.cond.notify()

    def _run(self):
        while True:
            with self.cond:
                while not self.pending:
                    self.cond.wait()
                node = next(iter(self.pending))
                percent, deadline = self.pending.pop(node)
            err = set_node_volume(node, percent)
            if err == "missing" and time.monotonic() < deadline:
                time.sleep(0.2)
                with self.cond:
                    self.pending.setdefault(node, (percent, deadline))  # unless a newer value came
            elif err:
                self.errors.put((node, err))


class InputDetector:
    """Auto input: stereo once the right channel has sound, mono after seconds of left-only sound; once per console."""

    SOUND_DB = -40          # a channel is playing something
    RIGHT_DB = -60          # sound on the right (unplugged is noise at -77..-84 dBFS)...
    LEAK_DB = 45            # ...and not the left leaking in (~60 dB down)
    RIGHT_BLOCKS = 3        # in a row, so a click doesn't count
    MONO_AFTER = 5.0        # seconds of left-only sound; wrongly picking mono loses the right channel

    def __init__(self):
        self.lock = threading.Lock()
        self.volume = 100   # recording volume, percent
        self.reset()

    def reset(self):
        with self.lock:
            self.layout = None      # "stereo", "mono" or None
            self.right_run = 0
            self.left_only = 0.0

    def add(self, left_db, right_db, seconds):
        if self.volume <= 0 or self.layout is not None:
            return
        gain = 60 * math.log10(self.volume / 100)  # wpctl's cubic volume
        left, right = left_db - gain, right_db - gain
        with self.lock:
            if right > self.RIGHT_DB and right > left - self.LEAK_DB:
                self.right_run += 1
                self.left_only = 0.0
                if self.right_run >= self.RIGHT_BLOCKS:
                    self.layout = "stereo"
                return
            self.right_run = 0
            if left > self.SOUND_DB:
                self.left_only += seconds
                if self.left_only >= self.MONO_AFTER:
                    self.layout = "mono"


class AudioMeter:
    """Peak levels after the source volume (what gets recorded); also feeds the detector."""

    BLOCK = 2400                    # 50 ms at 48 kHz
    HOLD, CLIP_HOLD = 1.5, 2.0      # seconds the peak tick and CLIP stay up
    CLIP = 32767 * 10 ** (-0.5 / 20)
    SETTLE = 2.5                    # ignore the start-up thump for detection

    def __init__(self, detector=None):
        self.proc = None
        self.detector = detector
        self.started = 0.0
        self.lock = threading.Lock()
        self._reset()

    def _reset(self):
        self.peak = [0, 0]          # since the last snapshot
        self.hold = [0, 0]
        self.hold_at = [0.0, 0.0]
        self.clip_at = -1e9

    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def start(self):
        if self.running():
            return
        self.stop()
        self.started = time.monotonic()
        self.proc = spawn(["pw-record", "--target", AUDIO_SRC, "--format", "s16", "--rate", "48000",
                           "--channels", "2", "--latency", "50ms", "--raw", "-"], "TERM",
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          process_group=0)
        threading.Thread(target=self._read, args=(self.proc,), daemon=True).start()

    def stop(self):
        if self.proc:
            if self.proc.poll() is None:
                self.proc.kill()
            self.proc.wait()
            self.proc.stdout.close()
            self.proc = None
        with self.lock:
            self._reset()

    def _read(self, proc):
        try:
            while True:
                data = proc.stdout.read(self.BLOCK * 4)
                if len(data) < 4:
                    return
                a = array.array("h")
                a.frombytes(data[:len(data) // 4 * 4])
                now = time.monotonic()
                peaks, raw = [], 0
                for x in (a[0::2], a[1::2]):
                    # Around the DC offset: an empty right input reads ~-58 dBFS of DC.
                    hi, lo = max(x), min(x)
                    mean = sum(x) / len(x)
                    peaks.append(max(hi - mean, mean - lo))
                    raw = max(raw, hi, -lo)
                self.add(*peaks, now=now, raw=raw)
                if self.detector and now - self.started >= self.SETTLE:
                    self.detector.add(self.db(peaks[0]), self.db(peaks[1]), len(a) / 2 / 48000)
        except (OSError, ValueError):  # stopped
            return

    def add(self, left, right, now=None, raw=None):
        """raw (largest sample, DC included) decides clipping."""
        now = time.monotonic() if now is None else now
        with self.lock:
            for c, p in enumerate((abs(left), abs(right))):
                self.peak[c] = max(self.peak[c], p)
                if p >= self.hold[c] or now - self.hold_at[c] > self.HOLD:
                    self.hold[c], self.hold_at[c] = p, now
            if (max(abs(left), abs(right)) if raw is None else raw) >= self.CLIP:
                self.clip_at = now

    @staticmethod
    def db(sample):
        return 20 * math.log10(sample / 32768) if sample > 0 else -200.0

    def snapshot(self, now=None):
        """(level dBFS per channel since last call, peak-hold dBFS per channel, clipping)."""
        now = time.monotonic() if now is None else now
        with self.lock:
            level = [self.db(p) for p in self.peak]
            self.peak = [0, 0]
            return level, [self.db(h) for h in self.hold], now - self.clip_at < self.CLIP_HOLD
