#!/usr/bin/env python3
"""HTTP server that relays rotation commands to an Arduino over serial.

Serves a single-page UI plus a small JSON API:

    GET  /              -> index.html
    GET  /camera        -> camera.html (live Pi Camera view)
    GET  /api/stream    -> MJPEG stream (multipart/x-mixed-replace) with
                           detected bright blobs and their (x, y) drawn on
    GET  /api/health    -> {"connected": bool, "camera": bool}
    GET  /api/serial-log -> recent serial commands, replies and errors
    GET  /api/telemetry  -> recent per-motor "steps=... enc=..." samples
                            streamed by the firmware (rolling ~60 s)
    GET  /api/test-grating -> {"offsets": [...]} ray offsets from
                              test/grating/test_grating.csv
    POST /api/rotate    {"polar": 30, "azimuth": -45}
                         -> writes "DET_POL_ABS:30\n" then "DET_AZ_ABS:-45\n"
                         and returns {"ok": bool, "response": "..."}
                         Either field may be omitted; "angle" is a legacy
                         alias for "polar". "light_polar"/"light_azimuth"
                         drive the light source the same way
                         (LIGHT_POL_ABS / LIGHT_AZ_ABS).
    POST /api/pulse     {"motor": "DET_POL", "steps": -1}
                         -> sends "PULSE <motor> <steps>" (raw step jog)
    POST /api/configure {"maxv": {"DET_POL": 600}, "maxa": {"DET_AZ": 30}}
                         -> sends "MAXV <motor> <v>" / "MAXA <motor> <v>"
                         per entry (DET_POL/DET_AZ/LIGHT_POL/LIGHT_AZ); each ends with a bare "OK" after its
                         "SUCCESS ..." line, or fails on "ERROR ...".
    GET/POST /api/repeatability {"iterations": 50}
                         -> repeatability test settings
    POST /api/repeatability/start {"targets": [{"index", "offset", "polar",
                         "azimuth"}, ...], "start_offset": 0}
                         -> runs the test in a background thread
                         (docs/repeatability-test.md); 409 if one is running
    POST /api/repeatability/stop  -> ends the run after the current step
    GET  /api/repeatability/status -> progress, last blob, run log path

Commands are written back-to-back so the FreeRTOS firmware can move the
motors in parallel; the reply is accumulated until each command's
"<MOTOR> OK" completion line (e.g. "DET_POL OK") has been seen, in
whatever order they arrive, or the response deadline passes.
"""

import argparse
import csv
import html
import io
import json
import math
import queue
import random
import re
import threading
import time
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    import serial
except ImportError:
    serial = None  # --simulate still works without pyserial installed

try:
    from picamera2 import Picamera2
except ImportError:
    Picamera2 = None  # /api/stream still serves simulated frames in --simulate

try:
    import numpy as np
    import blob_detector
except ImportError:
    blob_detector = None  # no OpenCV/numpy: stream runs without blob overlay

RESPONSE_TIMEOUT = 30.0   # seconds to wait for the terminating "OK"
RESET_DELAY = 2.0         # opening the port resets the ATmega via DTR
CAM_SIZE = (640, 480)
CAM_FPS = 10.0
CAM_FAILURE_LIMIT = 5       # consecutive capture errors -> camera lost
CAM_RECONNECT_ATTEMPTS = 3  # reopen tries after a loss
CAM_RECONNECT_DELAY = 5.0   # seconds between attempts
INDEX_HTML = Path(__file__).with_name("index.html")
CAMERA_HTML = Path(__file__).with_name("camera.html")
CONFIGURE_HTML = Path(__file__).with_name("configure.html")
LIBS_DIR = Path(__file__).with_name("libs")
IMAGES_DIR = Path(__file__).with_name("images")
TEST_GRATING_CSV = (Path(__file__).with_name("test") / "grating"
                    / "test_grating.csv")
# steps (and encoder counts) per degree, per motor — counts are relative to
# power-on. Editable live via POST /api/position-scale and the /configure page
STEPS_PER_DEG = {"DET_POL": 80.0, "DET_AZ": 9.4,
                 "LIGHT_POL": 80.0, "LIGHT_AZ": 80.0}

# Unidirectional-approach backlash compensation (docs/backlash-compensation.md).
# approach_dir: direction every final approach segment travels (+1 approaches
# the target from below). overshoot_deg: how far past the target on the
# non-approach side to go first — must exceed the worst-case slack.
BACKLASH = {
    "enabled": True,
    "approach_dir": {"DET_POL": 1, "DET_AZ": 1},
    "overshoot_deg": {"DET_POL": 5.0, "DET_AZ": 5.0},
}


def format_angle(angle: float) -> str:
    if angle == int(angle):
        return str(int(angle))
    return f"{angle:.6f}".rstrip("0").rstrip(".")


def expected_ack(command: str) -> str:
    """Completion line the firmware sends, e.g. DET_POL_ABS:30 -> 'DET_POL OK'."""
    head = command.split(":", 1)[0]
    return head.removesuffix("_ABS") + " OK"


MOTORS = ("DET_POL", "DET_AZ", "LIGHT_POL", "LIGHT_AZ")

# Unsolicited per-motor status lines the firmware streams, e.g.
# "DET_POL steps=48 enc=48" whenever that motor updates.
TELEMETRY_RE = re.compile(
    r"^(DET_POL|DET_AZ|LIGHT_POL|LIGHT_AZ)\s+steps=(-?\d+)\s+enc=(-?\d+)\s*$")


class SerialManager:
    """Owns the one serial connection; serializes access across requests.

    A daemon reader thread owns the port's read side so telemetry the
    firmware streams between commands is captured continuously. Replies to
    commands are routed to a queue that send() drains; telemetry lines go to
    per-motor sample buffers."""

    def __init__(self, port: str, baud: int, simulate: bool = False):
        self.port = port
        self.baud = baud
        self.simulate = simulate
        self._ser = None
        self._lock = threading.Lock()
        self._last_commands = []  # most recent commands written (for logging)
        self._traffic = deque(maxlen=500)
        # The monitor must remain readable while send() waits for a motor.
        self._traffic_lock = threading.Lock()
        # reply lines awaiting a send() call to claim them
        self._replies = queue.Queue()
        # telemetry samples per motor: (epoch_s, steps, enc)
        self._telemetry = {m: deque(maxlen=3000) for m in MOTORS}
        self._telemetry_lock = threading.Lock()
        self._open_error = None  # last open failure already logged
        # per-axis motion state for backlash compensation:
        #   target       = last commanded ABS angle (None = unknown)
        #   last_dir     = direction the arm last physically traveled —
        #                  which side of the slack is seated (None = unknown)
        #   last_cmd_dir = direction of the last commanded move
        self._motion = {m: {"target": None, "last_dir": None,
                            "last_cmd_dir": None}
                        for m in MOTORS}
        threading.Thread(target=(self._simulate_telemetry if simulate
                                 else self._read_loop),
                         daemon=True).start()

    def _log(self, direction, text):
        with self._traffic_lock:
            self._traffic.append({"time": datetime.now().strftime("%H:%M:%S"),
                                  "direction": direction, "text": text})

    def serial_log(self):
        with self._traffic_lock:
            return list(self._traffic)

    def telemetry(self, since=0.0):
        """{motor: [[t, steps, enc], ...]} with t > since."""
        with self._telemetry_lock:
            return {m: [list(p) for p in samples if p[0] > since]
                    for m, samples in self._telemetry.items()}

    @property
    def connected(self) -> bool:
        return self.simulate or bool(self._ser and self._ser.is_open)

    def _dispatch_line(self, line):
        """Route one decoded serial line: telemetry to the sample buffers,
        anything else to the reply queue. All lines reach the monitor."""
        if not line:
            return
        m = TELEMETRY_RE.match(line)
        if m:
            with self._telemetry_lock:
                self._telemetry[m[1]].append(
                    (time.time(), int(m[2]), int(m[3])))
        else:
            self._replies.put(line)
        self._log("RX", line)

    def _read_loop(self):
        """Read side of the port: split into lines and dispatch each. Reopens
        the port automatically after a loss (e.g. replugged USB)."""
        buf = b""
        while True:
            ser = self._ser
            if ser is None or not ser.is_open:
                if serial is None:
                    if self._open_error is None:
                        self._log("ERR", "pyserial is not installed")
                        self._open_error = "pyserial"
                    time.sleep(5)
                    continue
                try:
                    self._ser = ser = serial.Serial(
                        self.port, self.baud, timeout=0.25)
                    time.sleep(RESET_DELAY)  # let the Arduino finish rebooting
                    ser.reset_input_buffer()  # drop bootloader chatter
                    buf = b""
                    self._open_error = None
                    self._log("SYS", f"connected to {self.port}")
                except Exception as exc:
                    msg = f"cannot open {self.port}: {exc}"
                    if msg != self._open_error:
                        self._log("ERR", msg)
                        self._open_error = msg
                    time.sleep(1)
                continue
            try:
                chunk = ser.read(ser.in_waiting or 1)
            except Exception as exc:
                try:
                    ser.close()
                except Exception:
                    pass
                self._ser = None
                self._log("ERR", f"serial error: {exc}")
                continue
            if not chunk:  # read timeout: flush a tail that lacks a newline
                if buf:
                    self._dispatch_line(
                        buf.decode("utf-8", "replace").strip())
                    buf = b""
                continue
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                self._dispatch_line(raw.decode("utf-8", "replace").strip())

    def _simulate_telemetry(self):
        """Fake firmware streaming '<motor> steps=N enc=N' lines so the
        charts and serial monitor can be exercised without hardware."""
        base = dict(zip(MOTORS, (480, 475, 300, 650)))
        while True:
            t = time.time()
            for i, motor in enumerate(MOTORS):
                steps = base[motor] + round(8 * math.sin(t / 4 + i))
                enc = steps + round(2 * math.sin(t / 1.5 + i)) - 1
                self._dispatch_line(f"{motor} steps={steps} enc={enc}")
            time.sleep(0.2)

    def send(self, commands, timeout: float = RESPONSE_TIMEOUT, acks=None,
             record=True):
        """Write all commands back-to-back (FreeRTOS runs the motors in
        parallel), then read until every command's '<MOTOR> OK' ack has been
        seen, in whatever order they arrive. Returns (all_acked, text).
        Pass acks to override the expected completion lines (e.g. MAXV/MAXA
        commands end with a bare 'OK'); an 'ERROR' line always fails fast.
        record=False keeps internal polling out of _last_commands."""
        if isinstance(commands, str):
            commands = [commands]
        if acks is None:
            acks = [expected_ack(c) for c in commands]
        with self._lock:
            if record:
                self._last_commands = list(commands)
            if self.simulate:
                for cmd in commands:
                    self._log("TX", cmd)
                time.sleep(0.2)
                lines = [f"SIMULATED: {c}" for c in commands]
                lines += ["480,475" if c.startswith("STEPS") else ""
                          for c in commands]
                lines = [l for l in lines if l] + acks
                for line in lines:
                    self._log("RX", line)
                return True, "\n".join(lines)

            ser = self._ser
            if ser is None or not ser.is_open:
                # the reader thread may still be in its first open attempt
                deadline = time.monotonic() + RESET_DELAY + 1
                while (time.monotonic() < deadline
                       and (self._ser is None or not self._ser.is_open)):
                    time.sleep(0.1)
                ser = self._ser
            if ser is None or not ser.is_open:
                error = (f"cannot open {self.port}: {self._open_error}"
                         if self._open_error
                         else f"cannot open {self.port}: not connected")
                self._log("ERR", error)
                return False, error

            while True:  # drop replies left over from an earlier exchange
                try:
                    self._replies.get_nowait()
                except queue.Empty:
                    break
            try:
                for cmd in commands:
                    ser.write(cmd.encode("ascii") + b"\n")
                    self._log("TX", cmd)
                ser.flush()
            except Exception as exc:
                self._ser = None  # force reopen (e.g. replugged USB)
                error = f"serial error: {exc}"
                self._log("ERR", error)
                return False, error

            pending = set(acks)
            lines = []
            deadline = time.monotonic() + timeout
            while pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    line = self._replies.get(timeout=remaining)
                except queue.Empty:
                    break
                lines.append(line)
                if line.startswith("ERROR"):
                    return False, "\n".join(lines)
                pending.discard(line)
            if pending:
                lines.append(f"[timed out after {timeout:.0f}s waiting for: "
                             f"{', '.join(sorted(pending))}]")
                self._log("ERR", lines[-1])
                return False, "\n".join(lines)
            return True, "\n".join(lines)


def make_png(w, h, t):
    """Minimal truecolour PNG (stdlib only) — used for simulated camera frames."""
    import struct
    import zlib
    bar = int(t * 0.3 % 1 * w)
    raw = bytearray()
    for y in range(h):
        raw.append(0)  # filter: none
        for x in range(w):
            if abs(x - bar) < 2:
                raw += b"\x00\x00\x00"
            else:
                raw += bytes((x * 255 // w, y * 255 // h, 160))

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 1))
            + chunk(b"IEND", b""))


class CameraManager:
    """Captures frames in a background thread; stream clients get the latest."""

    def __init__(self, simulate=False, size=CAM_SIZE, fps=CAM_FPS,
                 blob_args=None):
        self.simulate = simulate
        self.size = size
        self.interval = 1.0 / fps
        self.blob_args = blob_args or {}  # detect_blobs() keyword overrides
        self._picam = None
        self._frame = None   # (data, mime)
        self._seq = 0
        self._cond = threading.Condition()
        self._thread = None
        self._open_lock = threading.Lock()
        self._failures = 0            # consecutive capture errors
        self._ctrl = {"exposure_us": None, "gain": None, "ae": True,
                      "awb": True}
        self._bayer = None            # latest raw frame (sensor levels)
        self._bayer_pattern = "RGGB"  # synthetic capture is RGGB
        self._bit_depth = 10
        self._blob_stats = None       # latest blob channel means + exposure
        self._positions = {}          # motor -> {"steps", "enc"} latest counts

    @property
    def available(self):
        return self.simulate or self._picam is not None

    def camera_settings(self):
        """Current exposure controls, e.g. for the /camera page sliders."""
        return dict(self._ctrl)

    def set_camera_settings(self, settings):
        """Update exposure/white-balance controls; remembered for when the
        camera opens. Keys: ae (bool), awb (bool), exposure_us (int),
        gain (float)."""
        self._ctrl.update(settings)
        if self._picam is None:
            return
        controls = {"AwbEnable": self._ctrl["awb"]}
        if self._ctrl["ae"]:
            controls["AeEnable"] = True
        else:
            controls["AeEnable"] = False
            if self._ctrl["exposure_us"] is not None:
                controls["ExposureTime"] = self._ctrl["exposure_us"]
            if self._ctrl["gain"] is not None:
                controls["AnalogueGain"] = self._ctrl["gain"]
        self._picam.set_controls(controls)

    def start(self):
        """Begin capturing. Raises if no camera can be opened."""
        if self.simulate:
            self._ensure_thread(self._simulate_loop)
            return
        if Picamera2 is None:
            raise RuntimeError("picamera2 is not installed")
        if self._picam is None:
            self._open()
        self._ensure_thread(self._capture_loop)

    def _open(self):
        """Create, configure and start a new Picamera2."""
        with self._open_lock:
            if self._picam is not None:
                return
            picam = Picamera2()
            try:
                mode = self._full_fov_mode(picam)
                # RGB888 arrays come out in B, G, R order, as OpenCV expects;
                # the unpacked raw format gives one 16-bit word per sensor
                # sample
                picam.configure(picam.create_video_configuration(
                    main={"size": self.size, "format": "RGB888"},
                    raw={"size": mode["size"], "format": mode["unpacked"]}))
                self._crop_limits = mode["crop_limits"]
                cfg = picam.camera_configuration()
                self._raw_width = cfg["raw"]["size"][0]
                # Pi 4 right-aligns e.g. 10-bit samples (0-1023); Pi 5
                # left-shifts them to fill 16 bits ("SRGGB16"). Shift back to
                # sensor levels.
                # (older picamera2 lacks cfg["sensor"]; the mode knows it too)
                container = int(
                    re.search(r"\d+$", cfg["raw"]["format"]).group())
                self._raw_shift = container - mode["bit_depth"]
                self._bit_depth = mode["bit_depth"]
                self._bayer_pattern = blob_detector.bayer_pattern(
                    cfg["raw"]["format"])
                picam.start()
            except Exception:
                try:
                    picam.close()
                except Exception:
                    pass
                raise
            self._picam = picam
            self._failures = 0
            self.set_camera_settings({})  # apply controls set pre-start
            if "AfMode" in picam.camera_controls:
                from libcamera import controls
                picam.set_controls({
                    "AfMode": controls.AfModeEnum.Continuous,
                    "AfRange": controls.AfRangeEnum.Full})

    def _close(self):
        """Release the current Picamera2 (if any) after a failure. The lock
        is held through stop/close so a racing _open() cannot create a new
        camera while the old one is still being released."""
        with self._open_lock:
            picam, self._picam = self._picam, None
            if picam is not None:
                for release in (picam.stop, picam.close):
                    try:
                        release()
                    except Exception:
                        pass

    def _reconnect(self):
        """Drop the failed camera and try to reopen it. -> True if back up."""
        self._close()
        for attempt in range(1, CAM_RECONNECT_ATTEMPTS + 1):
            print(f"camera: reconnecting ({attempt}/"
                  f"{CAM_RECONNECT_ATTEMPTS})")
            try:
                self._open()
                print("camera: reconnected")
                return True
            except Exception as exc:
                print(f"camera: reconnect failed: {exc}")
                time.sleep(CAM_RECONNECT_DELAY)
        print("camera: giving up; will retry on the next stream request")
        return False

    def _full_fov_mode(self, picam):
        """Smallest sensor mode that reads the whole sensor (no crop), so the
        ISP downscales to self.size instead of using a cropped, zoomed mode."""
        def area(m):
            return m["crop_limits"][2] * m["crop_limits"][3]
        modes = picam.sensor_modes
        widest = max(area(m) for m in modes)
        return min((m for m in modes if area(m) == widest),
                   key=lambda m: m["size"][0] * m["size"][1])

    def _ensure_thread(self, target):
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=target, daemon=True)
            self._thread.start()

    def _capture_loop(self):
        buf = io.BytesIO()
        while True:
            try:
                if blob_detector is None:
                    buf.seek(0)
                    buf.truncate(0)
                    self._picam.capture_file(buf, format="jpeg")
                    jpeg, blobs = buf.getvalue(), None
                else:
                    jpeg, blobs = self._capture_and_detect()
            except Exception:
                self._failures += 1
                if (self._failures >= CAM_FAILURE_LIMIT
                        and not self._reconnect()):
                    return  # a later stream request calls start() again
                time.sleep(1)
                continue
            self._failures = 0
            self._publish(jpeg, "image/jpeg", blobs=blobs)
            time.sleep(self.interval)

    def _simulate_loop(self):
        while True:
            t = time.monotonic()
            if blob_detector is None:
                self._publish(make_png(320, 240, t), "image/png")
            else:
                capture = blob_detector.synthetic_capture(self.size, t)
                self._bayer = capture[1]
                self._update_blob_stats(
                    capture[1],
                    {"ExposureTime": self._ctrl["exposure_us"] or 10000,
                     "AnalogueGain": self._ctrl["gain"] or 1})
                jpeg, blobs = self._detect_with_blobs(*capture)
                self._publish(jpeg, "image/jpeg", blobs=blobs)
            time.sleep(0.4)

    def _capture_and_detect(self):
        """Grab the preview and raw frames of one request, so the blobs found
        in the raw data line up with the image they are drawn on."""
        request = self._picam.capture_request()
        try:
            frame = request.make_array("main")
            raw = request.make_array("raw").view(np.uint16)
            meta = request.get_metadata()
            scaler_crop = meta["ScalerCrop"]
        finally:
            request.release()
        bayer = raw[:, :self._raw_width] >> self._raw_shift  # drop row padding
        self._bayer = bayer  # new array owned by us; safe after release()
        self._update_blob_stats(bayer, meta)
        return self._detect_with_blobs(
            frame, bayer, self._crop_limits, scaler_crop)

    def _detect_with_blobs(self, *args):
        """_detect plus the blob list, so publishes can pair frame+blobs."""
        jpeg, blobs = blob_detector.process(
            *args, pos_text=self._pos_text(), **self.blob_args)
        return jpeg, blobs

    def _update_blob_stats(self, bayer, meta):
        """Per-channel mean inside the largest saturated blob, tagged with
        the exposure that produced the frame. -> self._blob_stats"""
        means = blob_detector.blob_channel_means(
            bayer, self._bayer_pattern,
            self.blob_args.get("threshold", blob_detector.THRESHOLD))
        stats = {"exposure_us": meta.get("ExposureTime"),
                 "gain": meta.get("AnalogueGain"),
                 "bit_depth": self._bit_depth}
        if means:
            stats.update(means)
        self._blob_stats = stats

    def blob_stats(self):
        return dict(self._blob_stats) if self._blob_stats else None

    def blob_settings(self):
        """Detector tuning: threshold (raw level all 4 samples of a 2x2 cell
        must reach) and min_area (preview px). -> merged with defaults."""
        return {"threshold": self.blob_args.get(
                    "threshold", blob_detector.THRESHOLD),
                "min_area": self.blob_args.get(
                    "min_area", blob_detector.MIN_AREA)}

    def set_blob_settings(self, settings):
        self.blob_args.update(settings)

    def histogram(self):
        """R/G/B channel histograms of the latest raw frame, or None."""
        if self._bayer is None or blob_detector is None:
            return None
        return {"bit_depth": self._bit_depth,
                "pattern": self._bayer_pattern,
                **blob_detector.channel_histograms(
                    self._bayer, self._bayer_pattern, self._bit_depth)}

    def set_positions(self, motors):
        """Cache the latest STEPS counts, {motor: {"steps", "enc"}}."""
        self._positions.update(motors)

    def _pos_text(self):
        """'pol X.Xdeg  az Y.Ydeg' from the cached encoder counts (the
        measured position), or None until a STEPS reply has been seen."""
        parts = []
        for label, motor in (("pol", "DET_POL"), ("az", "DET_AZ")):
            m = self._positions.get(motor)
            if m:
                parts.append(f"{label} {m['enc'] / STEPS_PER_DEG[motor]:.1f}deg")
        return "  ".join(parts) or None

    @property
    def seq(self):
        with self._cond:
            return self._seq

    def save_capture(self, data, mime, positions, last_cmd="", blobs=None):
        """Write frame bytes to images/<YYYY-MM-DD>/ and append a row to that
        folder's log.csv (filename, raw steps/enc per motor, degrees from the
        encoder counts, last serial command, largest blob's centre). -> Path"""
        ext = ".jpg" if mime == "image/jpeg" else ".png"
        now = datetime.now()
        day_dir = IMAGES_DIR / now.strftime("%Y-%m-%d")
        day_dir.mkdir(parents=True, exist_ok=True)
        path = day_dir / (now.strftime("%H-%M-%S-%f")[:-3] + ext)
        path.write_bytes(data)
        self._log_capture(path, positions, last_cmd, blobs)
        return path

    _LOG_HEADER = ("file,pol_steps,pol_enc,az_steps,az_enc,"
                   "pol_deg,az_deg,pol_delta,az_delta,last_cmd,"
                   "blob_x,blob_y")

    def _log_capture(self, path, positions, last_cmd="", blobs=None):
        log = path.parent / "log.csv"
        if log.exists():
            # migrate older logs whose header lacks the newest columns:
            # rewrite with the current header, padding short rows
            lines = log.read_text().splitlines()
            if not lines:
                log.write_text(self._LOG_HEADER + "\n")
            elif lines[0] != self._LOG_HEADER:
                cols = self._LOG_HEADER.count(",")
                log.write_text("\n".join(
                    [self._LOG_HEADER]
                    + [l + "," * max(0, cols - l.count(","))
                       for l in lines[1:]]) + "\n")
        else:
            log.write_text(self._LOG_HEADER + "\n")
        with log.open("a") as f:
            cells = [path.name]
            for motor in ("DET_POL", "DET_AZ"):
                m = positions.get(motor)
                cells += ([m["steps"], m["enc"]] if m else ["", ""])
            for motor in ("DET_POL", "DET_AZ"):
                m = positions.get(motor)
                cells.append(f"{m['enc'] / STEPS_PER_DEG[motor]:.2f}"
                             if m else "")
            for motor in ("DET_POL", "DET_AZ"):
                m = positions.get(motor)
                cells.append(m["steps"] - m["enc"] if m else "")
            cells.append(f'"{last_cmd.replace(chr(34), chr(34)*2)}"')
            # largest blob's centre, centre-origin px like the overlay labels
            cells += self.blob_centre(blobs) or ["", ""]
            f.write(",".join(str(c) for c in cells) + "\n")

    def _publish(self, data, mime, blobs=None):
        with self._cond:
            self._frame = (data, mime, blobs)
            self._seq += 1
            self._cond.notify_all()

    def wait_frame(self, after_seq, timeout=10.0):
        """Block until a frame newer than after_seq exists.
        -> (data, mime, blobs, seq)"""
        with self._cond:
            if not self._cond.wait_for(lambda: self._seq > after_seq, timeout):
                return None, None, None, after_seq
            return *self._frame, self._seq

    def blob_centre(self, blobs):
        """Largest blob's centre in centre-origin px (as the overlay labels
        and log.csv use), or None when nothing was detected."""
        if not blobs:
            return None
        return (round(blobs[0].x - self.size[0] / 2, 1),
                round(blobs[0].y - self.size[1] / 2, 1))


def read_positions(manager, camera):
    """'STEPS <motor>' -> '<steps>,<enc_count>' then 'OK' (falls back to
    the reply's last two integers). Feeds the camera's position overlay.
    -> (ok, {motor: {"steps", "enc"}}, reply_text)"""
    # STEPS reads are internal polling: keep the last *real* command in
    # _last_commands so captures log e.g. the move, not this query
    motors, lines, ok = {}, [], True
    for motor in ("DET_POL", "DET_AZ", "LIGHT_POL", "LIGHT_AZ"):
        ok, text = manager.send(f"STEPS {motor}", acks=["OK"], record=False)
        lines.append(text)
        if not ok:
            break
        m = re.search(r"(-?\d+)\s*,\s*(-?\d+)", text)
        nums = ([int(m[1]), int(m[2])] if m
                else [int(n) for n in re.findall(r"-?\d+", text)][-2:])
        if len(nums) >= 2:
            motors[motor] = {"steps": nums[0], "enc": nums[1]}
    if motors:
        camera.set_positions(motors)
    return ok, motors, "\n".join(lines)


def move(manager, camera, angles):
    """Absolute move with backlash compensation. angles: subset of
    {"polar", "azimuth", "light_polar", "light_azimuth"} -> degrees (None =
    leave that axis alone). -> (all_acked, reply_text)"""
    # (head, target, motor, dir_needed, overshoot_target|None) per axis
    plan = []
    for key, head in (
        ("polar", "DET_POL_ABS"), ("azimuth", "DET_AZ_ABS"),
        ("light_polar", "LIGHT_POL_ABS"), ("light_azimuth", "LIGHT_AZ_ABS"),
    ):
        a = angles.get(key)
        if a is None:
            continue
        motor = head.removesuffix("_ABS")
        st = manager._motion[motor]
        if st["target"] is None or a == st["target"]:
            dir_needed = 0
        else:
            dir_needed = 1 if a > st["target"] else -1
        overshoot = None
        if BACKLASH["enabled"] and motor in BACKLASH["overshoot_deg"]:
            ad = BACKLASH["approach_dir"][motor]
            # Overshoot-then-approach whenever the engagement state is
            # unknown (first move, bump, prior failure), the move goes
            # against approach_dir, OR it reverses the last commanded
            # direction — the final approach segment then always seats
            # the slack the same way (docs/backlash-compensation.md).
            if (st["last_dir"] != ad
                    or dir_needed == -ad
                    or (dir_needed
                        and dir_needed != st["last_cmd_dir"])):
                overshoot = a - ad * BACKLASH["overshoot_deg"][motor]
        plan.append((head, a, motor, dir_needed, overshoot))

    pre = [f"{h}:{format_angle(o)}" for h, _, _, _, o in plan
           if o is not None]
    final = [f"{h}:{format_angle(a)}" for h, a, _, _, _ in plan]
    # two sequential batches: overshoot must complete before the final
    # approach (same-motor acks would also collide in a single batch)
    ok, lines = True, []
    for commands in (pre, final):
        if not commands:
            continue
        ok, text = manager.send(commands)
        lines.append(text)
        if not ok:
            break
    if ok:
        for _, a, motor, dir_needed, overshoot in plan:
            st = manager._motion[motor]
            st["target"] = a
            if dir_needed:
                st["last_cmd_dir"] = dir_needed
            if overshoot is not None:
                st["last_dir"] = BACKLASH["approach_dir"][motor]
            elif dir_needed:
                st["last_dir"] = dir_needed
        read_positions(manager, camera)  # keep the position overlay current
    else:
        for st in manager._motion.values():  # state now unknown
            st["target"] = st["last_dir"] = st["last_cmd_dir"] = None
    return ok, "\n".join(lines)


def capture(manager, camera):
    """Save the next frame (+ log.csv row) with fresh positions.
    -> (path, blobs), or (None, None) if no frame arrived"""
    try:
        camera.start()  # revive a camera the capture loop gave up on
    except Exception:
        pass
    last_cmd = "; ".join(manager._last_commands)
    read_positions(manager, camera)  # fresh counts for the overlay + log row
    # take a frame rendered after the position update, so its baked-in
    # text is current (seq snapshot must come after read_positions)
    data, mime, blobs, _ = camera.wait_frame(camera.seq, timeout=3)
    if data is None:
        return None, None
    path = camera.save_capture(data, mime, camera._positions, last_cmd, blobs)
    return path, blobs


# repeatability test (docs/repeatability-test.md); iterations is editable
# via POST /api/repeatability and the /configure page
REPEATABILITY = {"iterations": 20, "settle_s": 2.0}


class RepeatabilityRun:
    """Background loop: jump to a random grating ray (never the current
    one), settle, capture, log the largest blob; repeat `iterations` times.
    A failed move stops the run; a missing blob is logged empty."""

    _HEADER = ("iter,index,offset,target_polar,target_azimuth,"
               "pol_deg,az_deg,blob_x,blob_y,file")

    def __init__(self, manager, camera, targets, start_index, iterations,
                 settle_s):
        self.manager, self.camera = manager, camera
        self.targets = targets
        self.iterations = iterations
        self.settle_s = settle_s
        self._current = start_index
        self._stop = threading.Event()
        self._lock = threading.Lock()
        now = datetime.now()
        day_dir = IMAGES_DIR / now.strftime("%Y-%m-%d")
        day_dir.mkdir(parents=True, exist_ok=True)
        self.log = day_dir / f"repeatability-{now.strftime('%H-%M-%S')}.csv"
        self.log.write_text(self._HEADER + "\n")
        self._status = {"running": True, "iteration": 0,
                        "iterations": iterations, "current": None,
                        "last_blob": None, "error": None,
                        "log": str(self.log.relative_to(IMAGES_DIR.parent))}
        self.thread = threading.Thread(target=self._run, daemon=True)

    @property
    def running(self):
        return self._status["running"]

    def start(self):
        self.thread.start()

    def stop(self):
        self._stop.set()

    def snapshot(self):
        with self._lock:
            return dict(self._status)

    def _set(self, **kw):
        with self._lock:
            self._status.update(kw)

    def _run(self):
        try:
            for i in range(1, self.iterations + 1):
                if self._stop.is_set():
                    break
                nxt = random.choice([t for t in self.targets
                                     if t["index"] != self._current])
                self._set(iteration=i, current=dict(nxt))
                ok, text = move(self.manager, self.camera,
                                {"polar": nxt["polar"],
                                 "azimuth": nxt["azimuth"]})
                if not ok:
                    self._set(error=text or "move failed")
                    break
                self._current = nxt["index"]
                time.sleep(self.settle_s)
                path, blobs = capture(self.manager, self.camera)
                centre = self.camera.blob_centre(blobs)
                self._set(last_blob=list(centre) if centre else None)
                self._log_row(i, nxt, centre, path)
        except Exception as exc:
            self._set(error=f"{type(exc).__name__}: {exc}")
        finally:
            self._set(running=False)

    def _log_row(self, i, target, centre, path):
        pos = self.camera._positions
        degs = [f"{pos[m]['enc'] / STEPS_PER_DEG[m]:.2f}" if m in pos else ""
                for m in ("DET_POL", "DET_AZ")]
        cells = [i, target["index"], format_angle(target["offset"]),
                 format_angle(target["polar"]),
                 format_angle(target["azimuth"]), *degs,
                 *(centre or ("", "")), path.name if path else ""]
        with self.log.open("a") as f:
            f.write(",".join(str(c) for c in cells) + "\n")


class Handler(BaseHTTPRequestHandler):
    manager: SerialManager = None  # set in main()
    camera: CameraManager = None   # set in main()
    run = None                     # latest RepeatabilityRun
    _run_lock = threading.Lock()

    def _send_json(self, code: int, payload: dict):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_page(self, body: bytes, content_type="text/html; charset=utf-8"):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_images(self, rel: str):
        """File browser over the images/ tree: directory listings plus the
        saved frames themselves."""
        root = IMAGES_DIR.resolve()
        target = (root / rel).resolve()
        if target != root and root not in target.parents:
            self._send_json(404, {"error": "not found"})
            return
        if target.is_dir():
            entries = sorted(target.iterdir(),
                             key=lambda p: p.name, reverse=True)
            prefix = f"{rel}/" if rel else ""
            dirs, files = [], []
            for e in entries:
                if e.is_dir():
                    dirs.append(
                        f'<a href="/images/{prefix}{html.escape(e.name)}">'
                        f'{html.escape(e.name)}/</a>')
                elif e.suffix.lower() in (".jpg", ".jpeg", ".png"):
                    files.append(
                        f'<a href="/images/{prefix}{html.escape(e.name)}">'
                        f'<img src="/images/{prefix}{html.escape(e.name)}" '
                        f'loading="lazy"></a>')
            if rel:
                parent = "/".join(rel.split("/")[:-1])
                back = f'<a href="/images/{parent}">&larr; ../</a>'
            else:
                back = '<a href="/camera">&larr; camera</a>'
            grid = (f'<div class="grid">{"".join(files)}</div>'
                    if files else "")
            body = (f'<!DOCTYPE html><html><head><meta charset="utf-8">'
                    f'<title>images/{rel}</title></head><body>'
                    '<style>body{font-family:system-ui;margin:2rem}'
                    'a{display:block;color:#000;text-decoration:none;'
                    'padding:.2rem 0}'
                    '.grid{display:grid;gap:.5rem;margin-top:.5rem;'
                    'grid-template-columns:repeat(auto-fill,'
                    'minmax(180px,1fr))}'
                    '.grid img{width:100%;display:block}</style>'
                    f'<h3>images/{rel}</h3>{back}{"".join(dirs)}{grid}'
                    '</body></html>')
            self._send_page(body.encode())
        elif (target.is_file()
              and target.suffix.lower() in (".jpg", ".jpeg", ".png")):
            mime = "image/png" if target.suffix.lower() == ".png" else "image/jpeg"
            self._send_page(target.read_bytes(), mime)
        else:
            self._send_json(404, {"error": "not found"})

    def _send_logs(self):
        """Browser for the per-day capture logs: /logs lists the days that
        have a log.csv, /logs/<day> renders it as a table, ?download serves
        the raw CSV as an attachment."""
        from urllib.parse import urlsplit, parse_qs
        url = urlsplit(self.path)
        rel = url.path.removeprefix("/logs").lstrip("/")
        download = "download" in parse_qs(url.query)
        root = IMAGES_DIR.resolve()
        target = (root / rel).resolve()
        if target != root and root not in target.parents:
            self._send_json(404, {"error": "not found"})
            return
        style = ('<style>body{font-family:system-ui;margin:2rem}'
                 'a{color:#000}'
                 'table{border-collapse:collapse;margin-top:.5rem;'
                 'font-variant-numeric:tabular-nums;font-size:.85rem}'
                 'td,th{border:1px solid #ddd;padding:.15rem .6rem;'
                 'text-align:left}</style>')
        if rel:
            log = target / "log.csv" if target.is_dir() else None
            if log is None or not log.is_file():
                self._send_json(404, {"error": "not found"})
                return
            if download:
                body = log.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/csv")
                self.send_header("Content-Disposition",
                                 f'attachment; filename="log-{rel}.csv"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            with log.open() as f:
                rows = list(csv.reader(f))
            table = "".join(
                "<tr>" + "".join(
                    f'<{"th" if i == 0 else "td"}>{html.escape(c)}'
                    f'</{"th" if i == 0 else "td"}>' for c in r)
                + "</tr>" for i, r in enumerate(rows))
            body = (f'<!DOCTYPE html><html><head><meta charset="utf-8">'
                    f'<title>logs/{rel}</title>{style}</head><body>'
                    f'<h3>logs/{rel}</h3>'
                    f'<a href="/logs">&larr; logs</a>'
                    f'<a href="/logs/{rel}?download=1">download csv</a>'
                    f'<table>{table}</table>'
                    '</body></html>')
            self._send_page(body.encode())
        else:
            days = sorted((d.name for d in root.iterdir()
                           if d.is_dir() and (d / "log.csv").is_file()),
                          reverse=True)
            links = "".join(
                f'<div><a href="/logs/{d}">{d}</a> '
                f'<a href="/logs/{d}?download=1" '
                f'style="font-size:.8rem;color:#888">csv</a></div>'
                for d in days)
            body = (f'<!DOCTYPE html><html><head><meta charset="utf-8">'
                    f'<title>logs</title>{style}</head><body>'
                    f'<h3>logs</h3>'
                    f'<a href="/camera">&larr; camera</a>{links}'
                    '</body></html>')
            self._send_page(body.encode())

    def _send_html(self, path: Path):
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_stream(self):
        try:
            self.camera.start()
        except Exception as exc:
            self._send_json(503, {"error": f"camera unavailable: {exc}"})
            return
        self.send_response(200)
        self.send_header("Content-Type",
                         "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.end_headers()
        seq = 0
        try:
            while True:
                data, mime, _, seq = self.camera.wait_frame(seq)
                if data is None:
                    # no frames for a while: the camera may have died and the
                    # capture loop may have given up - kick start() and keep
                    # the stream open so it resumes on its own
                    try:
                        self.camera.start()
                    except Exception:
                        pass
                    continue
                self.wfile.write(
                    b"--frame\r\nContent-Type: " + mime.encode()
                    + b"\r\nContent-Length: " + str(len(data)).encode()
                    + b"\r\n\r\n" + data + b"\r\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass  # client disconnected

    _LIB_MIME = {".js": "text/javascript", ".css": "text/css",
                 ".ttf": "font/ttf", ".woff2": "font/woff2"}

    def _send_lib(self, name: str):
        mime = self._LIB_MIME.get(Path(name).suffix)
        if "/" in name or ".." in name or mime is None:
            self._send_json(404, {"error": "not found"})
            return
        f = LIBS_DIR / name
        if not f.is_file():
            self._send_json(404, {"error": "not found"})
            return
        body = f.read_bytes()
        self.send_response(200)
        ctype = mime + ("; charset=utf-8" if mime.startswith("text/") else "")
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._send_html(INDEX_HTML)
        elif self.path == "/camera":
            self._send_html(CAMERA_HTML)
        elif self.path == "/configure":
            self._send_html(CONFIGURE_HTML)
        elif self.path.startswith("/images"):
            self._send_images(self.path.removeprefix("/images").lstrip("/"))
        elif self.path.split("?")[0].startswith("/logs"):
            self._send_logs()
        elif self.path.startswith("/libs/"):
            self._send_lib(self.path.removeprefix("/libs/"))
        elif self.path == "/api/stream":
            self._send_stream()
        elif self.path == "/api/test-grating":
            self._test_grating()
        elif self.path == "/api/serial-log":
            self._send_json(200, {"entries": self.manager.serial_log(),
                                  "simulate": self.manager.simulate})
        elif self.path.startswith("/api/telemetry"):
            from urllib.parse import urlsplit, parse_qs
            qs = parse_qs(urlsplit(self.path).query)
            try:
                since = float(qs["since"][0])
            except (KeyError, ValueError):
                since = 0.0
            self._send_json(200, {"now": time.time(),
                                  "motors": self.manager.telemetry(since)})
        elif self.path == "/api/health":
            self._send_json(200, {"connected": self.manager.connected,
                                  "camera": self.camera.available})
        elif self.path == "/api/camera-settings":
            s = self.camera.camera_settings()
            s["available"] = self.camera.available
            self._send_json(200, s)
        elif self.path == "/api/steps":
            self._steps()
        elif self.path == "/api/position-scale":
            self._send_json(200, dict(STEPS_PER_DEG))
        elif self.path == "/api/backlash":
            self._send_json(200, {
                "enabled": BACKLASH["enabled"],
                "approach_dir": dict(BACKLASH["approach_dir"]),
                "overshoot_deg": dict(BACKLASH["overshoot_deg"]),
                "state": {m: dict(s)
                          for m, s in self.manager._motion.items()}})
        elif self.path == "/api/repeatability":
            self._send_json(200, dict(REPEATABILITY))
        elif self.path == "/api/repeatability/status":
            self._repeatability_status()
        elif self.path == "/api/blob-settings":
            if blob_detector is None:
                self._send_json(503, {"error": "blob detection unavailable"})
            else:
                self._send_json(200, self.camera.blob_settings())
        elif self.path == "/api/blob-stats":
            s = self.camera.blob_stats()
            if s is None:
                self._send_json(503, {"error": "no frame captured yet"})
            else:
                self._send_json(200, s)
        elif self.path == "/api/histogram":
            hist = self.camera.histogram()
            if hist is None:
                self._send_json(503, {"error": "no raw frame captured yet"})
            else:
                self._send_json(200, hist)
        else:
            self._send_json(404, {"error": "not found"})

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            return json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._send_json(400, {"error": "body must be JSON"})
            return None

    def _camera_settings(self, data):
        try:
            settings = {}
            if "ae" in data:
                settings["ae"] = bool(data["ae"])
            if "awb" in data:
                settings["awb"] = bool(data["awb"])
            if "exposure_us" in data:
                v = data["exposure_us"]
                if isinstance(v, bool) or not (0 < float(v) <= 1e6):
                    raise ValueError("exposure_us")
                settings["exposure_us"] = int(v)
            if "gain" in data:
                v = data["gain"]
                if isinstance(v, bool) or not (0 < float(v) <= 128):
                    raise ValueError("gain")
                settings["gain"] = float(v)
        except (ValueError, TypeError):
            self._send_json(400, {"error": "settings must be numbers in range"})
            return
        if not settings:
            self._send_json(400, {"error": "expected 'ae', 'awb', "
                                          "'exposure_us' and/or 'gain'"})
            return
        if not self.camera.available:
            self._send_json(503, {"error": "camera unavailable"})
            return
        self.camera.set_camera_settings(settings)
        self._send_json(200, {"ok": True})

    def _capture(self):
        path, _ = capture(self.manager, self.camera)
        if path is None:
            self._send_json(503, {"error": "no frame captured yet"})
            return
        self._send_json(200, {"ok": True,
                              "path": str(path.relative_to(
                                      IMAGES_DIR.parent))})

    def _repeatability_settings(self, data):
        """{"iterations": N} — how many moves a repeatability run makes."""
        v = data.get("iterations")
        if (isinstance(v, bool) or not isinstance(v, (int, float))
                or v != int(v) or v < 1):
            self._send_json(400, {"error": "'iterations' must be an "
                                          "integer >= 1"})
            return
        REPEATABILITY["iterations"] = int(v)
        self._send_json(200, {"ok": True, **REPEATABILITY})

    def _repeatability_start(self, data):
        """{"targets": [{"index", "offset", "polar", "azimuth"}, ...],
        "start_offset": 0.0} — detector positions per grating ray, computed
        by the browser from the grating's polar/fan."""
        try:
            targets = []
            for t in data.get("targets") or []:
                vals = {k: t[k] for k in ("index", "offset", "polar",
                                          "azimuth")}
                if any(isinstance(v, bool) or not math.isfinite(float(v))
                       for v in vals.values()):
                    raise ValueError
                targets.append({"index": int(vals["index"]),
                                **{k: float(vals[k]) for k in
                                   ("offset", "polar", "azimuth")}})
            start_offset = data.get("start_offset", 0.0)
            if isinstance(start_offset, bool):
                raise ValueError
            start_offset = float(start_offset)
        except (ValueError, TypeError, KeyError, AttributeError):
            self._send_json(400, {"error": "targets need finite 'index', "
                                          "'offset', 'polar' and 'azimuth'"})
            return
        if len({t["index"] for t in targets}) < 2:
            self._send_json(400, {"error": "need at least 2 distinct "
                                          "targets"})
            return
        start = next((t["index"] for t in targets
                      if math.isclose(t["offset"], start_offset,
                                      abs_tol=1e-9)), None)
        with Handler._run_lock:
            if Handler.run is not None and Handler.run.running:
                self._send_json(409, {"error": "repeatability test "
                                               "already running"})
                return
            Handler.run = RepeatabilityRun(
                self.manager, self.camera, targets, start,
                REPEATABILITY["iterations"], REPEATABILITY["settle_s"])
            Handler.run.start()
        self._send_json(200, {"ok": True, **Handler.run.snapshot()})

    def _repeatability_status(self):
        run = self.run
        self._send_json(200, run.snapshot() if run else
                        {"running": False, "iteration": 0,
                         "iterations": REPEATABILITY["iterations"],
                         "current": None, "last_blob": None,
                         "error": None, "log": None})

    def do_POST(self):
        data = self._read_json()
        if data is None:
            return
        if self.path == "/api/camera-settings":
            self._camera_settings(data)
        elif self.path == "/api/capture":
            self._capture()
        elif self.path == "/api/rotate":
            self._rotate(data)
        elif self.path == "/api/pulse":
            self._pulse(data)
        elif self.path == "/api/configure":
            self._configure(data)
        elif self.path == "/api/blob-settings":
            self._blob_settings(data)
        elif self.path == "/api/position-scale":
            self._position_scale(data)
        elif self.path == "/api/backlash":
            self._backlash(data)
        elif self.path == "/api/repeatability":
            self._repeatability_settings(data)
        elif self.path == "/api/repeatability/start":
            self._repeatability_start(data)
        elif self.path == "/api/repeatability/stop":
            if self.run is not None:
                self.run.stop()
            self._send_json(200, {"ok": True})
        else:
            self._send_json(404, {"error": "not found"})

    def _rotate(self, data):
        if self.run is not None and self.run.running:
            self._send_json(409, {"error": "repeatability test running"})
            return

        def angle_of(key):
            v = data.get(key)
            if v is None:
                return None
            a = float(v)  # raises TypeError/ValueError on bad input
            if isinstance(v, bool) or not math.isfinite(a):
                raise ValueError(key)
            return a

        try:
            polar = angle_of("polar")
            if polar is None:
                polar = angle_of("angle")  # legacy single-axis clients
            azimuth = angle_of("azimuth")
            light_polar = angle_of("light_polar")
            light_azimuth = angle_of("light_azimuth")
        except (ValueError, TypeError):
            self._send_json(400, {"error": "angles must be finite numbers"})
            return

        angles = {"polar": polar, "azimuth": azimuth,
                  "light_polar": light_polar, "light_azimuth": light_azimuth}
        if all(a is None for a in angles.values()):
            self._send_json(400, {"error": "expected 'polar', 'azimuth', "
                                          "'light_polar' and/or "
                                          "'light_azimuth'"})
            return
        ok, text = move(self.manager, self.camera, angles)
        self._send_json(200, {"ok": ok, "response": text})

    def _pulse(self, data):
        """Raw step jog: {"motor": "DET_POL", "steps": -1}
        -> sends 'PULSE DET_POL -1'; the firmware replies
        'SUCCESS: PULSE DET_POL -1', a telemetry line, then 'DET_POL OK'."""
        if self.run is not None and self.run.running:
            self._send_json(409, {"error": "repeatability test running"})
            return
        try:
            motor = data.get("motor")
            steps = data.get("steps")
            if (motor not in MOTORS or isinstance(steps, bool)
                    or not isinstance(steps, int) or steps == 0):
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            self._send_json(400, {"error": "expected 'motor' (one of "
                                  + ", ".join(MOTORS) + ") and a non-zero "
                                  "integer 'steps'"})
            return
        ok, text = self.manager.send(f"PULSE {motor} {steps}",
                                     acks=[f"{motor} OK"])
        self._send_json(200, {"ok": ok, "response": text})

    def _configure(self, data):
        """Motor limits: {"maxv": {"DET_POL": 600}, "maxa": {"DET_AZ": 30}}.
        Sends e.g. 'MAXV DET_POL 600'; each command ends with a bare 'OK'
        (after its 'SUCCESS ...' line) or an 'ERROR ...' line."""
        try:
            commands = []
            for key, word in (("maxv", "MAXV"), ("maxa", "MAXA")):
                for motor, value in (data.get(key) or {}).items():
                    if (motor not in MOTORS
                            or isinstance(value, bool)
                            or not math.isfinite(float(value))
                            or float(value) < 0):
                        raise ValueError(motor)
                    commands.append(
                        f"{word} {motor} {format_angle(float(value))}")
        except (ValueError, TypeError, AttributeError):
            self._send_json(400, {"error": "expected non-negative numbers "
                                          "under 'maxv'/'maxa' for "
                                          + ", ".join(MOTORS)})
            return
        if not commands:
            self._send_json(400, {"error": "expected 'maxv' and/or 'maxa'"})
            return

        ok, lines = True, []
        for cmd in commands:
            ok, text = self.manager.send(cmd, acks=["OK"])
            lines.append(text)
            if not ok:
                break
        self._send_json(200, {"ok": ok, "response": "\n".join(lines)})

    def _blob_settings(self, data):
        """{"threshold": 0..sensor max, "min_area": px} — live detector
        tuning, same as the --blob-* flags but without restarting."""
        max_level = (1 << self.camera._bit_depth) - 1
        try:
            settings = {}
            if "threshold" in data:
                v = data["threshold"]
                if isinstance(v, bool) or not (0 <= float(v) <= max_level):
                    raise ValueError("threshold")
                settings["threshold"] = int(float(v))
            if "min_area" in data:
                v = data["min_area"]
                if isinstance(v, bool) or not (1 <= float(v) <= 1e6):
                    raise ValueError("min_area")
                settings["min_area"] = int(float(v))
        except (ValueError, TypeError):
            self._send_json(400, {"error": "expected 'threshold' (0-"
                                  f"{max_level}) and/or 'min_area' (1+)"})
            return
        if not settings:
            self._send_json(400, {"error": "expected 'threshold' "
                                          "and/or 'min_area'"})
            return
        self.camera.set_blob_settings(settings)
        self._send_json(200, {"ok": True, **self.camera.blob_settings()})

    def _read_positions(self):
        return read_positions(self.manager, self.camera)

    def _test_grating(self):
        """Ray offsets of the measured test grating (degrees from the
        grating's normal), read from test/grating/test_grating.csv:
        one signed number per row under an 'offset' header."""
        try:
            with TEST_GRATING_CSV.open() as f:
                rows = [r for r in csv.reader(f) if r and r[0].strip()]
        except OSError:
            self._send_json(404, {"error": f"{TEST_GRATING_CSV.name} not found"})
            return
        try:
            offsets = [float(r[0]) for r in rows[1:]]
        except (ValueError, IndexError):
            self._send_json(400, {"error": f"could not parse "
                                          f"{TEST_GRATING_CSV.name}"})
            return
        self._send_json(200, {"offsets": offsets})

    def _steps(self):
        ok, motors, text = self._read_positions()
        self._send_json(200, {"ok": ok, "motors": motors, "response": text})

    def _position_scale(self, data):
        """{"DET_POL": 80, "DET_AZ": 9.4} — steps/encoder counts per degree,
        used to turn STEPS counts into logged angles."""
        try:
            updates = {}
            for motor, v in data.items():
                if (motor not in STEPS_PER_DEG or isinstance(v, bool)
                        or not (0 < float(v) <= 1e6)):
                    raise ValueError(motor)
                updates[motor] = float(v)
        except (ValueError, TypeError, AttributeError):
            self._send_json(400, {"error": "expected positive numbers for "
                                          + " and/or ".join(MOTORS)})
            return
        if not updates:
            self._send_json(400, {"error": "expected motor scale values"})
            return
        STEPS_PER_DEG.update(updates)
        self._send_json(200, {"ok": True, **STEPS_PER_DEG})

    def _backlash(self, data):
        """{"enabled": bool, "overshoot_deg": {motor: deg},
        "approach_dir": {motor: +-1}, "reprime": true} — unidirectional-
        approach backlash compensation; 'reprime' clears the tracked
        engagement state so the next move on each axis re-seats the slack."""
        try:
            if "enabled" in data:
                if not isinstance(data["enabled"], bool):
                    raise ValueError("enabled")
                BACKLASH["enabled"] = data["enabled"]
            for key, check in (
                ("overshoot_deg", lambda v: 0 <= float(v) <= 90),
                ("approach_dir", lambda v: float(v) in (-1.0, 1.0)),
            ):
                for motor, v in (data.get(key) or {}).items():
                    if motor not in BACKLASH[key] or isinstance(v, bool) \
                            or not check(v):
                        raise ValueError(motor)
                    if key == "overshoot_deg":
                        BACKLASH[key][motor] = float(v)
                    else:
                        BACKLASH[key][motor] = int(float(v))
        except (ValueError, TypeError, AttributeError):
            self._send_json(400, {"error": "expected 'enabled' bool, "
                                          "'overshoot_deg' 0-90 and/or "
                                          "'approach_dir' +-1 for DET_POL "
                                          "and/or DET_AZ"})
            return
        if data.get("reprime") is True:
            for st in self.manager._motion.values():
                st["target"] = st["last_dir"] = None
        self._send_json(200, {"ok": True, "enabled": BACKLASH["enabled"],
                              "approach_dir": dict(BACKLASH["approach_dir"]),
                              "overshoot_deg":
                                  dict(BACKLASH["overshoot_deg"])})


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", default="/dev/ttyACM0", help="serial device")
    ap.add_argument("--baud", type=int, default=38400,
                    help="must match the Arduino's Serial.begin()")
    ap.add_argument("--bind", default="0.0.0.0", help="HTTP listen address")
    ap.add_argument("--http-port", type=int, default=8000)
    ap.add_argument("--simulate", action="store_true",
                    help="run without serial hardware; returns fake OK replies")
    ap.add_argument("--blob-threshold", type=int,
                    help="raw sensor level (0-1023 at 10 bits) all four "
                         "samples of a Bayer cell must reach (default 1000)")
    ap.add_argument("--blob-min-area", type=int,
                    help="smallest blob in pixels (default 100)")
    args = ap.parse_args()

    mgr = SerialManager(args.port, args.baud, args.simulate)
    if mgr.simulate:
        print("SIMULATE mode: no serial port will be opened")
    else:
        try:
            mgr._ensure_open()
            print(f"Opened {args.port} @ {args.baud} baud")
        except Exception as exc:
            print(f"warning: {exc} (will retry on the first command)")

    blob_args = {"threshold": args.blob_threshold,
                 "min_area": args.blob_min_area}
    cam = CameraManager(simulate=args.simulate, blob_args={
        k: v for k, v in blob_args.items() if v is not None})
    if not args.simulate and Picamera2 is None:
        print("warning: picamera2 not installed; /camera will return 503")
    if blob_detector is None:
        print("warning: OpenCV/numpy not installed; no blob detection")

    Handler.manager = mgr
    Handler.camera = cam
    server = ThreadingHTTPServer((args.bind, args.http_port), Handler)
    print(f"Serving UI on http://{args.bind}:{args.http_port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
