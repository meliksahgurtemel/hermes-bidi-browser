"""Tool handlers for bidi_exec and bidi_status.

``bidi_exec`` takes a JSON list of steps (not code), runs them in order against one shared BiDi
session, and returns one compact result. Nothing the model sends is executed in the Hermes
process: page JavaScript (the ``js`` step and the helpers in ``page_scripts``) runs inside the
browser, which is a dedicated automation profile.
"""

from __future__ import annotations

import atexit
import base64
import importlib.util
import ipaddress
import json
import logging
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Optional

try:  # loaded by Hermes as a package
    from . import bidi_client as bc
    from . import page_scripts as js
except ImportError:  # imported directly (tests, scripts)
    import bidi_client as bc  # type: ignore[no-redef]
    import page_scripts as js  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

PLUGIN_NAME = "bidi-browser"
SANDBOX = "hermes-bidi"
LAUNCH_COMMAND = str(Path(__file__).resolve().parent / "launchers" / "launch_zen.sh")
CONFIG_KEYS = ("connection_mode", "ws_url", "webdriver_url", "browser_binary", "command_timeout_s")
DEFAULT_IDLE_RELEASE_S = 300

DEFAULT_TIMEOUT_S = 60
MAX_TIMEOUT_S = 300
MAX_STEPS = 40
PAGE_TEXT_DEFAULT = 8000
PAGE_TEXT_MAX = 20000
ELEMENTS_DEFAULT = 60
ELEMENTS_MAX = 150
JS_RESULT_MAX = 4000
NAV_SETTLE_S = 0.5     # how long to watch for a navigation after a click or Enter
LOAD_WAIT_MAX_S = 15.0

_EVENTS = [
    "browsingContext.navigationStarted",
    "browsingContext.domContentLoaded",
    "browsingContext.load",
    "browsingContext.contextCreated",
    "browsingContext.contextDestroyed",
    "browsingContext.userPromptOpened",
    "browsingContext.userPromptClosed",
]

_KEYS = {
    "enter": "", "return": "", "tab": "", "escape": "", "esc": "",
    "backspace": "", "delete": "", "space": " ", "arrowup": "", "up": "",
    "arrowdown": "", "down": "", "arrowleft": "", "left": "",
    "arrowright": "", "right": "", "pageup": "", "pagedown": "",
    "home": "", "end": "", "shift": "", "control": "", "ctrl": "",
    "alt": "", "option": "", "meta": "", "cmd": "", "command": "",
    **{f"f{n}": chr(0xE031 + n - 1) for n in range(1, 13)},
}

_BLOCKED_HOSTS = {"169.254.169.254", "fd00:ec2::254", "metadata.google.internal", "metadata"}
_ALLOWED_SCHEMES = {"http", "https", "data"}


class StepError(Exception):
    """A step failed in a way the model can fix (bad target, stale element, blocked URL...)."""


# ─── configuration and the shared session ────────────────────────────────────

_config_reader: Callable[[str, Any], Any] = lambda key, default=None: default  # noqa: E731


def set_config_reader(reader: Callable[[str, Any], Any]) -> None:
    """Called from register(): ``reader(key, default)`` reads this plugin's settings."""
    global _config_reader
    _config_reader = reader


# Gecko's default silently dismisses alert/confirm/prompt dialogs (a confirm() quietly becomes
# "Cancel"). Leave them open instead, report them, and let the model decide with the dialog step.
# beforeunload prompts are accepted so leaving a page with unsaved changes never blocks goto.
PROMPT_BEHAVIOR = {"default": "ignore", "beforeUnload": "accept"}


def connection_config() -> bc.ConnectionConfig:
    values = {}
    for key in CONFIG_KEYS:
        try:
            values[key] = _config_reader(key, None)
        except Exception:  # unreadable config falls back to defaults
            values[key] = None
    cfg = bc.ConnectionConfig.from_mapping({k: v for k, v in values.items() if v is not None})
    cfg.extra_capabilities.setdefault("unhandledPromptBehavior", PROMPT_BEHAVIOR)
    return cfg


def idle_release_seconds() -> float:
    try:
        value = float(_config_reader("idle_release_s", DEFAULT_IDLE_RELEASE_S))
    except (TypeError, ValueError):
        return DEFAULT_IDLE_RELEASE_S
    return max(0.0, value)


def short_url(url: Any, limit: int = 200) -> Any:
    """Keep URLs from eating the context: data: URLs and very long ones are abbreviated."""
    if not isinstance(url, str):
        return url
    if url.startswith("data:"):
        return f"data:… ({len(url)} chars)"
    return url if len(url) <= limit else url[: limit - 1] + "…"


def _connection_help(exc: Exception) -> dict:
    """Structured error for an unreachable or locked browser."""
    if isinstance(exc, bc.BiDiSessionBusy):
        return {"error": str(exc), "locked": True, "start_command": f"{LAUNCH_COMMAND} --restart",
                "hint": "Another automation client holds the browser, or a previous Hermes run crashed. "
                        "Ask the user before restarting: start_command closes the automation window's tabs."}
    return {"error": str(exc), "start_command": LAUNCH_COMMAND,
            "hint": "Ask the user to run start_command (it opens a separate Zen window with its own "
                    "profile), then retry."}


class BrowserSession:
    """One BiDi connection shared by every bidi_exec call, plus per-tab element numbering."""

    def __init__(self, config_factory: Callable[[], bc.ConnectionConfig] = connection_config,
                 idle_release: Callable[[], float] = idle_release_seconds):
        self._config_factory = config_factory
        self._idle_release = idle_release
        self._idle_timer: Optional[threading.Timer] = None
        self._last_used = 0.0
        self.lock = threading.RLock()
        self.client: Optional[bc.BiDiClient] = None
        self.current: Optional[str] = None
        self.elements: dict[str, list[str]] = {}       # context -> sharedIds, element #1 is [0]
        self.element_labels: dict[str, list[str]] = {}
        self.prompts: dict[str, dict] = {}              # context -> open user prompt

    def ensure(self) -> bc.BiDiClient:
        if self.client is not None and self.client.connected:
            return self.client
        # Reconnect but keep the tab and element state: context ids and element references belong
        # to the browser, not to the BiDi session, so they survive a release. If they went stale
        # meanwhile, the step reports it ("run interactive_elements again") or falls back to
        # another tab.
        self.detach()
        client = bc.BiDiClient(self._config_factory())
        client.connect()
        client.add_listener(self._on_event)
        try:
            client.subscribe(_EVENTS)
        except bc.BiDiError as exc:  # older engines may lack an event; navigation waits degrade
            logger.debug("BiDi subscribe failed: %s", exc)
        self.client = client
        return client

    def detach(self) -> None:
        """End the BiDi session but remember the current tab and element numbers."""
        if self._idle_timer is not None and self._idle_timer is not threading.current_thread():
            self._idle_timer.cancel()
        self._idle_timer = None
        if self.client is not None:
            self.client.close()
        self.client = None
        self.prompts.clear()

    def release(self, wait_s: float = 2.0) -> bool:
        """Detach unless a call is running. Used at the end of every conversation turn: Gecko
        never drops a session on its own and Hermes's gateway exits with ``os._exit`` (no atexit),
        so holding the session between turns would lock the browser after any gateway restart."""
        if self.client is None:
            return True
        if not self.lock.acquire(timeout=wait_s):
            return False
        try:
            self.detach()
            return True
        finally:
            self.lock.release()

    def touch(self) -> None:
        """Note a use and (re)arm the idle release, a backstop for turns whose end Hermes never
        reports. Gecko allows one BiDi session at a time, so a session held by a long-running
        Hermes would lock out every other client. The next call reconnects transparently."""
        self._last_used = time.monotonic()
        delay = self._idle_release()
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None
        if delay > 0 and self.client is not None:
            self._idle_timer = threading.Timer(delay + 0.05, self._release_if_idle, args=(delay,))
            self._idle_timer.daemon = True
            self._idle_timer.start()

    def _release_if_idle(self, delay: float) -> None:
        if not self.lock.acquire(blocking=False):
            return  # a call is running; it re-arms the timer when it finishes
        try:
            if self.client is not None and time.monotonic() - self._last_used >= delay:
                logger.debug("releasing idle BiDi session after %.0fs", delay)
                self.detach()
        finally:
            self.lock.release()

    def reset(self) -> None:
        """Detach and forget all tab and element state."""
        self.detach()
        self.current = None
        self.elements.clear()
        self.element_labels.clear()
        self.prompts.clear()

    def _on_event(self, method: str, params: dict) -> None:
        ctx = params.get("context")
        if method == "browsingContext.navigationStarted" and ctx:
            self.elements.pop(ctx, None)
            self.element_labels.pop(ctx, None)
        elif method == "browsingContext.contextDestroyed" and ctx:
            self.elements.pop(ctx, None)
            self.element_labels.pop(ctx, None)
            self.prompts.pop(ctx, None)
            if ctx == self.current:
                self.current = None
        elif method == "browsingContext.userPromptOpened" and ctx:
            self.prompts[ctx] = {"type": params.get("type"), "message": params.get("message", "")[:300]}
        elif method == "browsingContext.userPromptClosed" and ctx:
            self.prompts.pop(ctx, None)

    def tabs(self) -> list[dict]:
        return self.ensure().get_tree(max_depth=0)

    def current_context(self) -> str:
        # contextDestroyed events clear ``current``, so a set value is still a live tab.
        if self.current:
            return self.current
        tree = self.tabs()
        ids = [t["context"] for t in tree]
        if not ids:
            self.current = self.ensure().create_tab()
            return self.current
        # Prefer the tab the user is looking at.
        for ctx in ids:
            try:
                if self.client.call_function(ctx, js.TITLE, sandbox=SANDBOX).get("visible"):
                    self.current = ctx
                    return ctx
            except bc.BiDiError:
                continue
        self.current = ids[-1]
        return self.current

    def resolve_tab(self, tab: Any) -> str:
        tree = self.tabs()
        ids = [t["context"] for t in tree]
        if isinstance(tab, bool):
            raise StepError("tab must be a tab number from the tabs step")
        if isinstance(tab, int) or (isinstance(tab, str) and tab.strip().isdigit()):
            n = int(tab)
            if 1 <= n <= len(ids):
                return ids[n - 1]
            raise StepError(f"no tab {n}; there are {len(ids)} tabs")
        if isinstance(tab, str) and tab in ids:
            return tab
        raise StepError(f"unknown tab {tab!r}; use a number from the tabs step")


_session_lock = threading.Lock()
_session: Optional[BrowserSession] = None


def get_session() -> BrowserSession:
    global _session
    if _session is None:
        with _session_lock:
            if _session is None:
                _session = BrowserSession()
    return _session


@atexit.register
def close_session() -> None:
    """End the BiDi session on a normal interpreter exit (CLI runs, scripts). The gateway exits
    with ``os._exit`` and skips this, which is why sessions are also released per turn."""
    session = _session
    if session is not None:
        try:
            session.reset()
        except Exception:
            pass


def on_session_end(**kwargs) -> None:
    """Hermes hook: a conversation turn finished. Release the browser so nothing holds it between
    turns; the next bidi_exec reconnects in a few milliseconds and keeps its tab state."""
    session = _session
    if session is None:
        return
    try:
        session.release()
    except Exception:  # hooks must never break the turn
        logger.debug("bidi-browser: release at turn end failed", exc_info=True)


def set_session(session: Optional[BrowserSession]) -> None:
    """Replace the shared session (tests). The old one is closed so it can't orphan a browser."""
    global _session
    old, _session = _session, session
    if old is not None and old is not session:
        old.reset()


def check_requirements() -> bool:
    """Cheap availability check for the tool registry: no network, just the dependency."""
    return importlib.util.find_spec("websockets") is not None


# ─── step runner ─────────────────────────────────────────────────────────────

_SHORTHAND = {
    "goto": "url", "new_tab": "url", "click": "target", "fill": "target", "select": "target",
    "press": "key", "scroll": "direction",
    "wait": "ms", "js": "expr", "switch_tab": "tab", "close_tab": "tab", "page_text": "max_chars",
    "interactive_elements": "filter", "wait_for": "text",
}


def _normalize_step(raw: Any) -> tuple[str, dict]:
    if isinstance(raw, str) and raw in ACTIONS:
        return raw, {}
    if not isinstance(raw, dict) or not raw:
        raise StepError("each step must be an object like {\"goto\": \"https://…\"}")
    actions = [k for k in raw if k in ACTIONS]
    if len(actions) != 1:
        unknown = [k for k in raw if k not in ACTIONS]
        if unknown and not actions:
            raise StepError(f"unknown action {unknown[0]!r}; valid: {', '.join(sorted(ACTIONS))}")
        raise StepError("each step must have exactly one action key")
    action = actions[0]
    arg = raw[action]
    if isinstance(arg, dict):
        params = dict(arg)
    elif arg is None:
        params = {}
    elif action == "interactive_elements":
        params = {"max": arg} if isinstance(arg, int) and not isinstance(arg, bool) else {"filter": arg}
    elif action in _SHORTHAND:
        params = {_SHORTHAND[action]: arg}
    else:
        params = {}
    # Allow siblings at the top level too: {"fill": 3, "text": "hi"}
    for key, value in raw.items():
        if key != action:
            params.setdefault(key, value)
    return action, params


class _Run:
    """State for one bidi_exec call."""

    def __init__(self, session: BrowserSession, deadline: float):
        self.session = session
        self.client = session.ensure()
        self.deadline = deadline
        self.images: list[str] = []

    @property
    def ctx(self) -> str:
        return self.session.current_context()

    def remaining(self, cap: Optional[float] = None) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise StepError("batch timed out; split the work into smaller bidi_exec calls")
        return min(left, cap) if cap else left

    # helpers ---------------------------------------------------------------

    def call(self, fn: str, *args, ctx: Optional[str] = None, user_activation: bool = False):
        return self.client.call_function(ctx or self.ctx, fn, list(args), sandbox=SANDBOX,
                                         user_activation=user_activation)

    def resolve(self, target: Any) -> tuple[str, str]:
        """→ (sharedId, label). Element numbers refer to the latest interactive_elements."""
        ctx = self.ctx
        if target is None or target == "":
            raise StepError("missing target: give an element number or a selector like \"css:#login\"")
        if isinstance(target, bool):
            raise StepError("target must be an element number or a selector string")
        if isinstance(target, int) or (isinstance(target, str) and target.strip().isdigit()):
            n = int(target)
            ids = self.session.elements.get(ctx)
            if not ids:
                raise StepError("no element numbers for this page yet (or the page changed); "
                                "run interactive_elements first")
            if not 1 <= n <= len(ids):
                raise StepError(f"no element {n}; the latest interactive_elements listed {len(ids)}")
            return ids[n - 1], self.session.element_labels[ctx][n - 1]
        text = str(target).strip()
        kind, _, rest = text.partition(":")
        kind = kind.lower()
        if kind == "css" and rest:
            locator = {"type": "css", "value": rest}
        elif kind == "xpath" and rest:
            locator = {"type": "xpath", "value": rest}
        elif kind == "text" and rest:
            node = self.call(js.FIND_BY_TEXT, rest)
            if not isinstance(node, dict) or not node.get("sharedId"):
                raise StepError(f"no visible element contains the text {rest!r}")
            return node["sharedId"], text
        elif kind == "role" and rest:
            role, _, name = rest.partition(":")
            value = {"role": role}
            if name:
                value["name"] = name
            locator = {"type": "accessibility", "value": value}
        else:
            locator = {"type": "css", "value": text}
        try:
            nodes = self.client.locate_nodes(ctx, locator, max_count=1)
        except bc.BiDiError as exc:
            if exc.error in ("invalid selector", "invalid argument"):
                raise StepError(f"invalid selector {text!r}: {exc.message}") from exc
            raise
        if not nodes:
            raise StepError(f"no element matches {text!r}")
        return nodes[0]["sharedId"], text

    def settle(self, since: float) -> dict:
        """After a click or Enter: if a navigation started, wait for it to load."""
        ctx = self.ctx
        started = self.client.wait_for_event(
            "browsingContext.navigationStarted", lambda p: p.get("context") == ctx,
            timeout=min(NAV_SETTLE_S, self.remaining()), since=since)
        info: dict = {}
        if started:
            loaded = self.client.wait_for_event(
                "browsingContext.load", lambda p: p.get("context") == ctx,
                timeout=self.remaining(LOAD_WAIT_MAX_S), since=since)
            info["navigated"] = True
            if not loaded:
                info["still_loading"] = True
        prompt = self.session.prompts.get(ctx)
        if prompt:
            info["dialog"] = prompt
        return info

    def page_info(self, ctx: Optional[str] = None) -> dict:
        try:
            info = self.call(js.TITLE, ctx=ctx)
            return {"url": short_url(info.get("url")), "title": (info.get("title") or "")[:120]}
        except bc.BiDiError:
            return {}

    # actions ---------------------------------------------------------------

    def do_goto(self, p: dict) -> dict:
        url = _checked_url(p.get("url"))
        ctx = self.ctx
        try:
            nav = self.client.navigate(ctx, url, wait=p.get("wait", "complete"),
                                       timeout=self.remaining(LOAD_WAIT_MAX_S * 3))
        except bc.BiDiTimeout:
            return {**self.page_info(), "still_loading": True}
        except bc.BiDiError as exc:
            raise StepError(f"could not load {url}: {exc.message or exc.error}") from exc
        out = {"url": short_url(nav.get("url", url)), "title": self.page_info().get("title")}
        prompt = self.session.prompts.get(ctx)
        if prompt:
            out["dialog"] = prompt
        return out

    def do_page_text(self, p: dict) -> dict:
        limit = _bounded_int(p.get("max_chars"), PAGE_TEXT_DEFAULT, 200, PAGE_TEXT_MAX)
        result = self.call(js.PAGE_TEXT, limit)
        result["url"] = short_url(result.get("url"))
        return result

    def do_interactive_elements(self, p: dict) -> dict:
        limit = _bounded_int(p.get("max"), ELEMENTS_DEFAULT, 1, ELEMENTS_MAX)
        result = self.call(js.INTERACTIVE_ELEMENTS, limit, str(p.get("filter") or ""))
        ctx = self.ctx
        ids = [n.get("sharedId") for n in result.get("nodes", []) if isinstance(n, dict)]
        labels = list(result.get("items", []))[: len(ids)]
        self.session.elements[ctx] = ids
        self.session.element_labels[ctx] = labels
        lines = [f"[{i}] {label}" for i, label in enumerate(labels, 1)]
        out = {"elements": lines, "shown": len(lines), "total_visible": result.get("total", len(lines))}
        if p.get("filter"):
            out["filter"] = p["filter"]
        return out

    def do_click(self, p: dict) -> dict:
        shared_id, label = self.resolve(p.get("target"))
        since = time.monotonic()
        method = "pointer"
        try:
            self.client.click_node(self.ctx, shared_id)
        except bc.BiDiError as exc:
            if exc.error == "no such node":
                raise StepError(f"element {p.get('target')} is gone (page changed); "
                                "run interactive_elements again") from exc
            # Covered, off-screen or zero-size targets: fall back to a DOM click.
            self.call(js.JS_CLICK, bc.node_ref(shared_id), user_activation=True)
            method = "dom"
        return {"clicked": label, "method": method, **self.settle(since), **self.page_info()}

    def do_fill(self, p: dict) -> dict:
        if "text" not in p:
            raise StepError("fill needs \"text\"")
        shared_id, label = self.resolve(p.get("target"))
        state = self.call(js.PREPARE_FILL, bc.node_ref(shared_id))
        if state == "select":
            raise StepError(f"{label} is a <select>; use the select step")
        if state == "not-editable":
            raise StepError(f"{label} is not a text field")
        if state == "no-focus":
            self.client.click_node(self.ctx, shared_id)
        self.client.type_text(self.ctx, str(p["text"]))
        out = {"filled": label, **self.call(js.READ_VALUE, bc.node_ref(shared_id))}
        if out.get("value") is None:
            out.pop("value", None)
        if p.get("submit"):
            since = time.monotonic()
            self.client.type_text(self.ctx, "\n")
            out.update(self.settle(since))
            out.update(self.page_info())
        return out

    def do_select(self, p: dict) -> dict:
        shared_id, label = self.resolve(p.get("target"))
        result = self.call(js.SELECT_OPTION, bc.node_ref(shared_id), str(p.get("value", "")))
        if not result.get("ok"):
            options = result.get("options")
            raise StepError(f"{result.get('error')}" + (f"; options: {options}" if options else ""))
        return {"selected": result.get("selected"), "in": label}

    def do_press(self, p: dict) -> dict:
        combo = str(p.get("key") or "").strip()
        if not combo:
            raise StepError("press needs a key, e.g. \"Enter\" or \"Control+a\"")
        parts = [k for k in combo.replace(" ", "").split("+") if k]
        codes = []
        for part in parts:
            code = _KEYS.get(part.lower())
            if code is None and len(part) == 1:
                code = part
            if code is None:
                raise StepError(f"unknown key {part!r}")
            codes.append(code)
        actions = [{"type": "keyDown", "value": c} for c in codes]
        actions += [{"type": "keyUp", "value": c} for c in reversed(codes)]
        since = time.monotonic()
        self.client.perform_actions(self.ctx, [{"type": "key", "id": "keyboard", "actions": actions}])
        return {"pressed": combo, **self.settle(since)}

    def do_scroll(self, p: dict) -> dict:
        direction = str(p.get("direction") or "down").lower()
        if direction not in ("down", "up", "top", "bottom"):
            raise StepError("scroll direction must be down, up, top or bottom")
        return self.call(js.SCROLL, direction)

    def do_wait(self, p: dict) -> dict:
        ms = _bounded_int(p.get("ms"), 500, 0, 30000)
        time.sleep(min(ms / 1000, self.remaining()))
        return {"waited_ms": ms}

    def do_wait_for(self, p: dict) -> dict:
        timeout = _bounded_int(p.get("timeout_ms"), 5000, 100, 60000) / 1000
        if p.get("selector"):
            fn, arg, what = js.HAS_SELECTOR, str(p["selector"]), f"selector {p['selector']!r}"
        elif p.get("text"):
            fn, arg, what = js.HAS_TEXT, str(p["text"]), f"text {p['text']!r}"
        else:
            raise StepError("wait_for needs \"text\" or \"selector\"")
        end = time.monotonic() + min(timeout, self.remaining())
        while True:
            try:
                if self.call(fn, arg):
                    return {"found": what}
            except bc.ScriptException as exc:
                raise StepError(f"bad selector: {exc.message}") from exc
            except bc.BiDiError:
                pass  # page mid-navigation; try again
            if time.monotonic() >= end:
                raise StepError(f"timed out after {timeout:g}s waiting for {what}")
            time.sleep(0.2)

    def do_js(self, p: dict) -> dict:
        expr = str(p.get("expr") or "").strip()
        if not expr:
            raise StepError("js needs an expression")
        try:
            value = self.client.evaluate(self.ctx, expr, await_promise=True, user_activation=True)
        except bc.ScriptException as exc:
            raise StepError(f"JavaScript error: {exc.message}") from exc
        text = json.dumps(value, default=str, ensure_ascii=False)
        if len(text) > JS_RESULT_MAX:
            return {"result_truncated": text[:JS_RESULT_MAX], "total_chars": len(text)}
        return {"result": value}

    def do_screenshot(self, p: dict) -> dict:
        origin = "document" if p.get("full_page") else "viewport"
        data = self.client.capture_screenshot(self.ctx, origin=origin)
        self.images.append(data)
        size = len(base64.b64decode(data))
        out = {"image": len(self.images), "bytes": size}
        saved = _save_screenshot(data)
        if saved:
            out["saved"] = saved
        return out

    def do_tabs(self, p: dict) -> dict:
        tree = self.session.tabs()
        current = self.ctx
        rows = []
        for i, t in enumerate(tree, 1):
            info = self.page_info(t["context"]) or {"url": short_url(t.get("url"))}
            row = {"tab": i, "url": info.get("url") or short_url(t.get("url")),
                   "title": (info.get("title") or "")[:80]}
            if t["context"] == current:
                row["current"] = True
            rows.append(row)
        return {"tabs": rows}

    def do_new_tab(self, p: dict) -> dict:
        url = _checked_url(p["url"]) if p.get("url") else None
        ctx = self.client.create_tab(background=False)
        self.session.current = ctx
        out = {"tab": len(self.session.tabs())}
        if url:
            out.update(self.do_goto({"url": url}))
        return out

    def do_switch_tab(self, p: dict) -> dict:
        ctx = self.session.resolve_tab(p.get("tab"))
        self.client.activate(ctx)
        self.session.current = ctx
        return {"switched_to": p.get("tab"), **self.page_info()}

    def do_close_tab(self, p: dict) -> dict:
        ctx = self.session.resolve_tab(p.get("tab")) if p.get("tab") is not None else self.ctx
        if len(self.session.tabs()) <= 1:
            raise StepError("refusing to close the last tab (it would quit the browser)")
        self.client.close_context(ctx)
        if ctx == self.session.current:
            self.session.current = None
        return {"closed": p.get("tab", "current")}

    def do_back(self, p: dict) -> dict:
        since = time.monotonic()
        try:
            self.client.send("browsingContext.traverseHistory", {"context": self.ctx, "delta": -1})
        except bc.BiDiError as exc:
            raise StepError(f"cannot go back: {exc.message or exc.error}") from exc
        return {**self.settle(since), **self.page_info()}

    def do_reload(self, p: dict) -> dict:
        try:
            self.client.reload(self.ctx)
        except bc.BiDiTimeout:
            return {"still_loading": True}
        return self.page_info()

    def do_dialog(self, p: dict) -> dict:
        ctx = self.ctx
        params: dict = {"context": ctx, "accept": bool(p.get("accept", True))}
        if p.get("text") is not None:
            params["userText"] = str(p["text"])
        try:
            self.client.send("browsingContext.handleUserPrompt", params)
        except bc.BiDiError as exc:
            raise StepError(f"no dialog to handle: {exc.message or exc.error}") from exc
        self.session.prompts.pop(ctx, None)
        return {"dialog": "accepted" if params["accept"] else "dismissed"}


ACTIONS = {
    "goto", "page_text", "interactive_elements", "click", "fill", "select", "press", "scroll", "wait",
    "wait_for", "js", "screenshot", "tabs", "new_tab", "switch_tab", "close_tab", "back", "reload", "dialog",
}


def run_steps(session: BrowserSession, steps: list, timeout_s: float) -> dict:
    started = time.monotonic()
    run = _Run(session, started + timeout_s)
    results: list[dict] = []
    ok = True
    for index, raw in enumerate(steps):
        step_start = time.monotonic()
        entry: dict = {"step": index + 1}
        try:
            action, params = _normalize_step(raw)
            entry["action"] = action
            data = _with_reconnect(run, getattr(run, f"do_{action}"), params)
            entry.update({"ok": True, **(data or {})})
        except StepError as exc:
            entry.update({"ok": False, "error": str(exc)})
        except bc.ScriptException as exc:
            entry.update({"ok": False, "error": f"page script failed: {exc.message}"})
        except (bc.BiDiConnectionError, bc.BiDiSessionBusy) as exc:
            entry.update({"ok": False, **_connection_help(exc)})
        except bc.BiDiError as exc:
            entry.update({"ok": False, "error": str(exc)})
        entry["ms"] = round((time.monotonic() - step_start) * 1000)
        results.append(entry)
        if not entry["ok"]:
            ok = False
            if index + 1 < len(steps):
                entry["skipped_remaining"] = len(steps) - index - 1
            break

    summary: dict = {"ok": ok, "steps": results}
    try:
        if run.client.connected:
            tree = session.tabs()
            ids = [t["context"] for t in tree]
            current = session.current if session.current in ids else None
            if current:
                summary["tab"] = {"tab": ids.index(current) + 1, "of": len(ids), **run.page_info(current)}
                if session.prompts.get(current):
                    summary["dialog_open"] = session.prompts[current]
    except bc.BiDiError:
        pass
    summary["browser"] = run.client.browser
    summary["ms"] = round((time.monotonic() - started) * 1000)
    if run.images:
        return _multimodal(summary, run.images)
    return summary


def _with_reconnect(run: _Run, fn: Callable[[dict], dict], params: dict) -> dict:
    """If the browser restarted between calls, reconnect once and retry the step. If the tab we
    were using vanished (closed by the user), fall back to another tab and retry."""
    try:
        return fn(params)
    except bc.BiDiConnectionError:
        run.session.reset()
        run.client = run.session.ensure()
        return fn(params)
    except bc.BiDiError as exc:
        if exc.error != "no such frame":
            raise
        run.session.current = None
        return fn(params)


def _multimodal(summary: dict, images: list[str]) -> dict:
    text = json.dumps(summary, ensure_ascii=False)
    content: list[dict] = [{"type": "text", "text": text}]
    for data in images:
        content.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}})
    return {
        "_multimodal": True,
        "content": content,
        "text_summary": text + f"\n({len(images)} screenshot(s) captured; this model cannot view images, "
                               "use page_text or interactive_elements instead.)",
    }


# ─── small helpers ───────────────────────────────────────────────────────────

def _bounded_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, n))


def _checked_url(raw: Any) -> str:
    url = str(raw or "").strip()
    if not url:
        raise StepError("missing url")
    if url == "about:blank":
        return url
    # "scheme:rest" is a scheme unless rest starts with a port number ("localhost:8080").
    scheme_match = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*):(.*)$", url, re.S)
    if not scheme_match or re.match(r"\d", scheme_match.group(2)):
        url = "https://" + url
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise StepError(f"{scheme}: URLs are blocked; only http, https and data are allowed")
    host = (parsed.hostname or "").lower()
    if host in _BLOCKED_HOSTS:
        raise StepError("cloud metadata addresses are blocked")
    try:
        if ipaddress.ip_address(host).is_link_local:
            raise StepError("link-local addresses are blocked")
    except ValueError:
        pass
    return url


def _save_screenshot(data: str) -> Optional[str]:
    try:
        from plugins.plugin_storage import plugin_data_dir
    except ImportError:
        return None
    try:
        folder = plugin_data_dir(PLUGIN_NAME) / "screenshots"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"shot-{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}.png"
        path.write_bytes(base64.b64decode(data))
        return str(path)
    except Exception:  # never fail a step over a convenience copy
        logger.debug("could not save screenshot", exc_info=True)
        return None


# ─── handlers ────────────────────────────────────────────────────────────────

def bidi_exec(args: dict, **kwargs) -> Any:
    steps = args.get("steps")
    if isinstance(steps, str):
        try:
            steps = json.loads(steps)
        except ValueError:
            return json.dumps({"ok": False, "error": "steps must be a JSON array of step objects"})
    if isinstance(steps, dict):
        steps = [steps]
    if not isinstance(steps, list) or not steps:
        return json.dumps({"ok": False, "error": "steps must be a non-empty array, e.g. "
                                                 "[{\"goto\": \"https://example.com\"}, {\"page_text\": {}}]"})
    if len(steps) > MAX_STEPS:
        return json.dumps({"ok": False, "error": f"at most {MAX_STEPS} steps per call"})
    timeout_s = _bounded_int(args.get("timeout_s"), DEFAULT_TIMEOUT_S, 5, MAX_TIMEOUT_S)
    session = get_session()
    if not session.lock.acquire(timeout=timeout_s):
        return json.dumps({"ok": False, "error": "the browser is busy with another bidi_exec call; try again"})
    try:
        try:
            result = run_steps(session, steps, timeout_s)
        except bc.BiDiError as exc:
            return json.dumps({"ok": False, **_connection_help(exc)})
        except Exception as exc:  # never raise into Hermes
            logger.exception("bidi_exec failed")
            return json.dumps({"ok": False, "error": f"internal error: {exc}"})
        return result if isinstance(result, dict) and result.get("_multimodal") else json.dumps(
            result, ensure_ascii=False, default=str)
    finally:
        session.touch()
        session.lock.release()


def bidi_status(args: dict, **kwargs) -> str:
    cfg = connection_config()
    endpoint = cfg.ws_url if cfg.mode == bc.DIRECT else cfg.webdriver_url
    out: dict = {"mode": cfg.mode, "endpoint": endpoint}
    session = get_session()
    if not session.lock.acquire(timeout=10):
        return json.dumps({**out, "connected": True, "busy": True})
    try:
        client = session.ensure()
        tree = client.get_tree(max_depth=0)
        out.update({"connected": True, "browser": client.browser, "tabs": len(tree),
                    "urls": [short_url(t.get("url")) for t in tree][:10]})
    except bc.BiDiError as exc:
        out.update({"connected": False, **_connection_help(exc)})
    except Exception as exc:
        out.update({"connected": False, "error": f"internal error: {exc}"})
    finally:
        session.touch()
        session.lock.release()
    return json.dumps(out, ensure_ascii=False)
