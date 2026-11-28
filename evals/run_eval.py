#!/usr/bin/env python3
"""A/B eval of the bidi-browser reflexes through real Hermes chats.

Runs every task in evals/tasks.json as a one-shot ``hermes chat`` under each reflex mode (arm):

    off   no reflexes: the model handles banners, spinners and walls itself
    on    the plugin's local reflexes (the default)

and reports per task and arm: success rate, LLM calls (turns), wall-clock time, prompt and output
tokens, bidi_exec calls, and from the plugin's telemetry the reflex work done locally (banners
dismissed, time spent waiting, pages flagged as blocked).

Runs are interleaved (round 1: every task under every arm in shuffled order, then round 2, ...)
so drift in the provider's latency spreads evenly across arms.

Prerequisites: the plugin is enabled in Hermes and ./launchers/launch_zen.sh is running. The eval switches
``plugins.entries.bidi-browser.settings.reflexes`` between arms and restores it at the end.

    python evals/run_eval.py --runs 2                    # 10 tasks x 2 arms x 2 runs
    python evals/run_eval.py --runs 1 --suite fixtures   # quick smoke run on the local fixtures
    python evals/run_eval.py --report evals/results/<file>.jsonl   # re-print a saved run
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import random
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from fixtures import FixtureServer  # noqa: E402

SETTING = "plugins.entries.bidi-browser.settings.reflexes"
ARMS = ("off", "on")
SESSION_RE = re.compile(r"local-[0-9a-f]{20,}")
HERMES_HOME = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
TELEMETRY = HERMES_HOME / "plugin-data" / "bidi-browser" / "telemetry.jsonl"


# ─── Hermes plumbing ─────────────────────────────────────────────────────────

def hermes(*args: str, timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["hermes", *args], capture_output=True, text=True, timeout=timeout)


def current_setting() -> str | None:
    out = hermes("config", "get", SETTING).stdout.strip().splitlines()
    value = out[-1].strip() if out else ""
    return None if not value or "not set" in value.lower() else value


def set_arm(arm: str | None) -> None:
    if arm is None:
        hermes("config", "unset", SETTING)
    else:
        result = hermes("config", "set", SETTING, arm)
        if result.returncode != 0:
            raise SystemExit(f"could not set {SETTING}: {result.stderr or result.stdout}")


def run_chat(prompt: str, timeout: float, model: str | None) -> dict:
    cmd = ["chat", "--oneshot", "-t", "bidi-browser,skills", "--source", "tool", "-q", prompt]
    if model:
        cmd[1:1] = ["-m", model]
    started = time.monotonic()
    try:
        proc = hermes(*cmd, timeout=timeout)
        output, code = proc.stdout + proc.stderr, proc.returncode
    except subprocess.TimeoutExpired as exc:
        output, code = (exc.stdout or "") if isinstance(exc.stdout, str) else "", -1
    wall = time.monotonic() - started
    match = SESSION_RE.search(output)
    return {"session": match.group(0) if match else None, "exit": code, "wall_s": round(wall, 2),
            "log_tail": output[-600:]}


def export_session(session_id: str) -> dict | None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "s.jsonl"
        hermes("sessions", "export", str(path), "--format", "jsonl", "--session-id", session_id)
        if not path.exists():
            return None
        lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        return json.loads(lines[0]) if lines else None


def clear_browser_cookies() -> None:
    """Delete cookies over BiDi so live sites show fresh consent banners on every chat."""
    try:
        import bidi_client as bc
        client = bc.BiDiClient(bc.ConnectionConfig(connect_timeout_s=5)).connect()
        try:
            client.send("storage.deleteCookies", {})
        finally:
            client.close()
    except Exception as exc:  # noqa: BLE001 - best-effort reset
        print(f"  WARNING: could not clear browser cookies before chat: {exc}", flush=True)


def render_prompt(template: str, base: str, today: datetime.date | None = None) -> str:
    anchor = today or datetime.date.today()
    depart = anchor + datetime.timedelta(days=45)
    ret = depart + datetime.timedelta(days=2)
    fmt = lambda d: f"{d.strftime('%B')} {d.day}, {d.year}"  # noqa: E731
    return (
        template
        .replace("{base}", base)
        .replace("{depart_date}", fmt(depart))
        .replace("{return_date}", fmt(ret))
    )


def grade(answer: str, task: dict) -> bool:
    """Fixtures: an exact expected string. Live sites: a plausible answer (regex) with no failure words."""
    lowered = answer.lower()
    if task.get("expect_any"):
        return any(e.lower() in lowered for e in task["expect_any"])
    if any(word in lowered for word in task.get("fail_if_any", [])):
        return False
    return bool(re.search(task.get("expect_regex", r"\S"), answer))


def session_metrics(rec: dict, task: dict) -> dict:
    messages = rec.get("messages") or []
    answer = ""
    for m in reversed(messages):
        if m.get("role") == "assistant" and isinstance(m.get("content"), str) and m["content"].strip():
            answer = m["content"]
            break
    bidi_calls = sum(1 for m in messages if m.get("role") == "tool" and m.get("tool_name") == "bidi_exec")
    return {
        "success": grade(answer, task),
        "llm_calls": rec.get("api_call_count"),
        "input_tokens": rec.get("input_tokens") or 0,
        "cache_read_tokens": rec.get("cache_read_tokens") or 0,
        "output_tokens": rec.get("output_tokens") or 0,
        "bidi_calls": bidi_calls,
        "model": rec.get("model"),
        "answer": answer[:300],
    }


def telemetry_for(session_id: str) -> dict:
    totals = {"reflex_checks": 0, "dismissed": 0, "waited_ms": 0, "blocked": 0,
              "modes_seen": []}
    if not TELEMETRY.exists():
        return totals
    for line in TELEMETRY.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("session") != session_id or row.get("kind") != "batch":
            continue
        if row.get("mode") not in totals["modes_seen"]:
            totals["modes_seen"].append(row.get("mode"))
        totals["reflex_checks"] += row.get("checks", 0)
        totals["dismissed"] += row.get("dismissed", 0)
        totals["waited_ms"] += row.get("waited_ms", 0)
        totals["blocked"] += row.get("blocked", 0)
    return totals


# ─── preflight ───────────────────────────────────────────────────────────────

def preflight(arms: list[str]) -> None:
    if not shutil.which("hermes"):
        raise SystemExit("hermes CLI not found on PATH")
    listed = hermes("plugins", "show", "bidi-browser").stdout
    if "Status: enabled" not in listed:
        raise SystemExit("bidi-browser is not enabled: hermes plugins enable bidi-browser")
    try:
        import bidi_client as bc
        client = bc.BiDiClient(bc.ConnectionConfig(connect_timeout_s=3)).connect()
        client.close()
    except Exception as exc:  # noqa: BLE001 - report any failure plainly
        raise SystemExit(f"browser not reachable ({exc}). Start it: ./launchers/launch_zen.sh") from exc


# ─── report ──────────────────────────────────────────────────────────────────

def _median(values):
    values = [v for v in values if v is not None]
    return statistics.median(values) if values else None


def summarize(rows: list[dict], task_ids: list[str], arms: list[str],
              suites_by_task: dict[str, str] | None = None) -> str:
    excluded = [r for r in rows if r.get("arm_ok") is False]
    rows = [dict(r) for r in rows if r.get("arm_ok") is not False]
    lines = []
    if excluded:
        lines += [f"> {len(excluded)} chat(s) excluded: the plugin ran a different reflex mode than the arm.", ""]
    for r in rows:  # Hermes splits the prompt between fresh and cached tokens differently per run
        r["prompt_tokens"] = (r.get("input_tokens") or 0) + (r.get("cache_read_tokens") or 0)
    header = ("| task | arm | success | LLM calls | bidi calls | wall s | prompt tok (input+cached) | "
              "output tok | banners | waited ms | blocked |")
    lines += [header, "|" + "---|" * 11]

    def row_for(label: str, arm: str, group: list[dict]) -> str:
        ok = [r for r in group if r.get("success") is not None]
        rate = f"{sum(r['success'] for r in ok)}/{len(ok)}" if ok else "-"

        def med(key, fmt="{:.0f}"):
            m = _median([r.get(key) for r in group])
            return fmt.format(m) if m is not None else "-"
        return (f"| {label} | {arm} | {rate} | {med('llm_calls', '{:g}')} | {med('bidi_calls', '{:g}')} | "
                f"{med('wall_s', '{:.1f}')} | {med('prompt_tokens')} | "
                f"{med('output_tokens')} | "
                f"{med('dismissed', '{:g}')} | {med('waited_ms')} | {med('blocked', '{:g}')} |")

    for task in task_ids:
        for arm in arms:
            group = [r for r in rows if r["task"] == task and r["arm"] == arm]
            if group:
                lines.append(row_for(task, arm, group))
    lines.append("")
    lines.append("**All tasks (medians per chat):**")
    lines.append("")
    lines += [header, "|" + "---|" * 11]
    for arm in arms:
        group = [r for r in rows if r["arm"] == arm]
        if group:
            lines.append(row_for("all", arm, group))
    base_arm = "off" if any(r["arm"] == "off" for r in rows) else (arms[0] if arms else None)

    def _deltas(subset: list[dict], prefix: str) -> None:
        base = [r for r in subset if r["arm"] == base_arm]
        if not base:
            return
        for arm in arms:
            if arm == base_arm:
                continue
            group = [r for r in subset if r["arm"] == arm]
            if not group:
                continue
            parts = []
            for key, name in (("llm_calls", "LLM calls"), ("wall_s", "wall time"),
                              ("prompt_tokens", "prompt tokens"), ("output_tokens", "output tokens")):
                b, a = sum(r.get(key) or 0 for r in base), sum(r.get(key) or 0 for r in group)
                if b:
                    parts.append(f"{name} {100 * (a - b) / b:+.0f}%")
            lines.append(f"- **{prefix}{arm} vs {base_arm}** (totals): " + ", ".join(parts))

    if base_arm:
        lines.append("")
        _deltas(rows, "")
        if suites_by_task:
            suites = list(dict.fromkeys(suites_by_task.get(t, "fixtures") for t in task_ids))
            if len(suites) > 1:
                for suite in suites:
                    subset = [r for r in rows if suites_by_task.get(r["task"], "fixtures") == suite]
                    _deltas(subset, f"{suite} — ")
    return "\n".join(lines)


# ─── main ────────────────────────────────────────────────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--arms", default=",".join(ARMS))
    parser.add_argument("--tasks", default="all", help="comma-separated task ids, or all")
    parser.add_argument("--suite", default="all", help="fixtures, live, or all")
    parser.add_argument("--port", type=int, default=8765, help="fixture site port")
    parser.add_argument("--model", default=None, help="pin the Hermes model (default: your configured one)")
    parser.add_argument("--timeout", type=float, default=240, help="seconds per chat")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--keep-cookies", action="store_true",
                        help="do not clear browser cookies between chats (default clears them so consent banners reappear)")
    parser.add_argument("--report", type=Path, help="print the summary of a saved results file and exit")
    args = parser.parse_args()

    spec = json.loads((HERE / "tasks.json").read_text(encoding="utf-8"))["tasks"]
    suites_by_task = {t["id"]: t.get("suite", "fixtures") for t in spec}
    if args.report:
        rows = [json.loads(line) for line in args.report.read_text(encoding="utf-8").splitlines() if line.strip()]
        by_id = {t["id"]: t for t in spec}
        for row in rows:  # re-grade saved answers with the current graders
            if row.get("answer") is not None and row["task"] in by_id:
                row["success"] = grade(row["answer"], by_id[row["task"]])
        print(summarize(rows, [t["id"] for t in spec], [a for a in ARMS if any(r["arm"] == a for r in rows)],
                        suites_by_task))
        return 0

    arms = [a.strip() for a in args.arms.split(",") if a.strip()]
    if any(a not in ARMS for a in arms):
        raise SystemExit(f"arms must be among {ARMS}")
    tasks = spec if args.tasks == "all" else [t for t in spec if t["id"] in args.tasks.split(",")]
    if args.suite != "all":
        tasks = [t for t in tasks if t.get("suite", "fixtures") == args.suite]
    if not tasks:
        raise SystemExit("no matching tasks")
    preflight(arms)

    out_dir = HERE / "results"
    out_dir.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    results_path = out_dir / f"eval-{stamp}.jsonl"
    original = current_setting()
    rng = random.Random(args.seed)
    rows: list[dict] = []
    total = args.runs * len(tasks) * len(arms)
    print(f"{total} chats: {len(tasks)} tasks x {len(arms)} arms x {args.runs} runs -> {results_path}")

    try:
        with FixtureServer(args.port) as base:
            n = 0
            for run in range(1, args.runs + 1):
                for task in tasks:
                    order = list(arms)
                    rng.shuffle(order)
                    for arm in order:
                        n += 1
                        set_arm(arm)
                        if not args.keep_cookies:
                            clear_browser_cookies()
                        prompt = render_prompt(task["prompt"], base)
                        chat = run_chat(prompt, args.timeout, args.model)
                        row = {"task": task["id"], "arm": arm, "run": run, **chat}
                        if chat["session"]:
                            time.sleep(0.5)  # let the session finish writing
                            rec = export_session(chat["session"])
                            if rec:
                                row.update(session_metrics(rec, task))
                            row.update(telemetry_for(chat["session"]))
                            seen = row.get("modes_seen") or []
                            row["arm_ok"] = seen == [arm]
                            if not row["arm_ok"]:
                                print(f"  WARNING: {task['id']} ran with reflexes={seen or 'unknown'}, "
                                      f"expected {arm}; excluded from the summary", flush=True)
                        rows.append(row)
                        with results_path.open("a", encoding="utf-8") as fh:
                            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                        status = "ok " if row.get("success") else "FAIL"
                        print(f"[{n:>3}/{total}] {status} {task['id']:<18} {arm:<8} "
                              f"llm={row.get('llm_calls')} bidi={row.get('bidi_calls')} "
                              f"wall={row['wall_s']:.1f}s in={row.get('input_tokens')} "
                              f"banners={row.get('dismissed', 0)} waited={row.get('waited_ms', 0)}ms", flush=True)
    finally:
        set_arm(original)
        print(f"restored {SETTING} = {original or '(default)'}")

    summary = summarize(rows, [t["id"] for t in tasks], arms, suites_by_task)
    summary_path = results_path.with_suffix(".md")
    model = next((r.get("model") for r in rows if r.get("model")), "unknown")
    summary_path.write_text(f"# bidi-browser reflex eval, {stamp}\n\nModel: {model}. Runs per task and arm: "
                            f"{args.runs}. Medians unless noted.\n\n{summary}\n", encoding="utf-8")
    print()
    print(summary)
    print(f"\nsaved {results_path} and {summary_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
