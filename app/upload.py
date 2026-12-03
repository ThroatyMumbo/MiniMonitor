"""Copies recordings over NFS (rsync) or FTP, skipping ones already there and resuming hidden partials."""

import calendar
import ftplib
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from collections import deque
from pathlib import Path

from .common import RED, RST, YEL, fmt_bytes, fmt_rate, log, wrap
from .system import RUNTIME_DIR, spawn

UPLOAD_MOUNT = RUNTIME_DIR / "nfs-capture-upload"  # not in a temp dir, which startup deletes
FTP_PARTIAL = ".ftp-partial"


def unmount_upload_share():
    if os.path.ismount(UPLOAD_MOUNT):
        if subprocess.run(["sudo", "-n", "umount", str(UPLOAD_MOUNT)], capture_output=True).returncode:
            subprocess.run(["sudo", "-n", "umount", "-l", str(UPLOAD_MOUNT)], capture_output=True)


class UploadError(Exception):
    pass


class Upload:
    """Runs in a background thread; the app polls status/percent/speed."""

    def __init__(self, files, conf):
        self.files, self.conf = files, conf
        self.local_dir = str(files[0].parent)
        self.pinned_route = None     # (address, interface) of a route we added
        self.status = "connecting"   # connecting, copying, finished, failed, cancelled
        self.percent, self.speed, self.files_done = 0, "", 0
        self.to_send = []            # files not already on the server
        self.summary = []            # lines for the screen when done
        self.proc = None             # rsync
        self.ftp = None
        self.cancelled = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    @property
    def active(self):
        return self.status in ("connecting", "copying")

    def cancel(self):
        self.cancelled.set()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
        ftp = self.ftp
        if ftp is not None and ftp.sock is not None:
            try:  # wakes the thread if it's waiting on the server
                ftp.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def stop_and_wait(self, timeout=15):
        """Cancel and wait for the unmount / disconnect."""
        self.cancel()
        self.thread.join(timeout)

    def for_screen(self, text):
        """No usernames, passwords or hostnames; server paths relative to the share."""
        c = self.conf
        host, export = c["host"], c["nfs_export"]
        server = f"{host}:{export}"
        pairs = [(c["ftp_password"], "••••"),
                 # mount.nfs: "<reason> for <server> on <mount point>" / "... while mounting <server>"
                 (f" for {server} on {UPLOAD_MOUNT}", ""), (f" while mounting {server}", ""),
                 (f"{UPLOAD_MOUNT}/", ""), (str(UPLOAD_MOUNT), "the share"), (server, "the share"),
                 (export if len(export) > 1 else "", "the share"), (host, "the server"),
                 (f"{self.local_dir}/", ""), (str(Path.home()), "~")]
        for full, short in pairs:
            if full:
                text = text.replace(full, short)
        if c["ftp_user"]:
            text = re.sub(rf"(?<![\w.-]){re.escape(c['ftp_user'])}(?![\w-])", "the user", text)
        return text

    def _pin_route(self):
        """Route the server through `interface` for the upload, if set."""
        iface = self.conf["interface"]
        if not iface:
            return
        try:
            addr = socket.gethostbyname(self.conf["host"])
        except OSError:
            raise UploadError("Can't find the server on the network.")
        # `ip route get ... oif` answers even for an unplugged interface, so check the link.
        try:
            link = Path(f"/sys/class/net/{iface}/operstate").read_text().strip()
        except OSError:
            raise UploadError(f"There's no network interface called {iface}.")
        has_ip = subprocess.run(["ip", "-4", "-o", "addr", "show", "dev", iface],
                                capture_output=True, text=True).stdout.strip()
        if link not in ("up", "unknown") or not has_ip:
            raise UploadError(f"{iface} isn't connected.")
        via_iface = subprocess.run(["ip", "route", "get", addr, "oif", iface], capture_output=True, text=True)
        if f" dev {iface} " in subprocess.run(["ip", "route", "get", addr], capture_output=True, text=True).stdout:
            return
        gateway = re.search(r" via (\S+)", via_iface.stdout)
        cmd = ["sudo", "-n", "ip", "route", "replace", f"{addr}/32",
               *(["via", gateway.group(1)] if gateway else []), "dev", iface]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            log(f"{RED}Adding a route to the server failed: {r.stderr.strip()}{RST}")
            raise UploadError(f"Couldn't send the upload through {iface}.")
        log(f"Routing {addr} through {iface} for the upload")
        self.pinned_route = (addr, iface)

    def _unpin_route(self):
        if self.pinned_route:
            addr, iface = self.pinned_route
            subprocess.run(["sudo", "-n", "ip", "route", "del", f"{addr}/32", "dev", iface], capture_output=True)
            self.pinned_route = None

    def _run(self):
        try:
            self._pin_route()
            if self.conf["method"] == "ftp":
                self._transfer_ftp()
            else:
                self._transfer_nfs()
            sent = sum(f.stat().st_size for f in self.to_send)
            already = len(self.files) - len(self.to_send)
            self.summary = [f"Uploaded {len(self.to_send)} recording(s), {fmt_bytes(sent)}" if self.to_send
                            else "Nothing new to upload",
                            f"{already} were already on the server" if already else
                            f"to {self.conf['folder'] or 'the share'}"]
            self.status = "finished"
        except UploadError as e:
            if self.cancelled.is_set():
                self.status = "cancelled"
            else:
                log(f"{RED}Upload error: {e}{RST}")
                self.summary = wrap(self.for_screen(str(e)))
                self.status = "failed"
        except OSError as e:  # e.g. the server went away mid-copy (soft mount)
            log(f"{RED}Upload error: {e}{RST}")
            self.summary = wrap(self.for_screen(e.strerror or str(e)))
            self.status = "cancelled" if self.cancelled.is_set() else "failed"
        except Exception as e:  # anything else would leave the upload "active" forever
            log(f"{RED}Upload error: {e!r}{RST}")
            self.summary = wrap(self.for_screen(f"Unexpected error: {e}"))
            self.status = "failed"
        finally:
            self.proc = None
            if self.ftp is not None:
                self.ftp.close()
                self.ftp = None
            unmount_upload_share()
            self._unpin_route()

    def _mount(self):
        UPLOAD_MOUNT.mkdir(exist_ok=True)
        unmount_upload_share()  # left over from a dead run
        # retry=0 fails at once if the server isn't there; timeout bounds mount.nfs itself.
        cmd = ["sudo", "-n", "timeout", "40", "mount", "-t", "nfs",
               "-o", f"{self.conf['mount_options']},retry=0", f"{self.conf['host']}:{self.conf['nfs_export']}",
               str(UPLOAD_MOUNT)]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=50)
        except subprocess.TimeoutExpired:
            raise UploadError("The server didn't respond.")
        if r.returncode != 0:
            err = (r.stderr.strip().splitlines() or [f"mount exited with code {r.returncode}"])[-1]
            log(f"{RED}mount failed: {err}{RST}")
            if "password is required" in err:
                err = "Mounting needs sudo without a password."
            elif r.returncode == 124:
                err = "The server didn't respond."
            err = err.removeprefix("mount.nfs: ")
            raise UploadError(err[:1].upper() + err[1:])

    def _transfer_nfs(self):
        self._mount()
        if self.cancelled.is_set():
            raise UploadError("cancelled")
        dest = UPLOAD_MOUNT / self.conf["folder"]
        try:
            dest.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise UploadError(f"Can't create {self.conf['folder'] or 'the folder'} on the server: {e.strerror}")

        for f in self.files:
            st, remote = f.stat(), dest / f.name
            try:
                rst = remote.stat()
                if rst.st_size == st.st_size and int(rst.st_mtime) == int(st.st_mtime):
                    continue
            except FileNotFoundError:
                pass
            self.to_send.append(f)
        need = sum(f.stat().st_size for f in self.to_send)
        free = shutil.disk_usage(dest).free
        if need > free:
            raise UploadError(f"Not enough space on the server: {fmt_bytes(need)} needed, {fmt_bytes(free)} free.")

        if self.to_send:
            self.status = "copying"
            with tempfile.TemporaryFile() as errors:
                # Low priority, so a recording started meanwhile isn't disturbed.
                cmd = ["nice", "-n", "10", "ionice", "-c2", "-n7", "rsync", "-t", "--partial-dir=.rsync-partial",
                       "--info=progress2", "--no-inc-recursive", *map(str, self.to_send), f"{dest}/"]
                self.proc = spawn(cmd, "TERM", stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors)
                self._read_progress(self.proc.stdout)
                code = self.proc.wait()
                if self.cancelled.is_set():
                    raise UploadError("cancelled")
                if code != 0:
                    errors.seek(0)
                    lines = errors.read().decode(errors="replace").strip().splitlines()
                    raise UploadError(lines[0] if lines else f"rsync exited with code {code}")

        bad = [f.name for f in self.files
               if not (dest / f.name).exists() or (dest / f.name).stat().st_size != f.stat().st_size]
        if bad:
            raise UploadError(f"{len(bad)} file(s) didn't arrive intact, e.g. {bad[0]}")
        # All complete, so partials of them (from a cancelled upload) are garbage.
        partial = dest / ".rsync-partial"
        for f in self.files:
            (partial / f.name).unlink(missing_ok=True)
        try:
            partial.rmdir()
        except OSError:
            pass

    def _read_progress(self, stream):
        # e.g. "  172,269,077  27%  164.26MB/s    0:00:02", plus "(xfr#<n>, to-chk=...)" as a file finishes
        buf = b""
        while chunk := stream.read1(4096):
            *parts, buf = re.split(rb"[\r\n]", buf + chunk)
            for part in parts:
                m = re.search(rb"\s(\d+)%\s+(\S+/s)(?:.*?xfr#(\d+))?", part)
                if m:
                    self.percent = int(m.group(1))
                    v = re.match(rb"([\d.]+)(\w*B/s)", m.group(2))
                    self.speed = f"{float(v.group(1)):.0f} {v.group(2).decode()}" if v else ""
                    if m.group(3):
                        self.files_done = int(m.group(3))

    @staticmethod
    def _ftp_message(e):
        if isinstance(e, UploadError):
            return str(e)
        if isinstance(e, ConnectionRefusedError):
            return "The server's FTP service isn't running."
        if isinstance(e, (TimeoutError, socket.timeout)):
            return "The server didn't respond."
        if isinstance(e, socket.gaierror):
            return "Can't find the server on the network."
        if isinstance(e, EOFError):
            return "The server closed the connection."
        if isinstance(e, ftplib.Error):
            text = str(e).strip()
            code, _, rest = text.partition(" ")
            if code == "530":
                return "The server refused the login."
            if code in ("452", "552"):
                return "Not enough space on the server."
            return rest or text
        if isinstance(e, OSError):
            return e.strerror or str(e)
        return str(e)

    def _ftp_stat(self, name):
        """(size, mtime or None) on the server, or None if it isn't there."""
        ftp = self.ftp
        try:
            size = ftp.size(name)
        except ftplib.error_perm:
            return None
        mtime = None
        if self.ftp_times:
            try:
                stamp = ftp.sendcmd(f"MDTM {name}").split()[1]  # "213 20261130142312[.123]", UTC
                mtime = calendar.timegm(time.strptime(stamp[:14], "%Y%m%d%H%M%S"))
            except (ftplib.error_perm, ValueError, IndexError):
                pass
        return size, mtime

    def _ftp_same(self, f, remote):
        if remote is None:
            return False
        st = f.stat()
        return remote[0] == st.st_size and (not self.ftp_times or remote[1] == int(st.st_mtime))

    def _ftp_progress(self, block):
        if self.cancelled.is_set():
            raise UploadError("cancelled")
        self.done_bytes += len(block)
        now = time.monotonic()
        self.window.append((now, self.done_bytes))
        while len(self.window) > 2 and now - self.window[0][0] > 2:
            self.window.popleft()
        t0, b0 = self.window[0]
        if now - t0 > 0.5:
            self.speed = fmt_rate((self.done_bytes - b0) / (now - t0))
        self.percent = min(int(self.done_bytes * 100 / max(self.total_bytes, 1)), 100)

    def _transfer_ftp(self):
        try:
            self._ftp_transfer_inner()
        except ftplib.all_errors as e:
            if self.cancelled.is_set():
                raise UploadError("cancelled")
            log(f"{RED}FTP: {e!r}{RST}")
            raise UploadError(self._ftp_message(e))

    def _ftp_transfer_inner(self):
        c = self.conf
        try:  # low priority (per thread on Linux)
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
        except OSError:
            pass
        self.ftp = ftp = ftplib.FTP_TLS(timeout=15)  # plain FTP until auth()
        ftp.connect(c["host"], int(c["ftp_port"]))
        if self.cancelled.is_set():
            raise UploadError("cancelled")
        try:
            feat = ftp.sendcmd("FEAT")
            features = {line.strip().split(" ")[0].upper() for line in feat.splitlines()[1:-1]}
            features |= {line.strip().upper() for line in feat.splitlines()[1:-1]}
        except ftplib.error_perm:
            features = set()
        tls = "AUTH TLS" in features
        if tls:
            ftp.auth()
        ftp.login(c["ftp_user"], c["ftp_password"], secure=False)
        if tls:
            ftp.prot_p()
        log(f"FTP: logged in{' (TLS)' if tls else ''}")
        self.ftp_times = {"MFMT", "MDTM"} <= features
        if not self.ftp_times:
            log(f"{YEL}FTP server can't keep modification times; comparing by size only{RST}")
        ftp.voidcmd("TYPE I")
        folder = c["folder"]
        for part in [p for p in folder.split("/") if p]:
            try:
                ftp.cwd(part)
            except ftplib.error_perm:
                try:
                    ftp.mkd(part)
                    ftp.cwd(part)
                except ftplib.error_perm as e:
                    raise UploadError(f"Can't create {folder} on the server: {self._ftp_message(e)}")

        self.to_send = [f for f in self.files if not self._ftp_same(f, self._ftp_stat(f.name))]
        self.total_bytes = sum(f.stat().st_size for f in self.to_send)
        self.done_bytes = 0
        if self.to_send:
            self.status = "copying"
            try:
                ftp.mkd(FTP_PARTIAL)
            except ftplib.error_perm:
                pass
        for f in self.to_send:
            self._ftp_send(f)
            self.files_done += 1

        bad = [f.name for f in self.files if not self._ftp_same(f, self._ftp_stat(f.name))]
        if bad:
            raise UploadError(f"{len(bad)} file(s) didn't arrive intact, e.g. {bad[0]}")
        for f in self.files:
            try:
                ftp.delete(f"{FTP_PARTIAL}/{f.name}")
            except ftplib.error_perm:
                pass
        try:
            ftp.rmd(FTP_PARTIAL)  # only if that emptied it
        except ftplib.error_perm:
            pass
        try:
            ftp.quit()
        except ftplib.all_errors:
            pass

    def _ftp_send(self, f):
        ftp = self.ftp
        st = f.stat()
        part = f"{FTP_PARTIAL}/{f.name}"
        have = self._ftp_stat(part)
        offset = have[0] if have else 0
        if have and (offset == 0 or offset > st.st_size):
            ftp.delete(part)
            offset = 0
        if offset:
            log(f"FTP: resuming {f.name} at {fmt_bytes(offset)}")
        self.done_bytes += offset
        self.window = deque([(time.monotonic(), self.done_bytes)])
        if offset < st.st_size:
            with open(f, "rb") as fh:
                fh.seek(offset)
                # APPE, not REST + STOR: servers often refuse restarting a STOR.
                ftp.storbinary(f"{'APPE' if offset else 'STOR'} {part}", fh, blocksize=256 * 1024,
                               callback=self._ftp_progress)
        got = self._ftp_stat(part)
        if not got or got[0] != st.st_size:
            raise UploadError(f"{f.name} didn't arrive intact.")
        if self._ftp_stat(f.name) is not None:
            ftp.delete(f.name)  # overwriting usually isn't allowed
        ftp.rename(part, f.name)
        if self.ftp_times:
            stamp = time.strftime("%Y%m%d%H%M%S", time.gmtime(int(st.st_mtime)))
            try:
                ftp.sendcmd(f"MFMT {stamp} {f.name}")
            except ftplib.error_perm as e:
                raise UploadError(f"Couldn't set the time of {f.name} on the server: {self._ftp_message(e)}")
