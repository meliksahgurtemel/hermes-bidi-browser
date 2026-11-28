"""Offline tests for the reflex rules (reflexes.judge / resolve)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import reflexes as rx  # noqa: E402


def sig(**over):
    base = {"url": "https://shop.example/", "title": "Shop", "ready": "complete", "status": 200,
            "text_len": 5000, "h1": "Shop", "consent": None, "overlays": [],
            "consent_frames": [], "captcha": {"frames": 0, "widgets": 0, "phrase": ""},
            "loading": {"spinners": 0, "skeletons": 0, "says_loading": False}, "error_phrase": ""}
    base.update(over)
    return base


class RuleTests(unittest.TestCase):
    def test_clean_page(self):
        v = rx.judge(sig())
        self.assertEqual(v.as_dict(), {"cookie": False, "captcha": False, "loading": False, "error": False})
        self.assertEqual(v.unsure, [])

    def test_known_cmp_and_generic_banner(self):
        self.assertTrue(rx.judge(sig(consent={"kind": "cmp:onetrust", "reject": 0, "accept": 1})).cookie)
        self.assertTrue(rx.judge(sig(consent={"kind": "generic", "reject": 1})).cookie)
        self.assertIsNone(rx.judge(sig(consent={"kind": "generic", "reject": 0, "accept": 0, "close": 0})).cookie)
        self.assertTrue(rx.judge(sig(consent_frames=["https://cdn.privacy-mgmt.com/x"])).cookie)
        self.assertIsNone(rx.judge(sig(overlays=[{"text": "Abonnez-vous", "area": 40}])).cookie)

    def test_captcha(self):
        self.assertTrue(rx.judge(sig(captcha={"frames": 0, "widgets": 0, "phrase": "Just a moment..."})).captcha)
        self.assertTrue(rx.judge(sig(text_len=300, captcha={"frames": 1, "widgets": 0, "phrase": ""})).captcha)
        self.assertIsNone(rx.judge(sig(captcha={"frames": 1, "widgets": 0, "phrase": ""})).captcha)

    def test_loading_and_errors(self):
        self.assertTrue(rx.judge(sig(ready="loading")).loading)
        self.assertTrue(rx.judge(sig(text_len=120, loading={"spinners": 2, "skeletons": 0})).loading)
        self.assertIsNone(rx.judge(sig(loading={"spinners": 1, "skeletons": 0})).loading)
        self.assertIsNone(rx.judge(sig(text_len=10)).loading)
        self.assertTrue(rx.judge(sig(status=404)).error)
        self.assertTrue(rx.judge(sig(error_phrase="Page not found")).error)

    def test_interactive_page_with_content_is_not_loading(self):
        self.assertFalse(rx.judge(sig(ready="interactive", text_len=7900)).loading)
        self.assertIsNone(rx.judge(sig(ready="interactive", text_len=900)).loading)
        self.assertTrue(rx.judge(sig(ready="interactive", text_len=100)).loading)

    def test_unsure_resolves_to_no(self):
        v = rx.judge(sig(consent={"kind": "generic"}, loading={"spinners": 1, "skeletons": 0}))
        self.assertEqual(set(v.unsure), {"cookie", "loading"})
        resolved = rx.resolve(v)
        self.assertFalse(resolved.cookie, "the reflex only acts on what the rules recognise")
        self.assertFalse(resolved.loading)
        self.assertEqual(resolved.unsure, [])


if __name__ == "__main__":
    unittest.main()
