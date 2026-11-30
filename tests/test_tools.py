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

    def test_action_specs_match_runner_methods(self):
        methods = {name[3:] for name in dir(tools._Run) if name.startswith("do_")}
        self.assertEqual(set(tools.ACTIONS), methods)


class UrlPolicyTests(unittest.TestCase):
    def test_allowed(self):
        self.assertEqual(tools._checked_url("example.com/x"), "https://example.com/x")
        self.assertEqual(tools._checked_url("http://127.0.0.1:8080"), "http://127.0.0.1:8080")
        self.assertEqual(tools._checked_url("localhost:8080/app"), "https://localhost:8080/app")
        self.assertEqual(tools._checked_url("about:blank"), "about:blank")
        self.assertTrue(tools._checked_url("data:text/html,hi").startswith("data:"))

    def test_blocked(self):
        for url in ("file:///etc/passwd", "javascript:alert(1)", "about:config", "view-source:https://a.b",
                    "http://169.254.169.254/latest/meta-data", "http://169.254.169.254./",
                    "http://metadata.google.internal./", "http://[::ffff:169.254.169.254]/",
                    "http://[fe80::1]/", "http://0.0.0.0/", "http://[::]/", "chrome://settings"):
            with self.assertRaises(tools.StepError, msg=url):
                tools._checked_url(url)


class KeyComboTests(unittest.TestCase):
    def test_parse_key_combos(self):
        self.assertEqual(tools._parse_key_combo(" "), ("Space", [" "]))
        self.assertEqual(tools._parse_key_combo("+"), ("+", ["+"]))
        self.assertEqual(tools._parse_key_combo("Control++"), ("Control++", ["\ue009", "+"]))
        self.assertEqual(tools._parse_key_combo("Control + a"), ("Control + a", ["\ue009", "a"]))
        self.assertEqual(tools._parse_key_combo("Shift+Tab"), ("Shift+Tab", ["\ue008", "\ue004"]))
        for bad in ("", "   ", "NotAKey"):
            with self.assertRaises(tools.StepError, msg=bad):
                tools._parse_key_combo(bad)


class HandlerTests(unittest.TestCase):
    def setUp(self):
        cfg = bc.ConnectionConfig(ws_url="ws://127.0.0.1:1/session", connect_timeout_s=1)
        tools.set_session(tools.BrowserSession(lambda: cfg))

    def tearDown(self):
        tools.set_session(None)

    def test_unreachable_browser_is_structured(self):
        out = json.loads(tools.bidi_exec({"steps": [{"goto": "https://example.com"}]}))
        self.assertFalse(out["ok"])
        self.assertTrue(
            any(out["start_command"].endswith(s) for s in ("launch_zen.sh", "launch_firefox.sh", "launch_librewolf.sh")),
            out["start_command"],
        )
        self.assertIn("terminal", out["hint"])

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


class _StubClient:
    """In-memory BiDiClient stub for offline step-runner and reflex orchestration tests."""

    def __init__(self, mode=bc.DIRECT):
        self.config = bc.ConnectionConfig(mode=mode)
        self.connected = True
        self.browser = "zen 160.0"
        self.tree = [{"context": "ctx-1", "url": "https://example.com/", "children": []}]
        self.calls: list[tuple] = []
        self.on_call_function = None
        self.on_click_node = None
        self.on_navigate = None
        self.on_create_tab = None

    def get_tree(self, max_depth=0, root=None):
        self.calls.append(("get_tree", max_depth, root))
        if root:
            for node in self.tree:
                if node["context"] == root:
                    return [node]
        return list(self.tree)

    def create_tab(self, background=False):
        self.calls.append(("create_tab", background))
        if self.on_create_tab:
            return self.on_create_tab()
        self.tree.insert(0, {"context": "ctx-new", "url": "about:blank", "children": []})
        return "ctx-new"

    def activate(self, ctx):
        self.calls.append(("activate", ctx))

    def navigate(self, ctx, url, wait="complete", timeout=None):
        self.calls.append(("navigate", ctx, url, wait))
        if self.on_navigate:
            return self.on_navigate(ctx, url, wait)
        return {"url": url}

    def reload(self, ctx, wait="complete", timeout=None):
        self.calls.append(("reload", ctx, wait, timeout))
        return {}

    def call_function(self, ctx, fn, args=None, sandbox=None, user_activation=False, timeout=None):
        self.calls.append(("call_function", ctx, fn, list(args or []), timeout))
        if self.on_call_function:
            return self.on_call_function(ctx, fn, list(args or []), timeout)
        if fn == tools.js.TITLE:
            return {"title": "Example", "url": "https://example.com/", "visible": True}
        return {}

    def locate_nodes(self, ctx, locator, max_count=None):
        self.calls.append(("locate_nodes", ctx, locator))
        return [{"sharedId": "node-1"}]

    def click_node(self, ctx, shared_id):
        self.calls.append(("click_node", ctx, shared_id))
        if self.on_click_node:
            self.on_click_node(ctx, shared_id)

    def type_text(self, ctx, text):
        self.calls.append(("type_text", ctx, text))

    def wait_for_event(self, method, predicate=None, timeout=10.0, since=None):
        return None

    def close(self):
        self.connected = False


class StepRunnerOfflineTests(unittest.TestCase):
    def _session_with(self, client: _StubClient) -> tools.BrowserSession:
        session = tools.BrowserSession(idle_release=lambda: 0)
        session.client = client
        session.current = "ctx-1"
        return session

    def test_webdriver_connection_help_omits_zen_launcher(self):
        help_info = tools._connection_help(bc.BiDiConnectionError("refused"), mode=bc.WEBDRIVER)
        self.assertNotIn("start_command", help_info)
        self.assertIn("WebDriver", help_info["hint"])

    def test_direct_connection_help_picks_installed_browser(self):
        orig_has = tools._has_executable
        try:
            tools._has_executable = lambda c: c == "firefox"
            help_info = tools._connection_help(bc.BiDiConnectionError("refused"), mode=bc.DIRECT)
            self.assertTrue(help_info["start_command"].endswith("launch_firefox.sh"), help_info)
            self.assertIn("launch_zen.sh", help_info["hint"])
            self.assertIn("launch_librewolf.sh", help_info["hint"])

            tools._has_executable = lambda c: c == "librewolf"
            help_info = tools._connection_help(bc.BiDiConnectionError("refused"), mode=bc.DIRECT)
            self.assertTrue(help_info["start_command"].endswith("launch_librewolf.sh"), help_info)

            tools._has_executable = lambda c: False
            help_info = tools._connection_help(bc.BiDiConnectionError("refused"), mode=bc.DIRECT)
            self.assertEqual(help_info["start_command"], tools.LAUNCH_COMMAND)
        finally:
            tools._has_executable = orig_has

    def test_busy_connection_help_prefers_running_launcher_pid(self):
        import os
        import tempfile

        orig_has = tools._has_executable
        orig_dir = tools._plugin_data_dir
        try:
            with tempfile.TemporaryDirectory() as tmp:
                run_dir = Path(tmp) / "run"
                run_dir.mkdir()
                (run_dir / "firefox.pid").write_text(str(os.getpid()), encoding="utf-8")
                tools._has_executable = lambda c: c == "zen"
                tools._plugin_data_dir = lambda: Path(tmp)
                help_info = tools._connection_help(bc.BiDiSessionBusy("locked"), mode=bc.DIRECT)
                self.assertTrue(help_info["start_command"].endswith("launch_firefox.sh --restart"), help_info)
        finally:
            tools._has_executable = orig_has
            tools._plugin_data_dir = orig_dir

    def test_invalid_wait_rejected_on_goto_and_reload(self):
        client = _StubClient()
        session = self._session_with(client)
        out = tools.run_steps(session, [{"goto": {"url": "https://example.com", "wait": "networkidle"}}], 10)
        self.assertFalse(out["ok"])
        self.assertIn("none", out["steps"][0]["error"])
        out = tools.run_steps(session, [{"reload": {"wait": "networkidle"}}], 10)
        self.assertFalse(out["ok"])
        self.assertIn("none", out["steps"][0]["error"])

    def test_new_tab_reports_actual_position(self):
        client = _StubClient()
        session = self._session_with(client)
        # Stub inserts ctx-new at index 0, so its 1-based tab number must be 1 (not len=2).
        out = tools.run_steps(session, [{"new_tab": {}}], 10)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["steps"][0]["tab"], 1)
        self.assertIn(("create_tab", True), client.calls, "new_tab opens in background by default")

    def test_switch_tab_does_not_steal_focus_by_default(self):
        client = _StubClient()
        client.tree = [
            {"context": "ctx-1", "url": "https://a.example/", "children": []},
            {"context": "ctx-2", "url": "https://b.example/", "children": []},
        ]
        session = self._session_with(client)
        out = tools.run_steps(session, [{"switch_tab": 2}], 10)
        self.assertTrue(out["ok"], out)
        self.assertEqual(session.current, "ctx-2")
        self.assertFalse(any(c[0] == "activate" for c in client.calls))
        out = tools.run_steps(session, [{"switch_tab": {"tab": 1, "focus": True}}], 10)
        self.assertTrue(out["ok"], out)
        self.assertIn(("activate", "ctx-1"), client.calls)

    def test_tabs_and_current_context_skip_prompt_blocked_tab(self):
        client = _StubClient()
        client.tree = [
            {"context": "ctx-dialog", "url": "https://blocked.example/", "children": []},
            {"context": "ctx-2", "url": "https://ok.example/", "children": []},
        ]

        def on_call(ctx, fn, args, timeout):
            if ctx == "ctx-dialog":
                raise AssertionError("must not call JS on a tab with an open user prompt")
            return {"title": "OK", "url": "https://ok.example/", "visible": True}

        client.on_call_function = on_call
        session = self._session_with(client)
        session.current = None
        session.prompts["ctx-dialog"] = {"type": "alert", "message": "Hi"}
        self.assertEqual(session.current_context(), "ctx-2")
        out = tools.run_steps(session, [{"tabs": {}}], 10)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["steps"][0]["tabs"][0]["url"], "https://blocked.example/")

    def test_no_such_frame_does_not_replay_click_on_other_tab(self):
        client = _StubClient()
        clicks = []

        def on_click(ctx, shared_id):
            clicks.append(ctx)
            raise bc.BiDiError("no such frame", "tab closed")

        client.on_click_node = on_click
        session = self._session_with(client)
        out = tools.run_steps(session, [{"click": "#buy"}], 10)
        self.assertFalse(out["ok"])
        self.assertIn("active tab was closed", out["steps"][0]["error"])
        self.assertEqual(len(clicks), 1, "must not retry click on another tab")

    def test_connection_drop_mid_click_does_not_double_click(self):
        client = _StubClient()
        fresh = _StubClient()
        clicks = []

        def on_click(ctx, shared_id):
            clicks.append(ctx)
            raise bc.BiDiConnectionError("socket closed mid-click")

        client.on_click_node = on_click
        session = self._session_with(client)
        clients = iter([client, fresh])

        def next_client():
            c = next(clients, fresh)
            session.client = c
            return c

        session.ensure = next_client  # type: ignore[method-assign]
        out = tools.run_steps(session, [{"click": "#submit"}], 10)
        self.assertFalse(out["ok"])
        self.assertIn("connection dropped during click", out["steps"][0]["error"])
        self.assertEqual(len(clicks), 1)
        self.assertFalse(any(c[0] == "click_node" for c in fresh.calls))

    def test_fill_empty_clears_without_typing(self):
        client = _StubClient()
        prep_args = []

        def on_call(ctx, fn, args, timeout):
            if fn == tools.js.PREPARE_FILL:
                prep_args.append(args)
                return "ok"
            if fn == tools.js.READ_VALUE:
                return {"length": 0, "value": ""}
            return {"title": "T", "url": "https://example.com/", "visible": True}

        client.on_call_function = on_call
        session = self._session_with(client)
        out = tools.run_steps(session, [{"fill": {"target": "#q", "text": ""}}], 10)
        self.assertTrue(out["ok"], out)
        self.assertEqual(prep_args[0][1], True)
        self.assertFalse(any(c[0] == "type_text" for c in client.calls))

    def test_iframe_consent_checks_nested_quantcast_frame_before_top_page(self):
        client = _StubClient()
        client.tree = [{
            "context": "ctx-1", "url": "https://news.example/",
            "children": [{
                "context": "frame-outer", "url": "https://ads.example/wrapper",
                "children": [{"context": "frame-qc", "url": "https://cmp.quantcast.com/v2", "children": []}],
            }],
        }]
        find_order = []
        sig_calls = [0]

        def on_call(ctx, fn, args, timeout):
            if fn == tools.rx.PAGE_SIGNALS:
                sig_calls[0] += 1
                return {
                    "url": "https://news.example/", "title": "News", "ready": "complete", "status": 200,
                    "text_len": 5000, "h1": "Headline", "consent": None, "overlays": [],
                    "consent_frames": ["https://cmp.quantcast.com/v2"] if sig_calls[0] == 1 else [],
                    "captcha": {"frames": 0, "widgets": 0, "phrase": ""},
                    "loading": {"spinners": 0, "skeletons": 0, "says_loading": False}, "error_phrase": "",
                }
            if fn == tools.rx.FIND_CONSENT_BUTTON:
                find_order.append((ctx, args))
                if ctx == "frame-qc":
                    return {"node": {"sharedId": "btn-reject"}, "label": "Reject all", "kind": "reject", "src": "cmp:quantcast"}
                return {"node": None, "available": []}
            return {"title": "News", "url": "https://news.example/", "visible": True}

        client.on_call_function = on_call
        session = self._session_with(client)
        out = tools.run_steps(session, [{"goto": "https://news.example/"}], 10,
                              settings=tools.ReflexSettings(mode=tools.rx.ON))
        self.assertTrue(out["ok"], out)
        self.assertEqual(find_order[0], ("frame-qc", ["reject", True]))
        self.assertIn("dismissed: reject", out["steps"][0]["cookie_banner"])

    def test_async_cookie_banner_dismissed_after_loading_wait(self):
        client = _StubClient()
        sig_calls = [0]

        def on_call(ctx, fn, args, timeout):
            if fn == tools.rx.PAGE_SIGNALS:
                sig_calls[0] += 1
                if sig_calls[0] == 1:
                    return {
                        "url": "https://spa.example/", "title": "App", "ready": "complete", "status": 200,
                        "text_len": 20, "h1": "", "consent": None, "overlays": [], "consent_frames": [],
                        "captcha": {"frames": 0, "widgets": 0, "phrase": ""},
                        "loading": {"spinners": 1, "skeletons": 0, "says_loading": True}, "error_phrase": "",
                    }
                if sig_calls[0] == 2:
                    return {
                        "url": "https://spa.example/", "title": "App", "ready": "complete", "status": 200,
                        "text_len": 4000, "h1": "Loaded",
                        "consent": {"kind": "cmp:onetrust", "reject": 1, "accept": 1, "close": 0},
                        "overlays": [], "consent_frames": [],
                        "captcha": {"frames": 0, "widgets": 0, "phrase": ""},
                        "loading": {"spinners": 0, "skeletons": 0, "says_loading": False}, "error_phrase": "",
                    }
                return {
                    "url": "https://spa.example/", "title": "App", "ready": "complete", "status": 200,
                    "text_len": 4000, "h1": "Loaded", "consent": None, "overlays": [], "consent_frames": [],
                    "captcha": {"frames": 0, "widgets": 0, "phrase": ""},
                    "loading": {"spinners": 0, "skeletons": 0, "says_loading": False}, "error_phrase": "",
                }
            if fn == tools.rx.FIND_CONSENT_BUTTON:
                return {"node": {"sharedId": "ot-reject"}, "label": "Reject All", "kind": "reject", "src": "cmp:onetrust"}
            return {"title": "App", "url": "https://spa.example/", "visible": True}

        client.on_call_function = on_call
        session = self._session_with(client)
        out = tools.run_steps(session, [{"goto": "https://spa.example/"}], 10,
                              settings=tools.ReflexSettings(mode=tools.rx.ON, loading_wait_s=2))
        self.assertTrue(out["ok"], out)
        step = out["steps"][0]
        self.assertGreaterEqual(step.get("waited_ms", 0), 500)
        self.assertIn("dismissed: reject", step.get("cookie_banner", ""))


if __name__ == "__main__":
    unittest.main()
