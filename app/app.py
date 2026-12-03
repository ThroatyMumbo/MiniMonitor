import os
import queue
import subprocess
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from .app_screen import ScreenMixin
from .app_settings import SettingsMixin
from .audio_control import AudioController
from .common import BOLD, EXIT_DESKTOP, GRN, H, RED, RST, W, YEL, banner, bell, fmt_hms, log, wrap, write_err
from .config import VOLUME_KEY_STEP, VOLUME_OSD_SECONDS, clamp_volume, load_picture_config
from .feed import Feed
from .preview import Preview
from .recording import Session, new_recording_path, session_report, verify
from .system import device_present, usb_enumeration_failed
from .upload_control import UploadController

MAX_FAILED_STARTS = 5        # parts in a row that never produced a frame
REPLUG_HINT_AFTER = 15.0     # seconds missing before asking for a replug
PREVIEW_CRASH_LIMIT = 3      # mpv crashes within PREVIEW_CRASH_WINDOW before giving up
PREVIEW_CRASH_WINDOW = 60.0
LAG_QUERY_EVERY = 2.0        # seconds between preview lag checks
LAG_STEP = 0.25              # log each time the preview lag crosses another multiple of this

KEY_ACTIONS = {"r": "record", "s": "stop", "u": "upload", "q": "exit", "p": "shutdown", "m": "settings"}

stop_requested = threading.Event()


class App(SettingsMixin, ScreenMixin):
    """States: IDLE, RECORDING, RECOVERING (between parts), WAITING (no device), SHUTDOWN; sessions span the middle three."""

    def __init__(self, args, console, out_dir, tmp, events, mpv_args):
        self.args, self.console, self.out_dir, self.tmp = args, console, out_dir, tmp
        self.under_kiosk = console and os.environ.get("CAPTURE_KIOSK") == "1"
        self.events, self.mpv_args = events, mpv_args
        self.size, self.fps = ("720x576", 50) if args.pal else ("720x480", 60)
        self.state = "STARTING"
        self.session = None
        self.feed = None
        self.feed_no = 0
        self.preview = None
        self.preview_no = 0
        self.preview_crashes = deque()
        self.dialog = None
        self.toast = None
        self.volume_osd_until = 0.0
        self.lost_reason = ""
        self.resume_at = 0.0
        self.idle_failures = 0
        self.wait = {}
        self.free_bytes, self.free_next = None, 0.0
        self.last_overlay = None
        self.exit_code = None
        self.last_status = ""       # terminal status line
        self.lag_query_at = 0.0
        self.picture_settings = load_picture_config(args.picture_config)
        self.audio = AudioController(args.audio_config, self.show_toast)
        self.uploads = UploadController(args.upload_config, out_dir, self.show_toast, self.show_dialog)
        self.settings_page = None   # None, "menu", "video", "audio" or "upload"
        self.settings_row = 0
        self.picture_control = 0    # the slider Custom shows
        self.editing = None         # {"field", "text"} of the Upload field being typed into
        self.last_input = time.monotonic()
        self.force_hidden = False   # hidden with H
        self.ui_shown = True
        self.shown_at = 0.0

    def run(self):
        self.start_preview()
        self.go_idle()
        while True:
            try:
                ev = self.events.get(timeout=0.1)
                while True:
                    self.handle(ev)
                    ev = self.events.get_nowait()
            except queue.Empty:
                pass
            if stop_requested.is_set() and self.exit_code is None:
                self.quit(0)
            if self.exit_code is not None:
                return self.exit_code
            self.tick()
            if self.exit_code is not None:
                return self.exit_code
            self.draw()

    def tick(self):
        if self.preview.exited():
            self.preview_crashed()
            return
        now = time.monotonic()
        if self.toast and now > self.toast.until:
            self.toast = None
        self.uploads.poll()
        if self.feed:
            feed = self.feed
            r = feed.poll()
            if r is None:
                self.feed_running(feed, now)
                self.terminal_status(feed)
            elif feed.recording:
                self.part_lost(r)
            else:
                self.idle_lost(r)
        elif self.state == "WAITING":
            self.tick_waiting(now)
        elif self.state == "RECOVERING" and now >= self.resume_at:
            self.resume_session()
        elif self.state == "IDLE" and now >= self.resume_at:
            self.go_idle()
        self.update_audio()

    def update_audio(self):
        self.audio.update(self.feed, self.session is not None, self.settings_page == "audio")

    def cleanup(self):
        """Also runs after an unexpected error."""
        try:
            if self.session:
                self.end_session(then_idle=False)
        finally:
            self.stop_feed(5)
            self.audio.stop()
            self.uploads.stop()
            if self.preview:
                self.preview.close()

    def start_preview(self):
        self.preview_no += 1
        self.preview = Preview(self.mpv_args, self.tmp / f"mpv{self.preview_no}.sock", self.events)
        self.last_overlay = None  # the new connection has no overlay yet

    def start_feed(self, path=None, part_no=0):
        self.feed_no += 1
        fifo = str(self.tmp / f"feed{self.feed_no}.nut")
        os.mkfifo(fifo)
        self.apply_picture()  # the dongle may have reset its controls
        mono = self.audio.feed_starting(recording=path is not None)
        self.feed = Feed(fifo, self.size, self.fps, self.args.pal, self.args.stall_timeout, path, part_no, mono=mono)
        self.feed.signal.set_picture(self.picture)
        self.preview.play(fifo)

    def drop_feed(self):
        """Forget the finished feed and blank the picture."""
        self.audio.monitor.stop()
        if self.preview:
            self.preview.stop_video()
        if self.feed:
            Path(self.feed.fifo).unlink(missing_ok=True)
            self.feed = None

    def stop_feed(self, timeout=15):
        if not self.feed:
            return None
        r = self.feed.stop(timeout)
        self.drop_feed()
        return r

    def feed_running(self, feed, now):
        if not feed.got_frames:
            return
        self.audio.keep_monitor(now)
        if not feed.announced:
            feed.announced = True
            if not feed.recording:
                self.idle_failures = 0
            elif feed.part_no > 1:
                log(f"{GRN}{BOLD}Recording resumed: {feed.path}{RST}")
                self.show_toast("ok", [f"Recording resumed (part {feed.part_no})"])
        if feed.signal.no_signal != feed.signal_lost:
            feed.signal_lost = not feed.signal_lost
            feed.signal_since = now
            if feed.signal_lost:  # maybe a different console next
                self.audio.detector.reset()
            log(f"{YEL}No signal on the capture input{RST}" if feed.signal_lost
                else f"{GRN}Signal back on the capture input{RST}")
        self.watch_lag(feed, now)
        while feed.gap_watch.gaps:
            pos, gap = feed.gap_watch.gaps.popleft()
            where = f"part {feed.part_no} at {fmt_hms(int(pos))}.{int(pos % 1 * 1000):03d}" if feed.recording else "preview"
            log(f"{YEL}{datetime.now():%H:%M:%S} Video gap {gap * 1000:.0f} ms ({where}){RST}")

    def watch_lag(self, feed, now):
        """Logs the preview falling behind (or catching up) in LAG_STEP steps."""
        if now >= self.lag_query_at:
            self.lag_query_at = now + LAG_QUERY_EVERY
            self.preview.query_lag()
        lag = self.preview.lag
        # Half a step of hysteresis on the way down, so jitter at a boundary doesn't repeat the message.
        if lag >= (feed.lag_step + 1) * LAG_STEP or lag < (feed.lag_step - 0.5) * LAG_STEP:
            feed.lag_step = int(lag / LAG_STEP)
            state = "no signal" if feed.signal_lost else "signal"
            log(f"{YEL if feed.lag_step else GRN}{datetime.now():%H:%M:%S} Preview lag {lag:.2f} s "
                f"({state} for {fmt_hms(int(now - feed.signal_since))}){RST}")

    def terminal_status(self, feed):
        if not feed.got_frames:
            return
        if feed.recording:
            status = (f"{RED}●{RST} REC part {feed.part_no}  {fmt_hms(int(feed.progress.out_time))}"
                      f"  frames {feed.progress.frame}  dropped ~{feed.deficit()}")
        else:
            status = f"○ idle, NOT recording  frames {feed.progress.frame}"
        status += f"  lag {self.preview.lag:.1f}s"
        if status != self.last_status:
            self.last_status = status
            write_err(f"\r\033[K{status}")

    def no_signal(self):
        return self.feed is not None and self.feed.got_frames and self.feed.signal_lost

    def preview_crashed(self):
        log(f"{RED}{BOLD}Preview (mpv) exited unexpectedly (code {self.preview.proc.returncode}); "
            f"restarting it.{RST}")
        bell()
        now = time.monotonic()
        self.preview_crashes.append(now)
        while now - self.preview_crashes[0] > PREVIEW_CRASH_WINDOW:
            self.preview_crashes.popleft()
        # Finalize the part first; its preview pipe is broken, so the next part gets a new one.
        r = self.stop_feed(15)
        self.preview.close()
        if self.session and r is not None:
            self.add_part(r)
            stamp = datetime.now().strftime("%H:%M:%S")
            self.session.interruptions.append((stamp, "preview (mpv) crashed and was restarted"))
            self.session.resumed = False
            banner(YEL, f"RECORDING INTERRUPTED at {stamp}: the preview (mpv) crashed",
                   ([f"Saved so far: {r.path}"] if r.got_frames else [])
                   + ["Restarting the preview; recording continues in a new part."])
        if len(self.preview_crashes) >= PREVIEW_CRASH_LIMIT:
            if self.session:
                self.session.failure = (f"the preview (mpv) crashed {len(self.preview_crashes)} times "
                                        f"within a minute", [])
                self.end_session(then_idle=False)
            banner(RED, "CAPTURE FAILED: the preview (mpv) keeps crashing")
            self.exit_code = 1
            return
        self.start_preview()
        if self.session and self.state == "RECORDING":
            self.resume_session()
        elif self.state == "IDLE":
            self.go_idle()

    def go_idle(self):
        if self.feed:
            self.stop_feed(5)
        if not device_present():
            self.enter_waiting()
            return
        self.state = "IDLE"
        self.start_feed()

    def idle_lost(self, r):
        self.drop_feed()
        self.lost_reason = r.reason
        log(f"{YEL}Preview stopped: {r.reason}{RST}")
        if not device_present():
            self.enter_waiting()
            return
        self.idle_failures += 1
        self.resume_at = time.monotonic() + min(1 + self.idle_failures * 2, 8)

    def enter_waiting(self):
        if self.state == "WAITING":
            return
        log(f"{YEL}Waiting for the capture device to {'re' if self.session else ''}connect...{RST}")
        self.state = "WAITING"
        self.wait = {"since": time.monotonic(), "since_epoch": time.time() - 5, "hint": "",
                     "next_usb_check": 0.0, "next_poll": 0.0, "settle_until": None}

    def tick_waiting(self, now):
        w = self.wait
        if w["settle_until"] is not None:
            if now >= w["settle_until"]:
                w["settle_until"] = None
                if self.session:
                    self.resume_session()
                else:
                    self.go_idle()
            return
        if now < w["next_poll"]:
            return
        w["next_poll"] = now + 0.5
        if device_present():
            log(f"{GRN}Capture device detected.{RST}")
            w["settle_until"] = now + 1.0  # let the device and PipeWire settle
            return
        if not w["hint"] and now >= w["next_usb_check"]:
            w["next_usb_check"] = now + 2
            failed = usb_enumeration_failed(w["since_epoch"])
            if failed or now - w["since"] > REPLUG_HINT_AFTER:
                w["hint"] = ("The kernel couldn't re-initialize it (USB error)." if failed
                             else f"It has been missing for {REPLUG_HINT_AFTER:.0f}s.")
                banner(RED, "CAPTURE DEVICE DID NOT RECONNECT" if self.session else "CAPTURE DEVICE NOT FOUND",
                       [f"Reason: {w['hint']}", "Unplug the capture dongle and plug it back in firmly.",
                        "Recording will resume automatically once it is detected." if self.session
                        else "The preview will start once it is detected."])

    def start_session(self):
        if self.settings_page == "upload":
            self.open_settings("menu")
        self.stop_feed(5)
        self.session = Session()
        self.start_part()

    def start_part(self):
        s = self.session
        s.part_no += 1
        path = new_recording_path(self.out_dir)
        if s.part_no == 1:
            log(f"{GRN}Recording to {path}{RST}")
        self.state = "RECORDING"
        self.start_feed(path, s.part_no)

    def resume_session(self):
        if device_present():
            self.start_part()
        else:
            self.enter_waiting()

    def add_part(self, r):
        s = self.session
        if r.got_frames:
            s.resumed = True
            ok, summary = verify(r.path)
            s.parts.append((r.path, ok, summary, r.dropped))
        else:
            r.path.unlink(missing_ok=True)

    def part_lost(self, r):
        self.drop_feed()
        s = self.session
        self.add_part(r)
        stamp = datetime.now().strftime("%H:%M:%S")
        s.interruptions.append((stamp, r.reason))
        s.resumed = False
        s.failed_starts = 0 if r.got_frames else s.failed_starts + 1
        self.lost_reason = r.reason
        banner(YEL, f"RECORDING INTERRUPTED at {stamp}: {r.reason}",
               ([f"Saved so far: {r.path}"] if r.got_frames else [])
               + [f"ffmpeg: {l}" for l in r.err_tail[-3:]]
               + ["Reconnecting automatically..."])
        if s.failed_starts >= MAX_FAILED_STARTS:
            s.failure = (f"could not restart recording after {s.failed_starts} attempts "
                         f"(device is present but not delivering video)", r.err_tail)
            self.end_session()
            return
        self.resume_at = time.monotonic() + min(1 + s.failed_starts * 2, 8)
        self.state = "RECOVERING"

    def end_session(self, then_idle=True):
        s = self.session
        if self.feed and self.feed.recording:
            self.add_part(self.stop_feed(15))
        self.session = None
        level, title, lines = session_report(s)
        if level == "ok":
            self.show_toast("ok", [title] + lines[:1], 6)
        else:
            self.show_dialog(level, title, lines)
        if then_idle:
            self.go_idle()

    def quit(self, code):
        if self.session:
            self.end_session(then_idle=False)
        self.stop_feed(5)
        self.exit_code = code

    def do_shutdown(self):
        if self.session:
            self.end_session(then_idle=False)
        self.stop_feed(5)
        self.uploads.stop()
        log(f"{YEL}Shutting down...{RST}")
        r = subprocess.run(["systemctl", "--no-ask-password", "poweroff"], capture_output=True, text=True)
        if r.returncode != 0:
            msg = r.stderr.strip() or f"systemctl exited with code {r.returncode}"
            log(f"{RED}Shut down failed: {msg}{RST}")
            self.show_dialog("error", "Couldn't shut down", wrap(msg))
            self.go_idle()
            return
        self.open_settings(None)
        self.state = "SHUTDOWN"  # systemd sends SIGTERM shortly

    def handle(self, ev):
        if self.exit_code is not None or not ev:
            return
        now = time.monotonic()
        if ev[0] == "key" and ev[1:2] in (("volup",), ("voldown",)):
            # Works everywhere and doesn't bring the controls up.
            step = VOLUME_KEY_STEP if ev[1] == "volup" else -VOLUME_KEY_STEP
            value = clamp_volume(self.audio.settings["playback_volume"] + step)
            self.audio.set({**self.audio.settings, "playback_volume": value}, self.feed is not None)
            self.volume_osd_until = now + VOLUME_OSD_SECONDS
            return
        # Under X11 a touch is a move + click together, so controls that just appeared don't count.
        seen = self.ui_shown and now - self.shown_at >= 0.4
        self.last_input = now
        if ev[0] in ("key", "char") and len(ev) > 1:
            self.force_hidden = False
            if self.editing and not self.dialog and ev[1] not in ("close", "power"):
                self.on_edit_key(ev[0], ev[1])
                return
            key = ev[1].lower() if ev[0] == "char" else ev[1]
            if key == "h" and not self.dialog:
                self.force_hidden = seen
                return
            self.on_key(key)  # keys work even while hidden
        elif ev[0] == "tap":
            self.force_hidden = False
            if not seen:
                return  # the first tap on a hidden screen only shows the controls
            try:
                x, y, w, h = (float(v) for v in ev[1:5])
            except (TypeError, ValueError):
                return
            if w > 0 and h > 0:
                self.on_tap(x * W / w, y * H / h)
        else:  # "activity"
            self.force_hidden = False

    def on_tap(self, x, y):
        for b in self.active_buttons():
            if b.hit(x, y):
                if self.editing and not self.dialog and b.action != f"up:field:{self.editing['field']}":
                    if not self.finish_edit():
                        return
                self.act(b.action)
                return

    def on_key(self, key):
        if key in ("close", "power"):  # window close button / power button
            self.dialog = None
            self.act("exit" if key == "close" else "shutdown")
            return
        if self.dialog:
            action = self.dialog.action_for_key(key)
            if action:
                self.act(action)
            return
        if self.settings_page and key in ("escape", "up", "down", "left", "right", "enter", "tab", "backtab"):
            self.settings_key(key)
            return
        if key in KEY_ACTIONS:
            self.act(KEY_ACTIONS[key])

    def act(self, action):
        if self.dialog and any(action == choice[0] for choice in self.dialog.choices):
            self.dialog = None
        if action in ("dlg:cancel", "dlg:ok"):
            return
        if self.state == "SHUTDOWN" and action not in ("exit", "do_exit", "do_exit_desktop"):
            return
        prefix, _, rest = action.partition(":")
        page_action = {"set": self.settings_action, "pic": self.picture_action, "aud": self.audio_action,
                       "up": self.upload_action}.get(prefix)
        if page_action:
            page_action(rest)
        elif action == "record":
            if self.session:
                self.act("stop")
            elif self.state == "IDLE":
                self.start_session()
            else:
                self.show_toast("warn", ["No capture device connected."])
        elif action == "stop":
            if self.session:
                self.ask("Stop recording?", ["What's been recorded so far is kept."], "do_stop", "■ Stop",
                         "Keep recording")
        elif action == "do_stop":
            if self.session:
                self.end_session()
        elif action == "upload":
            if self.uploads.active:
                self.uploads.cancel()
            elif self.session:
                self.show_toast("warn", ["Stop recording before uploading."])
            else:
                self.uploads.start()
        elif action == "exit":
            if self.under_kiosk:
                self.ask_exit()
            elif self.session:
                self.ask("Stop recording and exit?", ["What's been recorded so far is kept."], "do_exit",
                         "Stop & exit", "Keep recording")
            else:
                self.quit(0)
        elif action == "do_exit":
            self.quit(0)
        elif action == "do_exit_desktop":
            self.quit(EXIT_DESKTOP)
        elif action == "shutdown":
            if not self.console:
                self.show_toast("info", ["Shut down is only available in console mode."])
            elif self.session:
                self.ask("Stop recording and shut down?", ["What's been recorded so far is kept."],
                         "do_shutdown", "Stop & shut down", "Keep recording")
            else:
                self.ask("Shut down?", ["The Pi will power off."], "do_shutdown", "Shut down")
        elif action == "do_shutdown":
            self.do_shutdown()
        elif action == "settings":
            self.open_settings(None if self.settings_page else "menu")
