"""Live end-to-end tests of bidi_exec against a running Gecko browser.

Skipped unless BIDI_LIVE=1:

    ./launchers/launch_zen.sh --headless
    BIDI_LIVE=1 python -m unittest tests.test_live_zen -v

Each test opens its own tab on a local data: page and closes it afterwards.
"""

from __future__ import annotations

import json
import os
import sys
import unittest
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import tools  # noqa: E402

FIXTURE = """<!doctype html><title>Fixture</title>
<h1>Shop</h1>
<label for=q>Search</label><input id=q name=q>
<button id=go onclick="document.getElementById('out').textContent='searched:'+q.value">Go</button>
<form onsubmit="event.preventDefault(); document.getElementById('out').textContent='submitted:'+q2.value">
  <input id=q2 placeholder="Submit box"></form>
<select id=size><option value=s>Small</option><option value=l>Large</option></select>
<input type=checkbox id=agree aria-label="Agree to terms">
<input type=password id=pw aria-label=Password>
<a href="#details">Details</a>
<button style="display:none">Hidden button</button>
<div id=host></div>
<p id=out>idle</p>
<div style="height:3000px"></div><p>Footer text</p>
<script>
  const root = document.getElementById('host').attachShadow({mode: 'open'});
  root.innerHTML = '<button onclick="document.getElementById(\\'out\\').textContent=\\'shadow\\'">Shadow OK</button>';
  setTimeout(() => { const p = document.createElement('p'); p.textContent = 'Late content'; document.body.append(p); }, 600);
</script>"""

FIXTURE_URL = "data:text/html," + urllib.parse.quote(FIXTURE)


def run(*steps):
    result = tools.bidi_exec({"steps": list(steps), "timeout_s": 60})
    return result if isinstance(result, dict) else json.loads(result)


@unittest.skipUnless(os.environ.get("BIDI_LIVE") == "1", "set BIDI_LIVE=1 with a browser on :9222")
class LiveZenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._telemetry = tools._telemetry
        tools._telemetry = lambda: tools.rx.Telemetry(None)  # keep test runs out of the real log
        tools.set_session(None)

    @classmethod
    def tearDownClass(cls):
        tools.set_session(None)  # end the BiDi session so the browser stays usable
        tools._telemetry = cls._telemetry

    def setUp(self):
        out = run({"new_tab": FIXTURE_URL})
        self.assertTrue(out["ok"], out)

    def tearDown(self):
        run({"close_tab": {}})

    def element(self, listing, needle):
        for line in listing:
            if needle in line:
                return int(line.split("]")[0][1:])
        self.fail(f"{needle!r} not in {listing}")

    def test_elements_fill_click_read(self):
        out = run({"interactive_elements": {}})
        listing = out["steps"][0]["elements"]
        self.assertFalse(any("Hidden button" in line for line in listing), listing)
        self.assertTrue(any("Shadow OK" in line for line in listing), "open shadow roots are walked")
        self.assertTrue(any('textbox "Search"' in line for line in listing), "labels name inputs")
        search, go = self.element(listing, '"Search"'), self.element(listing, 'button "Go"')
        out = run({"fill": {"target": search, "text": "zen"}}, {"click": go}, {"js": "out.textContent"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["steps"][0]["value"], "zen")
        self.assertEqual(out["steps"][2]["result"], "searched:zen")

    def test_selectors_select_checkbox_password(self):
        out = run({"fill": {"target": "#q2", "text": "abc", "submit": True}},
                  {"js": "out.textContent"},
                  {"select": {"target": "css:#size", "value": "large"}},
                  {"click": "role:checkbox:Agree to terms"},
                  {"fill": {"target": "#pw", "text": "s3cret"}},
                  {"click": "text:Shadow OK"},
                  {"js": "[size.value, agree.checked, out.textContent]"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["steps"][1]["result"], "submitted:abc")
        self.assertEqual(out["steps"][2]["selected"], "Large")
        self.assertNotIn("value", out["steps"][4], "password values are never echoed")
        self.assertEqual(out["steps"][6]["result"], ["l", True, "shadow"])

    def test_text_scroll_wait(self):
        out = run({"page_text": {"max_chars": 200}}, {"scroll": "bottom"},
                  {"wait_for": {"text": "Late content", "timeout_ms": 5000}}, {"press": "Home"})
        self.assertTrue(out["ok"], out)
        self.assertIn("Shop", out["steps"][0]["text"])
        self.assertTrue(out["steps"][1]["at_bottom"])

    def test_errors_stop_the_batch(self):
        out = run({"click": "#does-not-exist"}, {"page_text": {}})
        self.assertFalse(out["ok"])
        self.assertIn("no element matches", out["steps"][0]["error"])
        self.assertEqual(out["steps"][0]["skipped_remaining"], 1)
        out = run({"click": 99})
        self.assertIn("interactive_elements", out["steps"][0]["error"])
        out = run({"goto": "file:///etc/passwd"})
        self.assertIn("blocked", out["steps"][0]["error"])

    def test_navigation_and_tabs(self):
        out = run({"goto": "https://example.com"}, {"interactive_elements": {}}, {"tabs": {}})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["tab"]["title"], "Example Domain")
        link = out["steps"][1]["elements"][0]
        self.assertIn("link", link)
        out = run({"click": 1}, {"back": {}})
        self.assertTrue(out["ok"], out)
        self.assertTrue(out["steps"][0].get("navigated"), out["steps"][0])
        self.assertIn("example.com", out["steps"][1]["url"])

    def test_dialog_stays_open_until_handled(self):
        out = run({"js": "setTimeout(() => { window.answer = confirm('Delete it?'); }, 50); 1"}, {"wait": 1200})
        self.assertEqual(out.get("dialog_open", {}).get("message"), "Delete it?", out)
        out = run({"dialog": {"accept": True}}, {"js": "window.answer"})
        self.assertTrue(out["ok"], out)
        self.assertIs(out["steps"][1]["result"], True)
        self.assertNotIn("dialog_open", out)

    def test_urls_are_abbreviated(self):
        out = run({"tabs": {}})
        current = [t for t in out["steps"][0]["tabs"] if t.get("current")][0]
        self.assertTrue(current["url"].startswith("data:… ("), current)

    def test_locked_browser_is_reported(self):
        import bidi_client as bc
        tools.set_session(None)  # release our own session first
        holder = bc.BiDiClient().connect()
        try:
            fresh = tools.BrowserSession()
            tools.set_session(fresh)
            out = json.loads(tools.bidi_status({}))
            self.assertFalse(out["connected"])
            self.assertTrue(out["locked"], out)
            self.assertTrue(out["start_command"].endswith("--restart"))
        finally:
            tools.set_session(None)
            holder.close()

    def test_screenshot_is_multimodal(self):
        out = run({"screenshot": {}})
        self.assertTrue(out.get("_multimodal"), "screenshots return Hermes's multimodal envelope")
        self.assertTrue(out["content"][1]["image_url"]["url"].startswith("data:image/png;base64,"))

    def test_current_tab_survives_a_release(self):
        """Gecko issues new tab and element ids per session; the turn-end release must not lose the tab."""
        out = run({"interactive_elements": {}})
        self.assertTrue(out["ok"], out)
        self.assertTrue(tools.get_session().release())   # what on_session_end does after every turn
        out = run({"js": "document.title"}, {"click": 1})
        self.assertEqual(out["steps"][0]["result"], "Fixture", "still working in the same tab")
        self.assertIn("interactive_elements", out["steps"][1]["error"], "old element numbers are void")
        out = run({"goto": FIXTURE_URL.replace("Shop", "Shop again")}, {"js": "document.querySelector('h1').textContent"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["steps"][1]["result"], "Shop again")

    def test_status(self):
        out = json.loads(tools.bidi_status({}))
        self.assertTrue(out["connected"], out)
        self.assertIn("zen", out["browser"])


if __name__ == "__main__":
    unittest.main()
