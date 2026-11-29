"""Offline tests for the cloud decider-first browser runner (decider.py)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import decider  # noqa: E402
import reflexes as rx  # noqa: E402
import tools  # noqa: E402
from tests.test_tools import _StubClient  # noqa: E402


class _FakeOpenRouter:
    def __init__(self, decisions: list[dict], texts: list[str] | None = None):
        self._decisions = list(decisions)
        self._texts = list(texts or [])
        self.decide_calls: list[dict] = []
        self.chat_calls: list[dict] = []

    def decide(self, model: str, state, questions: dict) -> dict:
        self.decide_calls.append({"model": model, "state": state, "questions": questions})
        ans = self._decisions.pop(0)
        return {
            "model": model,
            "provider": "fake",
            "answers": ans,
            "usage": {"input_tokens": 500, "output_tokens": 0, "cost": 0.00002},
            "cost": 0.00002,
            "input_tokens": 500,
            "output_tokens": 0,
            "ms": 120.0,
        }

    def chat_text(self, model: str, system: str, prompt: str, max_tokens: int = 80) -> dict:
        self.chat_calls.append({"model": model, "prompt": prompt})
        txt = self._texts.pop(0) if self._texts else ""
        return {
            "text": txt,
            "usage": {"prompt_tokens": 100, "completion_tokens": 5, "cost": 0.00001},
            "cost": 0.00001,
            "prompt_tokens": 100,
            "completion_tokens": 5,
            "ms": 90.0,
        }


def _session_with_pages(pages: list[dict]) -> tuple[tools.BrowserSession, _StubClient]:
    client = _StubClient()
    idx = {"i": 0}

    def on_call(ctx, fn, args, timeout):
        cur = pages[min(idx["i"], len(pages) - 1)]
        if fn == tools.js.PAGE_TEXT:
            return {"title": cur["title"], "url": cur["url"], "text": cur["text"],
                    "total_chars": len(cur["text"]), "truncated": False}
        if fn == tools.js.INTERACTIVE_ELEMENTS:
            els = cur.get("elements", [])
            return {"items": els, "nodes": [{"sharedId": f"n-{j}"} for j in range(1, len(els) + 1)],
                    "total": len(els)}
        if fn == tools.js.PREPARE_FILL:
            return "focused"
        if fn == tools.js.READ_VALUE:
            return {"value": "bidi"}
        if fn == tools.js.TITLE:
            return {"title": cur["title"], "url": cur["url"], "visible": True}
        if fn == rx.PAGE_SIGNALS:
            return cur.get("signals") or {
                "url": cur["url"], "title": cur["title"], "ready": "complete", "status": 200,
                "text_len": len(cur["text"]), "h1": cur["title"], "consent": None, "overlays": [],
                "consent_frames": [], "captcha": {"frames": 0, "widgets": 0, "phrase": ""},
                "loading": {"spinners": 0, "skeletons": 0, "says_loading": False}, "error_phrase": "",
            }
        return {}

    def on_type(ctx, text):
        if "\n" in text:
            idx["i"] += 1

    orig_type = client.type_text

    def wrapped_type(ctx, text):
        orig_type(ctx, text)
        on_type(ctx, text)

    client.on_call_function = on_call
    client.type_text = wrapped_type
    session = tools.BrowserSession(idle_release=lambda: 0)
    session.client = client
    session.current = "ctx-1"
    return session, client


class CloudDeciderTests(unittest.TestCase):
    def test_fill_submit_then_done(self):
        session, client = _session_with_pages([
            {"url": "https://docs.example/search", "title": "Search", "text": "Search docs",
             "elements": ['textbox "Search docs"', 'button "Go"']},
            {"url": "https://docs.example/results?q=bidi", "title": "Results",
             "text": "Getting started with WebDriver BiDi", "elements": ['link "Getting started"']},
        ])
        or_client = _FakeOpenRouter(
            decisions=[
                {
                    "action": {"choice": "fill", "confidence": 0.95},
                    "target": {"choice": "1", "probabilities": {"1": 0.98, "2": 0.02}},
                    "submit_after_fill": {"probability": 0.9},
                },
                {
                    "action": {"choice": "done", "confidence": 0.99},
                    "target": {"choice": "none"},
                    "submit_after_fill": {"probability": 0.1},
                },
            ],
            texts=['"bidi"'],
        )
        agent = decider.CloudDeciderAgent(session, or_client, decider.DeciderConfig(max_steps=5))
        res = agent.run("Search for bidi and get the first result", start_url="https://docs.example/search")

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "done")
        self.assertEqual(res["metrics"]["decider_calls"], 2)
        self.assertEqual(res["metrics"]["text_calls"], 1)
        self.assertIn("WebDriver BiDi", res["page_text"])
        self.assertIn(("type_text", "ctx-1", "bidi"), client.calls)
        self.assertIn(("type_text", "ctx-1", "\n"), client.calls)

    def test_target_probability_fallback_when_none_picked(self):
        self.assertEqual(
            decider._pick_element_index(
                {"choice": "none", "probabilities": {"none": 0.6, "3": 0.35, "1": 0.05}},
                max_index=5,
            ),
            3,
        )

    def test_captcha_reflex_halts_decider_before_first_decision(self):
        session, _ = _session_with_pages([
            {
                "url": "https://walled.example/",
                "title": "Just a moment...",
                "text": "Verify you are human",
                "elements": [],
                "signals": {
                    "url": "https://walled.example/", "title": "Just a moment...", "ready": "complete",
                    "status": 403, "text_len": 120, "h1": "", "consent": None, "overlays": [],
                    "consent_frames": [], "captcha": {"frames": 0, "widgets": 0, "phrase": "Just a moment..."},
                    "loading": {"spinners": 0, "skeletons": 0, "says_loading": False}, "error_phrase": "",
                },
            }
        ])
        or_client = _FakeOpenRouter(decisions=[])
        agent = decider.CloudDeciderAgent(session, or_client, decider.DeciderConfig(max_steps=5))
        res = agent.run("Read headline", start_url="https://walled.example/")
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "blocked")
        self.assertEqual(res["blocked"]["kind"], "captcha")
        self.assertEqual(res["metrics"]["decider_calls"], 0, "reflex fast-fails without spending a decider call")

    def test_noul_parser_variants(self):
        self.assertTrue(decider._noul_is_true(0.85))
        self.assertFalse(decider._noul_is_true(0.15))
        self.assertTrue(decider._noul_is_true({"probability": 0.7}))
        self.assertFalse(decider._noul_is_true({"probabilities": {"true": 0.2, "false": 0.8}}))
        self.assertTrue(decider._submit_choice_is_true({"choice": "submit"}))
        self.assertFalse(decider._submit_choice_is_true({"choice": "pause"}))

    def test_scroll_slice_and_stuck_exclusion(self):
        long_text = "A" * 100 + "MIDDLE" + "Z" * 100
        self.assertTrue(decider._slice_for_scroll(long_text, 60, 0.0).startswith("AAAA"))
        self.assertIn("MIDDLE", decider._slice_for_scroll(long_text, 60, 0.5))
        self.assertTrue(decider._slice_for_scroll(long_text, 60, 1.0).endswith("ZZZZ"))
        self.assertEqual(
            decider._pick_element_index(
                {"choice": "2", "probabilities": {"2": 0.8, "4": 0.15, "1": 0.05}},
                max_index=5,
                exclude={2},
            ),
            4,
        )


if __name__ == "__main__":
    unittest.main()
