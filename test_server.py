import csv
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import server


class SerialLogTest(unittest.TestCase):
    def setUp(self):
        # pretend the reader thread already opened the port; park its read()
        self.ser = Mock(is_open=True, in_waiting=0)
        self.ser.read = lambda n: time.sleep(0.25) or b""
        self.manager = server.SerialManager("x", 0)
        self.manager._ser = self.ser

    def _reply_later(self, *lines):
        def feed():
            for line in lines:
                self.manager._dispatch_line(line)
        threading.Timer(0.05, feed).start()

    def test_partial_reply_and_error(self):
        self._reply_later("DET_POL OK", "ERROR limit")
        ok, _ = self.manager.send(["DET_POL_ABS:1", "DET_AZ_ABS:2"])
        self.assertFalse(ok)
        self.assertEqual(
            [(e["direction"], e["text"]) for e in self.manager.serial_log()
             if e["direction"] in ("TX", "RX")],
            [("TX", "DET_POL_ABS:1"), ("TX", "DET_AZ_ABS:2"),
             ("RX", "DET_POL OK"), ("RX", "ERROR limit")])

    def test_telemetry_goes_to_samples_not_replies(self):
        self.manager._dispatch_line("DET_POL steps=48 enc=47")
        self.manager._dispatch_line("LIGHT_AZ steps=-3 enc=-3")
        self.manager._dispatch_line("DET_POL OK")
        self.assertEqual(len(self.manager.telemetry()["DET_POL"]), 1)
        self.assertEqual(self.manager.telemetry()["DET_POL"][0][1:], [48, 47])
        self.assertEqual(self.manager.telemetry()["DET_AZ"], [])
        self.assertEqual(self.manager._replies.get_nowait(), "DET_POL OK")
        self.assertTrue(self.manager._replies.empty())

    def test_send_waits_for_queued_ack(self):
        self._reply_later("DET_AZ OK")
        ok, text = self.manager.send("DET_AZ_ABS:-45", timeout=2)
        self.assertTrue(ok)
        self.assertEqual(text, "DET_AZ OK")
        self.ser.write.assert_called_once_with(b"DET_AZ_ABS:-45\n")


class FakePicam:
    """Stand-in for Picamera2: enough surface for CameraManager._open()."""

    def __init__(self):
        self.started = False
        self.stopped = False
        self.closed = False

    sensor_modes = [{"size": (640, 480), "crop_limits": (0, 0, 640, 480),
                     "unpacked": "SRGGB10", "bit_depth": 10}]
    camera_controls = {}

    def create_video_configuration(self, **kw):
        return dict(kw)

    def configure(self, cfg):
        pass

    def camera_configuration(self):
        return {"raw": {"size": (640, 480), "format": "SRGGB10"}}

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def close(self):
        self.closed = True

    def set_controls(self, controls):
        pass


class OpenCloseTest(unittest.TestCase):
    def test_open_configures_and_starts_the_camera(self):
        cam = server.CameraManager()
        with patch.object(server, "Picamera2", FakePicam):
            cam._open()
        self.assertIsInstance(cam._picam, FakePicam)
        self.assertTrue(cam._picam.started)
        self.assertTrue(cam.available)

    def test_failed_open_cleans_up_and_reports_unavailable(self):
        class BadPicam(FakePicam):
            def start(self):
                raise RuntimeError("camera vanished mid-open")

        cam = server.CameraManager()
        with patch.object(server, "Picamera2", BadPicam):
            with self.assertRaises(RuntimeError):
                cam._open()
        self.assertIsNone(cam._picam)
        self.assertFalse(cam.available)

    def test_close_stops_and_releases_the_camera(self):
        cam = server.CameraManager()
        cam._picam = picam = FakePicam()
        cam._close()
        self.assertIsNone(cam._picam)
        self.assertTrue(picam.stopped and picam.closed)
        self.assertFalse(cam.available)


class ReconnectTest(unittest.TestCase):
    def setUp(self):
        patch.object(server.time, "sleep").start()  # keep the tests instant
        self.addCleanup(patch.stopall)

    def test_reconnect_tries_three_times_then_gives_up(self):
        cam = server.CameraManager()
        attempts = []

        def fail():
            attempts.append(1)
            raise RuntimeError("still unplugged")

        cam._open = fail
        self.assertFalse(cam._reconnect())
        self.assertEqual(len(attempts), 3)

    def test_reconnect_succeeds_within_the_attempts(self):
        cam = server.CameraManager()
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise RuntimeError("not yet")

        cam._open = flaky
        self.assertTrue(cam._reconnect())
        self.assertEqual(len(calls), 3)

    def test_capture_loop_reconnects_after_repeated_failures(self):
        cam = server.CameraManager()
        cam._picam = FakePicam()
        cam._capture_and_detect = self._always_dead
        reconnects = []
        cam._reconnect = lambda: reconnects.append(1) or False
        cam._capture_loop()  # must return so start() can retry later
        self.assertEqual(cam._failures, server.CAM_FAILURE_LIMIT)
        self.assertEqual(len(reconnects), 1)

    def test_capture_loop_recovers_after_reconnect(self):
        cam = server.CameraManager()
        cam._picam = FakePicam()
        fixed = []

        def detect():
            if fixed:
                raise SystemExit  # stop the loop once frames flow again
            raise RuntimeError("dead")

        cam._capture_and_detect = detect
        cam._picam.capture_file = lambda *a, **kw: detect()
        cam._reconnect = lambda: fixed.append(1) or True
        with self.assertRaises(SystemExit):
            cam._capture_loop()
        self.assertTrue(fixed)

    @staticmethod
    def _always_dead():
        raise RuntimeError("camera disconnected")


class FakeFrameCamera(server.CameraManager):
    """CameraManager whose frames come from a script: each wait_frame()
    pops the next blob list (an empty list = no blob detected)."""

    def __init__(self, blob_script, on_frame=None):
        super().__init__()
        self.blob_script = list(blob_script)
        self.on_frame = on_frame or (lambda n: None)
        self.frames = 0

    def start(self):
        pass

    def wait_frame(self, after_seq, timeout=10.0):
        self.frames += 1
        self.on_frame(self.frames)
        blobs = self.blob_script.pop(0) if self.blob_script else []
        return b"jpeg", "image/jpeg", blobs, after_seq + 1


def blob(x, y):
    return SimpleNamespace(x=x, y=y)


TARGETS = [{"index": i, "offset": a, "polar": a, "azimuth": 0.0}
           for i, a in enumerate([40.34, 18.91, 0.0, -17.0, -37.0])]


class RepeatabilityTest(unittest.TestCase):
    def setUp(self):
        patch.object(server.time, "sleep").start()  # no settle/serial delay
        patch.object(server.Handler, "log_message").start()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch.object(server, "IMAGES_DIR", Path(tmp.name) / "images").start()
        self.addCleanup(patch.stopall)
        self.saved = dict(server.REPEATABILITY)
        self.addCleanup(server.REPEATABILITY.update, self.saved)

        self.camera = FakeFrameCamera([])
        server.Handler.manager = server.SerialManager("x", 0, simulate=True)
        server.Handler.camera = self.camera
        server.Handler.run = None
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0),
                                                server.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def api(self, path, body=None):
        url = f"http://127.0.0.1:{self.httpd.server_address[1]}{path}"
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(url, data=data, method=(
            "GET" if body is None else "POST"))
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def run_to_end(self, targets=TARGETS, iterations=10):
        self.api("/api/repeatability", {"iterations": iterations})
        code, body = self.api("/api/repeatability/start",
                              {"targets": targets, "start_offset": 0})
        self.assertEqual(code, 200, body)
        server.Handler.run.thread.join(30)
        _, status = self.api("/api/repeatability/status")
        self.assertFalse(status["running"])
        with (server.IMAGES_DIR.parent / status["log"]).open() as f:
            return status, list(csv.DictReader(f))

    def test_settings_round_trip_and_validation(self):
        self.assertEqual(self.api("/api/repeatability", {"iterations": 7})[0],
                         200)
        self.assertEqual(self.api("/api/repeatability")[1]["iterations"], 7)
        for bad in (0, 2.5, "3", True, None):
            code, _ = self.api("/api/repeatability", {"iterations": bad})
            self.assertEqual(code, 400, bad)
        self.assertEqual(self.api("/api/repeatability")[1]["iterations"], 7)

    def test_start_rejects_bad_targets(self):
        for targets in ([], TARGETS[:1], [TARGETS[0], TARGETS[0]],
                        [TARGETS[0], {**TARGETS[1], "polar": "nan"}],
                        [TARGETS[0], {"index": 1}]):
            code, _ = self.api("/api/repeatability/start",
                               {"targets": targets})
            self.assertEqual(code, 400, targets)

    def test_run_visits_random_rays_never_repeating_the_current_one(self):
        status, rows = self.run_to_end(iterations=10)
        self.assertIsNone(status["error"])
        self.assertEqual(status["iteration"], 10)
        self.assertEqual([r["iter"] for r in rows],
                         [str(i) for i in range(1, 11)])
        indices = [r["index"] for r in rows]
        self.assertNotEqual(indices[0], "2")  # starts on the 0.00 ray
        self.assertTrue(all(a != b for a, b in zip(indices, indices[1:])))
        for r in rows:  # target matches the ray it claims
            t = TARGETS[int(r["index"])]
            self.assertEqual(float(r["target_polar"]), t["polar"])
            self.assertTrue(r["file"].endswith(".jpg"))

    def test_missing_blob_is_logged_empty_and_the_run_continues(self):
        self.camera.blob_script = [[blob(330, 230)], [], [blob(320, 240)]]
        status, rows = self.run_to_end(iterations=3)
        self.assertIsNone(status["error"])
        self.assertEqual(len(rows), 3)
        self.assertEqual((rows[0]["blob_x"], rows[0]["blob_y"]),
                         ("10.0", "-10.0"))
        self.assertEqual((rows[1]["blob_x"], rows[1]["blob_y"]), ("", ""))
        self.assertEqual((rows[2]["blob_x"], rows[2]["blob_y"]),
                         ("0.0", "0.0"))
        self.assertEqual(status["last_blob"], [0.0, 0.0])

    def test_stop_ends_the_run_after_the_current_step(self):
        self.camera.on_frame = lambda n: n == 3 and server.Handler.run.stop()
        status, rows = self.run_to_end(iterations=1000)
        self.assertEqual(len(rows), 3)
        self.assertEqual(status["iteration"], 3)

    def test_failed_move_stops_the_run_with_an_error(self):
        mgr = server.Handler.manager
        real_send = mgr.send
        mgr.send = lambda cmds, **kw: (
            (False, "ERROR stall") if "ABS" in str(cmds)
            else real_send(cmds, **kw))
        status, rows = self.run_to_end(iterations=5)
        self.assertEqual(rows, [])
        self.assertIn("ERROR stall", status["error"])

    def test_second_start_and_manual_moves_are_refused_while_running(self):
        server.Handler.run = SimpleNamespace(running=True)
        code, _ = self.api("/api/repeatability/start", {"targets": TARGETS})
        self.assertEqual(code, 409)
        self.assertEqual(self.api("/api/rotate", {"polar": 10})[0], 409)

    def test_rotate_and_capture_still_work_after_the_refactor(self):
        code, body = self.api("/api/rotate", {"polar": 10, "azimuth": -5})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertIn("DET_POL_ABS:10", body["response"])
        self.assertEqual(self.api("/api/rotate", {})[0], 400)
        self.api("/api/steps")  # polling must not become the logged command
        code, body = self.api("/api/capture", {})
        self.assertEqual(code, 200)
        self.assertTrue(body["path"].startswith("images/"))
        log = (server.IMAGES_DIR.parent / body["path"]).with_name("log.csv")
        with log.open() as f:
            last_cmd = list(csv.DictReader(f))[-1]["last_cmd"]
        self.assertIn("DET_POL_ABS:10", last_cmd)
        self.assertNotIn("STEPS", last_cmd)


class ConfigureTest(unittest.TestCase):
    setUp = RepeatabilityTest.setUp
    api = RepeatabilityTest.api

    def test_limits_for_all_four_motors(self):
        sent = []
        patch.object(server.Handler.manager, "send",
                     lambda cmd, acks=None: (sent.append(cmd), (True, "OK"))[1]
                     ).start()
        code, _ = self.api("/api/configure", {
            "maxv": {"LIGHT_POL": 600, "DET_AZ": 40},
            "maxa": {"LIGHT_AZ": 30}})
        self.assertEqual(code, 200)
        self.assertEqual(sent, ["MAXV LIGHT_POL 600", "MAXV DET_AZ 40",
                                "MAXA LIGHT_AZ 30"])
        for bad in ({"maxv": {"GRATING": 1}}, {"maxv": {"DET_POL": -1}},
                    {"maxa": {"LIGHT_AZ": True}}):
            self.assertEqual(self.api("/api/configure", bad)[0], 400, bad)

    def test_pulse_sends_raw_step_command(self):
        sent = []
        patch.object(server.Handler.manager, "send",
                     lambda cmd, acks=None:
                     (sent.append((cmd, acks)), (True, "OK"))[1]).start()
        code, _ = self.api("/api/pulse", {"motor": "LIGHT_AZ", "steps": -1})
        self.assertEqual(code, 200)
        self.assertEqual(sent, [("PULSE LIGHT_AZ -1", ["LIGHT_AZ OK"])])
        for bad in ({"motor": "GRATING", "steps": 1},
                    {"motor": "DET_POL", "steps": 0},
                    {"motor": "DET_POL", "steps": 1.5},
                    {"motor": "DET_POL", "steps": True},
                    {"motor": "DET_POL"}):
            self.assertEqual(self.api("/api/pulse", bad)[0], 400, bad)


if __name__ == "__main__":
    unittest.main()
