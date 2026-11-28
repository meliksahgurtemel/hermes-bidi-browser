"""Offline tests for the bidi_exec step runner (no browser needed)."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bidi_client as bc  # noqa: E402
import tools  # noqa: E402


class NormalizeTests(unittest.TestCase):
    def test_shorthand_forms(self):
        self.assertEqual(tools._normalize_step({"goto": "example.com"}), ("goto", {"url": "example.com"}))
        self.assertEqual(tools._normalize_step({"click": 3}), ("click", {"target": 3}))
        self.assertEqual(tools._normalize_step({"interactive_elements": 20}), ("interactive_elements", {"max": 20}))
        self.assertEqual(tools._normalize_step({"interactive_elements": "buy"}),
                         ("interactive_elements", {"filter": "buy"}))
        self.assertEqual(tools._normalize_step("tabs"), ("tabs", {}))
        self.assertEqual(tools._normalize_step({"fill": 2, "text": "hi"}), ("fill", {"target": 2, "text": "hi"}))

    def test_rejects_bad_steps(self):
        for bad in ({}, [], "fly", {"fly": 1}, {"goto": "a", "click": 1}):
            with self.assertRaises(tools.StepError):
                tools._normalize_step(bad)


class UrlPolicyTests(unittest.TestCase):
    def test_allowed(self):
        self.assertEqual(tools._checked_url("example.com/x"), "https://example.com/x")
        self.assertEqual(tools._checked_url("http://127.0.0.1:8080"), "http://127.0.0.1:8080")
        self.assertEqual(tools._checked_url("localhost:8080/app"), "https://localhost:8080/app")
        self.assertEqual(tools._checked_url("about:blank"), "about:blank")
        self.assertTrue(tools._checked_url("data:text/html,hi").startswith("data:"))

    def test_blocked(self):
        for url in ("file:///etc/passwd", "javascript:alert(1)", "about:config", "view-source:https://a.b",
                    "http://169.254.169.254/latest/meta-data", "http://[fe80::1]/", "chrome://settings"):
            with self.assertRaises(tools.StepError, msg=url):
                tools._checked_url(url)


class HandlerTests(unittest.TestCase):
    def setUp(self):
        cfg = bc.ConnectionConfig(ws_url="ws://127.0.0.1:1/session", connect_timeout_s=1)
        tools.set_session(tools.BrowserSession(lambda: cfg))

    def tearDown(self):
        tools.set_session(None)

    def test_unreachable_browser_is_structured(self):
        out = json.loads(tools.bidi_exec({"steps": [{"goto": "https://example.com"}]}))
        self.assertFalse(out["ok"])
        self.assertTrue(out["start_command"].endswith("launch_zen.sh"))

    def test_status_unreachable(self):
        out = json.loads(tools.bidi_status({}))
        self.assertFalse(out["connected"])
        self.assertIn("start_command", out)

    def test_argument_validation(self):
        self.assertIn("non-empty", json.loads(tools.bidi_exec({"steps": []}))["error"])
        self.assertIn("JSON array", json.loads(tools.bidi_exec({"steps": "not json"}))["error"])
        self.assertIn("at most", json.loads(tools.bidi_exec({"steps": [{"wait": 1}] * 41}))["error"])

    def test_config_reader(self):
        tools.set_config_reader(lambda key, default=None: {"ws_url": "ws://127.0.0.1:9333/session"}.get(key, default))
        try:
            self.assertEqual(tools.connection_config().ws_url, "ws://127.0.0.1:9333/session")
        finally:
            tools.set_config_reader(lambda key, default=None: default)

    def test_requirements(self):
        self.assertTrue(tools.check_requirements())

    def test_yaml_off_is_understood(self):
        """`hermes config set ... reflexes off` stores YAML `off`, which loads as False."""
        values = {"reflexes": False, "cookie_policy": False}
        tools.set_config_reader(lambda key, default=None: values.get(key, default))
        try:
            s = tools.reflex_settings()
            self.assertEqual(s.mode, "off")
            self.assertEqual(s.cookie_policy, "off")
            values.update(reflexes=True)            # bare `on`
            self.assertEqual(tools.reflex_settings().mode, "on")
            values.update(reflexes="rules")         # older name
            self.assertEqual(tools.reflex_settings().mode, "on")
        finally:
            tools.set_config_reader(lambda key, default=None: default)


class IdleReleaseTests(unittest.TestCase):
    def test_idle_session_is_released_and_busy_one_is_not(self):
        import threading
        import time

        class FakeClient:
            connected = True
            closed = 0

            def close(self):
                FakeClient.closed += 1

        session = tools.BrowserSession(idle_release=lambda: 0.2)
        session.client = FakeClient()
        session.touch()
        with session.lock:            # a call in progress blocks the release
            time.sleep(0.4)
        self.assertIsNotNone(session.client)
        session.touch()               # finishing the call re-arms the timer
        time.sleep(0.5)
        self.assertIsNone(session.client)
        self.assertEqual(FakeClient.closed, 1)
        self.assertEqual(threading.active_count() >= 1, True)

    def test_release_keeps_tab_state_and_respects_running_calls(self):
        class FakeClient:
            connected = True

            def close(self):
                self.connected = False

            def get_tree(self, max_depth=0):
                return [{"context": "ctx-1", "url": "https://a.example/"}]

        session = tools.BrowserSession(idle_release=lambda: 0)
        session.client = FakeClient()
        session.current = "ctx-1"
        session.elements["ctx-1"] = ["node-1"]
        tools.set_session(session)
        try:
            import threading
            held = threading.Event()
            done = threading.Event()

            def busy():
                with session.lock:
                    held.set()
                    done.wait(2)

            t = threading.Thread(target=busy)
            t.start()
            held.wait(2)
            self.assertFalse(session.release(wait_s=0.1), "a running call is never interrupted")
            done.set()
            t.join()
            tools.on_session_end(session_id="s", completed=True)
            self.assertIsNone(session.client)
            # Gecko re-issues ids per session: element refs are dropped, the tab is kept as a hint.
            self.assertEqual(session.elements, {})
            self.assertEqual(session._tab_hint, (0, "https://a.example/"))
        finally:
            tools._session = None  # don't let set_session reset a fake

    def test_zero_disables_release(self):
        session = tools.BrowserSession(idle_release=lambda: 0)
        session.client = object()
        session.touch()
        self.assertIsNone(session._idle_timer)


if __name__ == "__main__":
    unittest.main()
