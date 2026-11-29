#!/usr/bin/env python3
"""Head-to-head benchmark of cloud OpenRouter decision models in a true decider-first loop.

Runs evals/tasks.json through CloudDeciderAgent (decider.py) directly against Gecko WebDriver BiDi
for each model arm (e.g., liquid/d1.2, liquid/d1.2-ultra, typesafe/jev-1.14,
perplexity/pplx-decider-v1.3:free), clearing browser cookies between runs and grading answers with
the exact same grader as evals/run_eval.py.

Usage:
    python evals/bench_cloud_decider.py --suite fixtures --runs 1
    python evals/bench_cloud_decider.py --models liquid/d1.2 liquid/d1.2-ultra typesafe/jev-1.14 --runs 1
    python evals/bench_cloud_decider.py --tasks live_amazon live_google_flights live_booking --vision
"""

from __future__ import annotations

import argparse
import datetime
import json
import random
import re
import statistics
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import bidi_client as bc  # noqa: E402
import decider  # noqa: E402
from fixtures import FixtureServer  # noqa: E402
from run_eval import clear_browser_cookies, grade, render_prompt  # noqa: E402
from session import BrowserSession  # noqa: E402

DEFAULT_MODELS = [
    "liquid/d1.2",
    "liquid/d1.2-ultra",
    "typesafe/jev-1.14",
    "perplexity/pplx-decider-v1.3:free",
]

URL_RE = re.compile(r"https?://[^\s,'\")]+")


def extract_start_url(prompt: str) -> str | None:
    m = URL_RE.search(prompt)
    if not m:
        return None
    return m.group(0).rstrip(".,;:")


def clean_goal(prompt: str) -> str:
    return re.sub(r"^Using the Zen browser tools,\s*", "", prompt, flags=re.I).strip()


def _med(values: list[float | int | None]) -> float | None:
    xs = [v for v in values if v is not None]
    return statistics.median(xs) if xs else None


def summarize(rows: list[dict], task_ids: list[str], models: list[str]) -> str:
    header = ("| task | model | success | status | steps | wall s | decider ms | "
              "text calls | total cost ($) |")
    lines = [header, "|" + "---|" * 9]

    def fmt_row(label: str, model: str, group: list[dict]) -> str:
        ok = sum(1 for r in group if r.get("success"))
        statuses = ",".join(sorted({str(r.get("status")) for r in group}))
        m_steps = _med([r.get("steps") for r in group])
        m_wall = _med([r.get("wall_s") for r in group])
        m_dec = _med([r.get("decider_ms") for r in group])
        m_txt = _med([r.get("text_calls") for r in group])
        m_cost = _med([r.get("total_cost") for r in group])
        return (
            f"| {label} | `{model}` | {ok}/{len(group)} | {statuses} | "
            f"{m_steps:g} | {m_wall:.1f} | {m_dec:.0f} | {m_txt:g} | ${m_cost:.5f} |"
        )

    for tid in task_ids:
        for model in models:
            grp = [r for r in rows if r["task"] == tid and r["model"] == model]
            if grp:
                lines.append(fmt_row(tid, model, grp))

    lines += ["", "**Totals / Medians by Model:**", "", header, "|" + "---|" * 9]
    for model in models:
        grp = [r for r in rows if r["model"] == model]
        if grp:
            lines.append(fmt_row("ALL", model, grp))
    return "\n".join(lines)


def main() -> None:
    p = argparse.ArgumentParser(description="Benchmark OpenRouter decision models in a decider-first loop")
    p.add_argument("--models", nargs="+", default=DEFAULT_MODELS, help="OpenRouter decision model slugs")
    p.add_argument("--text-model", default=decider.DEFAULT_TEXT_MODEL, help="OpenRouter text helper model")
    p.add_argument("--suite", choices=("all", "fixtures", "live"), default="all")
    p.add_argument("--tasks", nargs="+", help="Specific task IDs from evals/tasks.json")
    p.add_argument("--runs", type=int, default=1)
    p.add_argument("--max-steps", type=int, default=22)
    p.add_argument("--vision", action="store_true", help="Attach viewport screenshots to Decisions API state")
    p.add_argument("--key-file", help="Path to file containing OPENROUTER_API_KEY")
    p.add_argument("--no-clear-cookies", action="store_true")
    p.add_argument("--seed", type=int, default=42)
    args = p.parse_args()

    api_key = decider.load_openrouter_key(args.key_file)
    or_client = decider.OpenRouterClient(api_key)

    # Check browser reachability upfront
    try:
        probe = bc.BiDiClient(bc.ConnectionConfig(connect_timeout_s=3)).connect()
        probe.close()
    except Exception as exc:
        raise SystemExit(f"Browser not reachable on :9222 ({exc}). Start Zen or Firefox launcher first.") from exc

    all_tasks = json.loads((HERE / "tasks.json").read_text(encoding="utf-8"))["tasks"]
    if args.suite != "all":
        all_tasks = [t for t in all_tasks if t.get("suite") == args.suite]
    if args.tasks:
        wanted = set(args.tasks)
        all_tasks = [t for t in all_tasks if t["id"] in wanted]
    if not all_tasks:
        raise SystemExit("No matching tasks selected.")

    out_dir = HERE / "results"
    out_dir.mkdir(exist_ok=True)
    out_path = out_dir / f"cloud-decider-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"

    rng = random.Random(args.seed)
    today = datetime.date.today()
    rows: list[dict] = []

    with FixtureServer() as base:
        for run_idx in range(1, args.runs + 1):
            order = [(t, m) for t in all_tasks for m in args.models]
            rng.shuffle(order)
            for idx, (task, model) in enumerate(order, 1):
                prompt = render_prompt(task["prompt"], base, today=today)
                start_url = extract_start_url(prompt)
                goal = clean_goal(prompt)
                print(
                    f"[run {run_idx}/{args.runs} {idx:02d}/{len(order)}] {task['id']:20s} | {model}",
                    flush=True,
                )
                if not args.no_clear_cookies:
                    clear_browser_cookies()
                session = BrowserSession(idle_release=lambda: 0)
                try:
                    cfg = decider.DeciderConfig(
                        decider_model=model,
                        text_model=args.text_model,
                        max_steps=args.max_steps,
                        use_vision=args.vision,
                    )
                    agent = decider.CloudDeciderAgent(session, or_client, cfg)
                    res = agent.run(goal, start_url=start_url)
                    answer = ""
                    ans_cost = 0.0
                    ans_ms = 0.0
                    if res.get("page_text"):
                        try:
                            ares = agent.answer_from_page(goal, res["url"], res["title"], res["page_text"])
                            answer = ares["text"]
                            ans_cost = ares["cost"]
                            ans_ms = ares["ms"]
                        except Exception as exc:
                            answer = f"ERROR: {exc}"
                finally:
                    session.reset()

                success = bool(res.get("ok")) and grade(answer, task)
                m = res.get("metrics") or {}
                total_cost = round(float(m.get("total_cost") or 0.0) + ans_cost, 6)
                wall_s = round(float(res.get("wall_s") or 0.0) + ans_ms / 1000.0, 2)
                row = {
                    "run": run_idx,
                    "task": task["id"],
                    "suite": task.get("suite"),
                    "model": model,
                    "vision": args.vision,
                    "success": success,
                    "status": res.get("status"),
                    "steps": res.get("steps"),
                    "wall_s": wall_s,
                    "decider_calls": m.get("decider_calls", 0),
                    "decider_ms": m.get("decider_ms", 0.0),
                    "decider_input_tokens": m.get("decider_input_tokens", 0),
                    "decider_cost": m.get("decider_cost", 0.0),
                    "text_calls": m.get("text_calls", 0),
                    "text_ms": m.get("text_ms", 0.0),
                    "text_cost": round(float(m.get("text_cost") or 0.0) + ans_cost, 6),
                    "total_cost": total_cost,
                    "reflex": m.get("reflex"),
                    "blocked": res.get("blocked"),
                    "error": res.get("error"),
                    "final_url": res.get("url"),
                    "answer": answer[:300],
                    "trace": res.get("trace"),
                }
                rows.append(row)
                with out_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                tag = "PASS" if success else "FAIL"
                print(
                    f"   -> {tag} ({row['status']}) steps={row['steps']} wall={wall_s:.1f}s "
                    f"decider={row['decider_ms']:.0f}ms text_calls={row['text_calls']} "
                    f"cost=${total_cost:.5f} | {answer[:90]!r}",
                    flush=True,
                )

    print("\n" + summarize(rows, [t["id"] for t in all_tasks], args.models))
    print(f"\nSaved raw results: {out_path}")


if __name__ == "__main__":
    main()
