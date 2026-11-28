"""Offline tests for decider.py (fake /v1/systemone server) and the reflex rules."""

from __future__ import annotations

import json
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import decider as dm  # noqa: E402
import reflexes as rx  # noqa: E402


class FakeSystemOne(BaseHTTPRequestHandler):
    requests: list = []
    delay = 0.0
    status = 200

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeSystemOne.requests.append(body)
        time.sleep(FakeSystemOne.delay)
        if FakeSystemOne.status != 200:
            self.send_response(FakeSystemOne.status)
            self.end_headers()
            self.wfile.write(b'{"error": "nope"}')
            return
        answers = {}
        for name, q in body["questions"].items():
            if q["type"] == "noul":
                answers[name] = {"type": "noul", "noul": 0.91 if "cookie" in name else 0.02}
            else:
                labels = list(q["criteria"])
                probs = {k: (0.8 if i == 1 else 0.1) for i, k in enumerate(labels)}
                answers[name] = {"type": "choice", "choice": labels[1], "probabilities": probs, "confidence": 0.8}
        data = json.dumps({"answers": answers, "usage": {"input_tokens": 321, "output_tokens": 0}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class DeciderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.http = ThreadingHTTPServer(("127.0.0.1", 0), FakeSystemOne)
        threading.Thread(target=cls.http.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.http.server_address[1]}/v1/systemone"

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()

    def setUp(self):
        FakeSystemOne.requests, FakeSystemOne.delay, FakeSystemOne.status = [], 0.0, 200

    def decider(self, **kw):
        return dm.Decider(dm.DeciderConfig(enabled=True, url=self.url, **kw))

    def test_round_trip_and_request_shape(self):
        d = self.decider(backend=dm.OLLAMA, model="pplx-decider-flash:4b")
        result = d.decide("URL: example.com", rx.QUESTIONS, images=["data:image/png;base64,QUJD"])
        self.assertTrue(result.ok, result.error)
        self.assertAlmostEqual(result.p("cookie_banner"), 0.91)
        self.assertEqual(result.choice("page_state"), ("still_loading", 0.8))
        self.assertEqual(result.input_tokens, 321)
        sent = FakeSystemOne.requests[0]
        self.assertEqual(sent["model"], "pplx-decider-flash:4b")
        self.assertEqual(sent["keep_alive"], "10m")
        self.assertEqual(sent["images"], ["QUJD"], "data: prefix is stripped")
        self.assertEqual(set(sent["questions"]), {"cookie_banner", "captcha", "page_state"})

    def test_llama_backend_omits_ollama_fields(self):
        self.decider(backend=dm.LLAMA).decide("s", rx.QUESTIONS)
        self.assertNotIn("keep_alive", FakeSystemOne.requests[0])
        self.assertNotIn("model", FakeSystemOne.requests[0])

    def test_disabled_makes_no_request(self):
        result = dm.Decider(dm.DeciderConfig(enabled=False, url=self.url)).decide("s", rx.QUESTIONS)
        self.assertFalse(result.ok)
        self.assertEqual(FakeSystemOne.requests, [])

    def test_unreachable_backs_off(self):
        d = dm.Decider(dm.DeciderConfig(enabled=True, url="http://127.0.0.1:1/v1/systemone", timeout_s=0.5))
        first = d.decide("s", rx.QUESTIONS)
        self.assertFalse(first.ok)
        self.assertFalse(d.available)
        second = d.decide("s", rx.QUESTIONS)
        self.assertIn("backing off", second.error)
        self.assertLess(second.ms, 5)

    def test_timeout_falls_back(self):
        FakeSystemOne.delay = 0.6
        result = self.decider(timeout_s=0.2).decide("s", rx.QUESTIONS)
        self.assertFalse(result.ok)
        self.assertIn("unreachable", result.error)

    def test_http_error_does_not_back_off(self):
        FakeSystemOne.status = 500
        d = self.decider()
        self.assertFalse(d.decide("s", rx.QUESTIONS).ok)
        self.assertTrue(d.available)

    def test_state_is_trimmed_under_cap(self):
        body = dm.build_request(dm.DeciderConfig(), "x" * 200_000, rx.QUESTIONS)
        self.assertLessEqual(len(body), dm.MAX_REQUEST_BYTES)

    def test_parse_variants(self):
        q = {"a": dm.noul("?"), "b": dm.choice("?", {"x": None, "y": None})}
        parsed = dm.parse_answers({"answers": {"a": {"probabilities": {"true": 0.7}},
                                               "b": {"probabilities": {"x": 0.2, "y": 0.8}}}}, q)
        self.assertEqual(parsed["a"]["p"], 0.7)
        self.assertEqual(parsed["b"]["choice"], "y")
        self.assertEqual(dm.parse_answers({"answers": {"a": {"noul": 4}}}, q), {}, "out-of-range is dropped")


def sig(**over):
    base = {"url": "https://shop.example/", "title": "Shop", "ready": "complete", "status": 200,
            "text_len": 5000, "text_head": "Welcome", "h1": "Shop", "consent": None, "overlays": [],
            "consent_frames": [], "captcha": {"frames": 0, "widgets": 0, "phrase": ""},
            "loading": {"spinners": 0, "skeletons": 0, "says_loading": False}, "error_phrase": "", "controls": []}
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

    def test_merge(self):
        unsure = rx.judge(sig(consent={"kind": "generic"}, loading={"spinners": 1, "skeletons": 0}))
        self.assertEqual(set(unsure.unsure), {"cookie", "loading"})
        no_model = rx.merge(rx.judge(sig(consent={"kind": "generic"})), None)
        self.assertFalse(no_model.cookie, "without a model, unsure means no")
        decision = dm.Decision(True, {"cookie_banner": {"p": 0.9}, "captcha": {"p": 0.1},
                                      "page_state": {"choice": "still_loading",
                                                     "probabilities": {"still_loading": 0.7}}})
        merged = rx.merge(unsure, decision)
        self.assertTrue(merged.cookie)
        self.assertTrue(merged.loading)
        firm = rx.merge(rx.judge(sig()), dm.Decision(True, {"cookie_banner": {"p": 0.99}}))
        self.assertFalse(firm.cookie, "the rules' firm answers win")

    def test_only_unsure_questions_are_asked(self):
        v = rx.judge(sig(consent={"kind": "generic"}))
        self.assertEqual(list(rx.questions_for(v)), ["cookie_banner"])
        v = rx.judge(sig(loading={"spinners": 1, "skeletons": 0}))
        self.assertEqual(list(rx.questions_for(v)), ["page_state"])

    def test_interactive_page_with_content_is_not_loading(self):
        self.assertFalse(rx.judge(sig(ready="interactive", text_len=7900)).loading)
        self.assertIsNone(rx.judge(sig(ready="interactive", text_len=900)).loading)
        self.assertTrue(rx.judge(sig(ready="interactive", text_len=100)).loading)

    def test_decider_state_is_compact(self):
        state = rx.decider_state(sig(text_head="x" * 1200, controls=['button "Accept"'] * 30,
                                     consent={"kind": "generic", "text": "We use cookies"}))
        self.assertLess(len(state), 2500)
        self.assertIn("We use cookies", state)


if __name__ == "__main__":
    unittest.main()
