"""Browser-agnostic W3C WebDriver BiDi client.

Every browser command goes over standard BiDi (``browsingContext.*``, ``script.*``, ``input.*``),
so the same code drives Gecko (Zen, Firefox, LibreWolf) and Chromium (Chrome, Brave) unchanged.
Two ways to get a BiDi WebSocket:

* ``direct``: connect to a Gecko browser started with ``--remote-debugging-port`` and send
  ``session.new`` ourselves (default ``ws://127.0.0.1:9222/session``).
* ``webdriver``: ``POST /session`` to a WebDriver server (chromedriver, geckodriver, Ladybird's
  WebDriver) with ``webSocketUrl: true`` and connect to the URL it returns.

The client is synchronous to its callers (Hermes tool handlers run in worker threads) and runs
its own asyncio loop on a background thread. It depends only on ``websockets`` and the standard
library, and imports nothing from Hermes, so it can be reused or tested on its own.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import itertools
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed

logger = logging.getLogger(__name__)

DIRECT = "direct"
WEBDRIVER = "webdriver"
_MAX_MESSAGE_BYTES = 256 * 1024 * 1024  # full-page screenshots can be large
_EVENT_BUFFER = 500


class BiDiError(Exception):
    """A BiDi command returned an error (``error`` is the BiDi error code)."""

    def __init__(self, error: str, message: str = "", method: str = "", stacktrace: str = ""):
        self.error = error
        self.message = message
        self.method = method
        self.stacktrace = stacktrace
        prefix = f"{method}: " if method else ""
        super().__init__(f"{prefix}{error}: {message}" if message else f"{prefix}{error}")


class BiDiConnectionError(BiDiError):
    """The browser could not be reached, or the connection dropped."""

    def __init__(self, message: str):
        super().__init__("connection error", message)


class BiDiSessionBusy(BiDiError):
    """Gecko already has a BiDi session. Gecko keeps a session alive after its client disconnects
    (even on a clean socket close) and offers no way to reattach, so only the client that created
    it can end it; otherwise the browser has to be restarted."""

    def __init__(self, message: str):
        super().__init__("session not created", message, "session.new")


class BiDiTimeout(BiDiError):
    def __init__(self, method: str, timeout: float):
        super().__init__("timeout", f"no response within {timeout:g}s", method)


class ScriptException(BiDiError):
    """JavaScript threw inside the page."""

    def __init__(self, text: str, details: dict):
        self.details = details
        super().__init__("javascript error", text, "script")


@dataclass
class ConnectionConfig:
    mode: str = DIRECT
    ws_url: str = "ws://127.0.0.1:9222/session"
    webdriver_url: str = "http://127.0.0.1:4444"
    browser_binary: str = ""
    command_timeout_s: float = 30.0
    connect_timeout_s: float = 10.0
    # Merged into alwaysMatch for webdriver mode, or into session.new capabilities in direct mode.
    extra_capabilities: dict = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, data: Optional[dict]) -> "ConnectionConfig":
        """Build from plugin settings; unknown keys are ignored, bad values fall back to defaults."""
        data = data or {}
        cfg = cls()
        mode = str(data.get("connection_mode") or data.get("mode") or cfg.mode).strip().lower()
        cfg.mode = mode if mode in (DIRECT, WEBDRIVER) else DIRECT
        for key in ("ws_url", "webdriver_url", "browser_binary"):
            value = data.get(key)
            if isinstance(value, str) and (value.strip() or key == "browser_binary"):
                setattr(cfg, key, value.strip())
        for key in ("command_timeout_s", "connect_timeout_s"):
            try:
                value = float(data.get(key, getattr(cfg, key)))
                if value > 0:
                    setattr(cfg, key, value)
            except (TypeError, ValueError):
                pass
        if isinstance(data.get("extra_capabilities"), dict):
            cfg.extra_capabilities = dict(data["extra_capabilities"])
        return cfg


# ─── RemoteValue → Python ────────────────────────────────────────────────────

_SPECIAL_NUMBERS = {"NaN": float("nan"), "-0": -0.0, "Infinity": float("inf"), "-Infinity": float("-inf")}


def deserialize(remote: Any) -> Any:
    """Turn a BiDi ``script.RemoteValue`` into plain Python.

    Primitives, arrays, objects, maps and sets convert directly. DOM nodes become
    ``{"type": "node", "sharedId": ..., "nodeName": ...}`` so they can be passed back to
    ``input.performActions`` or ``script.callFunction``. Anything else keeps its BiDi type tag.
    """
    if not isinstance(remote, dict) or "type" not in remote:
        return remote
    kind = remote["type"]
    value = remote.get("value")
    if kind in ("undefined", "null"):
        return None
    if kind in ("string", "boolean"):
        return value
    if kind == "number":
        return _SPECIAL_NUMBERS.get(value, value) if isinstance(value, str) else value
    if kind == "bigint":
        return int(value)
    if kind in ("array", "set", "nodelist", "htmlcollection"):
        return [deserialize(v) for v in (value or [])]
    if kind in ("object", "map"):
        out = {}
        for pair in value or []:
            key, val = pair
            out[key if isinstance(key, str) else json.dumps(deserialize(key))] = deserialize(val)
        return out
    if kind == "date":
        return value
    if kind == "regexp":
        return f"/{value.get('pattern', '')}/{value.get('flags', '')}" if isinstance(value, dict) else value
    if kind == "node":
        props = value or {}
        return {
            "type": "node",
            "sharedId": remote.get("sharedId"),
            "nodeName": props.get("localName") or props.get("nodeName"),
            "attributes": props.get("attributes") or {},
        }
    return {k: v for k, v in remote.items() if k in ("type", "handle", "sharedId", "internalId", "value")}


def node_ref(shared_id: str) -> dict:
    """A ``script.SharedReference`` for a node returned by ``locate_nodes`` or ``evaluate``."""
    return {"sharedId": shared_id}


# ─── Client ──────────────────────────────────────────────────────────────────

class BiDiClient:
    """One BiDi session. Thread-safe; every public method blocks until the browser answers."""

    def __init__(self, config: Optional[ConnectionConfig] = None):
        self.config = config or ConnectionConfig()
        self.session_id: Optional[str] = None
        self.capabilities: dict = {}
        self._webdriver_session_url: Optional[str] = None
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future] = {}
        self._ws = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._reader: Optional[asyncio.Task] = None
        self._lock = threading.Lock()
        self._closed = True
        self._close_reason = ""
        self._listeners: list[Callable[[str, dict], None]] = []
        self._events: deque = deque(maxlen=_EVENT_BUFFER)
        self._event_cv = threading.Condition()

    # ── lifecycle ────────────────────────────────────────────────────────────

    @property
    def connected(self) -> bool:
        return not self._closed

    @property
    def browser(self) -> str:
        name = self.capabilities.get("browserName", "unknown")
        version = self.capabilities.get("browserVersion", "")
        return f"{name} {version}".strip()

    def connect(self) -> "BiDiClient":
        """Open the WebSocket and start a BiDi session. Safe to call again after a drop."""
        with self._lock:
            if not self._closed:
                return self
            self._start_loop()
            try:
                if self.config.mode == WEBDRIVER:
                    ws_url = self._webdriver_new_session()
                    self._run(self._open(ws_url), self.config.connect_timeout_s)
                else:
                    self._run(self._open(self.config.ws_url), self.config.connect_timeout_s)
                    self._direct_new_session()
            except BaseException:
                self._teardown(end_session=True)
                raise
            logger.debug("BiDi session %s on %s", self.session_id, self.browser)
            return self

    def close(self) -> None:
        """End the session and close the socket. Never raises."""
        with self._lock:
            self._teardown(end_session=True)

    def __enter__(self) -> "BiDiClient":
        return self.connect()

    def __exit__(self, *exc) -> None:
        self.close()

    # ── raw protocol ─────────────────────────────────────────────────────────

    def send(self, method: str, params: Optional[dict] = None, timeout: Optional[float] = None) -> dict:
        """Send one BiDi command and return its ``result``. Raises ``BiDiError`` on failure."""
        if self._closed or self._loop is None:
            raise BiDiConnectionError(self._close_reason or "not connected; call connect() first")
        timeout = self.config.command_timeout_s if timeout is None else timeout
        return self._run(self._send(method, params or {}, timeout), timeout + 1.0, label=method)

    def subscribe(self, events: list[str], contexts: Optional[list[str]] = None) -> dict:
        params: dict = {"events": list(events)}
        if contexts:
            params["contexts"] = list(contexts)
        return self.send("session.subscribe", params)

    def add_listener(self, callback: Callable[[str, dict], None]) -> Callable[[], None]:
        """Call ``callback(method, params)`` for every event (on the client thread; keep it short)."""
        self._listeners.append(callback)
        return lambda: self._listeners.remove(callback) if callback in self._listeners else None

    def wait_for_event(self, method: str, predicate: Optional[Callable[[dict], bool]] = None,
                       timeout: float = 10.0, since: Optional[float] = None) -> Optional[dict]:
        """Block until an event named ``method`` arrives (optionally newer than ``since``,
        a ``time.monotonic()`` value) and matches ``predicate``. Returns its params or None."""
        deadline = time.monotonic() + timeout
        with self._event_cv:
            while True:
                for stamp, name, params in reversed(self._events):
                    if since is not None and stamp < since:
                        break
                    if name == method and (predicate is None or predicate(params)):
                        return params
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._closed:
                    return None
                self._event_cv.wait(remaining)

    # ── browsing contexts (tabs) ─────────────────────────────────────────────

    def get_tree(self, max_depth: Optional[int] = 0, root: Optional[str] = None) -> list[dict]:
        """Top-level browsing contexts (tabs/windows). ``max_depth=None`` includes all iframes."""
        params: dict = {}
        if max_depth is not None:
            params["maxDepth"] = max_depth
        if root:
            params["root"] = root
        return self.send("browsingContext.getTree", params).get("contexts", [])

    def create_tab(self, url: Optional[str] = None, background: bool = False,
                   wait: str = "complete") -> str:
        context = self.send("browsingContext.create", {"type": "tab", "background": background})["context"]
        if url:
            self.navigate(context, url, wait=wait)
        return context

    def activate(self, context: str) -> None:
        self.send("browsingContext.activate", {"context": context})

    def close_context(self, context: str) -> None:
        self.send("browsingContext.close", {"context": context})

    def navigate(self, context: str, url: str, wait: str = "complete",
                 timeout: Optional[float] = None) -> dict:
        """Load ``url``; ``wait`` is ``none``, ``interactive`` or ``complete``."""
        return self.send("browsingContext.navigate", {"context": context, "url": url, "wait": wait},
                         timeout=timeout or max(self.config.command_timeout_s, 60.0))

    def reload(self, context: str, wait: str = "complete", timeout: Optional[float] = None) -> dict:
        return self.send("browsingContext.reload", {"context": context, "wait": wait},
                         timeout=timeout or max(self.config.command_timeout_s, 60.0))

    def capture_screenshot(self, context: str, origin: str = "viewport") -> str:
        """Base64 PNG of the viewport (or ``origin="document"`` for the whole page)."""
        return self.send("browsingContext.captureScreenshot", {"context": context, "origin": origin})["data"]

    def locate_nodes(self, context: str, locator: dict, max_count: Optional[int] = None,
                     start_nodes: Optional[list[str]] = None) -> list[dict]:
        """Find elements. ``locator`` is e.g. ``{"type": "css", "value": "button"}``,
        ``{"type": "xpath", ...}``, ``{"type": "innerText", "value": "Accept"}`` or
        ``{"type": "accessibility", "value": {"role": "button", "name": "Accept"}}``."""
        params: dict = {"context": context, "locator": locator}
        if max_count:
            params["maxNodeCount"] = max_count
        if start_nodes:
            params["startNodes"] = [node_ref(s) for s in start_nodes]
        return [deserialize(n) for n in self.send("browsingContext.locateNodes", params).get("nodes", [])]

    # ── script ───────────────────────────────────────────────────────────────

    def evaluate(self, context: str, expression: str, await_promise: bool = True,
                 sandbox: Optional[str] = None, user_activation: bool = False,
                 timeout: Optional[float] = None) -> Any:
        """Evaluate JS in the page (or in an isolated ``sandbox`` the page can't see) and return
        the result as Python. Raises ``ScriptException`` if the script throws."""
        params = {
            "expression": expression,
            "target": self._target(context, sandbox),
            "awaitPromise": await_promise,
            "resultOwnership": "none",
            "serializationOptions": {"maxObjectDepth": 20, "maxDomDepth": 0},
            "userActivation": user_activation,
        }
        return self._script_result(self.send("script.evaluate", params, timeout=timeout))

    def call_function(self, context: str, function_declaration: str, arguments: Optional[list] = None,
                      await_promise: bool = True, sandbox: Optional[str] = None,
                      user_activation: bool = False, timeout: Optional[float] = None) -> Any:
        """Call ``function_declaration`` (e.g. ``"(el) => el.click()"``). Plain JSON-able
        arguments are serialized for you; pass ``node_ref(id)`` dicts for elements."""
        params = {
            "functionDeclaration": function_declaration,
            "arguments": [self._local_value(a) for a in (arguments or [])],
            "target": self._target(context, sandbox),
            "awaitPromise": await_promise,
            "resultOwnership": "none",
            "serializationOptions": {"maxObjectDepth": 20, "maxDomDepth": 0},
            "userActivation": user_activation,
        }
        return self._script_result(self.send("script.callFunction", params, timeout=timeout))

    # ── input ────────────────────────────────────────────────────────────────

    def perform_actions(self, context: str, actions: list[dict]) -> None:
        self.send("input.performActions", {"context": context, "actions": actions})

    def release_actions(self, context: str) -> None:
        self.send("input.releaseActions", {"context": context})

    def click_node(self, context: str, shared_id: str) -> None:
        """A real pointer click in the centre of an element (scrolls it into view first)."""
        self.call_function(context, "(el) => el.scrollIntoView({block: 'center', inline: 'center'})",
                           [node_ref(shared_id)])
        origin = {"type": "element", "element": node_ref(shared_id)}
        self.perform_actions(context, [{
            "type": "pointer", "id": "mouse", "parameters": {"pointerType": "mouse"},
            "actions": [
                {"type": "pointerMove", "x": 0, "y": 0, "origin": origin},
                {"type": "pointerDown", "button": 0},
                {"type": "pointerUp", "button": 0},
            ],
        }])

    def type_text(self, context: str, text: str) -> None:
        """Type into whatever element has focus."""
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        if not normalized:
            return
        keys = []
        for ch in normalized:
            ch = "\ue007" if ch == "\n" else ch  # WebDriver's Enter key
            keys += [{"type": "keyDown", "value": ch}, {"type": "keyUp", "value": ch}]
        self.perform_actions(context, [{"type": "key", "id": "keyboard", "actions": keys}])

    # ── internals ────────────────────────────────────────────────────────────

    @staticmethod
    def _target(context: str, sandbox: Optional[str]) -> dict:
        target = {"context": context}
        if sandbox:
            target["sandbox"] = sandbox
        return target

    @staticmethod
    def _script_result(result: dict) -> Any:
        if result.get("type") == "exception":
            details = result.get("exceptionDetails") or {}
            raise ScriptException(details.get("text") or "script threw", details)
        return deserialize(result.get("result"))

    @classmethod
    def _local_value(cls, value: Any) -> dict:
        """Python → ``script.LocalValue``."""
        if isinstance(value, dict) and ("sharedId" in value or "handle" in value) and len(value) <= 2:
            return value
        if value is None:
            return {"type": "null"}
        if isinstance(value, bool):
            return {"type": "boolean", "value": value}
        if isinstance(value, (int, float)):
            if isinstance(value, float) and value != value:
                return {"type": "number", "value": "NaN"}
            if value in (float("inf"), float("-inf")):
                return {"type": "number", "value": "Infinity" if value > 0 else "-Infinity"}
            return {"type": "number", "value": value}
        if isinstance(value, str):
            return {"type": "string", "value": value}
        if isinstance(value, (list, tuple)):
            return {"type": "array", "value": [cls._local_value(v) for v in value]}
        if isinstance(value, dict):
            return {"type": "object", "value": [[str(k), cls._local_value(v)] for k, v in value.items()]}
        return {"type": "string", "value": str(value)}

    def _start_loop(self) -> None:
        if self._loop is not None and self._loop.is_running():
            return
        self._loop = asyncio.new_event_loop()
        ready = threading.Event()

        def runner() -> None:
            asyncio.set_event_loop(self._loop)
            self._loop.call_soon(ready.set)
            self._loop.run_forever()

        self._thread = threading.Thread(target=runner, name="bidi-client", daemon=True)
        self._thread.start()
        ready.wait(5)

    def _run(self, coro, timeout: float, label: str = "bidi"):
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(timeout)
        except (TimeoutError, concurrent.futures.TimeoutError):
            future.cancel()
            raise BiDiTimeout(label, timeout) from None

    async def _open(self, ws_url: str) -> None:
        kwargs: dict = {"max_size": _MAX_MESSAGE_BYTES, "ping_interval": None, "compression": None,
                        "open_timeout": self.config.connect_timeout_s}
        if "proxy" in inspect.signature(ws_connect).parameters:
            kwargs["proxy"] = None  # never route a loopback debugging socket through a system proxy
        try:
            self._ws = await ws_connect(ws_url, **kwargs)
        except (OSError, asyncio.TimeoutError) as exc:
            raise BiDiConnectionError(f"could not connect to {ws_url}: {exc}. {self._launch_hint()}") from exc
        except Exception as exc:  # handshake rejected (HTTP 4xx), bad URI, ...
            raise BiDiConnectionError(f"WebSocket handshake with {ws_url} failed: {exc}") from exc
        self._closed = False
        self._close_reason = ""
        self._reader = asyncio.ensure_future(self._read_loop())

    async def _read_loop(self) -> None:
        reason = "connection closed by the browser"
        try:
            async for raw in self._ws:
                try:
                    message = json.loads(raw)
                except ValueError:
                    logger.debug("non-JSON BiDi frame ignored")
                    continue
                self._dispatch(message)
        except ConnectionClosed as exc:
            reason = f"connection closed by the browser ({exc.code})" if exc.code else reason
        except asyncio.CancelledError:
            reason = "client closed"
        except Exception as exc:  # pragma: no cover - defensive
            reason = f"reader failed: {exc}"
        finally:
            self._closed = True
            self._close_reason = reason
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(BiDiConnectionError(reason))
            self._pending.clear()
            with self._event_cv:
                self._event_cv.notify_all()

    def _dispatch(self, message: dict) -> None:
        msg_id = message.get("id")
        if msg_id is not None and msg_id in self._pending:
            fut = self._pending.pop(msg_id)
            if fut.done():
                return
            if message.get("type") == "error":
                fut.set_exception(BiDiError(message.get("error", "unknown error"), message.get("message", ""),
                                            stacktrace=message.get("stacktrace", "")))
            else:
                fut.set_result(message.get("result") or {})
            return
        if message.get("type") == "event":
            method, params = message.get("method", ""), message.get("params") or {}
            with self._event_cv:
                self._events.append((time.monotonic(), method, params))
                self._event_cv.notify_all()
            for listener in list(self._listeners):
                try:
                    listener(method, params)
                except Exception:  # a bad listener must not kill the reader
                    logger.debug("BiDi event listener failed", exc_info=True)
        elif message.get("type") == "error" and msg_id is None:
            logger.debug("BiDi protocol error: %s", message)

    async def _send(self, method: str, params: dict, timeout: float) -> dict:
        if self._closed or self._ws is None:
            raise BiDiConnectionError(self._close_reason or "not connected")
        msg_id = next(self._ids)
        fut = self._loop.create_future()
        self._pending[msg_id] = fut
        try:
            await self._ws.send(json.dumps({"id": msg_id, "method": method, "params": params}))
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            raise BiDiTimeout(method, timeout) from None
        except BiDiError as exc:
            if not exc.method:
                exc.method = method
                exc.args = (f"{method}: {exc.args[0]}",)
            raise
        except ConnectionClosed as exc:
            raise BiDiConnectionError(f"connection closed while sending {method}: {exc}") from exc
        finally:
            self._pending.pop(msg_id, None)

    def _direct_new_session(self) -> None:
        caps = {"alwaysMatch": dict(self.config.extra_capabilities)} if self.config.extra_capabilities else {}
        try:
            result = self.send("session.new", {"capabilities": caps})
        except BiDiError as exc:
            if exc.error == "session not created" and "maximum" in exc.message.lower():
                raise BiDiSessionBusy(
                    "the browser already has an automation session. Gecko allows one at a time and keeps it "
                    "after its client exits, so another client is attached or a previous one crashed. Close "
                    "the other client, or restart the browser.") from exc
            raise
        self.session_id = result.get("sessionId")
        self.capabilities = result.get("capabilities") or {}

    def _webdriver_new_session(self) -> str:
        base = self.config.webdriver_url.rstrip("/")
        always: dict = {"webSocketUrl": True}
        binary = self.config.browser_binary
        if binary:
            if any(n in binary.lower() for n in ("firefox", "zen", "librewolf", "gecko", "floorp", "waterfox")):
                always["moz:firefoxOptions"] = {"binary": binary}
            else:
                always["goog:chromeOptions"] = {"binary": binary}
        always.update(self.config.extra_capabilities)
        body = json.dumps({"capabilities": {"alwaysMatch": always}}).encode()
        request = urllib.request.Request(f"{base}/session", data=body, method="POST",
                                         headers={"Content-Type": "application/json; charset=utf-8"})
        value = self._http_json(request, f"POST {base}/session")
        caps = value.get("capabilities") or {}
        ws_url = caps.get("webSocketUrl")
        self.session_id = value.get("sessionId")
        self.capabilities = caps
        if self.session_id:
            self._webdriver_session_url = f"{base}/session/{self.session_id}"
        if not isinstance(ws_url, str) or not ws_url.startswith("ws"):
            raise BiDiError("session not created", f"{base} returned no webSocketUrl; the driver does not "
                            "support WebDriver BiDi (needs chromedriver 115+, geckodriver 0.31+).")
        return ws_url

    def _http_json(self, request: urllib.request.Request, label: str) -> dict:
        # Loopback only: skip any system proxy.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=max(self.config.connect_timeout_s, 30.0)) as resp:
                payload = json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            try:
                value = json.loads(exc.read() or b"{}").get("value") or {}
            except ValueError:
                value = {}
            raise BiDiError(value.get("error", f"HTTP {exc.code}"), value.get("message", str(exc)), label) from exc
        except (urllib.error.URLError, OSError) as exc:
            raise BiDiConnectionError(f"{label} failed: {exc}. Is the WebDriver server running?") from exc
        except ValueError as exc:
            raise BiDiError("invalid response", f"{label} did not return JSON") from exc
        return payload.get("value") or {}

    def _launch_hint(self) -> str:
        if self.config.mode == WEBDRIVER:
            return "Is the WebDriver server running?"
        return ("Start the browser with BiDi enabled, e.g. launchers/launch_zen.sh "
                "(uses --remote-debugging-port 9222).")

    def _teardown(self, end_session: bool) -> None:
        if self._loop is None:
            self._closed = True
            return
        if end_session and not self._closed and self.config.mode == DIRECT and self.session_id:
            try:
                self._run(self._send("session.end", {}, 3.0), 4.0)
            except Exception:
                pass
        if self._ws is not None:
            try:
                self._run(self._ws.close(), 3.0)
            except Exception:
                pass
        if self._reader is not None:
            self._loop.call_soon_threadsafe(self._reader.cancel)
        if end_session and self._webdriver_session_url:
            request = urllib.request.Request(self._webdriver_session_url, method="DELETE")
            try:
                urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=5).close()
            except Exception:
                pass
        self._webdriver_session_url = None
        self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread is not None:
            self._thread.join(3)
        if not self._loop.is_running():
            self._loop.close()
        self._loop = None
        self._thread = None
        self._ws = None
        self._reader = None
        self._closed = True
        self.session_id = None
