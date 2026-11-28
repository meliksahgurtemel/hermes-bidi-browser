"""Browser reflexes: routine checks bidi_exec handles locally instead of spending an LLM turn.

After a navigation (and, more lightly, after a click or key press) the step runner asks:

1. Is a cookie/consent banner in the way?  -> dismiss it (reject first, never accept by default)
2. Is the page still loading?              -> wait and re-check instead of returning a half page
3. Is it a CAPTCHA, bot wall or error page? -> stop the batch and say so plainly

Every question is answered by deterministic rules first (known consent platforms, CAPTCHA
iframes, HTTP status, spinners). Rules answer True, False or None (unsure). Only unsure answers
go to the optional local decision model (``decider.py``), so the model costs nothing on pages the
rules already understand. Modes: ``off``, ``rules``, ``decider`` (rules + model).
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

try:
    from . import decider as dm
except ImportError:  # imported directly (tests, scripts)
    import decider as dm  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

OFF, RULES, DECIDER = "off", "rules", "decider"
MODES = (OFF, RULES, DECIDER)
COOKIE_P = 0.75
CAPTCHA_P = 0.75
STATE_P = 0.6
POLL_S = 0.5
MAX_DECIDER_CALLS_PER_CHECK = 3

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
  const REJECT_RE = /^(reject|decline|deny|refuse|disagree)( all)?( cookies)?$|reject all|decline all|deny all|refuse all|reject (optional|non-essential|additional)|only (strictly )?(necessary|essential|required)|(necessary|essential|required) (cookies )?only|use (only )?necessary|continue without (accepting|agreeing|consent)|do not (accept|consent)|don'?t (accept|agree)|alle ablehnen|^ablehnen$|nur (notwendige|erforderliche|essenzielle)|tout refuser|^refuser$|continuer sans accepter|rechazar( todo| todas)?|rifiuta( tutto)?|alles weigeren|^weigeren$|odrzuć|recusar|reddet|tümünü reddet|zorunlu (olanlar|çerezler)/i;
  const ACCEPT_RE = /^(ok|okay|got it|i understand|i agree|agree|yes)$|^yes,? i (agree|accept)|agree to all|(agree|accept) and (close|continue)|accept|allow (all|cookies)|agree (and|&) (close|continue)|alle akzeptieren|akzeptieren|zustimmen|tout accepter|^accepter$|aceptar|accetta|akkoord|zaakceptuj|aceitar|kabul/i;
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
  out.text_head = text.slice(0, 1200);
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
    .filter((s) => /sp_message|privacy-mgmt|consent|cmp|truste|trustarc|cookielaw|quantcast/i.test(s)).slice(0, 3);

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
  const ERR = /\b(404|page not found|not found|403|forbidden|access denied|500 internal server error|internal server error|502 bad gateway|bad gateway|503|service unavailable|this page (isn'?t|is not) available|sayfa bulunamadı)\b/i;
  out.error_phrase = ((document.title + ' | ' + out.h1).match(ERR) || [])[0] || '';

  // a few visible controls, for the decision model
  out.controls = q('a[href], button, input:not([type=hidden]), select, textarea, [role="button"]').filter(vis).slice(0, 20)
    .map((el) => (el.tagName.toLowerCase() === 'a' ? 'link' : el.tagName.toLowerCase()) + ' "' + label(el) + '"');
  return out;
}
"""

# Finds the button to press for the current cookie banner under ``policy`` ("reject" or "accept").
# Returns {node, label, kind} or {node: null, available: [...kinds]}.
FIND_CONSENT_BUTTON = r"""
(policy, anyOverlay) => {
""" + _SHARED_JS + r"""
  // anyOverlay: the decision model confirmed a banner whose wording the rules don't know
  // (another language, unusual phrasing), so search every overlay, not only consent-worded ones.
  const order = policy === 'accept' ? ['accept', 'reject', 'close'] : ['reject', 'close'];
  const candidates = [];
  for (const [name, container, reject, accept] of CMPS) {
    if (!q(container).some(vis)) continue;
    for (const el of q(reject).filter(vis)) candidates.push({ el, kind: 'reject', src: 'cmp:' + name });
    for (const el of q(accept).filter(vis)) candidates.push({ el, kind: 'accept', src: 'cmp:' + name });
  }
  const scopes = overlays().filter((o) => anyOverlay || CONSENT_RE.test(textOf(o)));
  if (!scopes.length && CONSENT_RE.test((document.body && document.body.innerText || '').slice(0, 3000))) scopes.push(document.body);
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

    captcha = sig.get("captcha") or {}
    strong = captcha.get("phrase") or (captcha.get("frames") or captcha.get("widgets")) and text_len < 1500
    if strong:
        v.captcha = True
        v.detail["captcha"] = captcha.get("phrase") or "captcha widget"
    elif captcha.get("frames") or captcha.get("widgets"):
        v.captcha = None  # a widget on a content-rich page: maybe just a form's challenge
        v.detail["captcha"] = "captcha widget on a full page"

    status = int(sig.get("status") or 0)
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


# ─── decision model ──────────────────────────────────────────────────────────

QUESTIONS = {
    "cookie_banner": dm.noul("Is a cookie, privacy or consent banner or dialog shown on this page?"),
    "captcha": dm.noul("Is this page a CAPTCHA, bot check or 'verify you are human' challenge that blocks it?"),
    "page_state": dm.choice("What state is this web page in?", {
        "ready": "The page's main content has loaded and is usable",
        "still_loading": "Still loading: spinners, skeleton placeholders or 'loading' text instead of content",
        "blocked": "An error, 'not found', access-denied or CAPTCHA page blocks the content",
    }),
}


STATE_TEXT_CHARS = 400   # measured on an M3: ~1.2 ms per input token, so the state stays ~300-450 tokens
STATE_CONTROLS = 8


_QUESTION_FOR = {"cookie": "cookie_banner", "captcha": "captcha", "loading": "page_state"}


def questions_for(verdict: "Verdict") -> dict:
    """Only ask what the rules could not answer: every question adds input tokens (and latency)."""
    names = {_QUESTION_FOR[n] for n in verdict.unsure} or set(QUESTIONS)
    return {name: QUESTIONS[name] for name in QUESTIONS if name in names}


def decider_state(sig: dict) -> str:
    """Compact text description of the page (a few hundred tokens) for the decision model."""
    lines = [f"URL: {_host_path(sig.get('url'))}", f"Title: {sig.get('title', '')[:150]}",
             f"Load state: {sig.get('ready')}" + (f", HTTP {sig['status']}" if sig.get("status") else "")]
    if sig.get("h1"):
        lines.append(f"Main heading: {sig['h1']}")
    consent = sig.get("consent")
    if consent:
        lines.append(f"Overlay ({consent.get('kind')}): {consent.get('text', '')[:250]}")
    for o in (sig.get("overlays") or [])[:2]:
        if o.get("text"):
            lines.append(f"Overlay covering {o.get('area')}% of the screen: {o.get('text', '')[:160]}")
    load = sig.get("loading") or {}
    if load.get("spinners") or load.get("skeletons"):
        lines.append(f"Visible spinners: {load.get('spinners', 0)}, skeleton placeholders: {load.get('skeletons', 0)}")
    if sig.get("controls"):
        lines.append("Visible controls: " + "; ".join(sig["controls"][:STATE_CONTROLS]))
    lines.append(f"Page text ({sig.get('text_len', 0)} chars total), start: "
                 f"{str(sig.get('text_head', ''))[:STATE_TEXT_CHARS]}")
    return "\n".join(lines)


def merge(v: Verdict, d: Optional[dm.Decision]) -> Verdict:
    """Fill the rules' unsure answers from the model; the rules' firm answers always win."""
    if d is None or not d.ok:
        for name in v.unsure:
            setattr(v, name, False)  # no model: treat "unsure" as "no", like the rules-only mode
        return v
    label, p_state = d.choice("page_state")
    if v.cookie is None:
        v.cookie = (d.p("cookie_banner") or 0.0) >= COOKIE_P
    if v.captcha is None:
        v.captcha = (d.p("captcha") or 0.0) >= CAPTCHA_P
    if v.loading is None:
        v.loading = label == "still_loading" and p_state >= STATE_P
    if not v.error and label == "blocked" and p_state >= 0.85 and not v.captcha:
        v.error = True
        v.detail["error"] = f"decider: blocked ({p_state:.2f})"
    return v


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


def _host_path(url: Any) -> str:
    if not isinstance(url, str):
        return ""
    if url.startswith("data:"):
        return "data:…"
    parts = urllib.parse.urlsplit(url)
    return (parts.netloc + parts.path)[:150]


def host(url: Any) -> str:
    return urllib.parse.urlsplit(url).netloc if isinstance(url, str) and "://" in url else ""


def now_ms() -> float:
    return time.perf_counter() * 1000
