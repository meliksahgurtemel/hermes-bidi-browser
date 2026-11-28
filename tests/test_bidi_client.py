"""Offline tests for bidi_client against a fake BiDi WebSocket and a fake WebDriver HTTP server.

Run with:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from websockets.asyncio.server import serve  # noqa: E402

import bidi_client as bc  # noqa: E402


class FakeBrowser:
    """Minimal BiDi endpoint that answers the commands the client uses."""

    def __init__(self):
        self.received: list[dict] = []
        self.loop = asyncio.new_event_loop()
        self.port = 0
        self._server = None
        self._connections = set()
        started = threading.Event()

        async def start():
            self._server = await serve(self._handle, "127.0.0.1", 0)
            self.port = self._server.sockets[0].getsockname()[1]
            started.set()

        def run():
            asyncio.set_event_loop(self.loop)
            self.loop.run_until_complete(start())
            self.loop.run_forever()

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        started.wait(5)

    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/session"

    def methods(self) -> list[str]:
        return [m["method"] for m in self.received]

    def drop_connections(self):
        async def drop():
            for conn in list(self._connections):
                await conn.close()
        asyncio.run_coroutine_threadsafe(drop(), self.loop).result(5)

    def stop(self):
        async def shutdown():
            self._server.close()
            await self._server.wait_closed()
        asyncio.run_coroutine_threadsafe(shutdown(), self.loop).result(5)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        self.loop.close()

    async def _handle(self, ws):
        self._connections.add(ws)
        try:
            async for raw in ws:
                msg = json.loads(raw)
                self.received.append(msg)
                reply = self._answer(msg)
                if reply is None:
                    continue  # simulate a command that never answers
                for frame in reply if isinstance(reply, list) else [reply]:
                    await ws.send(json.dumps(frame))
        finally:
            self._connections.discard(ws)

    def _answer(self, msg):
        mid, method, params = msg["id"], msg["method"], msg.get("params", {})
        ok = lambda result: {"type": "success", "id": mid, "result": result}  # noqa: E731
        if method == "session.new":
            return ok({"sessionId": "s-1", "capabilities": {"browserName": "zen", "browserVersion": "160.0"}})
        if method == "session.end":
            return ok({})
        if method == "browsingContext.getTree":
            return ok({"contexts": [{"context": "ctx-1", "url": "about:blank", "children": None}]})
        if method == "browsingContext.create":
            return ok({"context": "ctx-2"})
        if method == "browsingContext.navigate":
            load = {"type": "event", "method": "browsingContext.load",
                    "params": {"context": params["context"], "url": params["url"]}}
            return [load, ok({"navigation": "nav-1", "url": params["url"]})]
        if method == "script.evaluate":
            expr = params["expression"]
            if expr == "throw":
                return ok({"type": "exception", "realm": "r",
                           "exceptionDetails": {"text": "Error: boom", "lineNumber": 0}})
            if expr == "hang":
                return None
            return ok({"type": "success", "realm": "r", "result": {
                "type": "object", "value": [
                    ["title", {"type": "string", "value": "Example Domain"}],
                    ["n", {"type": "number", "value": 3}],
                    ["inf", {"type": "number", "value": "Infinity"}],
                    ["list", {"type": "array", "value": [{"type": "boolean", "value": True}, {"type": "null"}]}],
                ]}})
        if method == "browsingContext.locateNodes":
            return ok({"nodes": [{"type": "node", "sharedId": "node-7",
                                  "value": {"localName": "button", "attributes": {"id": "ok"}}}]})
        return {"type": "error", "id": mid, "error": "unknown command", "message": method}


class FakeWebDriver(BaseHTTPRequestHandler):
    ws_url = ""
    calls: list = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeWebDriver.calls.append(("POST", self.path, body))
        caps = body["capabilities"]["alwaysMatch"]
        value = {"sessionId": "wd-1", "capabilities": {"browserName": "chrome", "browserVersion": "158.0",
                                                     "webSocketUrl": self.ws_url if caps.get("webSocketUrl") else None}}
        self._reply(200, {"value": value})

    def do_DELETE(self):
        FakeWebDriver.calls.append(("DELETE", self.path, None))
        self._reply(200, {"value": None})

    def _reply(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class DirectModeTests(unittest.TestCase):
    def setUp(self):
        self.browser = FakeBrowser()
        self.client = bc.BiDiClient(bc.ConnectionConfig(ws_url=self.browser.ws_url, command_timeout_s=2))
        self.client.connect()

    def tearDown(self):
        self.client.close()
        self.browser.stop()

    def test_session_and_tree(self):
        self.assertEqual(self.client.session_id, "s-1")
        self.assertEqual(self.client.browser, "zen 160.0")
        self.assertEqual([c["context"] for c in self.client.get_tree()], ["ctx-1"])
        self.assertEqual(self.browser.methods()[0], "session.new")

    def test_navigate_and_evaluate(self):
        ctx = self.client.create_tab()
        self.assertEqual(ctx, "ctx-2")
        result = self.client.navigate(ctx, "https://example.com")
        self.assertEqual(result["url"], "https://example.com")
        value = self.client.evaluate(ctx, "({})")
        self.assertEqual(value, {"title": "Example Domain", "n": 3, "inf": float("inf"), "list": [True, None]})

    def test_events_are_buffered(self):
        import time
        since = time.monotonic()
        self.client.navigate("ctx-1", "https://example.org")
        event = self.client.wait_for_event("browsingContext.load", lambda p: p["context"] == "ctx-1",
                                           timeout=2, since=since)
        self.assertEqual(event["url"], "https://example.org")

    def test_script_exception(self):
        with self.assertRaises(bc.ScriptException) as cm:
            self.client.evaluate("ctx-1", "throw")
        self.assertIn("boom", str(cm.exception))

    def test_protocol_error_names_method(self):
        with self.assertRaises(bc.BiDiError) as cm:
            self.client.send("nope.nothing")
        self.assertEqual(cm.exception.error, "unknown command")
        self.assertIn("nope.nothing", str(cm.exception))

    def test_timeout(self):
        with self.assertRaises(bc.BiDiTimeout):
            self.client.send("script.evaluate", {"expression": "hang", "target": {"context": "ctx-1"},
                                                 "awaitPromise": False}, timeout=0.3)
        self.assertTrue(self.client.connected)  # a slow command does not kill the session

    def test_locate_nodes(self):
        nodes = self.client.locate_nodes("ctx-1", {"type": "css", "value": "button"})
        self.assertEqual(nodes[0]["sharedId"], "node-7")
        self.assertEqual(nodes[0]["nodeName"], "button")

    def test_drop_fails_fast_and_reconnects(self):
        self.browser.drop_connections()
        with self.assertRaises(bc.BiDiConnectionError):
            for _ in range(50):  # the reader notices the close almost immediately
                self.client.get_tree()
                threading.Event().wait(0.05)
        self.assertFalse(self.client.connected)
        self.client.close()
        self.client.connect()
        self.assertEqual(len(self.client.get_tree()), 1)

    def test_close_ends_session(self):
        self.client.close()
        self.assertIn("session.end", self.browser.methods())
        self.assertFalse(self.client.connected)

    def test_type_text_empty_and_crlf(self):
        before = len(self.browser.received)
        self.client.type_text("ctx-1", "")
        self.assertEqual(len(self.browser.received), before, "empty text sends no input command")
        # FakeBrowser returns unknown command for input.performActions, so catch BiDiError and inspect payload.
        with self.assertRaises(bc.BiDiError):
            self.client.type_text("ctx-1", "a\r\nb")
        sent = self.browser.received[-1]["params"]["actions"][0]["actions"]
        values = [a["value"] for a in sent if a["type"] == "keyDown"]
        self.assertEqual(values, ["a", "\ue007", "b"])


class WebDriverModeTests(unittest.TestCase):
    def setUp(self):
        self.browser = FakeBrowser()
        FakeWebDriver.ws_url = self.browser.ws_url
        FakeWebDriver.calls = []
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), FakeWebDriver)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{self.http.server_address[1]}"
        self.client = bc.BiDiClient(bc.ConnectionConfig(
            mode=bc.WEBDRIVER, webdriver_url=url,
            browser_binary="/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"))

    def tearDown(self):
        self.client.close()
        self.http.shutdown()
        self.http.server_close()
        self.browser.stop()

    def test_handshake_then_bidi(self):
        self.client.connect()
        method, path, body = FakeWebDriver.calls[0]
        self.assertEqual((method, path), ("POST", "/session"))
        caps = body["capabilities"]["alwaysMatch"]
        self.assertTrue(caps["webSocketUrl"])
        self.assertIn("Brave", caps["goog:chromeOptions"]["binary"])
        self.assertEqual(self.client.session_id, "wd-1")
        self.assertEqual(self.client.get_tree()[0]["context"], "ctx-1")
        self.assertNotIn("session.new", self.browser.methods())  # the driver already made the session
        self.client.close()
        self.assertIn(("DELETE", "/session/wd-1", None), FakeWebDriver.calls)


class OfflineTests(unittest.TestCase):
    def test_refused_connection_has_hint(self):
        client = bc.BiDiClient(bc.ConnectionConfig(ws_url="ws://127.0.0.1:1/session", connect_timeout_s=2))
        with self.assertRaises(bc.BiDiConnectionError) as cm:
            client.connect()
        self.assertIn("launch_zen.sh", str(cm.exception))
        self.assertFalse(client.connected)

    def test_config_from_mapping(self):
        cfg = bc.ConnectionConfig.from_mapping({"connection_mode": "WebDriver", "webdriver_url": " http://x:1 ",
                                                "command_timeout_s": "bad", "ws_url": ""})
        self.assertEqual(cfg.mode, bc.WEBDRIVER)
        self.assertEqual(cfg.webdriver_url, "http://x:1")
        self.assertEqual(cfg.command_timeout_s, 30.0)
        self.assertEqual(cfg.ws_url, "ws://127.0.0.1:9222/session")
        self.assertEqual(bc.ConnectionConfig.from_mapping({"connection_mode": "cdp"}).mode, bc.DIRECT)

    def test_deserialize_edge_cases(self):
        self.assertEqual(bc.deserialize({"type": "bigint", "value": "12"}), 12)
        self.assertEqual(bc.deserialize({"type": "number", "value": "-0"}), 0.0)
        self.assertEqual(bc.deserialize({"type": "map", "value": [[{"type": "number", "value": 1},
                                                                   {"type": "string", "value": "a"}]]}), {"1": "a"})
        self.assertEqual(bc.deserialize({"type": "window", "value": {"context": "c"}})["type"], "window")

    def test_local_value_roundtrip_shapes(self):
        lv = bc.BiDiClient._local_value({"a": [1, "x", None], "el": bc.node_ref("n1")})
        self.assertEqual(lv["type"], "object")
        self.assertEqual(lv["value"][1], ["el", {"sharedId": "n1"}])


if __name__ == "__main__":
    unittest.main()
