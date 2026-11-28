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
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

try:  # loaded by Hermes as a package
    from . import bidi_client as bc
    from . import decider as dm
    from . import page_scripts as js
    from . import reflexes as rx
except ImportError:  # imported directly (tests, scripts)
    import bidi_client as bc  # type: ignore[no-redef]
    import decider as dm  # type: ignore[no-redef]
    import page_scripts as js  # type: ignore[no-redef]
    import reflexes as rx  # type: ignore[no-redef]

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


@dataclass
class ReflexSettings:
    mode: str = rx.RULES
    cookie_policy: str = "reject"     # reject | accept | off
    loading_wait_s: float = 8.0
    decider_images: bool = False
    decider: Optional[dm.Decider] = None


_deciders: dict = {}
_deciders_lock = threading.Lock()


def reflex_settings() -> ReflexSettings:
    """Read per call so `hermes config set` changes apply without a restart."""
    def get(key, default):
        try:
            value = _config_reader(key, default)
        except Exception:
            return default
        return default if value is None else value

    def word(value) -> str:
        # YAML 1.1 reads a bare `off` (what `hermes config set ... off` writes) as boolean False.
        if value is False:
            return "off"
        return str(value).strip().lower()

    s = ReflexSettings()
    mode = word(get("reflexes", rx.RULES))
    s.mode = mode if mode in rx.MODES else rx.RULES
    policy = word(get("cookie_policy", "reject"))
    s.cookie_policy = policy if policy in ("reject", "accept", "off") else "reject"
    s.loading_wait_s = float(_bounded_int(get("loading_wait_s", 8), 8, 0, 60))
    s.decider_images = dm._truthy(get("decider_images", False))
    if s.mode == rx.DECIDER:
        cfg = dm.DeciderConfig.from_mapping({
            "enabled": True, "backend": get("decider_backend", dm.LLAMA), "url": get("decider_url", ""),
            "model": get("decider_model", ""), "keep_alive": get("decider_keep_alive", "10m"),
            "timeout_s": get("decider_timeout_s", 2.0)})
        key = (cfg.backend, cfg.endpoint, cfg.model, cfg.keep_alive, cfg.timeout_s)
        with _deciders_lock:  # one instance per config, so the failure backoff persists across calls
            s.decider = _deciders.setdefault(key, dm.Decider(cfg))
    return s


def _telemetry() -> rx.Telemetry:
    try:
        from plugins.plugin_storage import plugin_data_dir
        return rx.Telemetry(plugin_data_dir(PLUGIN_NAME) / "telemetry.jsonl")
    except Exception:
        return rx.Telemetry(None)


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
        # Gecko issues new browsing-context ids and element references in every BiDi session, so
        # across a release the current tab is remembered by position and URL instead.
        self._tab_hint: Optional[tuple[int, str]] = None

    def ensure(self) -> bc.BiDiClient:
        if self.client is not None and self.client.connected:
            return self.client
        self.detach()
        client = bc.BiDiClient(self._config_factory())
        client.connect()
        client.add_listener(self._on_event)
        try:
            client.subscribe(_EVENTS)
        except bc.BiDiError as exc:  # older engines may lack an event; navigation waits degrade
            logger.debug("BiDi subscribe failed: %s", exc)
        self.client = client
        self._restore_tab()
        return client

    def _restore_tab(self) -> None:
        """Map the remembered (position, URL) of the current tab onto the new session's ids."""
        hint, self._tab_hint = self._tab_hint, None
        self.current = None
        self.elements.clear()          # element references from the old session are void
        self.element_labels.clear()
        if not hint:
            return
        index, url = hint
        try:
            tree = self.client.get_tree(max_depth=0)
        except bc.BiDiError:
            return
        if index < len(tree) and tree[index].get("url") == url:
            self.current = tree[index]["context"]
            return
        same_url = [t["context"] for t in tree if t.get("url") == url]
        if len(same_url) == 1:
            self.current = same_url[0]

    def detach(self) -> None:
        """End the BiDi session; remember which tab was current (by position and URL)."""
        if self._idle_timer is not None and self._idle_timer is not threading.current_thread():
            self._idle_timer.cancel()
        self._idle_timer = None
        if self.client is not None:
            if self.client.connected and self.current:
                try:
                    tree = self.client.get_tree(max_depth=0)
                    ids = [t["context"] for t in tree]
                    if self.current in ids:
                        i = ids.index(self.current)
                        self._tab_hint = (i, tree[i].get("url", ""))
                except bc.BiDiError:
                    pass
            self.client.close()
        self.client = None
        self.current = None
        self.elements.clear()
        self.element_labels.clear()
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
        self._tab_hint = None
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

    def __init__(self, session: BrowserSession, deadline: float,
                 settings: Optional[ReflexSettings] = None, telemetry: Optional[rx.Telemetry] = None,
                 hermes_session: str = ""):
        self.session = session
        self.client = session.ensure()
        self.deadline = deadline
        self.images: list[str] = []
        self.settings = settings or ReflexSettings(mode=rx.OFF)
        self.telemetry = telemetry or rx.Telemetry(None)
        self.hermes_session = hermes_session
        self.step_index = 0
        self.reflex_totals = {"checks": 0, "decider_calls": 0, "decider_ms": 0.0, "dismissed": 0,
                              "waited_ms": 0, "blocked": 0}

    # reflexes --------------------------------------------------------------

    def reflex(self, trigger: str, navigated: bool) -> dict:
        """Run the post-action checks. Returns extra step fields, only for things that happened."""
        s = self.settings
        if s.mode == rx.OFF:
            return {}
        started = rx.now_ms()
        ctx = self.ctx
        record: dict = {"kind": "check", "ts": round(time.time(), 3), "session": self.hermes_session, "step": self.step_index,
                        "trigger": trigger, "navigated": navigated, "mode": s.mode, "decider": []}
        sig = self._signals(ctx)
        if sig is None:
            return {}
        record["host"] = rx.host(sig.get("url"))
        verdict = self._judge(sig, navigated, record)
        record["rules"] = rx.judge(sig).as_dict()
        out: dict = {}

        if navigated and verdict.cookie and s.cookie_policy != "off":
            # The model confirmed a banner the rules could not read: search every overlay.
            model_found = rx.judge(sig).cookie is None
            out["cookie_banner"] = self._dismiss(ctx, record, any_overlay=model_found)
            if out["cookie_banner"].startswith("dismissed"):
                time.sleep(min(0.3, self.remaining()))
                sig = self._signals(ctx) or sig
                verdict = self._judge(sig, navigated, record)
                if verdict.cookie:
                    out["cookie_banner"] += " (still visible)"

        waited = 0.0
        last_decider = time.monotonic()
        while verdict.loading and waited < s.loading_wait_s and self.deadline - time.monotonic() > 1.0:
            time.sleep(rx.POLL_S)
            waited += rx.POLL_S
            sig = self._signals(ctx) or sig
            fresh = rx.judge(sig)
            if not navigated:
                fresh.cookie = False
            if fresh.loading is None:
                calls = len(record["decider"])
                if (s.mode == rx.DECIDER and calls < rx.MAX_DECIDER_CALLS_PER_CHECK
                        and time.monotonic() - last_decider >= 1.5):
                    last_decider = time.monotonic()
                    fresh = rx.merge(fresh, self._decide(sig, record))
                else:
                    fresh.loading = True  # still unsure: keep waiting until the rules see content
                    fresh = rx.merge(fresh, None)
            else:
                fresh = rx.merge(fresh, None)
            verdict = fresh
        if waited:
            out["waited_ms"] = int(waited * 1000)
        if verdict.loading:
            out["still_loading"] = True

        if verdict.captcha:
            out["blocked"] = {"kind": "captcha", "detail": verdict.detail.get("captcha", ""),
                              "hint": "Ask the user to solve it in the browser window, then continue."}
        elif verdict.error:
            out["blocked"] = {"kind": "error", "detail": verdict.detail.get("error", "")}

        decider_ms = sum(c.get("ms", 0) for c in record["decider"])
        if any(c.get("ok") for c in record["decider"]):
            out["decider_ms"] = round(decider_ms)
        record.update({"final": verdict.as_dict(), "result": out, "total_ms": round(rx.now_ms() - started, 1)})
        self.telemetry.write(record)
        t = self.reflex_totals
        t["checks"] += 1
        t["decider_calls"] += len(record["decider"])
        t["decider_ms"] += decider_ms
        t["waited_ms"] += int(waited * 1000)
        t["dismissed"] += int(str(out.get("cookie_banner", "")).startswith("dismissed"))
        t["blocked"] += int("blocked" in out)
        return out

    def _signals(self, ctx: str) -> Optional[dict]:
        try:
            sig = self.call(rx.PAGE_SIGNALS, ctx=ctx)
            return sig if isinstance(sig, dict) else None
        except bc.BiDiError as exc:  # page mid-navigation or a dialog open: skip the reflex
            logger.debug("reflex signals failed: %s", exc)
            return None

    def _judge(self, sig: dict, navigated: bool, record: dict) -> "rx.Verdict":
        verdict = rx.judge(sig)
        if not navigated:
            verdict.cookie = False  # banners are handled after navigations only
        if verdict.unsure and self.settings.mode == rx.DECIDER:
            return rx.merge(verdict, self._decide(sig, record))
        return rx.merge(verdict, None)

    def _decide(self, sig: dict, record: dict) -> Optional[dm.Decision]:
        decider = self.settings.decider
        if decider is None or not decider.available:
            record["decider"].append({"ok": False, "ms": 0, "error": "unavailable"})
            return None
        images = None
        if self.settings.decider_images:
            try:
                images = [self.client.send("browsingContext.captureScreenshot", {
                    "context": self.ctx, "format": {"type": "image/jpeg", "quality": 0.5}})["data"]]
            except bc.BiDiError:
                images = None
        decision = decider.decide(rx.decider_state(sig), rx.questions_for(rx.judge(sig)), images)
        entry = {"ok": decision.ok, "ms": decision.ms}
        if decision.ok:
            if "cookie_banner" in decision.answers:
                entry["p_cookie"] = round(decision.p("cookie_banner"), 3)
            if "captcha" in decision.answers:
                entry["p_captcha"] = round(decision.p("captcha"), 3)
            if "page_state" in decision.answers:
                label, p = decision.choice("page_state")
                entry["page_state"] = [label, round(p, 3)]
            entry["input_tokens"] = decision.input_tokens
        else:
            entry["error"] = decision.error
        record["decider"].append(entry)
        return decision

    def _dismiss(self, ctx: str, record: dict, any_overlay: bool = False) -> str:
        """Click the banner's reject (or, if allowed, accept) button, in the page or a consent iframe."""
        policy = self.settings.cookie_policy
        targets = [ctx]
        try:  # consent platforms that render inside an iframe (Sourcepoint, TrustArc...)
            for frame in (self.client.get_tree(max_depth=None, root=ctx) or [{}])[0].get("children") or []:
                if re.search(r"sp_message|privacy-mgmt|consent|cmp|truste|trustarc|cookielaw",
                             frame.get("url", ""), re.I):
                    targets.append(frame["context"])
        except bc.BiDiError:
            pass
        available: set = set()
        for target in targets:
            try:
                hit = self.client.call_function(target, rx.FIND_CONSENT_BUTTON, [policy, any_overlay],
                                                 sandbox=SANDBOX)
            except bc.BiDiError:
                continue
            node = (hit or {}).get("node")
            if not node or not node.get("sharedId"):
                available.update((hit or {}).get("available") or [])
                continue
            try:
                self.client.click_node(target, node["sharedId"])
            except bc.BiDiError:
                try:
                    self.call(js.JS_CLICK, bc.node_ref(node["sharedId"]), ctx=target, user_activation=True)
                except bc.BiDiError as exc:
                    record["dismiss"] = f"click failed: {exc}"
                    return "found but could not click it"
            record["dismiss"] = {"kind": hit.get("kind"), "label": hit.get("label"), "src": hit.get("src"),
                                 "frame": target != ctx}
            return f"dismissed: {hit.get('kind')} \"{hit.get('label')}\""
        if "accept" in available and policy == "reject":
            record["dismiss"] = "accept-only"
            return "left open: it only offers accept (cookie_policy is reject); ask the user or click it yourself"
        record["dismiss"] = "no button"
        return "left open: no reject or close button found"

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
        except bc.BiDiError as exc:
            if exc.error == "no such node":
                raise StepError(f"element {p.get('target')} is gone (page changed); "
                                "run interactive_elements again") from exc
            # Covered, off-screen or zero-size targets: fall back to a DOM click.
            self.call(js.JS_CLICK, bc.node_ref(shared_id), user_activation=True)
            method = "dom"
        settled = self.settle(since)
        extra = {} if settled.get("dialog") else self.reflex("click", bool(settled.get("navigated")))
        return {"clicked": label, "method": method, **settled, **extra, **self.page_info()}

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
            settled = self.settle(since)
            out.update(settled)
            if not settled.get("dialog"):
                out.update(self.reflex("submit", bool(settled.get("navigated"))))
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
        settled = self.settle(since)
        extra = {} if settled.get("dialog") else self.reflex("press", bool(settled.get("navigated")))
        return {"pressed": combo, **settled, **extra}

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
        settled = self.settle(since)
        extra = {} if settled.get("dialog") else self.reflex("back", True)
        return {**settled, **extra, **self.page_info()}

    def do_reload(self, p: dict) -> dict:
        try:
            self.client.reload(self.ctx)
        except bc.BiDiTimeout:
            return {"still_loading": True, **self.reflex("reload", True)}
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


ACTIONS = {
    "goto", "page_text", "interactive_elements", "click", "fill", "select", "press", "scroll", "wait",
    "wait_for", "js", "screenshot", "tabs", "new_tab", "switch_tab", "close_tab", "back", "reload", "dialog",
}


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
                             "ms": round((time.monotonic() - started) * 1000), **run.reflex_totals})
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
            result = run_steps(session, steps, timeout_s, reflex_settings(), _telemetry(),
                               str(kwargs.get("session_id") or kwargs.get("task_id") or ""))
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
    settings = reflex_settings()
    out["reflexes"] = {"mode": settings.mode, "cookie_policy": settings.cookie_policy}
    if settings.decider is not None:
        out["reflexes"]["decider"] = settings.decider.status()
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
