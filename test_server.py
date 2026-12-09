import unittest
from unittest.mock import patch

import server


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


if __name__ == "__main__":
    unittest.main()
