"""mpv: shows the live picture with the UI as an OSD overlay, and forwards input."""

import json
import socket
import subprocess
import threading
import time

from .common import RST, YEL, H, W, WINDOW_TITLE, log
from .system import spawn


class PreviewError(RuntimeError):
    pass


class Preview:
    """mpv driven over its IPC socket; "script-message capture ..." goes on the event queue."""

    def __init__(self, mpv_args, sock_path, events):
        self.events = events
        # Video only (MJPEG, decoded here), shown on arrival (--untimed); audio goes through AudioMonitor.
        # --swapchain-depth=1: DRM otherwise queues up to 3 frames (~2 frames of delay).
        # --profile=fast: bilinear scaling, no dithering (colours unchanged); ~20% less mpv CPU.
        cmd = ["mpv", "--idle=yes", "--force-window=yes", "--profile=low-latency", "--profile=fast", "--cache=no",
               "--untimed", "--swapchain-depth=1", "--aid=no", "--really-quiet", f"--title={WINDOW_TITLE}",
               "--osc=no", "--osd-bar=no", "--input-default-bindings=no", "--input-terminal=no",
               "--video-aspect-override=4:3",  # composite has non-square pixels
               f"--input-ipc-server={sock_path}", *mpv_args]
        self.proc = spawn(cmd, "TERM", stdin=subprocess.DEVNULL, process_group=0)
        self.sock = None
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and self.proc.poll() is None:
                s = socket.socket(socket.AF_UNIX)
                try:
                    s.connect(str(sock_path))
                    self.sock = s
                    break
                except OSError:
                    s.close()
                    time.sleep(0.1)
        finally:
            if self.sock is None:
                self.proc.kill()
                self.proc.wait()
        if self.sock is None:
            raise PreviewError("preview (mpv) failed to start")
        self.lag = 0.0          # see _pos_reply
        self._lag_base = None
        self._pos_id = 1        # request_id of time-pos queries; changes per play() so stale replies are ignored
        self._last_warning = None
        threading.Thread(target=self._read, daemon=True).start()
        self.cmd("request_log_messages", "warn")

    def _pos_reply(self, pos):
        """Lag: (now - shown frame's pts) above the least seen since play(); frames keep capture timestamps."""
        d = time.monotonic() - pos
        if self._lag_base is None or d < self._lag_base:
            self._lag_base = d
        self.lag = d - self._lag_base

    def _log_message(self, msg):
        text = f"[{msg.get('prefix')}] {str(msg.get('text', '')).rstrip()}"
        if text != self._last_warning:
            self._last_warning = text
            log(f"{YEL}mpv {msg.get('level')}: {text}{RST}")

    def _read(self):
        buf = b""
        try:
            while chunk := self.sock.recv(65536):
                *lines, buf = (buf + chunk).split(b"\n")
                for line in lines:
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    if msg.get("request_id") == self._pos_id:
                        if isinstance(msg.get("data"), (int, float)):
                            self._pos_reply(msg["data"])
                        continue
                    if msg.get("event") == "log-message":
                        self._log_message(msg)
                        continue
                    args = msg.get("args") or []
                    if msg.get("event") != "client-message" or args[:1] != ["capture"]:
                        continue
                    if args[1:2] == ["click"] and len(args) == 5:
                        try:
                            pos = json.loads(args[2])
                            self.events.put(("tap", pos["x"], pos["y"], args[3], args[4]))
                        except (ValueError, KeyError, TypeError):
                            pass
                    elif args[1:2] == ["char"] and len(args) == 3 and args[2].isdigit():
                        self.events.put(("char", chr(int(args[2]))))
                    else:
                        self.events.put(tuple(args[1:]))
        except OSError:
            pass

    def send(self, command, **extra):
        try:
            self.sock.sendall((json.dumps({"command": command, **extra}, ensure_ascii=False) + "\n").encode())
        except OSError:
            pass

    def cmd(self, *args):
        self.send(list(args))

    def overlay(self, ass):
        self.send({"name": "osd-overlay", "id": 1, "format": "ass-events", "data": ass,
                   "res_x": W, "res_y": H})

    def exited(self):
        return self.proc.poll() is not None

    def play(self, path):
        self.lag, self._lag_base = 0.0, None
        self._pos_id += 1
        self.cmd("loadfile", str(path))

    def query_lag(self):
        """Updates self.lag when mpv answers."""
        self.send(["get_property", "time-pos"], request_id=self._pos_id)

    def stop_video(self):
        self.cmd("stop")

    def close(self):
        if not self.exited():
            self.cmd("quit")
            try:
                self.proc.wait(3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        try:
            self.sock.close()
        except OSError:
            pass


def input_conf():
    """mpv bindings for desktop mode: everything is forwarded to the app."""
    # Printable keys are sent as codes so nothing needs quoting; "#" would start a comment.
    names = {" ": "SPACE", "#": "SHARP"}
    lines = [f"{names.get(c, c)} script-message capture char {ord(c)}" for c in map(chr, range(32, 127))]
    lines += [
        "MOUSE_MOVE script-message capture activity",
        "ANY_UNICODE script-message capture activity",
        "ENTER script-message capture key enter",
        "KP_ENTER script-message capture key enter",
        "ESC script-message capture key escape",
        "BS script-message capture key backspace",
        "TAB script-message capture key tab",
        "Shift+TAB script-message capture key backtab",
        "UP script-message capture key up",
        "DOWN script-message capture key down",
        "LEFT script-message capture key left",
        "RIGHT script-message capture key right",
        "CLOSE_WIN script-message capture key close",
        "VOLUME_UP repeatable script-message capture key volup",
        "VOLUME_DOWN repeatable script-message capture key voldown",
        # ${=mouse-pos} is JSON like {"x":86,"y":438,"hover":true}; ${mouse-pos/x} doesn't expand.
        'MBTN_LEFT script-message capture click "${=mouse-pos}" ${osd-width} ${osd-height}',
    ]
    return "\n".join(lines) + "\n"
