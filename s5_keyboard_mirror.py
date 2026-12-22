"""
S5 Keyboard & Mouse Mirror
Real-time keyboard and mouse mirroring from this PC to a rooted Galaxy S5
acting as USB HID keyboard + mouse for a Nintendo Switch 2 (or any USB host).

Built on the s5-keyboard codebase: the phone keeps its existing legacy HID USB
configuration (the S5 NetHunter kernel exposes two HID interfaces: hidg0 is an
8-byte boot keyboard, hidg1 is a 4-byte relative mouse with 5 buttons + wheel),
while this app opens a persistent streaming session on the phone and forwards
physical input in real time. Keyboard and mouse mirroring are toggled
independently.

Controls
    Ctrl+Alt+M   toggle keyboard mirroring on/off (works even when unfocused)
    Ctrl+Alt+N   toggle mouse mirroring on/off (works even when unfocused)
"""

import collections
import ctypes
import ipaddress
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from tkinter import ttk, scrolledtext, messagebox
import tkinter as tk

# ---------------------------------------------------------------- paths
if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(sys.executable)
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))

ANDROID_DIR = os.path.join(APP_DIR, "android")
LOCAL_LIB = os.path.join(ANDROID_DIR, "hidkb-lib.sh")
LOCAL_STREAM = os.path.join(ANDROID_DIR, "hidkb-stream.sh")

REMOTE_DIR = "/data/local/tmp"
REMOTE_LIB = f"{REMOTE_DIR}/hidkb-lib.sh"
REMOTE_STREAM = f"{REMOTE_DIR}/hidkb-stream.sh"
REMOTE_STREAM_LOG = f"{REMOTE_DIR}/hidkb-stream.log"

DEFAULT_DEVICE = ""   # e.g. "192.168.1.50:5555" (Wi-Fi ADB) or a USB serial
ZERO_REPORT = bytes(8)
ZERO_MOUSE = bytes(4)
TOGGLE_VK = 0x4D        # M -> Ctrl+Alt+M toggles keyboard mirroring
TOGGLE_MOUSE_VK = 0x4E  # N -> Ctrl+Alt+N toggles mouse mirroring
MOUSE_ECHO_WINDOW = 0.5     # seconds an expected loopback mouse echo stays matchable
MOUSE_ECHO_MIN_AGE = 0.003   # an event arriving in the same instant as our report is the
                             # physical event that triggered it, never its echo (the echo
                             # needs at least a phone round trip; measured 7-460 ms).
                             # Mouse echo timing uses perf_counter(): time.monotonic()
                             # only ticks every ~15.6 ms on Windows, which is coarser
                             # than a fast adb/USB round trip.

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _enable_dpi_awareness():
    """Use physical pixels everywhere so hook coordinates equal GetCursorPos().

    Without this, on a scaled display (e.g. 125%) the low-level mouse hook
    reports physical pixels while GetCursorPos/SetCursorPos use virtualised
    pixels, which corrupts the relative deltas used for mouse mirroring.
    """
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # per-monitor aware
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


_enable_dpi_awareness()


class MirrorError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Windows scancode (set 1) -> USB HID keyboard usage
# ---------------------------------------------------------------------------
# HID reports carry physical key *positions* (usages), never characters, so a
# scancode table mirrors the keyboard 1:1 regardless of the PC's layout setting.
_NON_EXT = {
    0x01: 0x29, 0x02: 0x1E, 0x03: 0x1F, 0x04: 0x20, 0x05: 0x21, 0x06: 0x22,
    0x07: 0x23, 0x08: 0x24, 0x09: 0x25, 0x0A: 0x26, 0x0B: 0x27, 0x0C: 0x2D,
    0x0D: 0x2E, 0x0E: 0x2A, 0x0F: 0x2B,
    0x10: 0x14, 0x11: 0x1A, 0x12: 0x08, 0x13: 0x15, 0x14: 0x17, 0x15: 0x1C,
    0x16: 0x18, 0x17: 0x0C, 0x18: 0x12, 0x19: 0x13, 0x1A: 0x2F, 0x1B: 0x30,
    0x1C: 0x28, 0x1D: 0xE0, 0x1E: 0x04, 0x1F: 0x16, 0x20: 0x07, 0x21: 0x09,
    0x22: 0x0A, 0x23: 0x0B, 0x24: 0x0D, 0x25: 0x0E, 0x26: 0x0F, 0x27: 0x33,
    0x28: 0x34, 0x29: 0x35, 0x2A: 0xE1, 0x2B: 0x31, 0x2C: 0x1D, 0x2D: 0x1B,
    0x2E: 0x06, 0x2F: 0x19, 0x30: 0x05, 0x31: 0x11, 0x32: 0x10, 0x33: 0x36,
    0x34: 0x37, 0x35: 0x38, 0x36: 0xE5, 0x37: 0x55, 0x38: 0xE2, 0x39: 0x2C,
    0x3A: 0x39,
    0x3B: 0x3A, 0x3C: 0x3B, 0x3D: 0x3C, 0x3E: 0x3D, 0x3F: 0x3E, 0x40: 0x3F,
    0x41: 0x40, 0x42: 0x41, 0x43: 0x42, 0x44: 0x43, 0x45: 0x53, 0x46: 0x47,
    0x47: 0x5F, 0x48: 0x60, 0x49: 0x61, 0x4A: 0x56, 0x4B: 0x5C, 0x4C: 0x5D,
    0x4D: 0x5E, 0x4E: 0x57, 0x4F: 0x59, 0x50: 0x5A, 0x51: 0x5B, 0x52: 0x62,
    0x53: 0x63, 0x56: 0x64, 0x57: 0x44, 0x58: 0x45,
    0x64: 0x68, 0x65: 0x69, 0x66: 0x6A, 0x67: 0x6B, 0x68: 0x6C, 0x69: 0x6D,
    0x6A: 0x6E, 0x6B: 0x6F, 0x6C: 0x70, 0x6D: 0x71, 0x6E: 0x72, 0x76: 0x73,
}

_EXT = {
    0x1C: 0x58,  # keypad Enter
    0x1D: 0xE4,  # Right Ctrl
    0x35: 0x54,  # keypad /
    0x37: 0x46,  # Print Screen
    0x38: 0xE6,  # Right Alt = AltGr
    0x46: 0x48,  # Ctrl+Break
    0x47: 0x4A, 0x48: 0x52, 0x49: 0x4B, 0x4B: 0x50, 0x4D: 0x4F,
    0x4F: 0x4D, 0x50: 0x51, 0x51: 0x4E, 0x52: 0x49, 0x53: 0x4C,
    0x5B: 0xE3,  # Left Win
    0x5C: 0xE7,  # Right Win
    0x5D: 0x65,  # Menu / Apps
}

VK_PAUSE = 0x13
VK_CONTROL = 0x11
VK_MENU = 0x12


def usage_for(vk, scan, flags):
    """Return the USB HID usage for a low-level keyboard event, or None."""
    scan &= 0xFF
    ext = bool(flags & 0x01)  # LLKHF_EXTENDED
    if vk == VK_PAUSE and not ext:
        return 0x48  # Pause/Break
    if ext:
        return _EXT.get(scan)
    usage = _NON_EXT.get(scan)
    if usage is not None:
        return usage
    # Some layouts/synthesised events only carry a virtual key.
    if vk == VK_CONTROL:
        return 0xE0
    if vk == VK_MENU:
        return 0xE2
    return None


# ---------------------------------------------------------------------------
# adb helpers
# ---------------------------------------------------------------------------
def find_adb():
    """Best-effort discovery of adb.exe on this PC."""
    exe = "adb.exe" if os.name == "nt" else "adb"
    candidates = [
        os.path.join(APP_DIR, "platform-tools", exe),
        os.path.join(os.path.dirname(APP_DIR), "platform-tools", exe),
        os.path.join(os.path.dirname(APP_DIR), "s5-keyboard", "platform-tools", exe),
    ]
    env_path = shutil.which("adb")
    if env_path:
        candidates.append(env_path)
    home = os.path.expanduser("~")
    candidates += [
        os.path.join(home, "Downloads", "platform-tools", exe),
        os.path.join(home, "platform-tools", exe),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Android", "Sdk", "platform-tools", exe),
        r"C:\platform-tools\adb.exe",
        os.path.join(home, "Documents", "deepseek-harness", "default-workspace", "_android", "platform-tools", exe),
        os.path.join(home, "Documents", "deepseek-harness", "default-workspace", "_toolchain", "sdk", "platform-tools", exe),
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return os.path.normpath(c)
    return ""


def _norm_serial(serial):
    """Accept 'ip:port', 'ip' or a USB serial; return the adb serial string."""
    serial = serial.strip()
    if ":" not in serial:
        try:
            # bare IPv4 -> default adb TCP port
            ipaddress.IPv4Address(serial)
            return serial + ":5555"
        except ValueError:
            return serial
    return serial


def _run(cmd, timeout=20, env=None):
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", creationflags=NO_WINDOW, timeout=timeout,
                          env=env)


def usb_adb_serial_for(adb, serial):
    """If `serial` is a Wi-Fi ADB address and the same phone is also attached
    over USB ADB, return the USB serial (much lower round-trip latency)."""
    try:
        if ":" not in serial:
            return serial
        r = _run([adb, "devices"], timeout=10)
        usb = []
        for line in (r.stdout or "").splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "device" and ":" not in parts[0]:
                usb.append(parts[0])
        if not usb:
            return serial
        r = _run([adb, "-s", serial, "shell", "getprop ro.serialno"], timeout=10)
        lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
        sn = lines[-1] if lines else ""
        for u in usb:
            if sn and (u == sn or u.endswith(sn) or sn.endswith(u)):
                return u
    except Exception:
        pass
    return serial


def phone_usb_ids(adb, serial):
    """Read the phone gadget's USB vendor/product ids (hex strings) via adb."""
    try:
        r = _run([adb, "-s", serial, "shell",
                  "cat /sys/class/android_usb/android0/idVendor /sys/class/android_usb/android0/idProduct"],
                 timeout=10)
        parts = (r.stdout or "").split()
        if len(parts) >= 2:
            return parts[0].strip().lower()[-4:].zfill(4), parts[1].strip().lower()[-4:].zfill(4)
    except Exception:
        pass
    return None


def phone_hid_on_this_pc(adb, serial):
    """True if this PC currently has a HID keyboard from the phone's USB gadget.

    That is the loopback case (phone plugged into this PC instead of the Switch):
    the phone's own HID output then arrives in Windows and would be captured by
    our hook again, so the router must recognise and not re-forward those events.
    """
    ids = phone_usb_ids(adb, serial)
    if not ids:
        return False
    pattern = f"VID_{ids[0].upper()}&PID_{ids[1].upper()}"
    ps = ("$d = Get-PnpDevice -PresentOnly -Class Keyboard -ErrorAction SilentlyContinue | "
          f"Where-Object {{ $_.InstanceId -like '*{pattern}*' }} | Select-Object -First 1; "
          "if ($d) { $d.InstanceId }")
    try:
        r = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], timeout=10)
        return pattern in (r.stdout or "").upper()
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Phone-side HID stream
# ---------------------------------------------------------------------------
class HidStream:
    """One persistent `su -c sh hidkb-stream.sh` session on the phone."""

    def __init__(self, log=None):
        self.log = log or (lambda _m: None)
        self.adb = ""
        self.serial = ""
        self.proc = None
        self.ready = threading.Event()
        self.ready_seen = False
        self.mouse_available = False   # phone exposes /dev/hidg1 (mouse HID)
        self.reader = None
        self.closing = False

    def _adb(self, args, timeout=20):
        return _run([self.adb, "-s", self.serial] + args, timeout=timeout)

    def tail_log(self, lines=25):
        try:
            r = self._adb(["shell", f"su -c 'cat {REMOTE_STREAM_LOG}'"], timeout=15)
            text = ((r.stdout or "") + (r.stderr or "")).strip()
            return "\n".join(text.splitlines()[-lines:])
        except Exception as exc:
            return f"(could not read phone log: {exc})"

    def start(self, adb, serial, log=None):
        if log:
            self.log = log
        adb, serial = adb.strip().strip('"'), _norm_serial(serial)
        if not os.path.isfile(adb):
            raise MirrorError(f"adb.exe not found:\n{adb}")
        for path in (LOCAL_LIB, LOCAL_STREAM):
            if not os.path.isfile(path):
                raise MirrorError(f"Missing phone-side helper:\n{path}")
        self.adb, self.serial = adb, serial
        self.closing = False
        self.ready.clear()
        self.ready_seen = False
        self.mouse_available = False

        if ":" in serial:
            self.log(f"> adb connect {serial}")
            r = _run([adb, "connect", serial], timeout=20)
            out = (r.stdout + r.stderr).strip()
            self.log(out)
            low = out.lower()
            if "connected to" not in low or "cannot" in low or "failed" in low:
                raise MirrorError(f"adb connect failed for {serial}: {out}")
            usb = usb_adb_serial_for(adb, serial)
            if usb != serial:
                self.log(f"Phone is also attached over USB adb ({usb}); using USB instead of "
                         f"{serial} for much lower input latency.")
                serial = usb

        self.log(f"> adb -s {serial} get-state")
        r = self._adb(["get-state"], timeout=15)
        state = (r.stdout + r.stderr).strip()
        if state != "device":
            raise MirrorError(f"phone {serial} is not ready in adb (get-state: {state})")

        for local, remote in ((LOCAL_LIB, REMOTE_LIB), (LOCAL_STREAM, REMOTE_STREAM)):
            self.log(f"> adb push {os.path.basename(local)} {remote}")
            r = self._adb(["push", local, remote], timeout=60)
            out = (r.stdout + r.stderr).strip()
            if out:
                self.log(out)
            if r.returncode != 0:
                raise MirrorError(f"adb push failed: {out}")

        self._adb(["shell", f"su -c 'rm -f {REMOTE_STREAM_LOG}'"], timeout=20)

        self.log("> starting phone HID stream")
        # Note: this old adb/device pair insists on a pty for `adb shell` (-T is
        # rejected), so stdin lines are echoed back on stdout; the reader simply
        # logs them. The device script strips any CR the pty line discipline adds.
        self.proc = subprocess.Popen(
            [adb, "-s", serial, "shell", f"su -c 'sh {REMOTE_STREAM}'"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            creationflags=NO_WINDOW,
        )
        self.reader = threading.Thread(target=self._read_output, daemon=True)
        self.reader.start()

        deadline = time.time() + 25
        while time.time() < deadline and not self.ready_seen:
            if self.proc.poll() is not None and not self.ready.wait(0.2):
                break
            if self.ready.wait(0.2) and self.ready_seen:
                break
        if not self.ready_seen:
            tail = self.tail_log()
            self.close(graceful=False)
            raise MirrorError("Phone HID stream did not become ready." +
                              (f"\n\nPhone log:\n{tail}" if tail else ""))
        self.log("Phone HID stream ready — keyboard/mouse are routed to the phone's USB HID output.")
        if self.mouse_available:
            self.log("Phone mouse HID interface (/dev/hidg1) available.")
        else:
            self.log("Phone reports no mouse HID interface (/dev/hidg1) — mouse mirroring will stay disabled.")

    def _read_output(self):
        try:
            for raw in iter(self.proc.stdout.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                if line.startswith("READY"):
                    self.mouse_available = "mouse=1" in line
                    self.ready_seen = True
                    self.ready.set()
                # The device pty echoes every report line we write back to us
                # (the old adb/device pair cannot turn echo off). Logging those
                # would flood the GUI log at mouse-report rates; ignore them.
                if line.startswith("M ") or line.startswith("K ") or line.startswith("\\"):
                    continue
                self.log("[phone] " + line)
        except Exception as exc:
            if not self.closing:
                self.log(f"[phone reader] {exc}")
        finally:
            self.ready.set()

    def _send_line(self, line):
        p = self.proc
        if p is None or p.poll() is not None or p.stdin is None:
            raise MirrorError("phone HID stream is not running")
        p.stdin.write((line + "\n").encode("ascii"))
        p.stdin.flush()

    def send_report(self, report: bytes):
        """Write one 8-byte keyboard report, encoded as mksh octal escapes."""
        self._send_line("K " + "".join("\\0%03o" % b for b in report))

    def send_mouse(self, report: bytes):
        """Write one 4-byte mouse report [buttons, dx, dy, wheel] to /dev/hidg1."""
        self._send_line("M " + "".join("\\0%03o" % b for b in report))

    def close(self, graceful=True):
        p = self.proc
        if p is None:
            return
        self.closing = True
        try:
            if graceful and p.poll() is None and p.stdin is not None:
                try:
                    p.stdin.write(b"QUIT\n")
                    p.stdin.flush()
                except Exception:
                    pass
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.log("Phone stream did not exit after QUIT; terminating adb client.")
            if p.poll() is None:
                _run(["taskkill", "/F", "/T", "/PID", str(p.pid)], timeout=15)
                try:
                    p.wait(timeout=5)
                except Exception:
                    pass
        finally:
            self.proc = None
            try:
                if p.stdin is not None:
                    p.stdin.close()
            except Exception:
                pass
            try:
                if p.stdout is not None:
                    p.stdout.close()
            except Exception:
                pass
            rc = p.poll()
            if rc is not None:
                self.log(f"Phone stream process exited (code {rc}).")


# ---------------------------------------------------------------------------
# Keystroke state -> HID reports
# ---------------------------------------------------------------------------
class MirrorEngine:
    """Owns the adb stream and a sender thread that turns key/mouse events into reports."""

    ECHO_WINDOW = 0.35   # seconds an expected loopback keyboard echo stays matchable

    def __init__(self, log):
        self.log = log
        self.stream = HidStream(log)
        self.q = queue.Queue()
        self._lock = threading.Lock()
        self.forwarding = False        # keyboard mirroring (read lock-free by hook thread)
        self.mouse_forwarding = False  # mouse mirroring (read lock-free by hook thread)
        self.connected = False
        self.sender = None
        self.on_lost = None       # called from sender thread on stream failure

        # Loopback-echo bookkeeping. When the phone's USB HID is plugged into
        # THIS PC, input we send to the phone comes back as ordinary Windows
        # events. Everything we put on the wire is remembered here so the
        # router can recognise the returning event and not forward it again.
        self.echo_guard = False
        self._echo = collections.deque()         # keyboard: (usage, down, ts)
        self._echo_moves = collections.deque()   # mouse: [dx, dy, ts]
        self._echo_wheel = collections.deque()   # mouse: (notches, ts)
        self._echo_mbtns = collections.deque()   # mouse: (bit, down, ts)
        self._echo_lock = threading.Lock()

        # Mouse accumulation: the hook thread only adds deltas; the sender
        # thread drains them and writes at whatever rate the phone can take.
        self._mtx_lock = threading.Lock()
        self._mdx = 0
        self._mdy = 0
        self._mwheel = 0        # pending wheel notches
        self._mwheel_acc = 0    # leftover Windows wheel units (120 per notch)
        self._mmove_queued = False

    # ---- lifecycle
    def connect(self, adb, serial):
        self.stream.start(adb, serial, self.log)
        self.q = queue.Queue()
        self.connected = True
        self.forwarding = False
        self.mouse_forwarding = False
        self._clear_echo()
        self._reset_mouse_accum()
        self.sender = threading.Thread(target=self._sender_loop, args=(self.stream, self.q),
                                       daemon=True)
        self.sender.start()

    def disconnect(self):
        with self._lock:
            self.forwarding = False
            self.mouse_forwarding = False
            was_connected, self.connected = self.connected, False
        self._reset_mouse_accum()
        if not was_connected:
            self.stream.close(graceful=False)
            return
        self.q.put(("clear",))
        self.q.put(("mclear",))
        self.q.put(("quit",))
        if self.sender is not None:
            self.sender.join(timeout=3)
        self.stream.close(graceful=True)

    # ---- mirroring switches
    def set_forwarding(self, on):
        with self._lock:
            if on:
                if not self.connected or self.forwarding:
                    return False
                self._clear_echo()
                self.q.put(("clear",))
                self.forwarding = True
            else:
                if not self.forwarding:
                    return False
                self.forwarding = False
                self.q.put(("clear",))
            return True

    def set_mouse_forwarding(self, on):
        with self._lock:
            if on:
                if not self.connected or self.mouse_forwarding:
                    return False
                if not self.stream.mouse_available:
                    return False
                self._clear_mouse_echo()
                self._reset_mouse_accum()
                self.q.put(("mclear",))
                self.mouse_forwarding = True
            else:
                if not self.mouse_forwarding:
                    return False
                self.mouse_forwarding = False
                self._reset_mouse_accum()
                self._clear_mouse_echo()
                self.q.put(("mclear",))
            return True

    def reset_keys(self):
        if self.connected:
            self.q.put(("clear",))
            self.q.put(("mclear",))

    # ---- loopback echo tracking
    def _clear_echo(self):
        with self._echo_lock:
            self._echo.clear()
            self._echo_moves.clear()
            self._echo_wheel.clear()
            self._echo_mbtns.clear()

    def _clear_mouse_echo(self):
        with self._echo_lock:
            self._echo_moves.clear()
            self._echo_wheel.clear()
            self._echo_mbtns.clear()

    def _reset_mouse_accum(self):
        with self._mtx_lock:
            self._mdx = self._mdy = self._mwheel = self._mwheel_acc = 0
            self._mmove_queued = False

    def _record_echo_changes(self, prev_keys, new_keys):
        now = time.monotonic()
        with self._echo_lock:
            for u in prev_keys - new_keys:
                self._echo.append((u, False, now))
            for u in new_keys - prev_keys:
                self._echo.append((u, True, now))
            while self._echo and now - self._echo[0][2] > self.ECHO_WINDOW:
                self._echo.popleft()

    def consume_echo(self, usage, down):
        """Called from the hook thread: is this key event the phone echoing our output?"""
        if not self.echo_guard:
            return False
        now = time.monotonic()
        with self._echo_lock:
            while self._echo and now - self._echo[0][2] > self.ECHO_WINDOW:
                self._echo.popleft()
            for i, (u, d, _ts) in enumerate(self._echo):
                if u == usage and d == down:
                    del self._echo[i]
                    return True
        return False

    def _prune_mouse_echo(self, now):
        limit = now - MOUSE_ECHO_WINDOW
        for dq in (self._echo_moves, self._echo_wheel, self._echo_mbtns):
            while dq and dq[0][-1] < limit:
                dq.popleft()

    def _record_mouse_echo_move(self, dx, dy, wheel, now=None):
        now = time.perf_counter() if now is None else now
        with self._echo_lock:
            if dx or dy:
                self._echo_moves.append([dx, dy, now])
            if wheel:
                # One entry per wheel notch so split/coalesced wheel events
                # on the Windows side still match one-to-one.
                sign = 1 if wheel > 0 else -1
                for _ in range(abs(int(wheel))):
                    self._echo_wheel.append((sign, now))
            self._prune_mouse_echo(now)

    def _record_mouse_echo_buttons(self, old, new, now=None):
        now = time.perf_counter() if now is None else now
        with self._echo_lock:
            diff = old ^ new
            for bit in range(5):
                if diff & (1 << bit):
                    self._echo_mbtns.append((bit, bool(new & (1 << bit)), now))
            self._prune_mouse_echo(now)

    def consume_mouse_move(self, dx, dy):
        """Called from the mouse hook: is this movement the phone echoing our output?

        Windows applies pointer acceleration (and can clamp at screen edges),
        so an echoed delta does not numerically match what was sent; we only
        rely on the round-trip timing. Each motion report we put on the wire
        produces exactly one movement event when it comes back from the
        phone; an incoming event matching a report that is old enough to have
        completed the round trip is that echo. Fresh events (< MIN_AGE) and
        events with no outstanding report are real physical movement.
        """
        if not self.echo_guard:
            return False
        now = time.perf_counter()
        with self._echo_lock:
            self._prune_mouse_echo(now)
            moves = self._echo_moves
            for i, (_mx, _my, ts) in enumerate(moves):
                if now - ts >= MOUSE_ECHO_MIN_AGE:
                    del moves[i]
                    return True
            return False

    def consume_mouse_wheel(self, delta120):
        if not self.echo_guard or not delta120:
            return False
        now = time.perf_counter()
        need = max(1, abs(int(delta120)) // 120)
        with self._echo_lock:
            self._prune_mouse_echo(now)
            wheel = self._echo_wheel
            victims = []
            for i, (notches, ts) in enumerate(wheel):
                if now - ts < MOUSE_ECHO_MIN_AGE:
                    continue
                if (notches > 0) == (delta120 > 0):
                    victims.append(i)
                    if len(victims) >= need:
                        break
            if not victims:
                return False
            for i in reversed(victims):
                del wheel[i]
            return True

    def consume_mouse_button(self, bit, down):
        if not self.echo_guard:
            return False
        now = time.perf_counter()
        with self._echo_lock:
            self._prune_mouse_echo(now)
            for i, (b, d, ts) in enumerate(self._echo_mbtns):
                if b == bit and d == down and now - ts >= MOUSE_ECHO_MIN_AGE:
                    del self._echo_mbtns[i]
                    return True
        return False

    # ---- called from the hook threads
    def queue_key(self, usage, down):
        with self._lock:
            if not self.forwarding:
                return False
            self.q.put(("key", usage, down))
            return True

    def queue_mouse_button(self, bit, down):
        with self._lock:
            if not self.mouse_forwarding:
                return False
            self.q.put(("mbtn", bit, down))
            return True

    def queue_mouse_move(self, dx, dy):
        with self._mtx_lock:
            if not self.mouse_forwarding:
                return False
            if dx or dy:
                self._mdx += dx
                self._mdy += dy
                if not self._mmove_queued:
                    self._mmove_queued = True
                    self.q.put(("mmove",))
            return True

    def queue_mouse_wheel(self, delta120):
        with self._mtx_lock:
            if not self.mouse_forwarding:
                return False
            if delta120:
                self._mwheel_acc += delta120
                notches = int(self._mwheel_acc / 120)
                if notches:
                    self._mwheel_acc -= notches * 120
                    self._mwheel += notches
                    if not self._mmove_queued:
                        self._mmove_queued = True
                        self.q.put(("mmove",))
            return True

    # ---- sender thread
    @staticmethod
    def _down_keys(mods, pressed):
        keys = {0xE0 + bit for bit in range(8) if mods & (1 << bit)}
        keys.update(pressed)
        return keys

    def _sender_loop(self, stream, q):
        pressed = []   # non-modifier usages currently held, in press order
        mods = 0
        prev_keys = set()
        mbuttons = 0
        try:
            while True:
                item = q.get()
                kind = item[0]
                if kind == "quit":
                    return
                if kind == "clear":
                    had = bool(pressed or mods)
                    pressed.clear()
                    mods = 0
                    stream.send_report(ZERO_REPORT)
                    if had and prev_keys:
                        self._record_echo_changes(prev_keys, set())
                    prev_keys = set()
                    continue
                if kind == "mclear":
                    self._reset_mouse_accum()
                    old = mbuttons
                    mbuttons = 0
                    stream.send_mouse(ZERO_MOUSE)
                    if old:
                        self._record_mouse_echo_buttons(old, 0)
                    continue
                if kind == "mbtn":
                    _, bit, down = item
                    mask = 1 << bit
                    if down:
                        if mbuttons & mask:
                            continue
                        new = mbuttons | mask
                    else:
                        if not (mbuttons & mask):
                            continue
                        new = mbuttons & ~mask
                    old, mbuttons = mbuttons, new
                    stream.send_mouse(bytes([mbuttons, 0, 0, 0]))
                    self._record_mouse_echo_buttons(old, mbuttons)
                    continue
                if kind == "mmove":
                    with self._mtx_lock:
                        dx, dy, wheel = self._mdx, self._mdy, self._mwheel
                        self._mdx = self._mdy = self._mwheel = 0
                        self._mmove_queued = False
                    if not (dx or dy or wheel):
                        continue
                    while dx or dy or wheel:
                        sx = max(-127, min(127, dx))
                        sy = max(-127, min(127, dy))
                        sw = max(-127, min(127, wheel))
                        dx -= sx
                        dy -= sy
                        wheel -= sw
                        report = bytes([mbuttons, sx & 0xFF, sy & 0xFF, sw & 0xFF])
                        stream.send_mouse(report)
                        self._record_mouse_echo_move(sx, sy, sw)
                    continue
                _, usage, down = item
                changed = False
                if usage >= 0xE0:
                    bit = 1 << (usage - 0xE0)
                    if down:
                        if not mods & bit:
                            mods |= bit
                            changed = True
                    else:
                        if mods & bit:
                            mods &= ~bit
                            changed = True
                else:
                    if down:
                        # Windows sends typematic repeats as repeated key-downs;
                        # the report is unchanged, so the host does its own repeat.
                        if usage not in pressed and len(pressed) < 6:
                            pressed.append(usage)
                            changed = True
                    elif usage in pressed:
                        pressed.remove(usage)
                        changed = True
                if changed:
                    report = bytes([mods, 0] + pressed + [0] * (6 - len(pressed)))
                    stream.send_report(report)
                    new_keys = self._down_keys(mods, pressed)
                    self._record_echo_changes(prev_keys, new_keys)
                    prev_keys = new_keys
        except Exception as exc:
            self.log(f"ERROR: HID stream failed: {exc}")
            with self._lock:
                self.connected = False
                self.forwarding = False
                self.mouse_forwarding = False
            try:
                stream.close(graceful=False)
            except Exception:
                pass
            if self.on_lost:
                self.on_lost(str(exc))


# ---------------------------------------------------------------------------
# Global low-level keyboard / mouse hooks (Windows)
# ---------------------------------------------------------------------------
WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
HC_ACTION = 0
WM_KEYDOWN, WM_KEYUP = 0x0100, 0x0101
WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0104, 0x0105
WM_QUIT = 0x0012
LLKHF_EXTENDED = 0x01
LLKHF_INJECTED = 0x10
LLMHF_INJECTED = 0x01

WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN, WM_LBUTTONUP = 0x0201, 0x0202
WM_RBUTTONDOWN, WM_RBUTTONUP = 0x0204, 0x0205
WM_MBUTTONDOWN, WM_MBUTTONUP = 0x0207, 0x0208
WM_MOUSEWHEEL = 0x020A
WM_XBUTTONDOWN, WM_XBUTTONUP = 0x020B, 0x020C
WM_MOUSEHWHEEL = 0x020E

# Low-level mouse message -> (HID button bit, down). X buttons (bits 3 and 4)
# are resolved from the high word of mouseData in the router.
MOUSE_BUTTON_MSGS = {
    WM_LBUTTONDOWN: (0, True), WM_LBUTTONUP: (0, False),
    WM_RBUTTONDOWN: (1, True), WM_RBUTTONUP: (1, False),
    WM_MBUTTONDOWN: (2, True), WM_MBUTTONUP: (2, False),
}


def _signed_high_word(value):
    """Signed 16-bit high word of a mouseData DWORD (wheel delta / X button id)."""
    hi = (int(value) >> 16) & 0xFFFF
    return hi - 0x10000 if hi & 0x8000 else hi

if os.name == "nt":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    LRESULT = ctypes.c_ssize_t
    WPARAM = ctypes.c_size_t
    LPARAM = ctypes.c_ssize_t
    HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, WPARAM, LPARAM)

    class KBDLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("vkCode", wintypes.DWORD),
            ("scanCode", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class MSLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("pt", wintypes.POINT),
            ("mouseData", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    _user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
    _user32.SetWindowsHookExW.restype = ctypes.c_void_p
    _user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, WPARAM, LPARAM]
    _user32.CallNextHookEx.restype = LRESULT
    _user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
    _user32.UnhookWindowsHookEx.restype = wintypes.BOOL
    _user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    _user32.GetMessageW.restype = ctypes.c_int
    _user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    _user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    _user32.DispatchMessageW.restype = LRESULT
    _user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, WPARAM, LPARAM]
    _user32.PostThreadMessageW.restype = wintypes.BOOL
    _user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    _user32.GetCursorPos.restype = wintypes.BOOL
    _kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    _kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    _kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    # Raw Input (unaccelerated HID mouse counts)
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HANDLE),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HANDLE),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HANDLE),
        ]

    class RAWINPUTDEVICE(ctypes.Structure):
        _fields_ = [
            ("usUsagePage", wintypes.USHORT),
            ("usUsage", wintypes.USHORT),
            ("dwFlags", wintypes.DWORD),
            ("hwndTarget", wintypes.HWND),
        ]

    class RAWINPUTHEADER(ctypes.Structure):
        _fields_ = [
            ("dwType", wintypes.DWORD),
            ("dwSize", wintypes.DWORD),
            ("hDevice", wintypes.HANDLE),
            ("wParam", wintypes.WPARAM),
        ]

    class _RAWMOUSEBUTTONS(ctypes.Structure):
        _fields_ = [("usButtonFlags", wintypes.USHORT), ("usButtonData", wintypes.USHORT)]

    class _RAWMOUSEBUTTONUNION(ctypes.Union):
        _fields_ = [("ulButtons", wintypes.ULONG), ("buttons", _RAWMOUSEBUTTONS)]

    class RAWMOUSE(ctypes.Structure):
        _fields_ = [
            ("usFlags", wintypes.USHORT),
            ("u", _RAWMOUSEBUTTONUNION),
            ("ulRawButtons", wintypes.ULONG),
            ("lLastX", wintypes.LONG),
            ("lLastY", wintypes.LONG),
            ("ulExtraInformation", wintypes.ULONG),
        ]

    class RAWINPUT(ctypes.Structure):
        _fields_ = [("header", RAWINPUTHEADER), ("mouse", RAWMOUSE)]

    _user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    _user32.DefWindowProcW.restype = LRESULT
    _user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    _user32.RegisterClassExW.restype = wintypes.ATOM
    _user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    _user32.UnregisterClassW.restype = wintypes.BOOL
    _user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
    ]
    _user32.CreateWindowExW.restype = wintypes.HWND
    _user32.DestroyWindow.argtypes = [wintypes.HWND]
    _user32.DestroyWindow.restype = wintypes.BOOL
    _user32.RegisterRawInputDevices.argtypes = [ctypes.POINTER(RAWINPUTDEVICE), wintypes.UINT, wintypes.UINT]
    _user32.RegisterRawInputDevices.restype = wintypes.BOOL
    _user32.GetRawInputData.argtypes = [wintypes.HANDLE, wintypes.UINT, ctypes.c_void_p,
                                        ctypes.POINTER(wintypes.UINT), wintypes.UINT]
    _user32.GetRawInputData.restype = wintypes.UINT
    _user32.GetRawInputDeviceInfoW.argtypes = [wintypes.HANDLE, wintypes.UINT, ctypes.c_void_p,
                                               ctypes.POINTER(wintypes.UINT)]
    _user32.GetRawInputDeviceInfoW.restype = wintypes.UINT

    WM_INPUT = 0x00FF
    WM_DESTROY = 0x0002
    RID_INPUT = 0x10000003
    RIDI_DEVICENAME = 0x20000007
    RIM_TYPEMOUSE = 0
    RIDEV_INPUTSINK = 0x00000100
    MOUSE_MOVE_ABSOLUTE = 0x01
    HWND_MESSAGE = -3


class KeyboardHook:
    """Installs WH_KEYBOARD_LL on its own thread with a message pump."""

    def __init__(self, on_event):
        self.on_event = on_event
        self.thread = None
        self.thread_id = None
        self.hook = None
        self._proc = None
        self.ready = threading.Event()
        self.error = None

    def start(self):
        self.thread = threading.Thread(target=self._run, name="keyboard-hook", daemon=True)
        self.thread.start()
        self.ready.wait(5)
        if self.error:
            raise MirrorError(f"Could not install keyboard hook (error {self.error})")

    def _run(self):
        try:
            self.thread_id = _kernel32.GetCurrentThreadId()
            self._proc = HOOKPROC(self._hook_proc)
            self.hook = _user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._proc,
                                                  _kernel32.GetModuleHandleW(None), 0)
            if not self.hook:
                self.error = ctypes.get_last_error()
                self.ready.set()
                return
            self.ready.set()
            msg = wintypes.MSG()
            while True:
                r = _user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if r <= 0:
                    break
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))
        except Exception as exc:
            self.error = str(exc)
            self.ready.set()
        finally:
            if self.hook:
                try:
                    _user32.UnhookWindowsHookEx(self.hook)
                except Exception:
                    pass
                self.hook = None

    def stop(self):
        if self.thread_id:
            try:
                _user32.PostThreadMessageW(self.thread_id, WM_QUIT, 0, 0)
            except Exception:
                pass
        if self.thread:
            self.thread.join(timeout=2)

    def _hook_proc(self, code, wparam, lparam):
        try:
            if code == HC_ACTION:
                msg = int(wparam)
                if msg in (WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP):
                    kb = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                    down = msg in (WM_KEYDOWN, WM_SYSKEYDOWN)
                    if self.on_event(kb.vkCode, kb.scanCode, kb.flags, down):
                        return 1  # swallow: do not pass this key to Windows
        except Exception:
            pass
        return _user32.CallNextHookEx(None, code, wparam, lparam)


class MouseHook:
    """Installs WH_MOUSE_LL on its own thread with a message pump."""

    def __init__(self, on_event):
        self.on_event = on_event
        self.thread = None
        self.thread_id = None
        self.hook = None
        self._proc = None
        self.ready = threading.Event()
        self.error = None

    def start(self):
        self.thread = threading.Thread(target=self._run, name="mouse-hook", daemon=True)
        self.thread.start()
        self.ready.wait(5)
        if self.error:
            raise MirrorError(f"Could not install mouse hook (error {self.error})")

    def _run(self):
        try:
            self.thread_id = _kernel32.GetCurrentThreadId()
            self._proc = HOOKPROC(self._hook_proc)
            self.hook = _user32.SetWindowsHookExW(WH_MOUSE_LL, self._proc,
                                                  _kernel32.GetModuleHandleW(None), 0)
            if not self.hook:
                self.error = ctypes.get_last_error()
                self.ready.set()
                return
            self.ready.set()
            msg = wintypes.MSG()
            while True:
                r = _user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if r <= 0:
                    break
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))
        except Exception as exc:
            self.error = str(exc)
            self.ready.set()
        finally:
            if self.hook:
                try:
                    _user32.UnhookWindowsHookEx(self.hook)
                except Exception:
                    pass
                self.hook = None

    def stop(self):
        if self.thread_id:
            try:
                _user32.PostThreadMessageW(self.thread_id, WM_QUIT, 0, 0)
            except Exception:
                pass
        if self.thread:
            self.thread.join(timeout=2)

    def _hook_proc(self, code, wparam, lparam):
        try:
            if code == HC_ACTION:
                msg = int(wparam)
                if WM_MOUSEMOVE <= msg <= WM_MOUSEHWHEEL:
                    ms = ctypes.cast(lparam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                    if self.on_event(msg, ms.pt.x, ms.pt.y, ms.mouseData, ms.flags):
                        return 1  # swallow: do not pass this mouse event to Windows
        except Exception:
            pass
        return _user32.CallNextHookEx(None, code, wparam, lparam)


class RawMouseListener:
    """Reads raw (unaccelerated) relative mouse counts from physical mice via WM_INPUT.

    The low-level mouse hook only reports cursor deltas *after* Windows applies
    its pointer acceleration curve ("Enhance pointer precision") and event
    coalescing, so forwarding those values gives the target a speed that depends
    on this PC's mouse settings. Raw Input gives the mouse's own report counts;
    they are forwarded as-is and the target host applies its own pointer
    processing, exactly as for a real USB mouse. WM_INPUT keeps arriving while
    the low-level hook swallows the legacy cursor movement for PC capture, so
    capturing on the PC and forwarding raw counts are independent.

    Runs on its own thread with a message-only window (RIDEV_INPUTSINK, so it
    works while the app is in the background).
    """

    def __init__(self, on_event):
        self.on_event = on_event          # on_event(dx, dy): raw counts
        self.thread = None
        self.thread_id = None
        self.hwnd = None
        self.ready = threading.Event()
        self.error = None
        self._proc = None
        self._class_name = f"S5MirrorRawInput_{os.getpid()}_{id(self):x}"
        self._names = {}
        self._exclude = ["VID_04E8&PID_6860"]   # S5 HID gadget (loopback echo)
        self._exclude_lock = threading.Lock()

    def set_exclude_ids(self, ids):
        """Exclude the connected phone's own HID mouse (loopback echo) by USB id."""
        if not ids:
            return
        pattern = f"VID_{ids[0].upper()}&PID_{ids[1].upper()}"
        with self._exclude_lock:
            self._exclude = [pattern]

    def start(self):
        self.thread = threading.Thread(target=self._run, name="raw-mouse", daemon=True)
        self.thread.start()
        self.ready.wait(5)
        if self.error:
            raise MirrorError(f"Could not start raw mouse input ({self.error})")

    def stop(self):
        if self.thread_id:
            try:
                _user32.PostThreadMessageW(self.thread_id, WM_QUIT, 0, 0)
            except Exception:
                pass
        if self.thread:
            self.thread.join(timeout=2)

    def _run(self):
        try:
            self.thread_id = _kernel32.GetCurrentThreadId()
            self._proc = WNDPROC(self._wndproc)
            hinst = _kernel32.GetModuleHandleW(None)
            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = self._proc
            wc.hInstance = hinst
            wc.lpszClassName = self._class_name
            if not _user32.RegisterClassExW(ctypes.byref(wc)):
                self.error = f"RegisterClassExW failed (error {ctypes.get_last_error()})"
                self.ready.set()
                return
            hwnd = _user32.CreateWindowExW(
                0, self._class_name, "S5 Mirror Raw Input", 0, 0, 0, 0, 0,
                ctypes.c_void_p(HWND_MESSAGE), None, hinst, None)
            if not hwnd:
                self.error = f"CreateWindowExW failed (error {ctypes.get_last_error()})"
                self.ready.set()
                return
            self.hwnd = hwnd
            rid = RAWINPUTDEVICE(0x01, 0x02, RIDEV_INPUTSINK, hwnd)   # generic desktop / mouse
            if not _user32.RegisterRawInputDevices(ctypes.byref(rid), 1, ctypes.sizeof(RAWINPUTDEVICE)):
                self.error = f"RegisterRawInputDevices failed (error {ctypes.get_last_error()})"
                self.ready.set()
                return
            self.ready.set()
            msg = wintypes.MSG()
            while True:
                r = _user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if r <= 0:
                    break
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))
        except Exception as exc:
            self.error = str(exc)
            self.ready.set()
        finally:
            try:
                if self.hwnd:
                    _user32.DestroyWindow(self.hwnd)
                    self.hwnd = None
                _user32.UnregisterClassW(self._class_name, _kernel32.GetModuleHandleW(None))
            except Exception:
                pass

    def _wndproc(self, hwnd, msg, wparam, lparam):
        if msg == WM_INPUT:
            try:
                self._handle(lparam)
            except Exception:
                pass
            return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)
        if msg == WM_DESTROY:
            _user32.PostQuitMessage(0)
            return 0
        return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _device_name(self, hdevice):
        try:
            return self._names[hdevice]
        except KeyError:
            pass
        name = ""
        try:
            n = wintypes.UINT(0)
            _user32.GetRawInputDeviceInfoW(hdevice, RIDI_DEVICENAME, None, ctypes.byref(n))
            if n.value:
                buf = ctypes.create_unicode_buffer(n.value + 1)
                r = _user32.GetRawInputDeviceInfoW(hdevice, RIDI_DEVICENAME, buf, ctypes.byref(n))
                if r not in (0, 0xFFFFFFFF):
                    name = buf.value
        except Exception:
            pass
        self._names[hdevice] = name
        return name

    def _is_excluded(self, name):
        up = name.upper()
        with self._exclude_lock:
            return any(p in up for p in self._exclude)

    def _handle(self, lparam):
        raw = RAWINPUT()
        size = wintypes.UINT(ctypes.sizeof(RAWINPUT))
        r = _user32.GetRawInputData(lparam if isinstance(lparam, int) else int(lparam),
                                    RID_INPUT, ctypes.byref(raw), ctypes.byref(size),
                                    ctypes.sizeof(RAWINPUTHEADER))
        if r in (0, 0xFFFFFFFF) or raw.header.dwType != RIM_TYPEMOUSE:
            return
        m = raw.mouse
        if m.usFlags & MOUSE_MOVE_ABSOLUTE:
            return   # tablets / RDP / VM absolute pointers have no relative counts
        dx, dy = int(m.lLastX), int(m.lLastY)
        if not (dx or dy):
            return
        if self._is_excluded(self._device_name(raw.header.hDevice)):
            return   # the phone's own HID mouse (loopback echo) must never be forwarded
        if self.on_event:
            self.on_event(dx, dy)


class InputRouter:
    """Runs inside the hook threads. Decides swallow vs. pass-through."""

    def __init__(self, engine):
        self.engine = engine
        self.block_pc = True          # keyboard capture
        self.block_mouse = True       # mouse capture
        self.raw_mouse = False        # True once RawMouseListener feeds raw counts
        self.mouse_scale = 1.0        # multiplier on forwarded counts (1.0 = raw passthrough)
        self._raw_frac = [0.0, 0.0]   # fractional carry for non-integer scales
        self.on_toggle_request = None        # set by GUI; must only enqueue work
        self.on_mouse_toggle_request = None  # ditto
        self.phys_ctrl = False
        self.phys_alt = False
        self._hotkeys_down = set()    # VKs of toggles currently held
        self._last_mouse = [0, 0]
        if os.name == "nt":
            pt = wintypes.POINT()
            if _user32.GetCursorPos(ctypes.byref(pt)):
                self._last_mouse = [pt.x, pt.y]

    def on_key(self, vk, scan, flags, down):
        # Ignore synthetic input (SendInput, remote-desktop, macro tools).
        if flags & LLKHF_INJECTED:
            return False

        usage = usage_for(vk, scan, flags)

        # Loopback case (phone plugged into this PC): the phone's HID output
        # shows up here as ordinary keyboard input. If it matches something we
        # just sent to the phone, let it reach Windows normally but never send
        # it back to the phone again (that would be an infinite key loop).
        if usage is not None and self.engine.echo_guard and self.engine.consume_echo(usage, down):
            return False

        if vk in (0xA2, 0xA3):
            self.phys_ctrl = down
        elif vk in (0xA4, 0xA5):
            self.phys_alt = down

        # Toggle hotkeys: Ctrl+Alt+M (keyboard) and Ctrl+Alt+N (mouse). Never forwarded.
        if vk in (TOGGLE_VK, TOGGLE_MOUSE_VK):
            if vk in self._hotkeys_down:
                if not down:
                    self._hotkeys_down.discard(vk)
                return True  # including auto-repeat
            if down and self.phys_ctrl and self.phys_alt:
                self._hotkeys_down.add(vk)
                cb = (self.on_toggle_request if vk == TOGGLE_VK
                      else self.on_mouse_toggle_request)
                if cb:
                    cb()
                return True

        if self.engine.forwarding:
            if usage is not None:
                self.engine.queue_key(usage, down)
            return bool(self.block_pc)
        return False

    def _queue_move(self, dx, dy):
        """Accumulate one relative movement, applying the optional speed multiplier."""
        scale = self.mouse_scale
        if scale != 1.0:
            ax = dx * scale + self._raw_frac[0]
            ay = dy * scale + self._raw_frac[1]
            ix, iy = int(ax), int(ay)
            self._raw_frac[0] = ax - ix
            self._raw_frac[1] = ay - iy
            dx, dy = ix, iy
        if dx or dy:
            self.engine.queue_mouse_move(dx, dy)

    def on_raw_mouse(self, dx, dy):
        """Raw (unaccelerated) counts from a physical mouse, on the raw-input thread.

        This is the primary source of mirrored movement: the values are the
        mouse's own report counts, so the target host applies its own pointer
        speed/acceleration, exactly as it would for a real USB mouse.
        """
        if self.engine.mouse_forwarding:
            self._queue_move(dx, dy)

    def on_mouse(self, msg, x, y, mouse_data, flags):
        if msg == WM_MOUSEMOVE:
            # Always keep the pointer reference current — even for ignored
            # (injected / teleported) events — so the next real movement is a
            # true relative delta.
            dx = x - self._last_mouse[0]
            dy = y - self._last_mouse[1]
            self._last_mouse = [x, y]
            # Ignore synthetic input (SendInput, remote-desktop, macro tools).
            if flags & LLMHF_INJECTED:
                return False
            if not (dx or dy):
                return False
            # Loopback: movement produced by the phone's own HID mouse comes
            # back as ordinary mouse movement here. Pass it to Windows (the
            # cursor should move) but never forward it to the phone again.
            if self.engine.echo_guard and self.engine.consume_mouse_move(dx, dy):
                return False
            if self.engine.mouse_forwarding:
                # With raw input active the movement itself is forwarded from
                # RawMouseListener (unaccelerated counts); the hook only decides
                # whether the PC cursor sees it ("Capture mouse").
                if not self.raw_mouse:
                    self._queue_move(dx, dy)
                return bool(self.block_mouse)
            return False

        if msg == WM_MOUSEWHEEL:
            delta = _signed_high_word(mouse_data)
            if not delta:
                return False
            if self.engine.echo_guard and self.engine.consume_mouse_wheel(delta):
                return False
            if self.engine.mouse_forwarding:
                self.engine.queue_mouse_wheel(delta)
                return bool(self.block_mouse)
            return False

        if msg == WM_MOUSEHWHEEL:
            # The phone's mouse descriptor has no horizontal wheel.
            if self.engine.mouse_forwarding:
                return bool(self.block_mouse)
            return False

        if msg in MOUSE_BUTTON_MSGS or msg in (WM_XBUTTONDOWN, WM_XBUTTONUP):
            if msg in MOUSE_BUTTON_MSGS:
                bit, down = MOUSE_BUTTON_MSGS[msg]
            else:
                # XBUTTON1 -> bit 3 (Back), XBUTTON2 -> bit 4 (Forward)
                bit = 3 if ((int(mouse_data) >> 16) & 0xFFFF) == 1 else 4
                down = msg == WM_XBUTTONDOWN
            if self.engine.echo_guard and self.engine.consume_mouse_button(bit, down):
                return False
            if self.engine.mouse_forwarding:
                self.engine.queue_mouse_button(bit, down)
                return bool(self.block_mouse)
            return False

        return False


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("S5 Keyboard & Mouse Mirror")
        self.geometry("780x720")
        self.minsize(640, 640)

        self.log_q = queue.Queue()
        self.ui_q = queue.Queue()
        self.engine = MirrorEngine(self.log)
        self.engine.on_lost = lambda msg: self.ui_q.put(lambda m=msg: self._stream_lost(m))
        self.router = InputRouter(self.engine)
        self.router.on_toggle_request = lambda: self.ui_q.put(self.toggle_mirroring)
        self.router.on_mouse_toggle_request = lambda: self.ui_q.put(self.toggle_mouse_mirroring)
        self.hook = None
        self.mouse_hook = None
        self.raw_mouse = None
        self._mouse_speed_logged = 1.0

        self.mirroring = False
        self.mouse_mirroring = False
        self.connecting = False
        self.closing = False
        self.closed = False

        self._build_ui()
        self.after(80, self._drain)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self.log(f"App folder: {APP_DIR}")
        adb = find_adb()
        if adb:
            self.var_adb.set(adb)
            self.log(f"Using adb: {adb}")
        else:
            self.log("WARNING: adb.exe not found automatically — set its path above.")
        if os.name == "nt":
            try:
                self.hook = KeyboardHook(self.router.on_key)
                self.hook.start()
                self.mouse_hook = MouseHook(self.router.on_mouse)
                self.mouse_hook.start()
                self.log("Input hooks installed. Hotkeys: Ctrl+Alt+M toggles keyboard mirroring, "
                         "Ctrl+Alt+N toggles mouse mirroring.")
                # Raw Input: forward the mouse's own unaccelerated counts. If it
                # cannot be started, the router falls back to hook cursor deltas.
                try:
                    self.raw_mouse = RawMouseListener(self.router.on_raw_mouse)
                    self.raw_mouse.start()
                    self.router.raw_mouse = True
                    self.log("Raw mouse input active — physical mouse counts are forwarded "
                             "unaccelerated (no Windows pointer acceleration).")
                except Exception as exc:
                    self.raw_mouse = None
                    self.router.raw_mouse = False
                    self.log(f"WARNING: raw mouse input unavailable ({exc}); falling back to "
                             "Windows-accelerated cursor deltas for mouse movement.")
            except Exception as exc:
                self.log(f"ERROR: {exc}")
                for h in (self.hook, self.mouse_hook, self.raw_mouse):
                    if h is not None:
                        try:
                            h.stop()
                        except Exception:
                            pass
                self.hook = self.mouse_hook = self.raw_mouse = None
        else:
            self.log("WARNING: input capture is only implemented for Windows.")

    # ------------------------------------------------------------- UI
    def _build_ui(self):
        pad = {"padx": 8, "pady": 4}

        cfg = ttk.LabelFrame(self, text="Connection settings")
        cfg.pack(fill="x", **pad)
        cfg.columnconfigure(1, weight=1)

        ttk.Label(cfg, text="adb.exe:").grid(row=0, column=0, sticky="w", **pad)
        self.var_adb = tk.StringVar(value="")
        ttk.Entry(cfg, textvariable=self.var_adb).grid(row=0, column=1, sticky="ew", **pad)
        ttk.Button(cfg, text="Browse…", command=self._browse_adb).grid(row=0, column=2, **pad)

        ttk.Label(cfg, text="Phone (IP:port or USB serial):").grid(row=1, column=0, sticky="w", **pad)
        self.var_dev = tk.StringVar(value=DEFAULT_DEVICE)
        ttk.Entry(cfg, textvariable=self.var_dev).grid(row=1, column=1, sticky="ew", **pad)
        ttk.Label(cfg, text="e.g. 192.168.1.50:5555 (Wi-Fi ADB) or your phone's USB serial",
                  foreground="gray").grid(row=2, column=1, sticky="w", padx=8)

        conn = ttk.LabelFrame(self, text="1. Phone connection")
        conn.pack(fill="x", **pad)
        self.btn_connect = ttk.Button(conn, text="Connect", command=self.on_connect)
        self.btn_connect.pack(side="left", **pad)
        self.btn_disconnect = ttk.Button(conn, text="Disconnect", command=self.on_disconnect,
                                         state="disabled")
        self.btn_disconnect.pack(side="left", **pad)
        self.btn_release = ttk.Button(conn, text="Release all keys/buttons", command=self.on_release,
                                      state="disabled")
        self.btn_release.pack(side="left", **pad)
        self.lbl_conn = ttk.Label(conn, text="Not connected", foreground="gray")
        self.lbl_conn.pack(side="right", **pad)

        mir = ttk.LabelFrame(self, text="2. Live keyboard mirroring")
        mir.pack(fill="x", **pad)
        self.btn_mirror = ttk.Button(mir, text="Start Keyboard Mirroring", command=self.toggle_mirroring,
                                     state="disabled")
        self.btn_mirror.pack(side="left", **pad)
        self.lbl_mirror = ttk.Label(mir, text="KEYBOARD OFF", foreground="gray",
                                    font=("Segoe UI", 12, "bold"))
        self.lbl_mirror.pack(side="left", padx=16, pady=4)

        self.var_block = tk.BooleanVar(value=True)
        ttk.Checkbutton(mir, text="Capture keyboard (while ON, keys go only to the Switch)",
                        variable=self.var_block, command=self._on_block_toggle).pack(anchor="w", **pad)

        hint_k = ("Hotkey: Ctrl+Alt+M toggles keyboard mirroring at any time (works even when this window is not "
                  "focused). Physical key positions are sent (US HID usages), so letters/numbers match a US/PT "
                  "Switch layout.")
        ttk.Label(mir, text=hint_k, foreground="#555", justify="left",
                  wraplength=730).pack(anchor="w", padx=8, pady=(0, 6))

        mim = ttk.LabelFrame(self, text="3. Live mouse mirroring (independent from the keyboard)")
        mim.pack(fill="x", **pad)
        self.btn_mouse = ttk.Button(mim, text="Start Mouse Mirroring", command=self.toggle_mouse_mirroring,
                                    state="disabled")
        self.btn_mouse.pack(side="left", **pad)
        self.lbl_mouse = ttk.Label(mim, text="MOUSE OFF", foreground="gray",
                                   font=("Segoe UI", 12, "bold"))
        self.lbl_mouse.pack(side="left", padx=16, pady=4)

        self.var_block_mouse = tk.BooleanVar(value=True)
        ttk.Checkbutton(mim, text="Capture mouse (while ON, pointer movement, clicks and wheel go only to the Switch)",
                        variable=self.var_block_mouse,
                        command=self._on_block_mouse_toggle).pack(anchor="w", **pad)

        spd = ttk.Frame(mim)
        spd.pack(anchor="w", padx=8, pady=(0, 4))
        ttk.Label(spd, text="Mouse speed multiplier (1.0 = raw counts straight through):").pack(side="left")
        self.var_mouse_speed = tk.StringVar(value="1.0")
        sb = ttk.Spinbox(spd, from_=0.2, to=5.0, increment=0.1, width=5,
                         textvariable=self.var_mouse_speed, command=self._on_mouse_speed)
        sb.pack(side="left", padx=6)
        sb.bind("<FocusOut>", lambda _e: self._on_mouse_speed())
        sb.bind("<Return>", lambda _e: self._on_mouse_speed())

        hint_m = ("Hotkey: Ctrl+Alt+N toggles mouse mirroring (also works while this window is not focused). "
                  "Movement is read with Windows Raw Input and the mouse's own unaccelerated counts are sent "
                  "(fast high-polling mice are coalesced into as many reports as the link can carry, like a "
                  "normal ~125-250 Hz mouse); the Switch applies its own pointer speed. Raise the multiplier if "
                  "the cursor on the target is too slow, or lower it if it is too fast. Left/right/middle/"
                  "back/forward buttons and vertical wheel are sent too.\n"
                  "The phone writes to its existing USB HID output (hidg0 keyboard, hidg1 mouse). Plug the phone's "
                  "USB cable into the Switch for normal use (Wi-Fi ADB); if it is plugged into THIS PC instead, "
                  "its HID echo is detected and not re-forwarded, and USB ADB is used automatically for lower lag.")
        ttk.Label(mim, text=hint_m, foreground="#555", justify="left",
                  wraplength=730).pack(anchor="w", padx=8, pady=(0, 6))

        logf = ttk.LabelFrame(self, text="Log")
        logf.pack(fill="both", expand=True, **pad)
        self.txt_log = scrolledtext.ScrolledText(logf, height=12, state="disabled",
                                                 font=("Consolas", 9))
        self.txt_log.pack(fill="both", expand=True, **pad)

    # -------------------------------------------------------- plumbing
    def log(self, msg):
        self.log_q.put(str(msg))

    def _drain(self):
        try:
            while True:
                self.ui_q.get_nowait()()
                if self.closed:
                    return
        except queue.Empty:
            pass
        try:
            while True:
                msg = self.log_q.get_nowait()
                self.txt_log.configure(state="normal")
                self.txt_log.insert("end", time.strftime("%H:%M:%S ") + msg.rstrip("\n") + "\n")
                self.txt_log.see("end")
                self.txt_log.configure(state="disabled")
        except queue.Empty:
            pass
        self.after(80, self._drain)

    def _browse_adb(self):
        from tkinter import filedialog
        path = filedialog.askopenfilename(title="Select adb.exe",
                                          filetypes=[("adb", "adb.exe"), ("Executables", "*.exe"), ("All", "*.*")])
        if path:
            self.var_adb.set(os.path.normpath(path))

    def _on_block_toggle(self):
        self.router.block_pc = bool(self.var_block.get())

    def _on_block_mouse_toggle(self):
        self.router.block_mouse = bool(self.var_block_mouse.get())

    def _on_mouse_speed(self):
        try:
            v = float(self.var_mouse_speed.get().strip().replace(",", "."))
        except ValueError:
            v = self._mouse_speed_logged
        v = max(0.1, min(10.0, v))
        self.router.mouse_scale = v
        self.var_mouse_speed.set(f"{v:g}")
        if v != self._mouse_speed_logged:
            self._mouse_speed_logged = v
            self.log(f"Mouse speed multiplier: {v:g}x ({'raw counts' if v == 1.0 else 'scaled counts'})")

    # -------------------------------------------------------- connection
    def on_connect(self):
        if self.connecting or self.engine.connected:
            return
        adb = self.var_adb.get().strip().strip('"')
        dev = self.var_dev.get().strip()
        if not adb or not os.path.isfile(adb):
            messagebox.showerror("adb not found", "Select a valid adb.exe first.")
            return
        if not dev:
            messagebox.showerror("No phone", "Enter the phone's Wi-Fi ADB address or USB serial.")
            return
        self.connecting = True
        self.btn_connect.configure(state="disabled")
        self.btn_disconnect.configure(state="disabled")
        self.lbl_conn.configure(text="Connecting…", foreground="darkorange")
        threading.Thread(target=self._connect_worker, args=(adb, dev), daemon=True).start()

    def _connect_worker(self, adb, dev):
        try:
            self.engine.connect(adb, dev)
        except Exception as exc:
            self.log(f"ERROR: {exc}")
            self.ui_q.put(lambda e=str(exc): self._connect_failed(e))
            return
        serial = _norm_serial(dev)
        if self.raw_mouse is not None:
            try:
                self.raw_mouse.set_exclude_ids(phone_usb_ids(adb, serial))
            except Exception:
                pass
        on_pc = phone_hid_on_this_pc(adb, serial)
        self.engine.echo_guard = on_pc
        self._log_echo_mode(on_pc)
        threading.Thread(target=self._echo_monitor, args=(adb, serial), daemon=True).start()
        self.ui_q.put(self._connect_ok)

    def _log_echo_mode(self, on_pc):
        if on_pc:
            self.log("Loopback detected: the phone's USB HID keyboard/mouse is attached to this PC. "
                     "Echo suppression is ON — mirrored keys, clicks and movement appear on this PC "
                     "and are not sent back to the phone a second time.")
        else:
            self.log("Phone USB HID is not attached to this PC (normal mode: it is feeding the "
                     "Switch / other host).")

    def _echo_monitor(self, adb, serial):
        """Re-check periodically whether the phone's USB cable was moved to this PC."""
        while self.engine.connected and not self.closing:
            time.sleep(2.0)
            if not self.engine.connected or self.closing:
                break
            try:
                on_pc = phone_hid_on_this_pc(adb, serial)
            except Exception:
                continue
            if on_pc != self.engine.echo_guard:
                self.engine.echo_guard = on_pc
                self._log_echo_mode(on_pc)

    def _connect_ok(self):
        self.connecting = False
        self.lbl_conn.configure(text="Connected", foreground="green")
        self.btn_disconnect.configure(state="normal")
        self.btn_mirror.configure(state="normal")
        self.btn_mouse.configure(state="normal" if self.engine.stream.mouse_available else "disabled")
        self.btn_release.configure(state="normal")
        self.btn_connect.configure(state="disabled")
        self._refresh_mirror_ui()

    def _connect_failed(self, error):
        self.connecting = False
        self.btn_connect.configure(state="normal")
        self.btn_disconnect.configure(state="disabled")
        self.btn_mirror.configure(state="disabled")
        self.btn_mouse.configure(state="disabled")
        self.lbl_conn.configure(text="Not connected", foreground="gray")
        messagebox.showerror("Connection failed", error)

    def on_disconnect(self):
        if self.connecting:
            return
        self.btn_disconnect.configure(state="disabled")
        threading.Thread(target=self._disconnect_worker, daemon=True).start()

    def _disconnect_worker(self):
        try:
            self.engine.disconnect()
        except Exception as exc:
            self.log(f"ERROR while disconnecting: {exc}")
        self.ui_q.put(self._disconnected)

    def _disconnected(self):
        self.mirroring = False
        self.mouse_mirroring = False
        self.btn_connect.configure(state="normal")
        self.btn_disconnect.configure(state="disabled")
        self.btn_mirror.configure(state="disabled")
        self.btn_mouse.configure(state="disabled")
        self.btn_release.configure(state="disabled")
        self.lbl_conn.configure(text="Not connected", foreground="gray")
        self._refresh_mirror_ui()
        if self.closing:
            self._finish_close()

    def _stream_lost(self, msg):
        self.log(f"Phone stream lost: {msg}")
        self.mirroring = False
        self.mouse_mirroring = False
        self.engine.connected = False
        self.btn_connect.configure(state="normal")
        self.btn_disconnect.configure(state="disabled")
        self.btn_mirror.configure(state="disabled")
        self.btn_mouse.configure(state="disabled")
        self.btn_release.configure(state="disabled")
        self.lbl_conn.configure(text="Not connected", foreground="gray")
        self._refresh_mirror_ui()

    # -------------------------------------------------------- mirroring
    def _refresh_mirror_ui(self):
        if self.mirroring:
            self.lbl_mirror.configure(text="KEYBOARD ON", foreground="green")
            self.btn_mirror.configure(text="Stop Keyboard Mirroring")
        else:
            self.lbl_mirror.configure(text="KEYBOARD OFF", foreground="gray")
            self.btn_mirror.configure(text="Start Keyboard Mirroring")
        if self.mouse_mirroring:
            self.lbl_mouse.configure(text="MOUSE ON", foreground="green")
            self.btn_mouse.configure(text="Stop Mouse Mirroring")
        else:
            self.lbl_mouse.configure(text="MOUSE OFF", foreground="gray")
            self.btn_mouse.configure(text="Start Mouse Mirroring")

    def toggle_mirroring(self):
        if self.closing:
            return
        if self.mirroring:
            self.mirroring = False
            self.engine.set_forwarding(False)
            self.log("Keyboard mirroring OFF — keys go to this PC again.")
        else:
            if not self.engine.connected:
                self.log("Not connected — press Connect first.")
                return
            self.router.block_pc = bool(self.var_block.get())
            if self.engine.set_forwarding(True):
                self.mirroring = True
                mode = "captured (not sent to this PC)" if self.router.block_pc else "also sent to this PC"
                self.log(f"Keyboard mirroring ON — keyboard is {mode}.")
        self._refresh_mirror_ui()

    def toggle_mouse_mirroring(self):
        if self.closing:
            return
        if self.mouse_mirroring:
            self.mouse_mirroring = False
            self.engine.set_mouse_forwarding(False)
            self.log("Mouse mirroring OFF — mouse controls this PC again.")
        else:
            if not self.engine.connected:
                self.log("Not connected — press Connect first.")
                return
            if not self.engine.stream.mouse_available:
                self.log("Mouse mirroring unavailable: the phone did not expose /dev/hidg1.")
                return
            self.router.block_mouse = bool(self.var_block_mouse.get())
            self._on_mouse_speed()
            if self.engine.set_mouse_forwarding(True):
                self.mouse_mirroring = True
                mode = "captured (not sent to this PC)" if self.router.block_mouse else "also sent to this PC"
                self.log(f"Mouse mirroring ON — mouse is {mode}.")
        self._refresh_mirror_ui()

    def on_release(self):
        self.engine.reset_keys()
        self.log("Released all keys and mouse buttons on the phone.")

    # ----------------------------------------------------------- close
    def _on_close(self):
        if self.closing:
            return
        self.closing = True
        self.mirroring = False
        self.mouse_mirroring = False
        self.engine.set_forwarding(False)
        self.engine.set_mouse_forwarding(False)
        if self.connecting or self.engine.connected:
            self.lbl_conn.configure(text="Closing…", foreground="darkorange")
            threading.Thread(target=self._disconnect_worker, daemon=True).start()
        else:
            self._finish_close()

    def _finish_close(self):
        for attr in ("hook", "mouse_hook", "raw_mouse"):
            h = getattr(self, attr)
            if h is not None:
                try:
                    h.stop()
                except Exception:
                    pass
                setattr(self, attr, None)
        self.closed = True
        self.destroy()


def main():
    if os.name != "nt":
        print("This app captures the keyboard on Windows only.")
        return 1
    App().mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
