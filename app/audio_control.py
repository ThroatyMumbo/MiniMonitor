"""Audio settings driving the monitor, level meter, input detector and volumes."""

import queue

from .audio import AudioMeter, AudioMonitor, InputDetector, VolumeSetter
from .common import AUDIO_SRC, BOLD, MONITOR_NODE, RED, RST, YEL, bell, log
from .config import load_audio_config, save_audio_config

SILENT = ([-200.0, -200.0], [-200.0, -200.0], False)


class AudioController:
    """toast(level, lines, seconds) shows a message; feeds are passed in, never kept."""

    def __init__(self, path, toast):
        self.path, self.toast = path, toast
        self.settings = load_audio_config(path)
        self.monitor = AudioMonitor()
        self.volumes = VolumeSetter()
        self.detector = InputDetector()
        self.meter = AudioMeter(self.detector)
        self.levels = SILENT        # meter snapshot for the screen, taken each update
        self.detected = None        # last layout logged
        self.monitor_mono = False   # layout the monitor was started with

    def input_mono(self):
        """Auto records stereo until it knows: a dead right channel can be fixed later, a lost one can't."""
        return self.settings["input"] == "mono" or (
            self.settings["input"] == "auto" and self.detector.layout == "mono")

    def monitor_wants_mono(self):
        """Auto keeps the current layout while the detector doesn't know (no blip at every power cycle)."""
        if self.settings["input"] != "auto":
            return self.settings["input"] == "mono"
        return self.monitor_mono if self.detector.layout is None else self.detector.layout == "mono"

    def feed_starting(self, recording):
        """Returns whether to record mono."""
        self.volumes.set(AUDIO_SRC, self.settings["record_volume"])  # WirePlumber restores its own
        mono = self.input_mono()
        if recording and self.settings["input"] == "auto":
            log(f"Audio input (auto): {'mono' if mono else 'stereo'}"
                + ("" if self.detector.layout else ", nothing heard yet"))
        return mono

    def start_monitor(self):
        self.monitor_mono = self.monitor_wants_mono()
        self.monitor.start(self.monitor_mono)
        self.volumes.set(MONITOR_NODE, self.settings["playback_volume"])

    def keep_monitor(self, now):
        """While frames arrive: start the monitor, or restart it if it died."""
        if self.monitor.proc is None:
            self.start_monitor()
        elif self.monitor.died() and now - self.monitor.last_start > 5:
            log(f"{YEL}{BOLD}WARNING: audio monitor (pw-loopback) stopped; restarting it. "
                f"The recording is not affected.{RST}")
            bell()
            self.start_monitor()

    def stop(self):
        self.monitor.stop()
        self.meter.stop()

    def set(self, values, capturing):
        """capturing: the source exists, so its volume can be set now (otherwise when the feed starts)."""
        old, self.settings = self.settings, values
        if values == old:
            return
        if values["record_volume"] != old["record_volume"] and capturing:
            self.volumes.set(AUDIO_SRC, values["record_volume"])
        if values["playback_volume"] != old["playback_volume"] and self.monitor.proc:
            self.volumes.set(MONITOR_NODE, values["playback_volume"])
        if values["input"] != old["input"] and self.monitor.proc and self.monitor_wants_mono() != self.monitor_mono:
            self.monitor.stop()  # keep_monitor restarts it with the new layout
        err = save_audio_config(self.path, values)
        if err:
            log(f"{RED}Couldn't save audio settings to {self.path}: {err}{RST}")
            self.toast("warn", [f"Couldn't save audio settings: {err}"])

    def auto_layout(self, recording, feed):
        """For the Audio page: the recording's layout while recording, else the detector's."""
        if self.settings["input"] != "auto":
            return None
        if recording:
            return ("mono" if feed.mono else "stereo") if feed else None
        return self.detector.layout

    def detecting(self, feed):
        """Auto is listening: there's a picture and it hasn't decided yet."""
        return (self.settings["input"] == "auto" and self.detector.layout is None
                and feed is not None and feed.got_frames and not feed.signal_lost)

    def update(self, feed, recording, page_open):
        """Meter runs while the Audio page is open (with frames) or Auto is listening."""
        self.detector.volume = self.settings["record_volume"]
        if self.detecting(feed) or (page_open and feed is not None and feed.got_frames):
            self.meter.start()
        elif self.meter.proc:
            self.meter.stop()
        self.levels = self.meter.snapshot() if self.meter.proc else SILENT  # also keeps peaks from piling up
        self.follow_detector(feed if recording else None)
        self.report_volume_errors()

    def follow_detector(self, recording_feed):
        layout = self.detector.layout
        if layout != self.detected:
            self.detected = layout
            if layout and self.settings["input"] == "auto":
                log(f"Audio input (auto): {layout} detected")
                later = recording_feed is not None and recording_feed.mono != (layout == "mono")
                self.toast("ok", [f"Audio input: {layout.capitalize()}" + (" (next recording)" if later else "")], 3)
        if self.monitor.proc and self.monitor_wants_mono() != self.monitor_mono:
            self.monitor.stop()  # keep_monitor restarts it with the new layout

    def report_volume_errors(self):
        while True:
            try:
                node, err = self.volumes.errors.get_nowait()
            except queue.Empty:
                return
            what = "playback" if node == MONITOR_NODE else "recording"
            log(f"{RED}Couldn't set the {what} volume: {err}{RST}")
            if err != "missing":  # a vanished node is reported by the feed
                self.toast("warn", [f"Couldn't set the {what} volume."])
