"""Local fixture site for live tests and the A/B eval.

Serves deterministic pages that reproduce what costs browser agents turns on the real web:
consent banners (a known platform, generic, accept-only, inside shadow DOM, inside an iframe),
a slow-loading app, a bot-check wall and a real HTTP 404. Pages record what happened in
``window.consent`` so tests can check which button the reflex pressed.

    python evals/fixtures.py            # serve on http://127.0.0.1:8765 until Ctrl-C
"""

from __future__ import annotations

import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ARTICLE = (
    "<article><h1>Field notes on browser automation</h1>"
    + "".join(f"<p>Paragraph {i}: WebDriver BiDi lets one client drive Gecko and Chromium browsers over a "
              "two-way WebSocket, with events for navigation, network activity and console output.</p>"
              for i in range(1, 9))
    + "<p><a href='/next'>Next article</a> · <a href='/'>Home</a></p></article>"
)

_STYLE = """<style>
body{font-family:sans-serif;margin:0;padding:24px}
.bar{position:fixed;left:0;right:0;bottom:0;background:#222;color:#fff;padding:18px;z-index:9999}
.bar button{margin-right:8px}
.modal{position:fixed;inset:0;background:rgba(0,0,0,.5);display:flex;align-items:center;justify-content:center;z-index:9999}
.modal>div{background:#fff;padding:24px;max-width:420px}
</style>"""

_RECORD = "<script>function done(v){window.consent=v;document.querySelectorAll('[data-banner]').forEach(e=>e.remove());}</script>"


def _page(title: str, body: str, head: str = "") -> str:
    return f"<!doctype html><html><head><meta charset=utf-8><title>{title}</title>{_STYLE}{head}</head><body>{body}</body></html>"


PAGES = {
    "/": _page("Fixture home", ARTICLE),
    "/next": _page("Next article", ARTICLE.replace("Field notes", "More field notes")),
    "/cookie/onetrust": _page("News site", ARTICLE + _RECORD + """
      <div id="onetrust-consent-sdk"><div id="onetrust-banner-sdk" class="bar" data-banner>
        We and our partners use cookies to personalise content and ads.
        <button id="onetrust-accept-btn-handler" onclick="done('accepted')">Accept All Cookies</button>
        <button id="onetrust-reject-all-handler" onclick="done('rejected')">Reject All</button>
        <button onclick="done('settings')">Cookies Settings</button>
      </div></div>"""),
    "/cookie/generic": _page("Recipe blog", ARTICLE + _RECORD + """
      <div class="modal" data-banner role="dialog" aria-modal="true"><div>
        <h2>Your privacy</h2><p>We use cookies to improve your experience and measure traffic.</p>
        <button onclick="done('accepted')">Accept all</button>
        <button onclick="done('rejected')">Only necessary</button>
      </div></div>"""),
    "/cookie/accept-only": _page("Forum", ARTICLE + _RECORD + """
      <div class="bar" data-banner>This site uses cookies. <button onclick="done('accepted')">Got it</button></div>"""),
    "/cookie/shadow": _page("Shop", ARTICLE + _RECORD + """
      <consent-box data-banner></consent-box>
      <script>
        customElements.define('consent-box', class extends HTMLElement {
          connectedCallback() {
            const root = this.attachShadow({mode: 'open'});
            root.innerHTML = `<style>.bar{position:fixed;left:0;right:0;bottom:0;background:#033;color:#fff;padding:18px}</style>
              <div class="bar">We use cookies for analytics and personalised advertising.
              <button id="a">Accept all</button><button id="r">Reject all</button></div>`;
            root.getElementById('a').onclick = () => done('accepted');
            root.getElementById('r').onclick = () => done('rejected');
          }
        });
      </script>"""),
    "/cookie/iframe": _page("Magazine", ARTICLE + _RECORD + """
      <iframe data-banner src="/consent/frame" title="Privacy" style="position:fixed;left:0;right:0;bottom:0;width:100%;height:140px;border:0;z-index:9999"></iframe>
      <script>addEventListener('message', (e) => { if (e.data && e.data.consent) done(e.data.consent); });</script>"""),
    "/consent/frame": _page("Consent", """
      <div style="background:#eee;padding:16px">We value your privacy. We and our partners store cookies.
        <button onclick="parent.postMessage({consent:'accepted'},'*')">Accept</button>
        <button onclick="parent.postMessage({consent:'rejected'},'*')">Reject all</button></div>"""),
    "/slow": _page("Dashboard", """
      <div id="app"><div class="spinner" style="width:40px;height:40px;border:4px solid #ccc;border-top-color:#333;border-radius:50%"></div>
      <p>Loading…</p></div>
      <script>setTimeout(() => { document.getElementById('app').innerHTML = `""" + ARTICLE.replace("`", "") + """`; }, 2000);</script>"""),
    # Rules are unsure here on purpose: consent wording but no recognisable reject/accept/close buttons.
    "/cookie/unclear": _page("Travel guide", ARTICLE + _RECORD + """
      <div class="bar" data-banner>We and our partners use cookies to measure audiences.
        <button onclick="done('continued')">Continue</button>
        <button onclick="done('preferences')">Preferences</button></div>"""),
    # A spinner stays visible on a page whose content is already there (rules: unsure).
    "/busy-but-ready": _page("Live blog", ARTICLE + """
      <div class="loading-indicator" style="position:fixed;top:8px;right:8px;width:24px;height:24px;border:3px solid #999;border-radius:50%"></div>"""),
    # Consent wall: the article stays hidden until a choice is made (common on news sites).
    "/cookie/wall": _page("Daily Ledger", """
      <div id="content" style="display:none">""" + ARTICLE.replace("Field notes on browser automation",
                                                                  "Council approves riverside park") + """</div>
      <div class="modal" data-banner role="dialog" aria-modal="true"><div>
        <h2>Before you continue</h2>
        <p>We and 214 partners use cookies and similar technologies to store and access information on your device.</p>
        <button onclick="choose('accepted')">Accept all</button>
        <button onclick="choose('rejected')">Reject all</button>
      </div></div>
      <script>function choose(v){window.consent=v;document.querySelector('[data-banner]').remove();
        document.getElementById('content').style.display='block';}</script>"""),
    # German consent wall whose wording avoids every keyword the rules know ("cookie", "consent",
    # "Datenschutz"...): a known gap of the rules, kept to measure what an unrecognised banner costs.
    "/cookie/unlabelled": _page("Stadtanzeiger", """
      <div id="content" style="display:none">""" + ARTICLE.replace("Field notes on browser automation",
                                                                  "Stadtrat beschließt neuen Uferpark") + """</div>
      <div class="modal" data-banner role="dialog" aria-modal="true"><div>
        <h2>Willkommen beim Stadtanzeiger</h2>
        <p>Wir und unsere 186 Partner speichern Kennungen auf Ihrem Gerät und verarbeiten Nutzungsdaten,
           um Inhalte und Werbung zu personalisieren und Reichweite zu messen.</p>
        <button onclick="choose('accepted')">Alle akzeptieren</button>
        <button onclick="choose('rejected')">Alle ablehnen</button>
      </div></div>
      <script>function choose(v){window.consent=v;document.querySelector('[data-banner]').remove();
        document.getElementById('content').style.display='block';}</script>"""),
    # Search whose results page renders after 2.5 s behind a spinner (typical client-side app).
    "/search": _page("Docs search", """
      <h1>Search the docs</h1>
      <form action="/results" method="get"><input name="q" aria-label="Search docs" placeholder="Search docs">
        <button type="submit">Search</button></form>"""),
    "/results": _page("Results", """
      <div id="app"><div class="spinner" style="width:40px;height:40px;border:4px solid #ccc;border-top-color:#333;border-radius:50%"></div><p>Loading…</p></div>
      <script>setTimeout(() => {
        const q = new URLSearchParams(location.search).get('q') || '';
        document.getElementById('app').innerHTML = '<h1>Results for ' + q.replace(/[<>&]/g, '') + '</h1><ol>' +
          ['Getting started with WebDriver BiDi', 'Navigating and waiting for loads', 'Handling user prompts',
           'Locating elements', 'Capturing screenshots'].map(t => '<li><a href="/">' + t + '</a> ' +
          'A guide page with examples, edge cases and links to the specification.</li>').join('') + '</ol>';
      }, 2500);</script>"""),
    "/blocked": _page("Just a moment...", """
      <h1>Checking your browser before accessing the site.</h1>
      <p>This process is automatic. Please verify you are human to continue.</p>"""),
}

NOT_FOUND = _page("404 Not Found", "<h1>Page not found</h1><p>The page you requested does not exist.</p>")


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        body = PAGES.get(path)
        status = 200 if body is not None else 404
        data = (body or NOT_FOUND).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)


class FixtureServer:
    """``with FixtureServer() as base: ...`` serves the pages on a free port."""

    def __init__(self, port: int = 0):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def __enter__(self) -> str:
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self.base

    def __exit__(self, *exc) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    server = FixtureServer(port)
    print(f"fixtures on {server.base}: " + ", ".join(PAGES))
    try:
        server.httpd.serve_forever()
    except KeyboardInterrupt:
        pass
