"""JavaScript run inside the page by the bidi_exec helpers.

These run in an isolated sandbox realm (``script.callFunction`` with ``sandbox``), so the page
can't see or tamper with them, and they never add globals to the page.
"""

PAGE_TEXT = r"""
(maxChars) => {
  const clean = (s) => s.replace(/[ \t ]+/g, ' ').replace(/ *\n */g, '\n').replace(/\n{3,}/g, '\n\n').trim();
  const text = document.body ? clean(document.body.innerText || '') : '';
  return {
    title: document.title,
    url: location.href,
    text: text.length > maxChars ? text.slice(0, maxChars) : text,
    total_chars: text.length,
    truncated: text.length > maxChars,
  };
}
"""

# Returns {items: [...descriptions], nodes: [...elements], total}. ``nodes`` come back as BiDi
# node references (sharedId) that click/fill use later; ``items`` is what the model sees.
_INTERACTIVE_SELECTOR = ",".join([
    "a[href]", "button", "input:not([type=hidden])", "textarea", "select", "summary",
    "[role=button]", "[role=link]", "[role=checkbox]", "[role=radio]", "[role=switch]", "[role=tab]",
    "[role=menuitem]", "[role=option]", "[role=combobox]", "[role=textbox]", "[role=searchbox]",
    '[contenteditable=""]', "[contenteditable=true]", "[onclick]",
])

_DOM_HELPERS = r"""
  const squash = (s, n) => {
    s = String(s || '').replace(/\s+/g, ' ').trim();
    return s.length > n ? s.slice(0, n - 1) + '…' : s;
  };
  const isVisible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) return false;
    const cs = getComputedStyle(el);
    return cs.visibility !== 'hidden' && cs.display !== 'none' && Number(cs.opacity) !== 0;
  };
  const walkRoots = (root, visit) => {
    visit(root);
    for (const host of root.querySelectorAll('*')) {
      if (host.shadowRoot) walkRoots(host.shadowRoot, visit);
    }
  };
"""

INTERACTIVE_ELEMENTS = r"""
(maxItems, filter) => {
  const SEL = '__SEL__';
__HELPERS__
  const found = [];
  const seen = new Set();
  walkRoots(document, (root) => {
    for (const el of root.querySelectorAll(SEL)) {
      if (!seen.has(el)) { seen.add(el); found.push(el); }
    }
  });

  const roleOf = (el) => {
    const explicit = el.getAttribute('role');
    if (explicit) return explicit.split(' ')[0];
    const tag = el.tagName.toLowerCase();
    if (tag === 'a') return 'link';
    if (tag === 'button' || tag === 'summary') return 'button';
    if (tag === 'select') return 'combobox';
    if (tag === 'textarea') return 'textbox';
    if (tag === 'input') {
      const t = (el.getAttribute('type') || 'text').toLowerCase();
      if (['checkbox', 'radio', 'range', 'file', 'color'].includes(t)) return t;
      if (['submit', 'button', 'reset', 'image'].includes(t)) return 'button';
      if (t === 'search') return 'searchbox';
      return 'textbox';
    }
    if (el.isContentEditable) return 'textbox';
    return 'clickable';
  };
  const nameOf = (el) => {
    const aria = el.getAttribute('aria-label');
    if (aria && aria.trim()) return aria;
    const by = el.getAttribute('aria-labelledby');
    if (by) {
      const root = el.getRootNode ? el.getRootNode() : document;
      const byId = (id) => (root && root.getElementById && root.getElementById(id)) || document.getElementById(id) || {};
      const t = by.split(/\s+/).map((id) => byId(id).innerText || '').join(' ').trim();
      if (t) return t;
    }
    if (el.labels && el.labels.length) {
      const t = Array.from(el.labels).map((l) => l.innerText).join(' ').trim();
      if (t) return t;
    }
    const inner = (el.innerText || '').trim();
    if (inner) return inner;
    const img = el.querySelector && el.querySelector('img[alt]');
    return el.getAttribute('placeholder') || el.getAttribute('title') || el.getAttribute('alt')
      || (img && img.alt) || el.getAttribute('name')
      || (['submit', 'button', 'reset'].includes((el.type || '').toLowerCase()) ? el.value : '') || '';
  };

  const vh = innerHeight, vw = innerWidth;
  const rows = [];
  for (const el of found) {
    if (!isVisible(el)) continue;
    const r = el.getBoundingClientRect();
    const inView = r.bottom > 0 && r.right > 0 && r.top < vh && r.left < vw;
    rows.push({ el, r, inView });
  }
  rows.sort((a, b) => (a.inView === b.inView ? 0 : a.inView ? -1 : 1));

  const needle = String(filter || '').toLowerCase();
  const items = [];
  const nodes = [];
  for (const { el, inView } of rows) {
    const role = roleOf(el);
    const name = squash(nameOf(el), 80);
    let line = `${role} "${name}"`;
    if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') {
      const t = (el.getAttribute('type') || '').toLowerCase();
      if (t && !['text', 'submit', 'button', 'checkbox', 'radio'].includes(t)) line += ` type=${t}`;
      if (t !== 'password' && el.value && !['submit', 'button', 'reset'].includes(t)) {
        line += ` value="${squash(el.value, 40)}"`;
      }
    }
    if (el.tagName === 'SELECT' && el.selectedOptions && el.selectedOptions[0]) {
      line += ` selected="${squash(el.selectedOptions[0].text, 40)}"`;
    }
    if (role === 'checkbox' || role === 'radio' || role === 'switch') {
      const on = el.checked !== undefined ? el.checked : el.getAttribute('aria-checked') === 'true';
      line += on ? ' [checked]' : ' [unchecked]';
    }
    if (el.disabled || el.getAttribute('aria-disabled') === 'true') line += ' [disabled]';
    if (el.tagName === 'A') {
      let href = el.getAttribute('href') || '';
      try {
        const u = new URL(href, location.href);
        href = u.origin === location.origin ? u.pathname + u.search + u.hash : u.href;
      } catch (e) {}
      if (href && href !== '#') line += ` -> ${squash(href, 80)}`;
    }
    if (!inView) line += ' (offscreen)';
    if (needle && !line.toLowerCase().includes(needle)) continue;
    items.push(line);
    nodes.push(el);
    if (items.length >= maxItems) break;
  }
  return { items, nodes, total: rows.length };
}
""".replace("__SEL__", _INTERACTIVE_SELECTOR).replace("__HELPERS__", _DOM_HELPERS)

# "text:" targets. Gecko does not implement BiDi's innerText locator yet, so match here:
# interactive elements first (exact label, then partial), else the deepest visible element
# whose text contains the needle. Walks open shadow roots. Returns a node or null.
FIND_BY_TEXT = r"""
(needle) => {
  const SEL = '__SEL__';
__HELPERS__
  const want = String(needle).replace(/\s+/g, ' ').trim().toLowerCase();
  const all = [];
  walkRoots(document, (root) => {
    for (const el of root.querySelectorAll('*')) all.push(el);
  });
  const label = (el) => (el.getAttribute('aria-label') || el.innerText || el.value
    || el.getAttribute('placeholder') || el.getAttribute('title') || '').replace(/\s+/g, ' ').trim().toLowerCase();
  const interactive = all.filter((el) => el.matches(SEL) && isVisible(el));
  for (const match of [(t) => t === want, (t) => t.includes(want)]) {
    const hit = interactive.find((el) => match(label(el)));
    if (hit) return hit;
  }
  let best = null;
  for (const el of all) {
    if (!(el.innerText || '').toLowerCase().includes(want) || !isVisible(el)) continue;
    if (!best || best.contains(el)) best = el;
  }
  return best;
}
""".replace("__SEL__", _INTERACTIVE_SELECTOR).replace("__HELPERS__", _DOM_HELPERS)

PREPARE_FILL = r"""
(el, clearOnly) => {
  el.scrollIntoView({ block: 'center', inline: 'center' });
  if (el.tagName === 'SELECT') return 'select';
  const NON_TEXT = new Set(['checkbox', 'radio', 'button', 'submit', 'reset', 'image', 'file', 'range', 'color', 'hidden']);
  if (el.tagName === 'INPUT' && NON_TEXT.has((el.getAttribute('type') || 'text').toLowerCase())) {
    return 'not-editable';
  }
  el.focus();
  if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') {
    // Native setter + input event so framework-controlled inputs (React, Vue) see the clear.
    const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
    if (setter) setter.call(el, '');
    else el.value = '';
    el.dispatchEvent(new Event('input', { bubbles: true }));
    if (clearOnly) el.dispatchEvent(new Event('change', { bubbles: true }));
  } else if (el.isContentEditable) {
    if (clearOnly) {
      el.textContent = '';
      el.dispatchEvent(new Event('input', { bubbles: true }));
    } else {
      const range = document.createRange();
      range.selectNodeContents(el);
      const sel = getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
    }
  } else {
    return 'not-editable';
  }
  const active = document.activeElement;
  return active === el || el.contains(active) || (el.getRootNode() && el.getRootNode().activeElement === el)
    ? 'ok' : 'no-focus';
}
"""

READ_VALUE = r"""
(el) => {
  const secret = (el.getAttribute('type') || '').toLowerCase() === 'password';
  const v = el.isContentEditable ? el.innerText : el.value;
  return { length: String(v || '').length, value: secret ? null : String(v || '').slice(0, 80) };
}
"""

SELECT_OPTION = r"""
(el, wanted) => {
  if (el.tagName !== 'SELECT') return { ok: false, error: 'target is not a <select>' };
  const opts = Array.from(el.options);
  const lc = String(wanted).trim().toLowerCase();
  const opt = opts.find((o) => o.value === wanted)
    || opts.find((o) => o.text.trim().toLowerCase() === lc)
    || opts.find((o) => o.text.toLowerCase().includes(lc));
  if (!opt) return { ok: false, error: 'no matching option', options: opts.slice(0, 25).map((o) => o.text.trim()) };
  el.value = opt.value;
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
  return { ok: true, selected: opt.text.trim() };
}
"""

JS_CLICK = r"""
(el) => { el.scrollIntoView({ block: 'center', inline: 'center' }); el.click(); return true; }
"""

SCROLL = r"""
(direction) => {
  const step = Math.round(innerHeight * 0.85);
  const doc = document.scrollingElement || document.documentElement;
  if (direction === 'top') scrollTo(0, 0);
  else if (direction === 'bottom') scrollTo(0, doc.scrollHeight);
  else scrollBy(0, direction === 'up' ? -step : step);
  return { y: Math.round(scrollY), height: doc.scrollHeight, viewport: innerHeight,
           at_bottom: Math.ceil(scrollY + innerHeight) >= doc.scrollHeight };
}
"""

HAS_TEXT = r"""(needle) => !!document.body && document.body.innerText.toLowerCase().includes(String(needle).toLowerCase())"""

HAS_SELECTOR = r"""(sel) => !!document.querySelector(sel)"""

TITLE = r"""() => ({ title: document.title, url: location.href, visible: document.visibilityState === 'visible' })"""
