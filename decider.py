"""Cloud decider-first browser runner over OpenRouter's Decisions API.

Implements a System One loop inspired by browser-use/jev-ultrafast on top of Gecko WebDriver BiDi:
- A fast Decision Model (liquid/d1.2, liquid/d1.2-ultra, typesafe/jev-1.14, etc.) sees the goal,
  compact page state, numbered interactive elements, and recent action history, and chooses the
  next operation + target element + submit flag in a single ~250-500 ms round trip.
- A small text LLM (e.g. google/gemini-2.5-flash-lite) is called ONLY when typing into a field or
  picking a <select> option (and optionally to synthesize a final answer for standalone evals).
- Deterministic reflexes from reflexes.py stay active after navigations/clicks (auto-rejecting
  cookie banners, waiting out spinners, and fast-failing CAPTCHAs/error pages).

Zero extra dependencies beyond Python stdlib (uses certifi if installed for macOS CA bundles).
"""

from __future__ import annotations

import json
import logging
import os
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

try:
    from . import bidi_client as bc
    from . import reflexes as rx
    from . import tools
    from .session import BrowserSession, StepError
except ImportError:
    import bidi_client as bc  # type: ignore[no-redef]
    import reflexes as rx  # type: ignore[no-redef]
    import tools  # type: ignore[no-redef]
    from session import BrowserSession, StepError  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

DECISIONS_URL = "https://openrouter.ai/api/alpha/decisions"
CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"

DEFAULT_DECIDER_MODEL = "liquid/d1.2-ultra"
DEFAULT_TEXT_MODEL = "google/gemini-2.5-flash-lite"

ACTION_CRITERIA: dict[str, str] = {
    "click": "Click an interactive element (button, link, tab, autocomplete option, date cell, checkbox, radio)",
    "fill": "Type text into a textbox, searchbox, or combobox input field",
    "select": "Choose an option in a native <select> dropdown",
    "press_enter": "Press Enter on the currently focused element",
    "press_escape": "Press Escape to dismiss a popup, modal, or dropdown",
    "scroll_down": "Scroll down to reveal more content or results",
    "scroll_up": "Scroll up to see earlier content or controls",
    "wait": "Wait 1.5 seconds for dynamic results or UI changes to finish rendering",
    "back": "Go back to the previous page in browser history",
    "done": "The goal is complete and all requested information is already visible in the page text above",
    "blocked": "Blocked by a CAPTCHA, human verification check, login wall, or hard error page",
}

TARGET_ACTIONS = frozenset({"click", "fill", "select"})


def _ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    try:
        import certifi  # type: ignore[import-not-found]
        ctx.load_verify_locations(certifi.where())
    except Exception:
        pass
    return ctx


def load_openrouter_key(key_file: Optional[str | Path] = None) -> str:
    """Resolve OPENROUTER_API_KEY from an explicit file, environment, or ~/.hermes/.env."""
    if key_file:
        text = Path(key_file).read_text(encoding="utf-8").strip()
        if text:
            return text
    env_val = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if env_val:
        return env_val
    hermes_env = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes")) / ".env"
    if hermes_env.is_file():
        for raw in hermes_env.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("OPENROUTER_API_KEY="):
                val = line.split("=", 1)[1].strip().strip("\"'")
                if val:
                    return val
    raise ValueError("OPENROUTER_API_KEY not found in key_file, environment, or ~/.hermes/.env")


class OpenRouterError(RuntimeError):
    """Raised when an OpenRouter API request fails."""


class OpenRouterClient:
    """Thin stdlib client for OpenRouter's Decisions API and Chat Completions API."""

    def __init__(self, api_key: str, timeout_s: float = 30.0,
                 referer: str = "https://github.com/meliksahgurtemel/hermes-bidi-browser",
                 title: str = "hermes-bidi-browser"):
        self.api_key = api_key
        self.timeout_s = timeout_s
        self.referer = referer
        self.title = title
        self._ssl = _ssl_context()

    def _post(self, url: str, payload: dict) -> tuple[dict, float]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "HTTP-Referer": self.referer,
                "X-Title": self.title,
            },
            method="POST",
        )
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s, context=self._ssl) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:400]
            raise OpenRouterError(f"HTTP {exc.code} from {url}: {detail}") from exc
        except Exception as exc:
            raise OpenRouterError(f"Request to {url} failed: {exc}") from exc
        ms = round((time.perf_counter() - t0) * 1000, 1)
        return data, ms

    def decide(self, model: str, state: Any, questions: dict) -> dict:
        data, ms = self._post(DECISIONS_URL, {"model": model, "state": state, "questions": questions})
        usage = data.get("usage") or {}
        return {
            "model": data.get("model") or model,
            "provider": data.get("provider"),
            "answers": data.get("answers") or {},
            "usage": usage,
            "cost": float(usage.get("cost") or 0.0),
            "input_tokens": int(usage.get("input_tokens") or 0),
            "output_tokens": int(usage.get("output_tokens") or 0),
            "ms": ms,
        }

    def chat_text(self, model: str, system: str, prompt: str, max_tokens: int = 80) -> dict:
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0,
            "max_tokens": max_tokens,
        }
        data, ms = self._post(CHAT_URL, payload)
        choices = data.get("choices") or []
        content = ""
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            content = str(msg.get("content") or "").strip()
        usage = data.get("usage") or {}
        return {
            "text": content,
            "usage": usage,
            "cost": float(usage.get("cost") or 0.0),
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
            "ms": ms,
        }


@dataclass
class DeciderConfig:
    decider_model: str = DEFAULT_DECIDER_MODEL
    text_model: str = DEFAULT_TEXT_MODEL
    max_steps: int = 22
    max_elements: int = 80
    page_text_chars: int = 6000
    use_vision: bool = False
    timeout_s: float = 120.0
    reflex_settings: rx.ReflexSettings = field(default_factory=lambda: rx.ReflexSettings(mode=rx.ON))


_SCROLL_RATIO_JS = """() => {
  const maxY = Math.max(0, (document.documentElement.scrollHeight || 0) - innerHeight);
  return maxY > 0 ? Math.min(1, Math.max(0, scrollY / maxY)) : 0;
}"""

_SOM_PAINT_JS = r"""(nodes) => {
  const old = document.getElementById('__hermes_som_overlay__');
  if (old) old.remove();
  const root = document.createElement('div');
  root.id = '__hermes_som_overlay__';
  root.style.cssText = 'position:fixed;inset:0;pointer-events:none;z-index:2147483647;overflow:hidden;';
  const vw = innerWidth, vh = innerHeight;
  for (let i = 0; i < nodes.length; i++) {
    const el = nodes[i];
    if (!el || !el.getBoundingClientRect) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2 || r.bottom <= 0 || r.right <= 0 || r.top >= vh || r.left >= vw) continue;
    const box = document.createElement('div');
    box.style.cssText = `position:fixed;left:${Math.max(0, r.left)}px;top:${Math.max(0, r.top)}px;`
      + `width:${Math.min(vw, r.right) - Math.max(0, r.left)}px;height:${Math.min(vh, r.bottom) - Math.max(0, r.top)}px;`
      + 'border:1.5px solid #ff2d55;box-sizing:border-box;pointer-events:none;';
    const tag = document.createElement('span');
    tag.textContent = String(i + 1);
    tag.style.cssText = 'position:absolute;left:0;top:0;background:#ff2d55;color:#fff;'
      + 'font:bold 11px/12px ui-monospace,monospace;padding:1px 3px;border-radius:2px;';
    box.appendChild(tag);
    root.appendChild(box);
  }
  (document.documentElement || document.body).appendChild(root);
  return root.childElementCount;
}"""

_SOM_CLEAR_JS = """() => {
  const el = document.getElementById('__hermes_som_overlay__');
  if (el) el.remove();
}"""


def _capture_som_image(run: tools._Run) -> Optional[tuple[str, str]]:
    """Capture a viewport screenshot annotated with Set-of-Mark element numbers.
    Returns ``(mime_type, base64_data)`` or None on failure."""
    ctx = run.ctx
    ids = run.session.elements.get(ctx) or []
    painted = False
    try:
        if ids:
            try:
                run.client.call_function(
                    ctx, _SOM_PAINT_JS, [[bc.node_ref(sid) for sid in ids]], sandbox=tools.SANDBOX, timeout=3.0
                )
                painted = True
            except bc.BiDiError:
                pass
        try:
            res = run.client.send(
                "browsingContext.captureScreenshot",
                {"context": ctx, "origin": "viewport", "format": {"type": "image/jpeg", "quality": 0.72}},
            )
            return "image/jpeg", res["data"]
        except bc.BiDiError:
            data = run.client.capture_screenshot(ctx, origin="viewport")
            return "image/png", data
    except bc.BiDiError:
        return None
    finally:
        if painted:
            try:
                run.call(_SOM_CLEAR_JS, timeout=2.0)
            except bc.BiDiError:
                pass


def _slice_for_scroll(full_text: str, max_chars: int, scroll_ratio: float) -> str:
    """Return a window of ``full_text`` aligned with the current viewport scroll position so
    scrolling down reveals new text instead of repeating the top sidebar/navigation."""
    if len(full_text) <= max_chars:
        return full_text
    if scroll_ratio <= 0.02:
        return full_text[:max_chars]
    max_start = len(full_text) - max_chars
    start = int(max_start * min(1.0, max(0.0, scroll_ratio)))
    prefix = "…\n" if start > 0 else ""
    suffix = "\n…" if start + max_chars < len(full_text) else ""
    return prefix + full_text[start : start + max_chars] + suffix


def _pick_non_stuck_action(action_ans: dict, blocked_actions: set[str]) -> tuple[str, Optional[float]]:
    choice = str(action_ans.get("choice") or "done")
    conf = action_ans.get("confidence")
    if choice not in blocked_actions:
        return choice, (float(conf) if isinstance(conf, (int, float)) else None)
    probs = action_ans.get("probabilities") or {}
    ranked = sorted(
        ((str(k), float(v)) for k, v in probs.items() if str(k) not in blocked_actions),
        key=lambda kv: -kv[1],
    )
    if ranked:
        return ranked[0][0], ranked[0][1]
    return choice, (float(conf) if isinstance(conf, (int, float)) else None)


def _pick_element_index(target_answer: dict, max_index: int,
                        exclude: Optional[set[int]] = None) -> Optional[int]:
    """Return a 1-based element index from a Decisions API choice answer, falling back to the
    highest-probability valid index if the top choice was 'none' or excluded as stuck."""
    if not isinstance(target_answer, dict):
        return None
    banned = exclude or set()
    choice = str(target_answer.get("choice") or "")
    if choice.isdigit():
        idx = int(choice)
        if 1 <= idx <= max_index and idx not in banned:
            return idx
    probs = target_answer.get("probabilities") or {}
    ranked = sorted(
        (
            (int(k), float(v))
            for k, v in probs.items()
            if str(k).isdigit() and 1 <= int(k) <= max_index and int(k) not in banned
        ),
        key=lambda kv: -kv[1],
    )
    return ranked[0][0] if ranked else None


def _submit_choice_is_true(answer: Any, default: bool = False) -> bool:
    if isinstance(answer, dict):
        c = str(answer.get("choice") or "").lower()
        if c == "submit":
            return True
        if c == "pause":
            return False
    return _noul_is_true(answer, default=default)


def _noul_is_true(answer: Any, default: bool = True) -> bool:
    if isinstance(answer, bool):
        return answer
    if isinstance(answer, (int, float)):
        return float(answer) >= 0.5
    if isinstance(answer, dict):
        for key in ("probability", "prob", "value", "score"):
            if key in answer and isinstance(answer[key], (int, float)):
                return float(answer[key]) >= 0.5
        if isinstance(answer.get("answer"), bool):
            return answer["answer"]
        if isinstance(answer.get("choice"), bool):
            return answer["choice"]
        probs = answer.get("probabilities")
        if isinstance(probs, dict) and "true" in probs:
            return float(probs["true"]) >= 0.5
    return default


def _build_state_text(goal: str, url: str, title: str, page_text: str,
                      elements: list[str], history: list[str]) -> str:
    hist_block = "\n".join(f"  {line}" for line in history[-8:]) if history else "  (none yet)"
    el_block = "\n".join(elements) if elements else "  (no visible interactive elements)"
    parts = [
        f"Goal: {goal}",
        f"Current URL: {url}",
        f"Page title: {title}",
        f"Recent actions:\n{hist_block}",
        f"Visible page text (excerpt):\n{page_text or '(empty)'}",
        f"Interactive elements:\n{el_block}",
    ]
    return "\n\n".join(parts)


def _clean_text_output(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"', "`"):
        text = text[1:-1].strip()
    # Keep single line for input fields
    return text.splitlines()[0].strip() if text else ""


class CloudDeciderAgent:
    """Runs a full System One browser task loop driven by an OpenRouter decision model."""

    def __init__(self, session: BrowserSession, client: OpenRouterClient,
                 config: Optional[DeciderConfig] = None):
        self.session = session
        self.or_client = client
        self.config = config or DeciderConfig()

    def _ask_fill_text(self, goal: str, element_label: str, url: str,
                       history: list[str]) -> tuple[str, dict]:
        hist = "\n".join(history[-6:]) if history else "(none)"
        prompt = (
            f"Goal: {goal}\n"
            f"URL: {url}\n"
            f"Target field: {element_label}\n"
            f"Recent actions:\n{hist}\n\n"
            "Return ONLY the exact short string to type into this field. No quotes, no explanation."
        )
        res = self.or_client.chat_text(
            self.config.text_model,
            system="You output only the exact text value to type into a web form input. No punctuation wrapper, no prose.",
            prompt=prompt,
            max_tokens=48,
        )
        return _clean_text_output(res["text"]), res

    def _ask_select_value(self, goal: str, element_label: str, url: str,
                          history: list[str]) -> tuple[str, dict]:
        hist = "\n".join(history[-6:]) if history else "(none)"
        prompt = (
            f"Goal: {goal}\n"
            f"URL: {url}\n"
            f"Dropdown: {element_label}\n"
            f"Recent actions:\n{hist}\n\n"
            "Return ONLY the exact option label or value to select. No quotes, no explanation."
        )
        res = self.or_client.chat_text(
            self.config.text_model,
            system="You output only the option label to select in a web dropdown.",
            prompt=prompt,
            max_tokens=32,
        )
        return _clean_text_output(res["text"]), res

    def answer_from_page(self, goal: str, url: str, title: str, page_text: str) -> dict:
        """Synthesize a concise final answer from the final page text (used by standalone evals)."""
        prompt = (
            f"Task: {goal}\n"
            f"Final URL: {url}\n"
            f"Title: {title}\n\n"
            f"Page text:\n{page_text[:10000]}\n\n"
            "Answer the task concisely using only facts visible in the page text above."
        )
        return self.or_client.chat_text(
            self.config.text_model,
            system="Answer concisely and accurately based strictly on the provided webpage text.",
            prompt=prompt,
            max_tokens=220,
        )

    def run(self, goal: str, start_url: Optional[str] = None) -> dict:
        cfg = self.config
        started = time.monotonic()
        deadline = started + cfg.timeout_s
        run = tools._Run(self.session, deadline, settings=cfg.reflex_settings)

        history: list[str] = []
        trace: list[dict] = []
        metrics = {
            "decider_calls": 0,
            "decider_ms": 0.0,
            "decider_input_tokens": 0,
            "decider_cost": 0.0,
            "text_calls": 0,
            "text_ms": 0.0,
            "text_cost": 0.0,
            "browser_ms": 0.0,
        }
        status = "max_steps"
        blocked_info: Optional[dict] = None
        last_signature: Optional[tuple[str, Optional[int], str, int]] = None
        repeat_count = 0
        consecutive_waits = 0
        last_page_fp: Optional[tuple[str, int, str]] = None
        stuck_targets: set[int] = set()

        if start_url:
            t0 = time.perf_counter()
            try:
                nav = run.do_goto({"url": start_url})
            except (StepError, bc.BiDiError) as exc:
                return self._finish("error", started, metrics, trace, run, error=str(exc))
            b_ms = round((time.perf_counter() - t0) * 1000, 1)
            metrics["browser_ms"] += b_ms
            note = f"goto {start_url} -> {nav.get('title') or nav.get('url')}"
            if nav.get("cookie_banner"):
                note += f" (cookie: {nav['cookie_banner']})"
            if nav.get("waited_ms"):
                note += f" (waited {nav['waited_ms']}ms)"
            history.append(f"0. {note}")
            trace.append({"step": 0, "action": "goto", "url": start_url, "browser_ms": b_ms, "result": nav})
            if nav.get("blocked"):
                blocked_info = nav["blocked"]
                return self._finish("blocked", started, metrics, trace, run, blocked=blocked_info)

        for step_num in range(1, cfg.max_steps + 1):
            if time.monotonic() >= deadline - 1.0:
                status = "timeout"
                break
            run.step_index = step_num

            # 1. Observe page state (scroll-aware text window so scroll_down reveals lower text)
            t_obs = time.perf_counter()
            try:
                page = run.do_page_text({"max_chars": tools.PAGE_TEXT_MAX})
                el_res = run.do_interactive_elements({"max": cfg.max_elements})
                try:
                    scroll_ratio = float(run.call(_SCROLL_RATIO_JS) or 0.0)
                except Exception:
                    scroll_ratio = 0.0
            except (StepError, bc.BiDiError) as exc:
                return self._finish("error", started, metrics, trace, run, error=str(exc))
            elements: list[str] = el_res.get("elements") or []
            url = str(page.get("url") or "")
            title = str(page.get("title") or "")
            full_text = str(page.get("text") or "")
            text = _slice_for_scroll(full_text, cfg.page_text_chars, scroll_ratio)

            page_fp = (url, len(full_text), text[:200])
            if last_page_fp is not None and page_fp != last_page_fp:
                stuck_targets.clear()
            last_page_fp = page_fp

            state_text = _build_state_text(goal, url, title, text, elements, history)
            state_payload: Any = state_text
            if cfg.use_vision:
                shot = _capture_som_image(run)
                if shot:
                    mime, shot_b64 = shot
                    state_payload = [
                        {
                            "type": "text",
                            "text": state_text + "\n\n(The attached screenshot has red numbered boxes matching the interactive element numbers [1..N].)",
                        },
                        {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{shot_b64}"}},
                    ]
            obs_ms = round((time.perf_counter() - t_obs) * 1000, 1)
            metrics["browser_ms"] += obs_ms

            # 2. Single OpenRouter Decisions API round trip
            allowed_actions = dict(ACTION_CRITERIA)
            if consecutive_waits >= 2:
                allowed_actions.pop("wait", None)
            questions: dict[str, dict] = {
                "action": {
                    "type": "choice",
                    "instructions": (
                        "Choose the single best next browser action to accomplish the Goal. "
                        "Choose 'done' as soon as the information requested by the Goal is visible in "
                        "the page text above. For custom dropdowns (role=combobox or button), use 'click' "
                        "instead of 'select'. Do not repeat an action that caused no change."
                    ),
                    "criteria": allowed_actions,
                },
                "fill_mode": {
                    "type": "choice",
                    "instructions": (
                        "If action is 'fill', should Enter be pressed right after typing to submit a simple "
                        "search form, or should we pause without Enter so we can click an autocomplete suggestion "
                        "(e.g. flights, hotels, cities, dates)?"
                    ),
                    "criteria": {
                        "submit": "Press Enter immediately to submit a standard search box",
                        "pause": "Do NOT press Enter yet; wait to click an autocomplete option or another field",
                    },
                },
            }
            if elements:
                target_criteria = {str(i): line.split("] ", 1)[-1] for i, line in enumerate(elements, 1)}
                target_criteria["none"] = "No element needed (scroll, wait, back, done, or blocked)"
                questions["target"] = {
                    "type": "choice",
                    "instructions": "If action is click, fill, or select, choose the exact interactive element number.",
                    "criteria": target_criteria,
                }

            try:
                dec = self.or_client.decide(cfg.decider_model, state_payload, questions)
            except OpenRouterError as exc:
                return self._finish("error", started, metrics, trace, run, error=str(exc))

            metrics["decider_calls"] += 1
            metrics["decider_ms"] += dec["ms"]
            metrics["decider_input_tokens"] += dec["input_tokens"]
            metrics["decider_cost"] += dec["cost"]

            ans = dec["answers"]
            action_ans = ans.get("action") or {}
            banned_actions = {"wait"} if consecutive_waits >= 2 else set()
            action, action_conf = _pick_non_stuck_action(action_ans, banned_actions)
            target_idx = (
                _pick_element_index(ans.get("target") or {}, len(elements), exclude=stuck_targets)
                if action in TARGET_ACTIONS
                else None
            )
            submit_flag = _submit_choice_is_true(ans.get("fill_mode") or ans.get("submit_after_fill"), default=False)

            step_entry: dict[str, Any] = {
                "step": step_num,
                "action": action,
                "target": target_idx,
                "confidence": round(float(action_conf), 3) if isinstance(action_conf, (int, float)) else None,
                "obs_ms": obs_ms,
                "decider_ms": dec["ms"],
                "decider_cost": dec["cost"],
            }

            if action == "done":
                status = "done"
                trace.append(step_entry)
                break
            if action == "blocked":
                status = "blocked"
                blocked_info = {"kind": "decider_blocked", "detail": "Decision model flagged page as blocked"}
                trace.append(step_entry)
                break

            # 3. Execute chosen action (calling text_model ONLY for fill / select)
            consecutive_waits = consecutive_waits + 1 if action == "wait" else 0
            sig_now = (action, target_idx, url, len(full_text))
            if sig_now == last_signature:
                repeat_count += 1
                if repeat_count >= 1 and target_idx is not None:
                    stuck_targets.add(target_idx)
            else:
                repeat_count = 0
            repeated = repeat_count >= 1
            last_signature = sig_now

            t_act = time.perf_counter()
            act_result: dict = {}
            label_summary = elements[target_idx - 1] if (target_idx and target_idx <= len(elements)) else ""
            try:
                if action == "click":
                    if target_idx is None:
                        raise StepError("no interactive element available to click")
                    act_result = run.do_click({"target": target_idx})
                    desc = f"click {label_summary}"
                elif action == "fill":
                    if target_idx is None:
                        raise StepError("no input element available to fill")
                    fill_text, tres = self._ask_fill_text(goal, label_summary, url, history)
                    metrics["text_calls"] += 1
                    metrics["text_ms"] += tres["ms"]
                    metrics["text_cost"] += tres["cost"]
                    step_entry["text"] = fill_text
                    step_entry["submit"] = submit_flag
                    step_entry["text_ms"] = tres["ms"]
                    act_result = run.do_fill({"target": target_idx, "text": fill_text, "submit": submit_flag})
                    desc = f"fill {label_summary} with {fill_text!r} (submit={submit_flag})"
                elif action == "select":
                    if target_idx is None:
                        raise StepError("no select element available")
                    sel_val, tres = self._ask_select_value(goal, label_summary, url, history)
                    metrics["text_calls"] += 1
                    metrics["text_ms"] += tres["ms"]
                    metrics["text_cost"] += tres["cost"]
                    step_entry["value"] = sel_val
                    step_entry["text_ms"] = tres["ms"]
                    act_result = run.do_select({"target": target_idx, "value": sel_val})
                    desc = f"select {sel_val!r} in {label_summary}"
                elif action == "press_enter":
                    act_result = run.do_press({"key": "Enter"})
                    desc = "press Enter"
                elif action == "press_escape":
                    act_result = run.do_press({"key": "Escape"})
                    desc = "press Escape"
                elif action == "scroll_down":
                    act_result = run.do_scroll({"direction": "down"})
                    desc = "scroll down"
                elif action == "scroll_up":
                    act_result = run.do_scroll({"direction": "up"})
                    desc = "scroll up"
                elif action == "wait":
                    act_result = run.do_wait({"ms": 1500})
                    desc = "wait 1500ms"
                elif action == "back":
                    act_result = run.do_back({})
                    desc = "back"
                else:
                    raise StepError(f"unsupported action {action!r}")

                act_ms = round((time.perf_counter() - t_act) * 1000, 1)
                metrics["browser_ms"] += act_ms
                step_entry["act_ms"] = act_ms
                step_entry["ok"] = True
                if act_result.get("navigated"):
                    desc += " -> navigated"
                if act_result.get("cookie_banner"):
                    desc += f" (cookie: {act_result['cookie_banner']})"
                if repeated:
                    desc += " [NOTE: repeated exact same action with no change; try a different element or action]"
                history.append(f"{step_num}. {desc}")
                trace.append(step_entry)

                if act_result.get("blocked"):
                    status = "blocked"
                    blocked_info = act_result["blocked"]
                    break
            except (StepError, bc.BiDiError) as exc:
                act_ms = round((time.perf_counter() - t_act) * 1000, 1)
                metrics["browser_ms"] += act_ms
                step_entry["act_ms"] = act_ms
                step_entry["ok"] = False
                step_entry["error"] = str(exc)
                history.append(f"{step_num}. {action} {label_summary} FAILED: {exc}")
                trace.append(step_entry)

        return self._finish(status, started, metrics, trace, run, blocked=blocked_info)

    def _finish(self, status: str, started: float, metrics: dict, trace: list[dict],
                run: tools._Run, blocked: Optional[dict] = None, error: Optional[str] = None) -> dict:
        final_page: dict = {}
        try:
            final_page = run.do_page_text({"max_chars": 8000})
        except Exception:
            pass
        wall_s = round(time.monotonic() - started, 2)
        total_cost = round(metrics["decider_cost"] + metrics["text_cost"], 6)
        out: dict[str, Any] = {
            "ok": status == "done",
            "status": status,
            "decider_model": self.config.decider_model,
            "text_model": self.config.text_model,
            "vision": self.config.use_vision,
            "wall_s": wall_s,
            "steps": len(trace),
            "url": final_page.get("url", ""),
            "title": final_page.get("title", ""),
            "page_text": final_page.get("text", ""),
            "metrics": {
                **metrics,
                "decider_ms": round(metrics["decider_ms"], 1),
                "text_ms": round(metrics["text_ms"], 1),
                "browser_ms": round(metrics["browser_ms"], 1),
                "decider_cost": round(metrics["decider_cost"], 6),
                "text_cost": round(metrics["text_cost"], 6),
                "total_cost": total_cost,
                "reflex": dict(run.reflexes.totals),
            },
            "trace": trace,
        }
        if blocked:
            out["blocked"] = blocked
        if error:
            out["error"] = error
        return out
