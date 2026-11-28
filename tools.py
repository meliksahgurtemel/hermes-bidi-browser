"""Tool handlers and batched step runner for bidi_exec and bidi_status.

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
import os
import re
import shutil
import threading
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

try:  # loaded by Hermes as a package
    from . import bidi_client as bc
    from . import page_scripts as js
    from . import reflexes as rx
    from .session import (
        DEFAULT_IDLE_RELEASE_S,
        PROMPT_BEHAVIOR,
        SANDBOX,
        BrowserSession,
        StepError,
    )
except ImportError:  # imported directly (tests, scripts)
    import bidi_client as bc  # type: ignore[no-redef]
    import page_scripts as js  # type: ignore[no-redef]
    import reflexes as rx  # type: ignore[no-redef]
    from session import (  # type: ignore[no-redef]
        DEFAULT_IDLE_RELEASE_S,
        PROMPT_BEHAVIOR,
        SANDBOX,
        BrowserSession,
        StepError,
    )

ReflexSettings = rx.ReflexSettings  # re-exported for callers and tests

logger = logging.getLogger(__name__)

PLUGIN_NAME = "bidi-browser"
_LAUNCHERS_DIR = Path(__file__).resolve().parent / "launchers"
LAUNCH_COMMAND = str(_LAUNCHERS_DIR / "launch_zen.sh")
_BROWSER_LAUNCHERS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("zen", "launch_zen.sh", (
        "/Applications/Zen.app/Contents/MacOS/zen",
        "~/Applications/Zen.app/Contents/MacOS/zen",
        "zen", "zen-browser", "/opt/zen/zen", "/opt/zen-browser/zen",
    )),
    ("firefox", "launch_firefox.sh", (
        "/Applications/Firefox.app/Contents/MacOS/firefox",
        "~/Applications/Firefox.app/Contents/MacOS/firefox",
        "/Applications/Firefox Developer Edition.app/Contents/MacOS/firefox",
        "/Applications/Firefox Nightly.app/Contents/MacOS/firefox",
        "firefox", "firefox-esr",
        "/usr/lib/firefox/firefox", "/opt/firefox/firefox", "/snap/bin/firefox",
    )),
    ("librewolf", "launch_librewolf.sh", (
        "/Applications/LibreWolf.app/Contents/MacOS/librewolf",
        "~/Applications/LibreWolf.app/Contents/MacOS/librewolf",
        "librewolf", "/usr/lib/librewolf/librewolf", "/opt/librewolf/librewolf",
    )),
)
CONFIG_KEYS = ("connection_mode", "ws_url", "webdriver_url", "browser_binary", "command_timeout_s")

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

_KEYS = {
    "enter": "\ue007", "return": "\ue006", "tab": "\ue004", "escape": "\ue00c", "esc": "\ue00c",
    "backspace": "\ue003", "delete": "\ue017", "space": " ", "arrowup": "\ue013", "up": "\ue013",
    "arrowdown": "\ue015", "down": "\ue015", "arrowleft": "\ue012", "left": "\ue012",
    "arrowright": "\ue014", "right": "\ue014", "pageup": "\ue00e", "pagedown": "\ue00f",
    "home": "\ue011", "end": "\ue010", "shift": "\ue008", "control": "\ue009", "ctrl": "\ue009",
    "alt": "\ue00a", "option": "\ue00a", "meta": "\ue03d", "cmd": "\ue03d", "command": "\ue03d",
    **{f"f{n}": chr(0xE031 + n - 1) for n in range(1, 13)},
}

_BLOCKED_HOSTS = {"169.254.169.254", "fd00:ec2::254", "metadata.google.internal", "metadata"}
_ALLOWED_SCHEMES = {"http", "https", "data"}
_VALID_WAIT = ("none", "interactive", "complete")


# ─── configuration and shared session ────────────────────────────────────────

_config_reader: Callable[[str, Any], Any] = lambda key, default=None: default  # noqa: E731


def set_config_reader(reader: Callable[[str, Any], Any]) -> None:
    """Called from register(): ``reader(key, default)`` reads this plugin's settings."""
    global _config_reader
    _config_reader = reader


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


def reflex_settings() -> ReflexSettings:
    """Read per call so `hermes config set` changes apply without a restart."""
    def get(key, default):
        try:
            value = _config_reader(key, default)
        except Exception:
            return default
        return default if value is None else value

    def word(value) -> str:
        # YAML 1.1 reads bare `on`/`off` (what `hermes config set ... off` writes) as booleans.
        if isinstance(value, bool):
            return "on" if value else "off"
        return str(value).strip().lower()

    s = ReflexSettings()
    mode = word(get("reflexes", rx.ON))
    s.mode = rx.OFF if mode in ("off", "false", "no", "0") else rx.ON  # "rules" (older name) means on
    policy = word(get("cookie_policy", "reject"))
    s.cookie_policy = policy if policy in ("reject", "accept", "off") else "reject"
    s.loading_wait_s = float(_bounded_int(get("loading_wait_s", 8), 8, 0, 60))
    return s


def _plugin_data_dir() -> Optional[Path]:
    try:
        from plugins.plugin_storage import plugin_data_dir
        return plugin_data_dir(PLUGIN_NAME)
    except Exception:
        return None


def _telemetry() -> rx.Telemetry:
    folder = _plugin_data_dir()
    return rx.Telemetry(folder / "telemetry.jsonl" if folder else None)


def idle_release_seconds() -> float:
    try:
        value = float(_config_reader("idle_release_s", DEFAULT_IDLE_RELEASE_S))
    except (TypeError, ValueError):
        return DEFAULT_IDLE_RELEASE_S
    return max(0.0, value)


def focus_tabs_enabled() -> bool:
    try:
        value = _config_reader("focus_tabs", False)
    except Exception:
        return False
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "on", "yes", "1")


def short_url(url: Any, limit: int = 200) -> Any:
    """Keep URLs from eating the context: data: URLs and very long ones are abbreviated."""
    if not isinstance(url, str):
        return url
    if url.startswith("data:"):
        return f"data:… ({len(url)} chars)"
    return url if len(url) <= limit else url[: limit - 1] + "…"


def _has_executable(candidate: str) -> bool:
    if candidate.startswith("/") or candidate.startswith("~"):
        path = Path(candidate).expanduser()
        return path.is_file() and os.access(path, os.X_OK)
    return shutil.which(candidate) is not None


def _detect_launcher(prefer_running: bool = False) -> tuple[str, list[str]]:
    """Pick the best launcher script: a running launcher's pid on restart, else first installed
    Gecko browser (Zen -> Firefox -> LibreWolf), with remaining launcher names for the hint."""
    if prefer_running:
        data_dir = _plugin_data_dir()
        if data_dir is not None:
            for name, script, _ in _BROWSER_LAUNCHERS:
                pid_file = data_dir / "run" / f"{name}.pid"
                try:
                    pid = int(pid_file.read_text(encoding="utf-8").strip())
                    os.kill(pid, 0)
                    others = [s for _, s, _ in _BROWSER_LAUNCHERS if s != script]
                    return str(_LAUNCHERS_DIR / script), others
                except (OSError, ValueError):
                    continue
    for _, script, candidates in _BROWSER_LAUNCHERS:
        if any(_has_executable(c) for c in candidates):
            others = [s for _, s, _ in _BROWSER_LAUNCHERS if s != script]
            return str(_LAUNCHERS_DIR / script), others
    return LAUNCH_COMMAND, [s for _, s, _ in _BROWSER_LAUNCHERS[1:]]


def _connection_help(exc: Exception, mode: Optional[str] = None) -> dict:
    """Structured error for an unreachable or locked browser."""
    if mode is None:
        try:
            mode = connection_config().mode
        except Exception:
            mode = bc.DIRECT
    if mode == bc.WEBDRIVER:
        return {"error": str(exc),
                "hint": "Check that your WebDriver BiDi server (e.g. geckodriver) is running at webdriver_url, then retry."}
    if isinstance(exc, bc.BiDiSessionBusy):
        cmd, others = _detect_launcher(prefer_running=True)
        alt = " / ".join(others)
        return {"error": str(exc), "locked": True, "start_command": f"{cmd} --restart",
                "hint": "Another automation client holds the browser, or a previous Hermes run crashed. "
                        f"Ask the user before restarting: start_command (or {alt} "
                        "--restart) closes the automation window's tabs."}
    cmd, others = _detect_launcher()
    alt = " / ".join(others)
    return {"error": str(exc), "start_command": cmd,
            "hint": f"No Gecko browser is listening on the BiDi port. Run start_command (or {alt}) "
                    "via your terminal tool to open a dedicated automation browser window, "
                    "then retry. If you do not have terminal access, ask the user to run it."}


_session_lock = threading.Lock()
_session: Optional[BrowserSession] = None


def get_session() -> BrowserSession:
    global _session
    if _session is None:
        with _session_lock:
            if _session is None:
                _session = BrowserSession(connection_config, idle_release_seconds)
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


# ─── action registry and step normalization ──────────────────────────────────

@dataclass(frozen=True)
class ActionSpec:
    shorthand: Optional[str] = None
    idempotent: bool = False
    tab_agnostic: bool = False


_ACTION_SPECS: dict[str, ActionSpec] = {
    "goto": ActionSpec(shorthand="url", idempotent=True, tab_agnostic=True),
    "page_text": ActionSpec(shorthand="max_chars", idempotent=True),
    "interactive_elements": ActionSpec(shorthand="filter", idempotent=True),
    "click": ActionSpec(shorthand="target"),
    "fill": ActionSpec(shorthand="target"),
    "select": ActionSpec(shorthand="target"),
    "press": ActionSpec(shorthand="key"),
    "scroll": ActionSpec(shorthand="direction", idempotent=True),
    "wait": ActionSpec(shorthand="ms", idempotent=True),
    "wait_for": ActionSpec(shorthand="text", idempotent=True),
    "js": ActionSpec(shorthand="expr"),
    "screenshot": ActionSpec(idempotent=True),
    "tabs": ActionSpec(idempotent=True, tab_agnostic=True),
    "new_tab": ActionSpec(shorthand="url", tab_agnostic=True),
    "switch_tab": ActionSpec(shorthand="tab", idempotent=True, tab_agnostic=True),
    "close_tab": ActionSpec(shorthand="tab"),
    "back": ActionSpec(),
    "reload": ActionSpec(idempotent=True),
    "dialog": ActionSpec(),
}

ACTIONS = frozenset(_ACTION_SPECS)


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
    spec = _ACTION_SPECS[action]
    if isinstance(arg, dict):
        params = dict(arg)
    elif arg is None:
        params = {}
    elif action == "interactive_elements":
        params = {"max": arg} if isinstance(arg, int) and not isinstance(arg, bool) else {"filter": arg}
    elif spec.shorthand:
        params = {spec.shorthand: arg}
    else:
        params = {}
    # Allow siblings at the top level too: {"fill": 3, "text": "hi"}
    for key, value in raw.items():
        if key != action:
            params.setdefault(key, value)
    return action, params


# ─── step runner ─────────────────────────────────────────────────────────────

class _Run:
    """State for one bidi_exec call."""

    def __init__(self, session: BrowserSession, deadline: float,
                 settings: Optional[ReflexSettings] = None, telemetry: Optional[rx.Telemetry] = None,
                 hermes_session: str = ""):
        self.session = session
        self.client = session.ensure()
        self.deadline = deadline
        self.images: list[str] = []
        self.settings = settings or ReflexSettings(mode=rx.OFF)
        self.telemetry = telemetry or rx.Telemetry(None)
        self.step_index = 0
        self.reflexes = rx.ReflexRunner(
            self.client, self.settings, self.telemetry,
            sandbox=SANDBOX, hermes_session=hermes_session, js_click=js.JS_CLICK,
        )

    @property
    def ctx(self) -> str:
        return self.session.current_context()

    def remaining(self, cap: Optional[float] = None) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise StepError("batch timed out; split the work into smaller bidi_exec calls")
        return min(left, cap) if cap else left

    # helpers ---------------------------------------------------------------

    def call(self, fn: str, *args, ctx: Optional[str] = None, user_activation: bool = False,
             timeout: Optional[float] = None):
        return self.client.call_function(ctx or self.ctx, fn, list(args), sandbox=SANDBOX,
                                         user_activation=user_activation, timeout=timeout)

    def reflex(self, trigger: str, navigated: bool) -> dict:
        return self.reflexes.check(self.ctx, trigger, navigated, self.deadline, self.step_index)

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

    def _after_action(self, trigger: str, settled: dict, navigated: Optional[bool] = None,
                      include_page: bool = True) -> dict:
        out = dict(settled)
        if not out.get("dialog"):
            is_nav = bool(out.get("navigated")) if navigated is None else navigated
            out.update(self.reflex(trigger, is_nav))
        if include_page:
            out.update(self.page_info())
        return out

    def page_info(self, ctx: Optional[str] = None, timeout: Optional[float] = 2.0) -> dict:
        target = ctx or self.ctx
        if target in self.session.prompts:
            return {}
        try:
            info = self.call(js.TITLE, ctx=target, timeout=timeout)
            return {"url": short_url(info.get("url")), "title": (info.get("title") or "")[:120]}
        except bc.BiDiError:
            return {}

    # actions ---------------------------------------------------------------

    def do_goto(self, p: dict) -> dict:
        url = _checked_url(p.get("url"))
        wait = _validate_wait(p.get("wait"), "goto")
        ctx = self.ctx
        try:
            nav = self.client.navigate(ctx, url, wait=wait, timeout=self.remaining(LOAD_WAIT_MAX_S * 3))
        except bc.BiDiTimeout:
            return {**self.page_info(), "still_loading": True, **self.reflex("goto", True)}
        except bc.BiDiError as exc:
            if exc.error == "no such frame":
                raise  # the tab vanished: _with_reconnect falls back to another tab and retries
            raise StepError(f"could not load {url}: {exc.message or exc.error}") from exc
        prompt = self.session.prompts.get(ctx)
        if prompt:
            return {"url": short_url(nav.get("url", url)), "dialog": prompt}
        extra = self.reflex("goto", True)
        return {"url": short_url(nav.get("url", url)), "title": self.page_info().get("title"), **extra}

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
        except (bc.BiDiConnectionError, bc.BiDiSessionBusy, bc.BiDiTimeout):
            raise
        except bc.BiDiError as exc:
            if exc.error == "no such frame":
                raise
            if exc.error == "no such node":
                raise StepError(f"element {p.get('target')} is gone (page changed); "
                                "run interactive_elements again") from exc
            # Covered, off-screen or zero-size targets: fall back to a DOM click.
            self.call(js.JS_CLICK, bc.node_ref(shared_id), user_activation=True)
            method = "dom"
        return {"clicked": label, "method": method, **self._after_action("click", self.settle(since))}

    def do_fill(self, p: dict) -> dict:
        if "text" not in p:
            raise StepError("fill needs \"text\"")
        text = str(p["text"])
        shared_id, label = self.resolve(p.get("target"))
        state = self.call(js.PREPARE_FILL, bc.node_ref(shared_id), text == "")
        if state == "select":
            raise StepError(f"{label} is a <select>; use the select step")
        if state == "not-editable":
            raise StepError(f"{label} is not a text field")
        if state == "no-focus":
            self.client.click_node(self.ctx, shared_id)
        if text:
            self.client.type_text(self.ctx, text)
        out = {"filled": label, **self.call(js.READ_VALUE, bc.node_ref(shared_id))}
        if out.get("value") is None:
            out.pop("value", None)
        if p.get("submit"):
            since = time.monotonic()
            self.client.type_text(self.ctx, "\n")
            out.update(self._after_action("submit", self.settle(since)))
        return out

    def do_select(self, p: dict) -> dict:
        shared_id, label = self.resolve(p.get("target"))
        result = self.call(js.SELECT_OPTION, bc.node_ref(shared_id), str(p.get("value", "")))
        if not result.get("ok"):
            options = result.get("options")
            raise StepError(f"{result.get('error')}" + (f"; options: {options}" if options else ""))
        return {"selected": result.get("selected"), "in": label}

    def do_press(self, p: dict) -> dict:
        combo, codes = _parse_key_combo(p.get("key"))
        actions = [{"type": "keyDown", "value": c} for c in codes]
        actions += [{"type": "keyUp", "value": c} for c in reversed(codes)]
        since = time.monotonic()
        self.client.perform_actions(self.ctx, [{"type": "key", "id": "keyboard", "actions": actions}])
        return {"pressed": combo, **self._after_action("press", self.settle(since), include_page=False)}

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
        focus = bool(p["focus"]) if "focus" in p else focus_tabs_enabled()
        ctx = self.client.create_tab(background=not focus)
        self.session.current = ctx
        ids = [t["context"] for t in self.session.tabs()]
        out = {"tab": (ids.index(ctx) + 1) if ctx in ids else len(ids)}
        if url:
            out.update(self.do_goto({"url": url}))
        return out

    def do_switch_tab(self, p: dict) -> dict:
        ctx = self.session.resolve_tab(p.get("tab"))
        focus = bool(p["focus"]) if "focus" in p else focus_tabs_enabled()
        if focus:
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
        return self._after_action("back", self.settle(since), navigated=True)

    def do_reload(self, p: dict) -> dict:
        wait = _validate_wait(p.get("wait"), "reload")
        ctx = self.ctx
        try:
            self.client.reload(ctx, wait=wait, timeout=self.remaining(LOAD_WAIT_MAX_S * 3))
        except bc.BiDiTimeout:
            return {"still_loading": True, **self.reflex("reload", True)}
        prompt = self.session.prompts.get(ctx)
        if prompt:
            return {"dialog": prompt}
        return {**self.reflex("reload", True), **self.page_info()}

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


def run_steps(session: BrowserSession, steps: list, timeout_s: float,
              settings: Optional[ReflexSettings] = None, telemetry: Optional[rx.Telemetry] = None,
              hermes_session: str = "") -> dict:
    started = time.monotonic()
    run = _Run(session, started + timeout_s, settings, telemetry, hermes_session)
    results: list[dict] = []
    ok = True
    blocked = None
    for index, raw in enumerate(steps):
        step_start = time.monotonic()
        run.step_index = index + 1
        entry: dict = {"step": index + 1}
        try:
            action, params = _normalize_step(raw)
            entry["action"] = action
            data = _with_reconnect(run, action, getattr(run, f"do_{action}"), params)
            entry.update({"ok": True, **(data or {})})
        except StepError as exc:
            entry.update({"ok": False, "error": str(exc)})
        except bc.ScriptException as exc:
            entry.update({"ok": False, "error": f"page script failed: {exc.message}"})
        except (bc.BiDiConnectionError, bc.BiDiSessionBusy) as exc:
            entry.update({"ok": False, **_connection_help(exc, run.client.config.mode)})
        except bc.BiDiError as exc:
            entry.update({"ok": False, "error": str(exc)})
        entry["ms"] = round((time.monotonic() - step_start) * 1000)
        results.append(entry)
        if not entry["ok"] or entry.get("blocked"):
            ok = ok and entry["ok"]
            blocked = entry.get("blocked")
            if index + 1 < len(steps):
                entry["skipped_remaining"] = len(steps) - index - 1
            break

    summary: dict = {"ok": ok, "steps": results}
    if blocked:
        summary["blocked"] = blocked
    if run.settings.mode != rx.OFF or hermes_session:  # evals check which mode each chat really ran
        run.telemetry.write({"kind": "batch", "ts": round(time.time(), 3), "session": hermes_session,
                             "mode": run.settings.mode, "steps": len(results), "ok": ok,
                             "ms": round((time.monotonic() - started) * 1000), **run.reflexes.totals})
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


def _with_reconnect(run: _Run, action: str, fn: Callable[[dict], dict], params: dict) -> dict:
    """Reconnect once if the browser dropped before or during a safe step. If the active tab
    vanished (closed by the user), only fall back to another tab for tab-agnostic steps so
    page-bound clicks/fills never execute on the wrong tab."""
    spec = _ACTION_SPECS[action]
    was_connected = run.client.connected
    try:
        return fn(params)
    except bc.BiDiConnectionError:
        run.session.reset()
        run.client = run.session.ensure()
        run.reflexes.client = run.client
        if was_connected and not spec.idempotent:
            raise StepError(
                f"browser connection dropped during {action}; reconnected — inspect the page before retrying"
            ) from None
        return fn(params)
    except bc.BiDiError as exc:
        if exc.error != "no such frame":
            raise
        run.session.current = None
        if not spec.tab_agnostic:
            raise StepError(
                f"the active tab was closed during {action}; run tabs or goto before continuing"
            ) from exc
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

def _validate_wait(raw: Any, action: str) -> str:
    wait = str(raw or "complete").strip().lower()
    if wait not in _VALID_WAIT:
        raise StepError(f"{action} wait must be 'none', 'interactive', or 'complete'")
    return wait


def _bounded_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, n))


def _parse_key_combo(raw: Any) -> tuple[str, list[str]]:
    if raw == " ":
        return "Space", [" "]
    combo = str(raw or "").strip()
    if not combo:
        raise StepError("press needs a key, e.g. \"Enter\" or \"Control+a\"")
    if combo == "+":
        return "+", ["+"]
    parts: list[str] = []
    buf = ""
    for ch in combo:
        if ch == "+":
            token = buf.strip()
            if token:
                parts.append(token)
                buf = ""
            else:
                buf += ch
        else:
            buf += ch
    if buf.strip():
        parts.append(buf.strip())
    if not parts:
        raise StepError("press needs a key, e.g. \"Enter\" or \"Control+a\"")
    codes = []
    for part in parts:
        code = _KEYS.get(part.lower())
        if code is None and len(part) == 1:
            code = part
        if code is None:
            raise StepError(f"unknown key {part!r}")
        codes.append(code)
    return combo, codes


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
    host = (parsed.hostname or "").lower().rstrip(".")
    if host in _BLOCKED_HOSTS:
        raise StepError("cloud metadata addresses are blocked")
    try:
        ip = ipaddress.ip_address(host)
        mapped = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) else None
        if mapped is not None and str(mapped) in _BLOCKED_HOSTS:
            raise StepError("cloud metadata addresses are blocked")
        if ip.is_link_local or (mapped is not None and mapped.is_link_local):
            raise StepError("link-local addresses are blocked")
        if ip.is_unspecified or (mapped is not None and mapped.is_unspecified):
            raise StepError("unspecified addresses are blocked")
    except ValueError:
        pass
    return url


def _save_screenshot(data: str) -> Optional[str]:
    root = _plugin_data_dir()
    if root is None:
        return None
    try:
        folder = root / "screenshots"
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
            result = run_steps(session, steps, timeout_s, reflex_settings(), _telemetry(),
                               str(kwargs.get("session_id") or kwargs.get("task_id") or ""))
        except bc.BiDiError as exc:
            mode = session._config_factory().mode
            return json.dumps({"ok": False, **_connection_help(exc, mode)})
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
    settings = reflex_settings()
    out["reflexes"] = {"mode": settings.mode, "cookie_policy": settings.cookie_policy}
    session = get_session()
    if not session.lock.acquire(timeout=10):
        return json.dumps({**out, "connected": True, "busy": True})
    try:
        client = session.ensure()
        tree = client.get_tree(max_depth=0)
        out.update({"connected": True, "browser": client.browser, "tabs": len(tree),
                    "urls": [short_url(t.get("url")) for t in tree][:10]})
    except bc.BiDiError as exc:
        out.update({"connected": False, **_connection_help(exc, cfg.mode)})
    except Exception as exc:
        out.update({"connected": False, "error": f"internal error: {exc}"})
    finally:
        session.touch()
        session.lock.release()
    return json.dumps(out, ensure_ascii=False)
