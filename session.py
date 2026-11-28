"""Shared WebDriver BiDi browser session and tab/element lifecycle.

Gecko allows only one BiDi session at a time, never drops it on its own, and issues fresh tab and
element IDs per session. ``BrowserSession`` encapsulates that lifecycle: lazy connect, event
tracking (stale elements, closed tabs, open user prompts), turn-end / idle release, and restoring
the current tab by position and URL on reconnect.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Optional

try:  # loaded by Hermes as a package
    from . import bidi_client as bc
    from . import page_scripts as js
except ImportError:  # imported directly (tests, scripts)
    import bidi_client as bc  # type: ignore[no-redef]
    import page_scripts as js  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

SANDBOX = "hermes-bidi"
DEFAULT_IDLE_RELEASE_S = 300

# Gecko's default silently dismisses alert/confirm/prompt dialogs (a confirm() quietly becomes
# "Cancel"). Leave them open instead, report them, and let the model decide with the dialog step.
# beforeunload prompts are accepted so leaving a page with unsaved changes never blocks goto.
PROMPT_BEHAVIOR = {"default": "ignore", "beforeUnload": "accept"}


def default_connection_config() -> bc.ConnectionConfig:
    return bc.ConnectionConfig(extra_capabilities={"unhandledPromptBehavior": PROMPT_BEHAVIOR})

_EVENTS = [
    "browsingContext.navigationStarted",
    "browsingContext.domContentLoaded",
    "browsingContext.load",
    "browsingContext.contextCreated",
    "browsingContext.contextDestroyed",
    "browsingContext.userPromptOpened",
    "browsingContext.userPromptClosed",
]


class StepError(Exception):
    """A step failed in a way the model can fix (bad target, stale element, blocked URL...)."""


class BrowserSession:
    """One BiDi connection shared by every bidi_exec call, plus per-tab element numbering."""

    def __init__(self, config_factory: Callable[[], bc.ConnectionConfig] = default_connection_config,
                 idle_release: Callable[[], float] = lambda: DEFAULT_IDLE_RELEASE_S):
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
            self.current = self.ensure().create_tab(background=True)
            return self.current
        # Prefer the tab the user is looking at.
        for ctx in ids:
            if ctx in self.prompts:
                continue
            try:
                if self.client.call_function(ctx, js.TITLE, sandbox=SANDBOX, timeout=2.0).get("visible"):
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
