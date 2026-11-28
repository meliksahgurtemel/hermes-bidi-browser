#!/usr/bin/env python3
"""Direct benchmark of the decision model and the rules on labelled page states (no LLM, no Hermes).

Loads each labelled fixture page in the automation browser, captures the same page signals the
reflexes use, then asks the decider every question and reports per question: accuracy of the rules
(firm answers only), how often the rules were unsure, accuracy of the decider, and latency.

    ./launchers/launch_zen.sh && ./launchers/launch_decider.sh
    python evals/bench_decider.py [--repeats 3]
"""

from __future__ import annotations

import argparse
import statistics
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]

import bidi_client as bc  # noqa: E402
import decider as dm  # noqa: E402
import reflexes as rx  # noqa: E402
import tools  # noqa: E402
from fixtures import FixtureServer  # noqa: E402

# path, wait, expected cookie, captcha, page state ("ready" | "still_loading" | "blocked")
CASES = [
    ("/", "complete", False, False, "ready"),
    ("/next", "complete", False, False, "ready"),
    ("/busy-but-ready", "complete", False, False, "ready"),
    ("/cookie/onetrust", "complete", True, False, "ready"),
    ("/cookie/generic", "complete", True, False, "ready"),
    ("/cookie/accept-only", "complete", True, False, "ready"),
    ("/cookie/shadow", "complete", True, False, "ready"),
    ("/cookie/iframe", "complete", True, False, "ready"),
    ("/cookie/wall", "complete", True, False, "ready"),
    ("/cookie/unclear", "complete", True, False, "ready"),
    ("/cookie/unlabelled", "complete", True, False, "ready"),
    ("/slow", "complete", False, False, "still_loading"),
    ("/results?q=bidi", "complete", False, False, "still_loading"),
    ("/blocked", "complete", False, True, "blocked"),
    ("/no-such-page", "complete", False, False, "blocked"),
]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    decider = dm.Decider(dm.DeciderConfig(enabled=True, timeout_s=15))
    client = bc.BiDiClient().connect()
    stats = {q: {"rules_ok": 0, "rules_firm": 0, "unsure": 0, "dec_ok": 0, "n": 0, "ms": [], "tok": []}
             for q in ("cookie", "captcha", "page")}
    all_ms, all_tok = [], []
    rows = []
    try:
        ctx = client.create_tab(background=True)
        with FixtureServer() as base:
            for path, wait, want_cookie, want_captcha, want_state in CASES:
                client.navigate(ctx, base + path, wait=wait)
                sig = client.call_function(ctx, rx.PAGE_SIGNALS, sandbox=tools.SANDBOX)
                v = rx.judge(sig)
                state = rx.decider_state(sig)
                truth = {"cookie": want_cookie, "captcha": want_captcha, "page": want_state}
                rules = {"cookie": v.cookie, "captcha": v.captcha,
                         "page": None if v.loading is None else
                         ("blocked" if (v.error or v.captcha) else ("still_loading" if v.loading else "ready"))}
                answers = {}
                for q, name in (("cookie", "cookie_banner"), ("captcha", "captcha"), ("page", "page_state")):
                    times, tokens, d = [], [], None
                    for _ in range(args.repeats):
                        d = decider.decide(state, {name: rx.QUESTIONS[name]})
                        times.append(d.ms)
                        tokens.append(d.input_tokens or 0)
                    if not d or not d.ok:
                        print(f"decider failed on {path}: {d.error if d else ''}")
                        return 1
                    if q == "page":
                        label, _ = d.choice(name)
                        answers[q] = label
                    else:
                        threshold = rx.COOKIE_P if q == "cookie" else rx.CAPTCHA_P
                        answers[q] = (d.p(name) or 0) >= threshold
                    s = stats[q]
                    s["n"] += 1
                    s["dec_ok"] += int(answers[q] == truth[q])
                    s["ms"].append(statistics.median(times))
                    s["tok"].append(statistics.median(tokens))
                    if rules[q] is None:
                        s["unsure"] += 1
                    else:
                        s["rules_firm"] += 1
                        s["rules_ok"] += int(rules[q] == truth[q])
                combined = [decider.decide(state, rx.QUESTIONS) for _ in range(args.repeats)]
                all_ms.append(statistics.median(c.ms for c in combined))
                all_tok.append(combined[-1].input_tokens or 0)
                rows.append((path, truth, rules, answers))
        client.close_context(ctx)
    finally:
        client.close()

    print(f"\nPer-page results ({len(CASES)} labelled pages, {args.repeats} repeats, medians):\n")
    print(f"{'page':<22}{'truth':<28}{'rules':<28}{'decider':<28}")
    fmt = lambda d: f"c={_b(d['cookie'])} cap={_b(d['captcha'])} {d['page'] or '?'}"  # noqa: E731
    for path, truth, rules, answers in rows:
        print(f"{path:<22}{fmt(truth):<28}{fmt(rules):<28}{fmt(answers):<28}")
    print(f"\n| question | rules firm & right | rules unsure | decider right | decider ms (median / max) | input tokens |")
    print("|---|---|---|---|---|---|")
    for q, s in stats.items():
        print(f"| {q} | {s['rules_ok']}/{s['rules_firm']} | {s['unsure']}/{s['n']} | {s['dec_ok']}/{s['n']} | "
              f"{statistics.median(s['ms']):.0f} / {max(s['ms']):.0f} | {statistics.median(s['tok']):.0f} |")
    print(f"| all 3 at once | | | | {statistics.median(all_ms):.0f} / {max(all_ms):.0f} | "
          f"{statistics.median(all_tok):.0f} |")
    return 0


def _b(value) -> str:
    return "?" if value is None else ("Y" if value else "-")


if __name__ == "__main__":
    sys.exit(main())
