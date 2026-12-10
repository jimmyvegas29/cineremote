"""Regression tests for Backend connection loop & session ownership."""
import asyncio
import os
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication

from cineremote import backend as backend_mod


class _FakeSession:
    """Minimal CameraSession stand-in with controllable close latency."""
    instances = []
    active_count = 0
    max_active = 0
    close_delay = 0.0
    fail_when_busy = False

    def __init__(self, host, port, password, controller_name, controller_id):
        self.host = host
        self.port = port
        self.password = password
        self.state = "idle"
        self.stats = {}
        self.props = {}
        self.on_state = lambda st, d="": None
        self.on_property = lambda f, v: None
        self.on_event = lambda k, m: None
        self.on_video = lambda fr: None
        self.on_audio = lambda fr: None
        self._closed = False
        self._counted = False
        type(self).instances.append(self)

    async def connect(self):
        self.state = "connecting"
        self.on_state("connecting", f"{self.host}:{self.port}")
        if type(self).fail_when_busy and type(self).active_count > 0:
            raise backend_mod.SessionError("camera unavailable: BusyError")
        type(self).active_count += 1
        self._counted = True
        type(self).max_active = max(type(self).max_active, type(self).active_count)
        self.state = "connected"
        self.on_state("connected", "FakePhone")

    async def start_preview(self):
        self.state = "previewing"
        self.on_state("previewing", "")
        return True

    async def close(self, clean=True):
        if self._closed:
            return
        self._closed = True
        if type(self).close_delay:
            await asyncio.sleep(type(self).close_delay)
        if self._counted:
            type(self).active_count -= 1
            self._counted = False
        self.state = "disconnected"
        self.on_state("disconnected", "")


class BackendConnectLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QCoreApplication.instance() or QCoreApplication([])

    def setUp(self):
        _FakeSession.instances = []
        _FakeSession.active_count = 0
        _FakeSession.max_active = 0
        _FakeSession.close_delay = 0.0
        _FakeSession.fail_when_busy = False
        self.backend = backend_mod.Backend("TestController")
        self.backend.vcam_error = "disabled in test"

    def tearDown(self):
        self.backend.shutdown()

    def _wait_until(self, pred, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._app.processEvents()
            if pred():
                return True
            time.sleep(0.02)
        return pred()

    def test_disconnect_then_immediate_reconnect_never_runs_two_loops(self):
        _FakeSession.close_delay = 0.2
        _FakeSession.fail_when_busy = True

        with patch.object(backend_mod, "CameraSession", _FakeSession), \
             patch.object(backend_mod, "ShmPublisher", side_effect=RuntimeError("no obs")):
            key = self.backend.add_manual("192.0.2.10", 2222, "TestPhone")
            h = self.backend.cams[key]
            h.obs_enabled = False
            h.vcam_enabled = False

            self.backend.connect_camera(key, "123")
            self.assertTrue(self._wait_until(lambda: h.state == "previewing" and h.session is not None))

            # Trigger rapid disconnect + reconnect while the first session's close() is still in flight.
            self.backend.disconnect_camera(key)
            self.backend.connect_camera(key, "123")

            # Wait past close_delay and settle time so any stale loop would have collided.
            self.assertTrue(self._wait_until(
                lambda: len(_FakeSession.instances) >= 2 and h.state == "previewing" and h.session is not None
            ))
            time.sleep(0.35)
            self._app.processEvents()

            self.assertEqual(_FakeSession.max_active, 1, "two sessions were active concurrently on the same camera")
            self.assertEqual(len(_FakeSession.instances), 2, "stale connect loop spawned extra sessions")
            self.assertIsNotNone(h.session, "stale loop cleared h.session on an active camera")
            self.assertEqual(h.state, "previewing", f"expected previewing, got {h.state!r} ({h.detail!r})")

    def test_stale_session_callback_cannot_overwrite_active_session_state(self):
        with patch.object(backend_mod, "CameraSession", _FakeSession), \
             patch.object(backend_mod, "ShmPublisher", side_effect=RuntimeError("no obs")):
            key = self.backend.add_manual("192.0.2.11", 2222, "TestPhone")
            h = self.backend.cams[key]
            h.obs_enabled = False
            h.vcam_enabled = False

            self.backend.connect_camera(key, "123")
            self.assertTrue(self._wait_until(lambda: h.state == "previewing"))
            first = h.session

            self.backend.disconnect_camera(key)
            self.assertTrue(self._wait_until(lambda: h.session is None))

            self.backend.connect_camera(key, "123")
            self.assertTrue(self._wait_until(lambda: h.state == "previewing" and h.session is not first))
            second = h.session

            # Late callback from the old session must be ignored.
            first.on_state("disconnected", "late")
            self.assertIs(h.session, second)
            self.assertEqual(h.state, "previewing")

    def test_duplicate_host_port_handles_do_not_open_two_sessions(self):
        _FakeSession.fail_when_busy = True
        with patch.object(backend_mod, "CameraSession", _FakeSession), \
             patch.object(backend_mod, "ShmPublisher", side_effect=RuntimeError("no obs")):
            manual_key = self.backend.add_manual("192.0.2.12", 2222, "ManualPhone")
            self.backend.cams[manual_key].obs_enabled = False
            self.backend.cams[manual_key].vcam_enabled = False

            self.backend.connect_camera(manual_key, "123")
            self.assertTrue(self._wait_until(lambda: self.backend.cams[manual_key].state == "previewing"))

            # mDNS discovers the same physical phone under a UUID key.
            self.backend._on_discovered("uuid-phone-12", "uuid-phone-12._bmd-cam-control._tcp.local.",
                                        "192.0.2.12", 2222, {"name": "TestPhone"})
            mdns_h = self.backend.cams["uuid-phone-12"]
            mdns_h.obs_enabled = False
            mdns_h.vcam_enabled = False

            # Connecting the duplicate handle must not leave two concurrent loops fighting over the phone.
            self.backend.connect_camera("uuid-phone-12", "123")
            self.assertTrue(self._wait_until(lambda: mdns_h.state == "previewing"))
            time.sleep(0.25)
            self._app.processEvents()

            self.assertEqual(_FakeSession.max_active, 1)
            self.assertFalse(self.backend.cams[manual_key].want_connected)
            self.assertIsNotNone(mdns_h.session)
            self.assertEqual(mdns_h.state, "previewing")


if __name__ == "__main__":
    unittest.main()
