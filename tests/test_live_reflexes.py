"""Live tests of the reflexes (rules mode) against the local fixture site.

    ./launchers/launch_zen.sh --headless
    BIDI_LIVE=1 python -m unittest tests.test_live_reflexes -v
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "evals"))

import tools  # noqa: E402
from fixtures import FixtureServer  # noqa: E402

SETTINGS = {"reflexes": "rules", "cookie_policy": "reject", "idle_release_s": 0}


def run(*steps):
    result = tools.bidi_exec({"steps": list(steps), "timeout_s": 60})
    return result if isinstance(result, dict) else json.loads(result)


@unittest.skipUnless(os.environ.get("BIDI_LIVE") == "1", "set BIDI_LIVE=1 with a browser on :9222")
class LiveReflexTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = FixtureServer()
        cls.base = cls.server.__enter__()
        tools.set_config_reader(lambda key, default=None: SETTINGS.get(key, default))
        cls._telemetry = tools._telemetry
        tools._telemetry = lambda: tools.rx.Telemetry(None)  # keep test runs out of the real log
        tools.set_session(None)
        run({"new_tab": "about:blank"})

    @classmethod
    def tearDownClass(cls):
        run({"close_tab": {}})
        tools.set_session(None)
        tools.set_config_reader(lambda key, default=None: default)
        tools._telemetry = cls._telemetry
        cls.server.__exit__()

    def goto(self, path, *more):
        return run({"goto": self.base + path}, *more)

    def test_known_platform_is_rejected(self):
        out = self.goto("/cookie/onetrust", {"js": "window.consent"})
        step = out["steps"][0]
        self.assertTrue(step["cookie_banner"].startswith("dismissed: reject"), step)
        self.assertEqual(out["steps"][1]["result"], "rejected")

    def test_generic_banner_prefers_only_necessary(self):
        out = self.goto("/cookie/generic", {"js": "window.consent"})
        self.assertIn("Only necessary", out["steps"][0]["cookie_banner"])
        self.assertEqual(out["steps"][1]["result"], "rejected")

    def test_accept_only_banner_is_left_alone(self):
        out = self.goto("/cookie/accept-only", {"js": "window.consent ?? null"})
        self.assertTrue(out["steps"][0]["cookie_banner"].startswith("left open"), out["steps"][0])
        self.assertIsNone(out["steps"][1]["result"], "never accepts on the user's behalf")

    def test_accept_policy(self):
        SETTINGS["cookie_policy"] = "accept"
        try:
            out = self.goto("/cookie/accept-only", {"js": "window.consent"})
            self.assertEqual(out["steps"][1]["result"], "accepted")
        finally:
            SETTINGS["cookie_policy"] = "reject"

    def test_shadow_dom_banner(self):
        out = self.goto("/cookie/shadow", {"js": "window.consent"})
        self.assertTrue(out["steps"][0]["cookie_banner"].startswith("dismissed"), out["steps"][0])
        self.assertEqual(out["steps"][1]["result"], "rejected")

    def test_banner_inside_iframe(self):
        out = self.goto("/cookie/iframe", {"wait": 200}, {"js": "window.consent"})
        self.assertTrue(out["steps"][0]["cookie_banner"].startswith("dismissed"), out["steps"][0])
        self.assertEqual(out["steps"][2]["result"], "rejected")

    def test_slow_page_is_waited_for(self):
        out = self.goto("/slow", {"page_text": {"max_chars": 300}})
        step = out["steps"][0]
        self.assertGreaterEqual(step.get("waited_ms", 0), 1500, step)
        self.assertNotIn("still_loading", step)
        self.assertIn("WebDriver BiDi", out["steps"][1]["text"])

    def test_bot_wall_stops_the_batch(self):
        out = self.goto("/blocked", {"page_text": {}})
        self.assertEqual(out["blocked"]["kind"], "captcha")
        self.assertEqual(out["steps"][0]["skipped_remaining"], 1)

    def test_http_404_is_reported(self):
        out = self.goto("/no-such-page")
        self.assertEqual(out["blocked"]["kind"], "error")
        self.assertIn("404", out["blocked"]["detail"])

    def test_clean_page_adds_nothing(self):
        out = self.goto("/")
        step = out["steps"][0]
        for key in ("cookie_banner", "waited_ms", "blocked", "decider_ms"):
            self.assertNotIn(key, step)

    def test_unknown_wording_is_left_to_the_model(self):
        if SETTINGS["reflexes"] != "rules":
            self.skipTest("rules mode only")
        out = self.goto("/cookie/unlabelled", {"js": "window.consent ?? null"})
        self.assertNotIn("cookie_banner", out["steps"][0], "rules alone don't recognise this banner")
        self.assertIsNone(out["steps"][1]["result"])

    def test_off_mode(self):
        SETTINGS["reflexes"] = "off"
        try:
            out = self.goto("/cookie/onetrust", {"js": "window.consent ?? null"})
            self.assertNotIn("cookie_banner", out["steps"][0])
            self.assertIsNone(out["steps"][1]["result"])
        finally:
            SETTINGS["reflexes"] = "rules"

    def test_click_into_slow_page_waits(self):
        out = run({"goto": self.base + "/"}, {"js": "document.querySelector('a').href = '/slow'; 1"},
                  {"click": "text:Next article"}, {"page_text": {"max_chars": 200}})
        self.assertTrue(out["ok"], out)
        self.assertGreaterEqual(out["steps"][2].get("waited_ms", 0), 1500, out["steps"][2])


@unittest.skipUnless(os.environ.get("BIDI_LIVE") == "1" and os.environ.get("BIDI_DECIDER") == "1",
                     "set BIDI_LIVE=1 BIDI_DECIDER=1 with launch_zen.sh and launch_decider.sh running")
class LiveDeciderTests(LiveReflexTests.__mro__[0]):  # same fixtures and setup
    @classmethod
    def setUpClass(cls):
        SETTINGS["reflexes"] = "decider"
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        SETTINGS["reflexes"] = "rules"

    def test_off_mode(self):  # not meaningful here
        pass

    def test_clean_page_adds_nothing(self):
        out = self.goto("/")
        self.assertNotIn("decider_ms", out["steps"][0], "pages the rules understand cost no model call")

    def test_unclear_banner_is_recognised_by_the_model(self):
        out = self.goto("/cookie/unclear", {"js": "window.consent ?? null"})
        step = out["steps"][0]
        self.assertIn("decider_ms", step, step)
        self.assertTrue(step.get("cookie_banner", "").startswith("left open"), step)
        self.assertIsNone(out["steps"][1]["result"], "neither 'Continue' nor 'Preferences' is pressed")

    def test_model_confirmed_banner_in_unknown_wording_is_rejected(self):
        out = self.goto("/cookie/unlabelled", {"js": "window.consent ?? null"})
        step = out["steps"][0]
        self.assertIn("decider_ms", step, step)
        self.assertTrue(step.get("cookie_banner", "").startswith("dismissed: reject"), step)
        self.assertEqual(out["steps"][1]["result"], "rejected")

    def test_spinner_on_a_full_page_does_not_wait(self):
        out = self.goto("/busy-but-ready")
        step = out["steps"][0]
        self.assertIn("decider_ms", step, step)
        self.assertNotIn("waited_ms", step, step)


if __name__ == "__main__":
    unittest.main()
