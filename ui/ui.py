#!/usr/bin/env python3
"""
Serve a web page that shows the emulated Nest (diamond3, j49 or diamond;
--name says which) as a person would see it — the round face with its
screen, the rotating wheel and the button — with the console alongside.

run.sh --ui starts this next to QEMU. Everything it knows comes from the
flintstone.board chardev (see hw/arm/flintstone_board.c): the page's
button drives the line the gpio-keys node listens on, and the firmware's
own driven lines (poweroff, wifi reset, hall power, battery divider)
are reported as they change. The wheel is a machine property the page
sets through QMP (the adc model turns the detent count into the two Hall
samples). The screen comes from QMP screendump, converted to PNG here and
streamed over SSE. Nothing in the firmware knows it is being watched.

The log is the guest's serial console, which QEMU serves on a socket
(--console), so the page reads exactly what the terminal sees.

Standard library only:

    ui.py --board /tmp/nest-ui.XXXX/board.sock
          [--qmp QMP.sock] [--console tcp:HOST:PORT] [--port 8075]
          [--pins button=HU-BUTTON,...]
          [--parent PID --cleanup DIR]
"""
import argparse
import base64
import codecs
import collections
import errno
import hashlib
import json
import os
import queue
import re
import shutil
import signal
import socket
import socketserver
import struct
import sys
import termios
import threading
import time
import urllib.parse
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fs_channel import FileChannel, LIMIT
from gdb_session import GdbSession
from backplate import Rt1061Backplate

HERE = os.path.dirname(os.path.abspath(__file__))
# The page's wordmark typeface (Inter, SIL OFL; see fonts/OFL-Inter.txt).
FONTS = os.path.join(HERE, "fonts")

def dial(spec, timeout=5):
    """
    Connect to "tcp:HOST:PORT" or "unix:PATH" (a bare path also works).
    QEMU may be in a container, so everything runs over TCP there; native
    builds can use unix sockets.
    """
    if spec.startswith("tcp:"):
        _, host, port = spec.split(":", 2)
        sock = socket.create_connection((host, int(port)), timeout=timeout)
        return sock
    path = spec[5:] if spec.startswith("unix:") else spec
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    sock.connect(path)
    sock.settimeout(None)
    return sock

def parse_pins(spec):
    """
    'button=HU-BUTTON,poweroff=POWEROFF' -> {"button": "HU-BUTTON", ...}.
    """
    return dict(kv.split("=", 1) for kv in (spec or "").split(",") if "=" in kv)


class Board:
    """The line state QEMU reports, and the listeners waiting on it."""

    def __init__(self, spec):
        self.spec = spec
        self.lock = threading.Lock()
        self.pins = {}
        self.linked = False
        self.sensor = False
        self.sock = None
        self.listeners = []

    def snapshot(self):
        with self.lock:
            return {"linked": self.linked, "pins": dict(self.pins),
                    "sensor": self.sensor}

    def subscribe(self):
        q = queue.Queue()
        with self.lock:
            self.listeners.append(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            self.listeners.remove(q)

    def publish(self):
        state = self.snapshot()
        with self.lock:
            for q in self.listeners:
                q.put(state)

    def publish_tone(self, hz, t):
        """The piezo starts (hz) or stops (0) at guest time t (us). Each one
        goes out, unlike line states, which coalesce: a click is 3 ms."""
        with self.lock:
            for q in self.listeners:
                q.put({"tone": {"hz": hz, "t": t}})

    def follow_sensor(self, path):
        """The temperature sensor in radio range. Its launcher sends the MHz
        of each packet the radio transmits, and "on" twice a second."""
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        sock.bind(path)
        sock.settimeout(2)
        while True:
            try:
                message = sock.recv(16)
            except TimeoutError:
                message = b""
            if self.sensor != bool(message):
                self.sensor = bool(message)
                self.publish()
            if message.isdigit():
                with self.lock:
                    for q in self.listeners:
                        q.put({"packet": int(message)})

    def drive(self, line, level):
        with self.lock:
            sock = self.sock
        if sock:
            sock.sendall(f"set {line} {level}\n".encode())

    def run(self):
        """Follow the chardev for as long as QEMU lives, and across restarts."""
        while True:
            sock = None
            try:
                # A connect can block while QEMU still holds a previous
                # client (it serves one at a time), so bound it and retry.
                sock = dial(self.spec, timeout=2)
                sock.settimeout(None)
                with self.lock:
                    self.sock = sock
                sock.sendall(b"dump\n")
                self.follow(sock)
            except OSError:
                pass
            # QEMU exited (the guest powered off), restarted, or turned us away.
            with self.lock:
                was_linked = self.linked
                self.sock = None
                self.linked = False
                self.pins = {}
            if sock:
                sock.close()
            if was_linked:
                self.publish()
            time.sleep(0.2)

    def follow(self, sock):
        buf = b""
        while True:
            data = sock.recv(4096)
            if not data:
                return
            # Connected is not linked: a second client waits in QEMU's
            # listen backlog, and only hears anything once it is served.
            with self.lock:
                self.linked = True
            buf += data
            *lines, buf = buf.split(b"\n")
            for line in lines:
                parts = line.decode(errors="replace").split()
                # "POWEROFF out 1000 1234567"
                if len(parts) >= 3 and parts[2].isdigit():
                    with self.lock:
                        self.pins[parts[0]] = int(parts[2])
                    # "BEEPER out 2000 1234567": the piezo, level in Hz
                    if parts[0] == "BEEPER" and len(parts) >= 4 and \
                            parts[3].isdigit():
                        self.publish_tone(int(parts[2]), int(parts[3]))
            self.publish()


class ConsoleLog:
    """
    The device's console, connected live. QEMU serves the serial on a
    socket (its own logfile= would hide inside a container's cache), so
    this client reads what the terminal would, replays it to new viewers
    and accepts input back from the page. Two views of the same stream:
    lines (for the scripts) and the raw text (for the page's terminal).
    """

    KEEP = 4000                            # lines a new viewer is replayed
    KEEP_RAW = 256 * 1024                  # raw text a new terminal replays

    def __init__(self, spec, echo=False):
        self.spec = spec
        self.echo = echo        # also copy the console to our stdout
        self.lock = threading.Lock()
        self.lines = []
        self.listeners = []
        self.raw = ""
        self.total = 0          # characters ever received: raw ends here
        self.arrived = threading.Condition(self.lock)
        self.raw_listeners = []
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.sock = None
        self.pending = b""      # input waiting for the socket to come back

    def subscribe_raw(self):
        q = queue.Queue()
        with self.lock:
            self.raw_listeners.append(q)
            return q, self.raw

    def unsubscribe_raw(self, q):
        with self.lock:
            self.raw_listeners.remove(q)

    def subscribe(self):
        q = queue.Queue()
        with self.lock:
            self.listeners.append(q)
            return q, list(self.lines)

    def unsubscribe(self, q):
        with self.lock:
            self.listeners.remove(q)

    def read(self, since=None, wait=0.0):
        """
        The console text after offset `since` (characters since this
        process started), waiting up to `wait` s for some to arrive. No
        `since`, or one from before a restart, reads the whole replay
        buffer. Returns (start, end, text); start > since means the text
        in between has already scrolled out of the buffer.
        """
        with self.arrived:
            if since is None or since > self.total:
                since = self.total - len(self.raw)
            self.arrived.wait_for(lambda: self.total > since, wait)
            first = self.total - len(self.raw)
            start = max(since, first)
            return start, self.total, self.raw[start - first:]

    def send(self, text):
        data = text.encode() if isinstance(text, str) else text
        with self.lock:
            sock = self.sock
            if not sock:
                self.pending += data
                return
        try:
            sock.sendall(data)
        except OSError:
            pass

    def run(self):
        buf = b""
        while True:
            try:
                sock = dial(self.spec, timeout=2)
                sock.settimeout(None)
                with self.lock:
                    self.sock = sock
                    pending, self.pending = self.pending, b""
                if pending:
                    sock.sendall(pending)
                buf = b""
                while True:
                    data = sock.recv(4096)
                    if not data:
                        raise OSError("console closed")
                    if self.echo:
                        sys.stdout.buffer.write(data)
                        sys.stdout.buffer.flush()
                    self._push_raw(self.decoder.decode(data))
                    buf += data
                    *lines, buf = buf.split(b"\n")
                    if lines:
                        self._push(l.strip(b"\r") for l in lines)
            except OSError:
                pass
            with self.lock:
                self.sock = None
            time.sleep(0.3)

    def _push_raw(self, text):
        if not text:
            return
        with self.lock:
            self.raw = (self.raw + text)[-self.KEEP_RAW:]
            self.total += len(text)
            self.arrived.notify_all()
            for q in self.raw_listeners:
                q.put(text)

    def _push(self, lines):
        text = [l.decode(errors="replace") for l in lines if l.strip()]
        if not text:
            return
        with self.lock:
            self.lines = (self.lines + text)[-self.KEEP:]
            for q in self.listeners:
                q.put(text)


def ppm_to_png(data):
    """QEMU screendump PPM (P6) -> PNG bytes. Returns (png, digest)."""
    # "P6", then width, height and maxval separated by whitespace (with
    # optional comments), then exactly one whitespace byte before the
    # pixels - which may themselves start with whitespace-valued bytes.
    m = re.match(rb"P6(?:\s+|#[^\n]*\n)+(\d+)(?:\s+|#[^\n]*\n)+(\d+)"
                 rb"(?:\s+|#[^\n]*\n)+(\d+)\s", data)
    if not m:
        raise ValueError("not a P6 PPM")
    w, h = int(m.group(1)), int(m.group(2))
    raw = data[m.end():m.end() + w * h * 3]

    def chunk(tag, payload):
        c = struct.pack(">I", len(payload)) + tag + payload
        return c + struct.pack(">I", zlib.crc32(tag + payload) & 0xffffffff)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    stride = w * 3
    scanlines = b"".join(b"\x00" + raw[y:y + stride] for y in range(0, len(raw), stride))
    idat = zlib.compress(scanlines, 4)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) \
        + chunk(b"IEND", b"")
    return png, hashlib.sha1(png).hexdigest()[:16]


def frame_event(name, frame):
    """A frame as a server-sent event: its number and when it was grabbed
    (ms, this host's monotonic clock) as the event's id, the PNG as data."""
    png, stamp, n = frame
    head = f"event: {name}\n" if name else ""
    return f"{head}id: {n}@{stamp}\ndata: {png}\n\n".encode()


class Latest:
    """A viewer's mailbox: the newest frame and the newest fps, nothing
    older. A viewer slower than the screen skips frames instead of falling
    behind."""

    def __init__(self):
        self.cond = threading.Condition()
        self.frame = None
        self.fps = None

    def put(self, frame=None, fps=None):
        with self.cond:
            if frame is not None:
                self.frame = frame
            if fps is not None:
                self.fps = fps
            self.cond.notify()

    def get(self, timeout):
        """Returns (frame, fps), each None if unchanged; (None, None) on
        timeout."""
        with self.cond:
            if self.frame is None and self.fps is None:
                self.cond.wait(timeout)
            frame, fps, self.frame, self.fps = self.frame, self.fps, None, None
            return frame, fps


class Screen:
    """QMP screendump polled faster than the panel refreshes (60 Hz), so
    every frame the guest shows is caught; each new one is pushed to the
    viewers, with how many new frames the guest showed in the last second."""

    def __init__(self, qmp, tmpfile, period=0.01):
        self.qmp = qmp
        self.tmp = tmpfile          # a path QEMU and this process can see
        self.period = period
        self.lock = threading.Lock()
        self.listeners = []
        self.frame = None            # (base64 png, grabbed at, number)
        self.digest = None
        self.count = 0
        self.shown = collections.deque()    # times of new frames, last 1 s

    def subscribe(self):
        q = Latest()
        with self.lock:
            self.listeners.append(q)
            backlog = self.frame
        return q, backlog

    def unsubscribe(self, q):
        with self.lock:
            self.listeners.remove(q)

    def latest(self):
        """The newest frame as PNG bytes, or None before the first."""
        with self.lock:
            frame = self.frame
        return base64.b64decode(frame[0]) if frame else None

    def grab(self):
        r = self.qmp.execute("screendump",
                             {"filename": self.tmp, "format": "ppm"})
        if "error" in r:
            return
        try:
            with open(self.tmp, "rb") as f:
                data = f.read()
        except OSError:
            return
        # Only a new frame is worth encoding.
        digest = hashlib.sha1(data).digest()
        if digest == self.digest:
            return
        try:
            png, _ = ppm_to_png(data)
        except (ValueError, struct.error, IndexError):
            return                  # caught mid-write: the next poll has it
        # Stamped when grabbed (ms of this host's monotonic clock), so a
        # viewer slower than the screen still knows when each frame showed.
        frame = (base64.b64encode(png).decode("ascii"),
                 int(time.monotonic() * 1000), self.count)
        with self.lock:
            self.digest = digest
            self.frame = frame
            self.count += 1
            self.shown.append(time.monotonic())
            for q in self.listeners:
                q.put(frame=frame)

    def fps(self):
        now = time.monotonic()
        with self.lock:
            while self.shown and self.shown[0] < now - 1:
                self.shown.popleft()
            n = len(self.shown)
            for q in self.listeners:
                q.put(fps=n)

    def run(self):
        last = time.monotonic()
        while True:
            time.sleep(self.period)
            if self.qmp:
                self.grab()
            if time.monotonic() - last >= 1:
                last = time.monotonic()
                self.fps()


class Qmp:
    """Just enough QMP for screendump and qom-get/qom-set on /machine."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.sock = None
        self.buf = b""

    def _line(self):
        while b"\n" not in self.buf:
            data = self.sock.recv(65536)
            if not data:
                raise OSError("QMP closed")
            self.buf += data
        line, self.buf = self.buf.split(b"\n", 1)
        return json.loads(line)

    def _call(self, command, arguments=None):
        msg = {"execute": command}
        if arguments:
            msg["arguments"] = arguments
        self.sock.sendall(json.dumps(msg).encode() + b"\n")
        while True:
            reply = self._line()
            if "return" in reply or "error" in reply:  # not an event
                return reply

    def execute(self, command, arguments=None):
        with self.lock:
            for attempt in (0, 1):
                try:
                    if not self.sock:
                        self.sock = dial(self.path)
                        self.buf = b""
                        self._line()                    # the greeting
                        self._call("qmp_capabilities")
                    return self._call(command, arguments)
                except (OSError, ValueError):
                    if self.sock:
                        self.sock.close()
                    self.sock = None
            return {"error": {"desc": "QEMU is not reachable"}}

    def wheel_position(self):
        r = self.execute("qom-get", {"path": "/machine",
                                     "property": "wheel-position"})
        if "return" in r:
            return int(r["return"])
        return None

    def turn_wheel(self, delta):
        pos = self.wheel_position()
        if pos is None:
            return {"error": {"desc": "the wheel is not reachable"}}
        r = self.execute("qom-set", {"path": "/machine",
                                     "property": "wheel-position",
                                     "value": pos + int(delta)})
        return r if "error" in r else {"return": pos + int(delta)}

    def warm_sensor(self, delta):
        """Change the temperature sensor's room by delta (C), within 0-50 C."""
        where = {"path": "/machine/tmp112", "property": "temperature"}
        r = self.execute("qom-get", where)
        if "error" in r or not delta:
            return r
        value = min(max(r["return"] + round(delta * 1000), 0), 50000)
        r = self.execute("qom-set", {**where, "value": value})
        return r if "error" in r else {"return": value}


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # HTTPServer's own server_bind resolves this host's FQDN, which can
        # stall for tens of seconds on slow reverse DNS. Nothing uses it.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def backplate_control(spec, want):
    """One change to a UART backplate service or the local RT1061 adapter."""
    if isinstance(spec, Rt1061Backplate):
        return spec.control(want)
    _, host, port = spec.split(":", 2)
    with socket.create_connection((host, int(port)), timeout=5) as s, \
            s.makefile("rwb") as f:
        f.write(json.dumps(want).encode() + b"\n")
        f.flush()
        return json.loads(f.readline() or b"{}")


def zigbee_control(spec, command):
    """One line to ezsp_ncp.py's control port, and its JSON answer."""
    _, host, port = spec.split(":", 2)
    with socket.create_connection((host, int(port)), timeout=5) as s, \
            s.makefile("rwb") as f:
        f.write(command.encode() + b"\n")
        f.flush()
        return json.loads(f.readline() or b"{}")


def make_handler(board, log, screen, qmp, pins, name, backplate=None, filesystem=None,
                 debugger=None, face="steel", zigbee=None, sensor=None):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def send_body(self, code, ctype, body):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass                    # the page gave up on it (a poll)

        def start_events(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

        def do_GET(self):
            if self.path == "/":
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    self.send_body(200, "text/html; charset=utf-8", f.read())
            elif self.path == "/config":
                body = json.dumps({"pins": pins, "name": name, "face": face}).encode()
                self.send_body(200, "application/json", body)
            elif self.path == "/usb":
                self.usb({})
            elif self.path == "/fs":
                self.send_body(200, "application/json", json.dumps({
                    "mode": filesystem.mode if filesystem else None,
                    "failed": filesystem.failed if filesystem else None,
                }).encode())
            elif urllib.parse.urlsplit(self.path).path == "/fs/file":
                self.file_transfer(False)
            elif self.path == "/wheel":
                pos = qmp.wheel_position() if qmp else None
                self.send_body(200, "application/json",
                               json.dumps({"position": pos}).encode())
            elif self.path == "/events":
                self.events()
            elif self.path == "/stream":
                self.stream()
            elif self.path == "/screen":
                self.screen_stream()
            elif self.path == "/screen.png":
                png = screen.latest()
                if png:
                    self.send_body(200, "image/png", png)
                else:
                    self.send_body(503, "text/plain", b"no frame yet\n")
            elif self.path == "/state":
                state = board.snapshot()
                state.update(wiring=pins, name=name,
                             wheel=qmp.wheel_position() if qmp else None)
                self.send_body(200, "application/json", json.dumps(state).encode())
            elif self.path.startswith("/console/read"):
                self.console_read()
            elif self.path == "/logs":
                self.logs()
            elif self.path == "/console/raw":
                self.console_raw()
            elif self.path.startswith("/vendor/"):
                self.vendor(self.path[len("/vendor/"):])
            elif self.path.startswith("/font/"):
                self.font(self.path[len("/font/"):])
            elif self.path == "/favicon.ico":
                with open(os.path.join(HERE, "favicon.ico"), "rb") as f:
                    self.send_body(200, "image/x-icon", f.read())
            else:
                self.send_body(404, "text/plain", b"not found\n")

        def usb(self, want):
            if not qmp:
                self.send_body(503, "text/plain", b"no QMP\n")
                return
            if not isinstance(want, dict) or set(want) - {"connected"} or \
                    ("connected" in want and type(want["connected"]) is not bool):
                self.send_body(400, "text/plain", b"connected must be a boolean\n")
                return
            if "connected" in want:
                result = qmp.execute("qom-set", {"path": "/machine",
                                     "property": "usb-connected",
                                     "value": want["connected"]})
                if "error" in result:
                    self.send_body(503, "application/json", json.dumps(result).encode())
                    return
            state = {}
            for key, prop in (("connected", "usb-connected"), ("vbus", "usb-vbus")):
                result = qmp.execute("qom-get", {"path": "/machine", "property": prop})
                if "error" in result:
                    self.send_body(503, "application/json", json.dumps(result).encode())
                    return
                state[key] = result["return"]
            self.send_body(200, "application/json", json.dumps(state).encode())

        def do_POST(self):
            if self.path == "/gdb":
                n = int(self.headers.get("Content-Length") or 0)
                if n < 0 or n > 140000:
                    self.close_connection = True
                    self.send_body(400, "text/plain", b"GDB request too large\n")
                    return
                body = self.rfile.read(n)
                if not debugger:
                    self.send_body(503, "text/plain", b"GDB disabled: start with --ui --gdb\n")
                    return
                try:
                    result = debugger.execute(json.loads(body or b"{}"))
                except ValueError as error:
                    self.send_body(400, "text/plain", str(error).encode())
                except OSError as error:
                    self.send_body(503, "text/plain", str(error).encode())
                else:
                    self.send_body(200, "application/json", json.dumps(result).encode())
                return
            # The press and the release are separate so a hold lasts as
            # long as the pointer is down; the firmware times any holds
            # off the line itself.
            # Each answers with when the line changed, on the frames' clock
            # (ms of this host's monotonic clock, as /screen stamps them),
            # so an input can be timed against the frames it causes.
            if urllib.parse.urlsplit(self.path).path == "/fs/file":
                self.file_transfer(True)
            elif self.path == "/button/press" and "button" in pins:
                board.drive(pins["button"], 1)
                self.send_body(200, "application/json",
                               json.dumps({"at": int(time.monotonic() * 1000)}).encode())
            elif self.path == "/button/release" and "button" in pins:
                board.drive(pins["button"], 0)
                self.send_body(200, "application/json",
                               json.dumps({"at": int(time.monotonic() * 1000)}).encode())
            elif self.path == "/wheel/turn":
                if not qmp:
                    self.send_body(503, "text/plain", b"no QMP\n")
                    return
                n = int(self.headers.get("Content-Length") or 0)
                try:
                    want = json.loads(self.rfile.read(n) or b"{}")
                except ValueError:
                    want = None
                if not isinstance(want, dict) or \
                        not isinstance(want.get("delta"), int):
                    self.send_body(400, "text/plain", b"bad delta\n")
                    return
                # With pace_ms the detents come one at a time that far
                # apart, timed here rather than by the caller's requests.
                pace = want.get("pace_ms")
                if isinstance(pace, (int, float)) and pace > 0 and abs(want["delta"]) > 1:
                    step = 1 if want["delta"] > 0 else -1
                    due = time.monotonic()
                    for _ in range(abs(want["delta"])):
                        r = qmp.turn_wheel(step)
                        if "error" in r:
                            break
                        due += pace / 1000
                        time.sleep(max(0, due - time.monotonic()))
                else:
                    r = qmp.turn_wheel(want["delta"])
                body = json.dumps({"position": r.get("return"),
                                   "error": r.get("error", {}).get("desc")})
                self.send_body(200 if "return" in r else 500,
                               "application/json", body.encode())
            elif self.path == "/sensor":
                n = int(self.headers.get("Content-Length") or 0)
                try:
                    delta = float(json.loads(self.rfile.read(n) or b"{}").get("delta", 0))
                except (ValueError, TypeError, AttributeError):
                    self.send_body(400, "text/plain", b"bad delta\n")
                    return
                if not sensor:
                    self.send_body(503, "text/plain", b"no temperature sensor\n")
                    return
                r = sensor.warm_sensor(delta)
                body = json.dumps({"temperature": r["return"] / 1000 if "return" in r else None,
                                   "error": r.get("error", {}).get("desc")})
                self.send_body(200 if "return" in r else 500,
                               "application/json", body.encode())
            elif self.path == "/console/send":
                # A line typed on the page, into the guest's console.
                if not log:
                    self.send_body(503, "text/plain", b"no console\n")
                    return
                n = int(self.headers.get("Content-Length") or 0)
                log.send(self.rfile.read(n).decode(errors="replace") + "\r")
                self.send_body(204, "text/plain", b"")
            elif self.path == "/console/input":
                # Keystrokes from the page's terminal, sent as typed.
                if not log:
                    self.send_body(503, "text/plain", b"no console\n")
                    return
                n = int(self.headers.get("Content-Length") or 0)
                log.send(self.rfile.read(n).decode(errors="replace"))
                self.send_body(204, "text/plain", b"")
            elif self.path == "/usb":
                n = int(self.headers.get("Content-Length") or 0)
                try:
                    want = json.loads(self.rfile.read(n) or b"{}")
                except ValueError:
                    self.send_body(400, "text/plain", b"bad JSON\n")
                    return
                self.usb(want)
            elif self.path == "/qmp":
                # {"execute": ..., "arguments": {...}}, passed to QEMU as is.
                if not qmp:
                    self.send_body(503, "text/plain", b"no QMP\n")
                    return
                n = int(self.headers.get("Content-Length") or 0)
                try:
                    want = json.loads(self.rfile.read(n) or b"{}")
                except ValueError:
                    want = None
                if not isinstance(want, dict) or \
                        not isinstance(want.get("execute"), str):
                    self.send_body(400, "text/plain", b"bad command\n")
                    return
                # State changes must not interrupt a borrowed syscall context
                # or bypass a persistent GDB session's run-state tracking.
                guarded = want["execute"] in ("stop", "cont", "system_reset", "system_powerdown",
                                               "quit", "human-monitor-command")
                if debugger and guarded:
                    if not debugger.lock.acquire(blocking=False):
                        self.send_body(409, "text/plain", b"debugger busy; retry\n")
                        return
                    try:
                        if debugger.debug:
                            self.send_body(409, "text/plain", b"GDB session active; use GDB controls or detach\n")
                            return
                        r = qmp.execute(want["execute"], want.get("arguments"))
                    finally:
                        debugger.lock.release()
                else:
                    r = qmp.execute(want["execute"], want.get("arguments"))
                self.send_body(200, "application/json", json.dumps(r).encode())
            elif self.path == "/zigbee":
                # {"command": "status"}: one line to the radio model (--zigbee).
                if not zigbee:
                    self.send_body(503, "text/plain", b"no zigbee radio (run.sh --zigbee)\n")
                    return
                n = int(self.headers.get("Content-Length") or 0)
                try:
                    want = json.loads(self.rfile.read(n) or b"{}")
                    r = zigbee_control(zigbee, str(want.get("command") or "status"))
                except (ValueError, AttributeError):
                    self.send_body(400, "text/plain", b"bad JSON\n")
                    return
                except OSError as e:
                    self.send_body(502, "text/plain", f"{e}\n".encode())
                    return
                self.send_body(400 if "error" in r else 200, "application/json",
                               json.dumps(r).encode())
            elif self.path == "/backplate":
                # {"temp": ..., "wires": [...], "detached": true, ...}: {}
                # reads the state.
                if not backplate:
                    self.send_body(503, "text/plain", b"no backplate control\n")
                    return
                n = int(self.headers.get("Content-Length") or 0)
                try:
                    want = json.loads(self.rfile.read(n) or b"{}")
                    # "detached" is the board's detect line, not backplate.py's.
                    detached = (want.pop("detached", None)
                                if isinstance(want, dict) and
                                not isinstance(backplate, Rt1061Backplate) else None)
                    if detached is not None:
                        board.drive("BP-DETACHED", 1 if detached else 0)
                    r = backplate_control(backplate, want)
                except ValueError:
                    self.send_body(400, "text/plain", b"bad JSON\n")
                    return
                except OSError as e:
                    self.send_body(502, "text/plain", f"{e}\n".encode())
                    return
                self.send_body(400 if "error" in r else 200, "application/json",
                               json.dumps(r).encode())
            elif self.path == "/fs":
                # {"reset": true}: clear the wedged-debugger latch after the
                # task-restore failure left QEMU stopped; resume QEMU via
                # POST /qmp {"execute": "cont"} first, then reset here.
                if not filesystem:
                    self.send_body(503, "text/plain",
                                   b"filesystem channel disabled: start with --fs ro or --fs rw\n")
                    return
                n = int(self.headers.get("Content-Length") or 0)
                try:
                    want = json.loads(self.rfile.read(n) or b"{}")
                except ValueError:
                    self.send_body(400, "text/plain", b"bad JSON\n")
                    return
                if isinstance(want, dict) and want.get("reset"):
                    filesystem.failed = False
                self.send_body(200, "application/json", json.dumps({
                    "mode": filesystem.mode, "failed": filesystem.failed}).encode())
            else:
                self.send_body(404, "text/plain", b"not found\n")

        def stream(self):
            """Board, display and console share one browser connection."""
            self.start_events()
            states = board.subscribe()
            frames, frame = screen.subscribe()
            chunks, chunk = log.subscribe_raw() if log else (None, "")
            try:
                self.wfile.write(f"event: console-backlog\ndata: {json.dumps(chunk)}\n\n".encode())
                chunk = ""
                state = board.snapshot()
                heartbeat = time.monotonic()
                while True:
                    while not states.empty():
                        item = states.get_nowait()
                        if "linked" in item:
                            state = item
                            continue
                        for event, data in item.items():
                            self.wfile.write((f"event: {event}\ndata: " +
                                              json.dumps(data) + "\n\n").encode())
                    if state is not None:
                        self.wfile.write(f"data: {json.dumps(state)}\n\n".encode())
                        state = None
                    if frame:
                        self.wfile.write(frame_event("frame", frame))
                    if chunks is not None:
                        while not chunks.empty():
                            chunk += chunks.get_nowait()
                    if chunk:
                        self.wfile.write(f"event: console\ndata: {json.dumps(chunk)}\n\n".encode())
                        chunk = ""
                    if time.monotonic() - heartbeat >= 15:
                        self.wfile.write(b": keep-alive\n\n")
                        heartbeat = time.monotonic()
                    self.wfile.flush()
                    frame, fps = frames.get(timeout=0.02)
                    if fps is not None:
                        self.wfile.write(f"event: fps\ndata: {fps}\n\n".encode())
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                board.unsubscribe(states)
                screen.unsubscribe(frames)
                if chunks is not None:
                    log.unsubscribe_raw(chunks)

        def events(self):
            self.start_events()
            q = board.subscribe()
            try:
                state = board.snapshot()
                while True:
                    if state is not None:
                        self.wfile.write(f"data: {json.dumps(state)}\n\n".encode())
                    self.wfile.flush()
                    try:
                        item = q.get(timeout=15)
                    except queue.Empty:
                        item = board.snapshot()     # keep-alive
                    # Coalesce a burst of states into the latest; tones and
                    # the sensor's packets all go.
                    state = None
                    while True:
                        if "linked" in item:
                            state = item
                        else:
                            for event, data in item.items():
                                self.wfile.write((f"event: {event}\ndata: " +
                                                  json.dumps(data) +
                                                  "\n\n").encode())
                        if q.empty():
                            break
                        item = q.get_nowait()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                board.unsubscribe(q)

        def screen_stream(self):
            self.start_events()
            q, backlog = screen.subscribe()
            try:
                if backlog:
                    self.wfile.write(frame_event(None, backlog))
                    self.wfile.flush()
                while True:
                    frame, fps = q.get(timeout=15)
                    if frame is None and fps is None:
                        self.wfile.write(b": keep-alive\n\n")
                    if fps is not None:
                        self.wfile.write(f"event: fps\ndata: {fps}\n\n".encode())
                    if frame:
                        self.wfile.write(frame_event(None, frame))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                screen.unsubscribe(q)

        def vendor(self, name):
            """Third-party page assets kept next to index.html (xterm.js)."""
            types = {".js": "text/javascript", ".css": "text/css"}
            ext = os.path.splitext(name)[1]
            path = os.path.join(HERE, "vendor", name)
            if "/" in name or ext not in types or not os.path.isfile(path):
                self.send_body(404, "text/plain", b"not found\n")
                return
            with open(path, "rb") as f:
                self.send_body(200, types[ext] + "; charset=utf-8", f.read())

        def file_transfer(self, writing):
            if not filesystem:
                self.close_connection = True
                self.send_body(503, "text/plain", b"filesystem channel disabled: start with --fs ro or --fs rw\n")
                return
            try:
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                path = query.get("path", [""])[0]
                data = None
                if writing:
                    count = int(self.headers.get("Content-Length", "0"))
                    if count < 0 or count > LIMIT:
                        self.close_connection = True
                        raise ValueError("filesystem transfers are limited to 16 MiB")
                    data = self.rfile.read(count)
                    if len(data) != count:
                        raise ValueError("incomplete upload")
                with filesystem.lock:
                    if filesystem.debug_active:
                        raise OSError("GDB session active; detach it before filesystem access")
                    if qmp:
                        status = qmp.execute("query-status")
                        if not status.get("return", {}).get("running"):
                            raise OSError("filesystem access needs a running Linux kernel; resume QEMU first")
                    result = filesystem.transfer(path, data, query.get("mode", [None])[0])
                self.send_body(200, "application/octet-stream", result)
            except ValueError as error:
                self.send_body(400, "text/plain", str(error).encode())
            except OSError as error:
                if filesystem.failed and qmp:
                    qmp.execute("stop")
                status = (404 if error.errno == errno.ENOENT else
                          403 if isinstance(error, PermissionError) or error.errno == errno.EROFS else 503)
                self.send_body(status, "text/plain", str(error).encode())

        def font(self, name):
            """A webfont kept next to the page."""
            path = os.path.join(FONTS, name)
            if "/" in name or not name.endswith(".ttf") or not os.path.isfile(path):
                self.send_body(404, "text/plain", b"not found\n")
                return
            with open(path, "rb") as f:
                self.send_body(200, "font/ttf", f.read())

        def console_read(self):
            """The console from an offset: JSON {start, end, text}.
            ?since=N reads on from N (end of the last read), waiting up
            to ?wait=S seconds for something new."""
            if not log:
                self.send_body(503, "text/plain", b"no console\n")
                return
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            try:
                since = int(q["since"][0]) if "since" in q else None
                wait = min(max(float(q.get("wait", ["0"])[0]), 0.0), 30.0)
            except ValueError:
                self.send_body(400, "text/plain", b"bad since or wait\n")
                return
            start, end, text = log.read(since, wait)
            body = json.dumps({"start": start, "end": end, "text": text})
            self.send_body(200, "application/json", body.encode())

        def console_raw(self):
            """The console as the terminal sees it: JSON text chunks, SSE."""
            if not log:
                self.send_body(503, "text/plain", b"no console\n")
                return
            self.start_events()
            q, backlog = log.subscribe_raw()
            try:
                chunk = backlog
                while True:
                    if chunk:
                        self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                        self.wfile.flush()
                    try:
                        chunk = q.get(timeout=15)
                        while not q.empty():        # coalesce a burst
                            chunk += q.get_nowait()
                    except queue.Empty:
                        self.wfile.write(b": keep-alive\n\n")
                        chunk = ""
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                log.unsubscribe_raw(q)

        def logs(self):
            """The device's console, as Server-Sent Events, backlog first."""
            if not log:
                self.send_body(503, "text/plain", b"no console log\n")
                return
            self.start_events()
            q, backlog = log.subscribe()
            try:
                lines = backlog
                while True:
                    for line in lines:
                        self.wfile.write(f"data: {line}\n\n".encode())
                    self.wfile.flush()
                    try:
                        lines = q.get(timeout=15)
                    except queue.Empty:
                        self.wfile.write(b": keep-alive\n\n")
                        lines = []
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                log.unsubscribe(q)

    return Handler


# The terminal's settings before Keyboard made it raw, to put back on exit.
saved_tty = None


def restore_tty():
    global saved_tty
    if saved_tty is not None:
        termios.tcsetattr(0, termios.TCSADRAIN, saved_tty)
        saved_tty = None


class Keyboard:
    """
    run.sh's terminal as a second keyboard on the console, beside the
    page's: raw, so every key (Ctrl-C included) goes to the guest, whose
    echo comes back to both. Ctrl-] quits QEMU, as does Ctrl-A X as under
    -nographic; Ctrl-A Ctrl-A sends a Ctrl-A.
    """

    def __init__(self, log, qmp, parent):
        self.log = log
        self.qmp = qmp
        self.parent = parent

    def run(self):
        global saved_tty
        saved_tty = termios.tcgetattr(0)
        raw = termios.tcgetattr(0)
        raw[0] &= ~(termios.BRKINT | termios.ICRNL | termios.INPCK |
                    termios.ISTRIP | termios.IXON)
        raw[3] &= ~(termios.ECHO | termios.ICANON | termios.IEXTEN |
                    termios.ISIG)
        raw[6][termios.VMIN], raw[6][termios.VTIME] = 1, 0
        termios.tcsetattr(0, termios.TCSADRAIN, raw)   # output as it was
        escape = False
        while True:
            data = os.read(0, 1024)
            if not data:
                return
            out = bytearray()
            for b in data:
                if escape:
                    escape = False
                    if b in (ord("x"), ord("X")):
                        self.quit()
                        return
                    if b != 0x01:
                        continue
                elif b == 0x01:
                    escape = True
                    continue
                elif b == 0x1d:                         # Ctrl-]
                    self.quit()
                    return
                out.append(b)
            if out:
                self.log.send(bytes(out))

    def quit(self):
        restore_tty()
        sys.stderr.write("\r\nQEMU: quit\r\n")
        if self.qmp:
            # QEMU may be gone before its answer makes it out: no answer
            # proves nothing, so watch for it to go instead.
            self.qmp.execute("quit")
        if not self.parent:
            return
        for _ in range(50):
            try:
                os.kill(self.parent, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        os.kill(self.parent, signal.SIGTERM)    # docker run passes it on


def leave(cleanup):
    try:
        restore_tty()
    except (termios.error, OSError):
        pass                    # the terminal went first; leave all the same
    if cleanup:
        shutil.rmtree(cleanup, ignore_errors=True)
    os._exit(0)


def follow_parent(pid, cleanup):
    """Go when QEMU goes: run.sh execs it, so it keeps run.sh's PID. Watched
    by reparenting, not kill(pid, 0): a dead QEMU stays a zombie (and its
    PID can be reused) until whoever started run.sh reaps it."""
    while os.getppid() == pid:
        time.sleep(0.2)
    leave(cleanup)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--board", required=True,
                    help="flintstone.board chardev (tcp:HOST:PORT or path)")
    ap.add_argument("--qmp", help="QEMU's QMP (tcp:HOST:PORT or path)")
    ap.add_argument("--console", help="the guest's serial (tcp:HOST:PORT or path)")
    ap.add_argument("--fs", help="filesystem debugger endpoint (tcp:HOST:PORT)")
    ap.add_argument("--fs-mode", choices=("ro", "rw"), default="ro")
    ap.add_argument("--gdb", help="GDB endpoint (tcp:HOST:PORT); may share --fs")
    ap.add_argument("--echo-console", action="store_true",
                    help="also print the console on stdout (run.sh's terminal)")
    ap.add_argument("--keyboard", action="store_true",
                    help="type into the console from stdin, a terminal "
                         "(Ctrl-] or Ctrl-A X quits QEMU)")
    ap.add_argument("--screen-file",
                    help="scratch PPM path QEMU screendump writes into "
                         "(must be shared with QEMU)")
    ap.add_argument("--port", type=int, default=8075, help="port to serve on")
    ap.add_argument("--pins", help="name=LINE,... from the board's wiring")
    ap.add_argument("--name", default="Nest",
                    help="the unit, as the page titles it (e.g. 'Nest diamond3')")
    ap.add_argument("--face", choices=("steel", "onyx", "rt1061"), default="steel",
                    help="thermostat housing shown by the UI")
    ap.add_argument("--screen-period", type=float, default=0.01,
                    help="seconds between screendumps")
    ap.add_argument("--parent", type=int,
                    help="exit when this process does (QEMU, via run.sh)")
    ap.add_argument("--cleanup", help="directory to remove on exit")
    ap.add_argument("--backplate", metavar="tcp:HOST:PORT",
                    help="backplate.py's --control, for /backplate")
    ap.add_argument("--zigbee", metavar="tcp:HOST:PORT",
                    help="ezsp_ncp.py's --control, for /zigbee")
    ap.add_argument("--sensor", metavar="PATH",
                    help="datagram socket to hear the temperature sensor's "
                         "launcher on (boards/kr1/launch.py)")
    args = ap.parse_args()
    if args.gdb and args.fs and args.gdb != args.fs:
        ap.error("--gdb and --fs must share the same debugger endpoint")

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: leave(args.cleanup))
    if args.parent:
        threading.Thread(target=follow_parent,
                         args=(args.parent, args.cleanup), daemon=True).start()

    board = Board(args.board)
    threading.Thread(target=board.run, daemon=True).start()
    sensor = None
    if args.sensor:
        sensor = Qmp(os.path.join(os.path.dirname(args.sensor), "qmp"))
        threading.Thread(target=board.follow_sensor, args=(args.sensor,),
                         daemon=True).start()

    qmp = Qmp(args.qmp) if args.qmp else None
    screen = Screen(qmp, args.screen_file or
                    os.path.join(os.environ.get("TMPDIR", "/tmp"),
                                 "nest-screen.ppm"),
                    args.screen_period)
    threading.Thread(target=screen.run, daemon=True).start()

    log = ConsoleLog(args.console, args.echo_console) if args.console else None
    if log:
        threading.Thread(target=log.run, daemon=True).start()

    filesystem = FileChannel(args.fs, args.fs_mode) if args.fs else None
    debugger = GdbSession(args.gdb or args.fs, filesystem) if args.gdb or args.fs else None
    backplate = args.backplate
    if args.face == "rt1061" and qmp and not backplate:
        backplate = Rt1061Backplate(qmp)
    # Bound before the terminal goes raw: a failed bind must not leave it so.
    server = Server(("127.0.0.1", args.port),
                    make_handler(board, log, screen, qmp, parse_pins(args.pins),
                                 args.name, backplate,
                                 filesystem, debugger, args.face, args.zigbee,
                                 sensor))
    if log and args.keyboard and os.isatty(0):
        threading.Thread(target=Keyboard(log, qmp, args.parent).run,
                         daemon=True).start()
    if not args.parent:     # run.sh prints it before QEMU takes the tty
        print(f"{args.name} UI: http://127.0.0.1:{args.port}", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
