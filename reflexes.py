"""Browser reflexes: routine checks bidi_exec handles locally instead of spending an LLM turn.

After a navigation (and, more lightly, after a click or key press) the step runner asks:

1. Is a cookie/consent banner in the way?  -> dismiss it (reject first, never accept by default)
2. Is the page still loading?              -> wait and re-check instead of returning a half page
3. Is it a CAPTCHA, bot wall or error page? -> stop the batch and say so plainly

Every question is answered by deterministic rules (known consent platforms, CAPTCHA iframes,
HTTP status, spinners). The rules answer True, False or None (unsure); unsure counts as "no", so
the reflex only acts on what it recognises. Modes: ``on`` (default) and ``off``.

A local decision model for the unsure cases was built and measured (see the
``experiment/decider`` branch); it changed an outcome too rarely to justify its setup cost.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

ON, OFF = "on", "off"
MODES = (ON, OFF)
POLL_S = 0.5
CONSENT_FRAME_PATTERN = r"sp_message|privacy-mgmt|consent|cmp|truste|trustarc|cookielaw|quantcast"

# ─── in-page scripts (run in the isolated sandbox) ───────────────────────────

_SHARED_JS = r"""
  const vw = innerWidth, vh = innerHeight;
  const roots = [document];
  for (let i = 0; i < roots.length; i++) {
    for (const el of roots[i].querySelectorAll('*')) if (el.shadowRoot) roots.push(el.shadowRoot);
  }
  const q = (sel) => { const out = []; for (const r of roots) { try { out.push(...r.querySelectorAll(sel)); } catch (e) {} } return out; };
  const vis = (el) => {
    if (!el || !el.getBoundingClientRect) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2 || r.bottom < 0 || r.right < 0 || r.top > vh || r.left > vw) return false;
    const cs = getComputedStyle(el);
    return cs.display !== 'none' && cs.visibility !== 'hidden' && Number(cs.opacity) > 0.05;
  };
  const squash = (s, n) => { s = String(s || '').replace(/\s+/g, ' ').trim(); return s.length > n ? s.slice(0, n) + '…' : s; };
  const label = (el) => squash(el.getAttribute('aria-label') || el.innerText || el.value || el.getAttribute('title') || '', 60);
  const CMPS = [
    ['onetrust', '#onetrust-banner-sdk, #onetrust-pc-sdk', '#onetrust-reject-all-handler, .ot-pc-refuse-all-handler', '#onetrust-accept-btn-handler'],
    ['cookiebot', '#CybotCookiebotDialog', '#CybotCookiebotDialogBodyButtonDecline, #CybotCookiebotDialogBodyLevelButtonLevelOptinDeclineAll', '#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll, #CybotCookiebotDialogBodyButtonAccept'],
    ['didomi', '#didomi-popup, #didomi-notice', '#didomi-notice-disagree-button, .didomi-continue-without-agreeing', '#didomi-notice-agree-button'],
    ['quantcast', '.qc-cmp2-container, #qc-cmp2-ui', '.qc-cmp2-summary-buttons button[mode="secondary"]', '.qc-cmp2-summary-buttons button[mode="primary"]'],
    ['usercentrics', '#usercentrics-root, #usercentrics-cmp-ui, [data-testid="uc-banner-content"]', '[data-testid="uc-deny-all-button"]', '[data-testid="uc-accept-all-button"]'],
    ['cookieyes', '.cky-consent-container', '.cky-btn-reject', '.cky-btn-accept'],
    ['complianz', '.cmplz-cookiebanner', '.cmplz-deny', '.cmplz-accept'],
    ['osano', '.osano-cm-window, .osano-cm-dialog', '.osano-cm-denyAll, .osano-cm-deny', '.osano-cm-accept-all, .osano-cm-accept'],
    ['iubenda', '#iubenda-cs-banner', '.iubenda-cs-reject-btn', '.iubenda-cs-accept-btn'],
    ['klaro', '.klaro .cookie-notice, .klaro .cookie-modal', '.cn-decline, .cm-btn-decline', '.cm-btn-accept-all, .cm-btn-success'],
    ['trustarc', '#truste-consent-track, #truste-consent-content', '#truste-consent-required', '#truste-consent-button'],
    ['borlabs', '#BorlabsCookieBox', '._brlbs-refuse-btn a, ._brlbs-refuse', '._brlbs-btn-accept-all'],
    ['termly', '[data-tid="banner-decline"]', '[data-tid="banner-decline"]', '[data-tid="banner-accept"]'],
    ['funding-choices', '.fc-consent-root', '.fc-cta-do-not-consent', '.fc-cta-consent'],
    ['consentmanager', '#cmpbox', '.cmpboxbtnno', '.cmpboxbtnyes'],
  ];
  const CONSENT_RE = /\b(cookies?|consent|gdpr|ccpa|privacy|tracking|personali[sz]ed ads|çerez|datenschutz|confidentialité|privacidad|privacy-instellingen)\b/i;
  const REJECT_RE = /^(reject|decline|deny|refuse|disagree)( all)?( cookies)?$|reject all|decline all|deny all|refuse all|reject (optional|non-essential|additional)|(accept )?(only )?(strictly )?(necessary|essential|required)( cookies)?$|(necessary|essential|required) (cookies )?only|use (only )?necessary|continue without (accepting|agreeing|consent)|do not (accept|consent)|don'?t (accept|agree)|alle ablehnen|^ablehnen$|nur (notwendige|erforderliche|essenzielle)|tout refuser|^refuser$|continuer sans accepter|rechazar( todo| todas)?|rifiuta( tutto)?|alles weigeren|^weigeren$|odrzuć|recusar|reddet|tümünü reddet|zorunlu (olanlar|çerezler)/i;
  const ACCEPT_RE = /^(ok|okay|got it|i understand|i agree|agree|yes)$|^yes,? i (agree|accept)|agree to all|(agree|accept) and (close|continue)|\baccept\b|allow (all|cookies)|agree (and|&) (close|continue)|alle akzeptieren|akzeptieren|zustimmen|tout accepter|^accepter$|aceptar|accetta|akkoord|zaakceptuj|aceitar|kabul/i;
  const CLOSE_RE = /^(close|dismiss|×|✕|✖|x|no,? thanks|not now|maybe later|kapat|schließen|fermer|cerrar|chiudi)$/i;
  const CONTROLS = 'button, a, [role="button"], input[type="button"], input[type="submit"]';
  const classify = (el) => {
    const t = label(el);
    const aria = (el.getAttribute('aria-label') || '').toLowerCase();
    if (REJECT_RE.test(t)) return 'reject';
    if (CLOSE_RE.test(t) || /\b(close|dismiss)\b/.test(aria)) return 'close';
    if (ACCEPT_RE.test(t)) return 'accept';
    return null;
  };
  const controlsIn = (root) => {
    const found = [...root.querySelectorAll(CONTROLS)];
    if (root.shadowRoot) found.push(...root.shadowRoot.querySelectorAll(CONTROLS));
    return found.filter(vis);
  };
  // Overlays: the outermost fixed/sticky/dialog ancestor under a few probe points.
  const overlays = () => {
    const points = [[vw / 2, vh - 15], [vw / 2, vh - 70], [vw / 2, vh - 150], [vw / 2, vh / 2],
                    [vw / 2, 70], [60, vh - 40], [vw - 60, vh - 40]];
    const found = new Set();
    const hitsAt = (x, y) => {  // document hits retarget to shadow hosts; drill into open shadow roots
      const out = [];
      const seen = new Set();
      const visit = (root) => {
        for (const h of root.elementsFromPoint(x, y)) {
          if (seen.has(h)) continue;
          seen.add(h);
          out.push(h);
          if (h.shadowRoot && h.shadowRoot.elementsFromPoint) visit(h.shadowRoot);
        }
      };
      visit(document);
      return out;
    };
    for (const [x, y] of points) {
      for (const hit of hitsAt(x, y)) {
        let top = null;
        for (let el = hit; el && el !== document.body && el !== document.documentElement; el = el.parentElement || (el.getRootNode() && el.getRootNode().host)) {
          const cs = getComputedStyle(el);
          if (cs.position === 'fixed' || cs.position === 'sticky' || el.getAttribute('role') === 'dialog'
              || el.getAttribute('aria-modal') === 'true' || el.tagName === 'DIALOG') top = el;
        }
        if (top) found.add(top);
      }
    }
    return [...found].filter(vis);
  };
  const textOf = (el) => squash((el.innerText || '') + ' ' + (el.shadowRoot ? el.shadowRoot.textContent || '' : ''), 400);
"""

PAGE_SIGNALS = r"""
() => {
""" + _SHARED_JS + r"""
  const out = { url: location.href, title: document.title, ready: document.readyState };
  try { const nav = performance.getEntriesByType('navigation')[0]; out.status = (nav && nav.responseStatus) || 0; } catch (e) { out.status = 0; }
  const body = document.body;
  const text = body ? squash(body.innerText || '', 100000) : '';
  out.text_len = text.length;
  const h1 = document.querySelector('h1');
  out.h1 = h1 ? squash(h1.innerText, 120) : '';

  // consent
  let consent = null;
  for (const [name, container, reject, accept] of CMPS) {
    const box = q(container).find(vis);
    if (box) {
      consent = { kind: 'cmp:' + name, text: textOf(box).slice(0, 300),
                  reject: q(reject).filter(vis).length, accept: q(accept).filter(vis).length, close: 0 };
      break;
    }
  }
  const overlayInfo = [];
  for (const el of overlays()) {
    const t = textOf(el);
    const kinds = { reject: 0, accept: 0, close: 0 };
    for (const c of controlsIn(el)) { const k = classify(c); if (k) kinds[k]++; }
    const r = el.getBoundingClientRect();
    overlayInfo.push({ consent: CONSENT_RE.test(t), text: t.slice(0, 300), area: Math.round(100 * r.width * r.height / (vw * vh)), ...kinds });
  }
  if (!consent) {
    const hit = overlayInfo.find((o) => o.consent);
    if (hit) consent = { kind: 'generic', text: hit.text, reject: hit.reject, accept: hit.accept, close: hit.close };
  }
  out.consent = consent;
  out.overlays = overlayInfo.filter((o) => !o.consent).slice(0, 3).map((o) => ({ text: o.text.slice(0, 160), area: o.area }));
  out.consent_frames = q('iframe').filter(vis).map((f) => f.src || '')
    .filter((s) => /__CONSENT_FRAME_PATTERN__/i.test(s)).slice(0, 3);

  // captcha
  const CAPTCHA_FRAME = /recaptcha\/(api2|enterprise)\/(anchor|bframe)|hcaptcha\.com|challenges\.cloudflare\.com|turnstile|arkoselabs|funcaptcha|geetest|captcha-delivery|perimeterx/i;
  const frames = q('iframe').filter(vis).filter((f) => CAPTCHA_FRAME.test(f.src || '') && !/size=invisible/.test(f.src || '')
    && !f.closest('.grecaptcha-badge'));
  const widgets = q('#px-captcha, .g-recaptcha:not([data-size="invisible"]), .h-captcha, .cf-turnstile, #challenge-form, #cf-challenge-running').filter(vis);
  const PHRASE = /verify you are (a )?human|are you (a )?(robot|human)|unusual traffic|checking (if the site connection is secure|your browser)|press (&|and) hold|complete the security check|i'?m not a robot|bot (check|detection|protection)|just a moment\.\.\.|attention required|access to this page has been denied|please (solve|complete) (the|this) (captcha|challenge)|robot olmadığınızı/i;
  const phrase = ((document.title + ' ' + text.slice(0, 2000)).match(PHRASE) || [])[0] || '';
  out.captcha = { frames: frames.length, widgets: widgets.length, phrase };

  // loading
  const spinners = q('[class*="spinner" i], [class*="loader" i], [class*="loading" i], [id*="loading" i], [aria-busy="true"], [role="progressbar"], progress').filter(vis);
  const skeletons = q('[class*="skeleton" i], [class*="shimmer" i], [class*="placeholder-glow" i]').filter(vis);
  out.loading = { spinners: Math.min(spinners.length, 50), skeletons: Math.min(skeletons.length, 50),
                  says_loading: /^(loading|please wait|one moment|yükleniyor|lädt|chargement|cargando)\b/i.test(text) };

  // errors
  const ERR_STRONG = /\b(404 not found|page not found|403 forbidden|500 internal server error|internal server error|502 bad gateway|bad gateway|503 service unavailable|service unavailable|this page (isn'?t|is not) available|sayfa bulunamadı)\b/i;
  const ERR_WEAK = /\b(404|not found|403|forbidden|access denied|503)\b/i;
  const errTarget = document.title + ' | ' + out.h1;
  out.error_phrase = (errTarget.match(ERR_STRONG) || [])[0] || '';
  if (!out.error_phrase && (out.status === 0 || out.status >= 400 || out.text_len < 1500)) {
    out.error_phrase = (errTarget.match(ERR_WEAK) || [])[0] || '';
  }

  return out;
}
""".replace("__CONSENT_FRAME_PATTERN__", CONSENT_FRAME_PATTERN)

# Finds the button to press for the current cookie banner under ``policy`` ("reject" or "accept").
# Returns {node, label, kind} or {node: null, available: [...kinds]}.
FIND_CONSENT_BUTTON = r"""
(policy, allowBodyFallback) => {
""" + _SHARED_JS + r"""
  const order = policy === 'accept' ? ['accept', 'reject', 'close'] : ['reject', 'close'];
  const candidates = [];
  for (const [name, container, reject, accept] of CMPS) {
    if (!q(container).some(vis)) continue;
    for (const el of q(reject).filter(vis)) candidates.push({ el, kind: 'reject', src: 'cmp:' + name });
    for (const el of q(accept).filter(vis)) candidates.push({ el, kind: 'accept', src: 'cmp:' + name });
  }
  const scopes = overlays().filter((o) => CONSENT_RE.test(textOf(o)));
  const inFrame = (() => { try { return window !== window.top; } catch (e) { return true; } })();
  const canUseBody = inFrame || (allowBodyFallback !== false && (document.body && (document.body.innerText || '').length < 4000));
  if (!scopes.length && canUseBody && CONSENT_RE.test((document.body && document.body.innerText || '').slice(0, 3000))) {
    scopes.push(document.body);
  }
  for (const scope of scopes) {
    for (const el of controlsIn(scope)) {
      const kind = classify(el);
      if (kind) candidates.push({ el, kind, src: scope === document.body ? 'page' : 'generic' });
    }
  }
  for (const kind of order) {
    const hit = candidates.find((c) => c.kind === kind);
    if (hit) return { node: hit.el, label: label(hit.el), kind, src: hit.src };
  }
  return { node: null, available: [...new Set(candidates.map((c) => c.kind))] };
}
"""


# ─── rules ───────────────────────────────────────────────────────────────────

@dataclass
class Verdict:
    cookie: Optional[bool] = False
    captcha: Optional[bool] = False
    loading: Optional[bool] = False
    error: bool = False
    detail: dict = field(default_factory=dict)

    @property
    def unsure(self) -> list[str]:
        return [n for n in ("cookie", "captcha", "loading") if getattr(self, n) is None]

    def as_dict(self) -> dict:
        return {"cookie": self.cookie, "captcha": self.captcha, "loading": self.loading, "error": self.error}


def judge(sig: dict) -> Verdict:
    """Deterministic verdicts from PAGE_SIGNALS output. None means "the rules can't tell"."""
    v = Verdict()
    text_len = int(sig.get("text_len") or 0)

    consent = sig.get("consent")
    if sig.get("consent_frames"):
        v.cookie = True
        v.detail["cookie"] = "consent iframe"
    elif consent:
        known = str(consent.get("kind", "")).startswith("cmp:")
        has_buttons = any(consent.get(k) for k in ("reject", "accept", "close"))
        v.cookie = True if (known or has_buttons) else None
        v.detail["cookie"] = consent.get("kind")
    elif any(o.get("area", 0) >= 8 for o in sig.get("overlays") or []):
        v.cookie = None  # a sizeable overlay without consent words: could be a consent wall in another language
        v.detail["cookie"] = "unlabelled overlay"

    status = int(sig.get("status") or 0)

    captcha = sig.get("captcha") or {}
    phrase = str(captcha.get("phrase") or "")
    strong_phrase = bool(phrase) and (
        text_len < 2500
        or status in (0, 403, 429, 503)
        or any(k in phrase.lower() for k in ("just a moment", "attention required", "checking your browser",
                                             "checking if the site connection is secure",
                                             "access to this page has been denied"))
    )
    strong = strong_phrase or (captcha.get("frames") or captcha.get("widgets")) and text_len < 1500
    if strong:
        v.captcha = True
        v.detail["captcha"] = phrase or "captcha widget"
    elif phrase or captcha.get("frames") or captcha.get("widgets"):
        v.captcha = None  # a widget or phrase on a content-rich page: maybe just a form or an article about bots
        v.detail["captcha"] = phrase or "captcha widget on a full page"

    if status >= 400 or sig.get("error_phrase"):
        v.error = True
        v.detail["error"] = f"HTTP {status}" if status >= 400 else sig["error_phrase"]

    load = sig.get("loading") or {}
    busy = (load.get("spinners") or 0) + (load.get("skeletons") or 0)
    ready = sig.get("ready")
    if ready == "loading" or load.get("says_loading"):
        v.loading = True
    elif (ready == "interactive" or busy) and text_len < 400:
        v.loading = True
    elif ready == "interactive" and text_len < 1500:
        # DOM parsed but the load event is still pending (slow third-party resources hold it back
        # on many news sites); with this much text it is usually usable already.
        v.loading = None
    elif busy or (text_len < 80 and not v.error and not v.captcha):
        v.loading = None  # spinner on a full page, or a nearly empty page an app may still be rendering
    if v.loading:
        v.detail["loading"] = f"{sig.get('ready')}, {busy} spinner/skeleton, {text_len} chars"
    return v


def resolve(v: Verdict) -> Verdict:
    """Unsure counts as "no": the reflex acts only on what the rules recognise."""
    for name in v.unsure:
        setattr(v, name, False)
    return v


# ─── runner ──────────────────────────────────────────────────────────────────

_FALLBACK_CLICK_JS = "(el) => { el.scrollIntoView({ block: 'center', inline: 'center' }); el.click(); return true; }"


@dataclass
class ReflexSettings:
    mode: str = ON
    cookie_policy: str = "reject"     # reject | accept | off
    loading_wait_s: float = 8.0


def _bidi_error_type() -> type[Exception]:
    """Resolve BiDiError lazily so reflexes.py stays importable without websockets installed."""
    try:
        from .bidi_client import BiDiError
        return BiDiError
    except ImportError:
        try:
            from bidi_client import BiDiError  # type: ignore[no-redef]
            return BiDiError
        except ImportError:
            return Exception


class ReflexRunner:
    """Runs post-action page checks (cookie banners, loading waits, bot walls) against a BiDi client."""

    def __init__(self, client: Any, settings: Optional[ReflexSettings] = None,
                 telemetry: Optional["Telemetry"] = None, sandbox: str = "hermes-bidi",
                 hermes_session: str = "", js_click: str = _FALLBACK_CLICK_JS):
        self.client = client
        self.settings = settings or ReflexSettings(mode=OFF)
        self.telemetry = telemetry or Telemetry(None)
        self.sandbox = sandbox
        self.hermes_session = hermes_session
        self._js_click = js_click
        self._bidi_err = _bidi_error_type()
        self.totals = {"checks": 0, "dismissed": 0, "waited_ms": 0, "blocked": 0}

    def check(self, ctx: str, trigger: str, navigated: bool, deadline: float, step_index: int = 0) -> dict:
        """Run the post-action checks. Returns extra step fields, only for things that happened."""
        s = self.settings
        if s.mode == OFF:
            return {}
        started = now_ms()
        record: dict = {"kind": "check", "ts": round(time.time(), 3), "session": self.hermes_session,
                        "step": step_index, "trigger": trigger, "navigated": navigated, "mode": s.mode}
        sig = self._signals(ctx)
        if sig is None:
            return {}
        record["host"] = host(sig.get("url"))
        raw_verdict = judge(sig)
        record["rules"] = raw_verdict.as_dict()
        verdict = self._apply_scope(raw_verdict, navigated)
        out: dict = {}

        if navigated and verdict.cookie and s.cookie_policy != "off":
            sig, verdict = self._dismiss_and_recheck(ctx, sig, verdict, navigated, deadline, record, out)

        waited = 0.0
        while verdict.loading and waited < s.loading_wait_s and deadline - time.monotonic() > 1.0:
            time.sleep(POLL_S)
            waited += POLL_S
            sig = self._signals(ctx) or sig
            fresh = judge(sig)
            if not navigated:
                fresh.cookie = False
            if fresh.loading is None:
                fresh.loading = True  # we started waiting on firm evidence; wait until the rules see content
            verdict = resolve(fresh)
        if waited:
            out["waited_ms"] = int(waited * 1000)
            if navigated and verdict.cookie and s.cookie_policy != "off" and "cookie_banner" not in out:
                sig, verdict = self._dismiss_and_recheck(ctx, sig, verdict, navigated, deadline, record, out)
        if verdict.loading:
            out["still_loading"] = True

        if verdict.captcha:
            out["blocked"] = {
                "kind": "captcha",
                "detail": verdict.detail.get("captcha", ""),
                "hint": "Leave this tab parked (do not steal focus). If you have independent work on "
                        "other sites, finish it in a new background tab first, then use the clarify "
                        "tool (or ask in your reply if clarify is unavailable) with this tab number "
                        "and URL so the user can solve it when ready.",
            }
        elif verdict.error:
            out["blocked"] = {"kind": "error", "detail": verdict.detail.get("error", "")}

        record.update({"final": verdict.as_dict(), "result": out, "total_ms": round(now_ms() - started, 1)})
        self.telemetry.write(record)
        self.totals["checks"] += 1
        self.totals["waited_ms"] += int(waited * 1000)
        self.totals["dismissed"] += int(str(out.get("cookie_banner", "")).startswith("dismissed"))
        self.totals["blocked"] += int("blocked" in out)
        return out

    def _signals(self, ctx: str) -> Optional[dict]:
        try:
            sig = self.client.call_function(ctx, PAGE_SIGNALS, [], sandbox=self.sandbox)
            return sig if isinstance(sig, dict) else None
        except self._bidi_err as exc:  # page mid-navigation or a dialog open: skip the reflex
            logger.debug("reflex signals failed: %s", exc)
            return None

    @staticmethod
    def _apply_scope(verdict: Verdict, navigated: bool) -> Verdict:
        if not navigated:
            verdict.cookie = False  # banners are handled after navigations only
        return resolve(verdict)

    def _dismiss_and_recheck(self, ctx: str, sig: dict, verdict: Verdict, navigated: bool,
                             deadline: float, record: dict, out: dict) -> tuple[dict, Verdict]:
        out["cookie_banner"] = self._dismiss(ctx, record, sig)
        if out["cookie_banner"].startswith("dismissed"):
            pause = min(0.3, max(0.0, deadline - time.monotonic()))
            if pause > 0:
                time.sleep(pause)
            sig = self._signals(ctx) or sig
            verdict = self._apply_scope(judge(sig), navigated)
            if verdict.cookie:
                out["cookie_banner"] += " (still visible)"
        return sig, verdict

    def _consent_iframes(self, ctx: str) -> list[str]:
        """Recursively collect matching consent iframes under ``ctx``."""
        matches: list[str] = []
        pattern = re.compile(CONSENT_FRAME_PATTERN, re.I)

        def walk(nodes: list[dict]) -> None:
            for frame in nodes or []:
                if pattern.search(frame.get("url") or ""):
                    matches.append(frame["context"])
                walk(frame.get("children") or [])

        try:
            for root in self.client.get_tree(max_depth=None, root=ctx) or []:
                walk(root.get("children") or [])
        except self._bidi_err:
            pass
        return matches

    def _dismiss(self, ctx: str, record: dict, sig: Optional[dict] = None) -> str:
        """Click the banner's reject (or, if allowed, accept) button, in the page or a consent iframe."""
        policy = self.settings.cookie_policy
        frames = self._consent_iframes(ctx)
        has_top_consent = bool((sig or {}).get("consent"))
        # When consent was detected only via an iframe, check matching iframes first and do not
        # fall back to document.body on the main page (which could click an unrelated Close button).
        targets: list[tuple[str, bool]] = []
        if frames and not has_top_consent:
            targets.extend((f, True) for f in frames)
            targets.append((ctx, False))
        else:
            targets.append((ctx, not frames))
            targets.extend((f, True) for f in frames)
        available: set = set()
        for target, allow_body in targets:
            try:
                hit = self.client.call_function(target, FIND_CONSENT_BUTTON, [policy, allow_body], sandbox=self.sandbox)
            except self._bidi_err:
                continue
            node = (hit or {}).get("node")
            if not node or not node.get("sharedId"):
                available.update((hit or {}).get("available") or [])
                continue
            try:
                self.client.click_node(target, node["sharedId"])
            except self._bidi_err:
                try:
                    self.client.call_function(target, self._js_click, [{"sharedId": node["sharedId"]}],
                                              sandbox=self.sandbox, user_activation=True)
                except self._bidi_err as exc:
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


# ─── telemetry ───────────────────────────────────────────────────────────────

class Telemetry:
    """Append-only JSONL log of every reflex check, for evals/run_eval.py."""

    def __init__(self, path: Optional[Path]):
        self.path = path
        self._lock = threading.Lock()

    def write(self, record: dict) -> None:
        if self.path is None:
            return
        try:
            line = json.dumps(record, ensure_ascii=False, default=str)
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
        except Exception:
            logger.debug("telemetry write failed", exc_info=True)


def host(url: Any) -> str:
    return urllib.parse.urlsplit(url).netloc if isinstance(url, str) and "://" in url else ""


def now_ms() -> float:
    return time.perf_counter() * 1000
