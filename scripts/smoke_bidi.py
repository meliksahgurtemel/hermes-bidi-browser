#!/usr/bin/env python3
"""Live smoke test: connect to a running browser over BiDi and exercise the basics.

    ./launchers/launch_zen.sh
    python scripts/smoke_bidi.py                                  # direct, ws://127.0.0.1:9222/session
    python scripts/smoke_bidi.py --webdriver http://127.0.0.1:4444 [--binary /path/to/Brave]

Opens one new tab, loads https://example.com, reads it back, then closes that tab.
Existing tabs are listed but never touched.
"""

from __future__ import annotations

import argparse
import base64
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bidi_client as bc  # noqa: E402


def step(label: str, fn):
    start = time.perf_counter()
    value = fn()
    print(f"  ok  {label:<28} {(time.perf_counter() - start) * 1000:7.1f} ms")
    return value


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ws", default="ws://127.0.0.1:9222/session")
    parser.add_argument("--webdriver", default="")
    parser.add_argument("--binary", default="")
    parser.add_argument("--url", default="https://example.com/")
    args = parser.parse_args()

    cfg = bc.ConnectionConfig(mode=bc.WEBDRIVER if args.webdriver else bc.DIRECT, ws_url=args.ws,
                              webdriver_url=args.webdriver or "http://127.0.0.1:4444", browser_binary=args.binary)
    client = bc.BiDiClient(cfg)
    try:
        step("connect + session", client.connect)
        print(f"      browser: {client.browser}  session: {client.session_id}")
        tabs = step("browsingContext.getTree", client.get_tree)
        for t in tabs:
            print(f"      tab {t['context'][:12]}…  {t['url']}")
        ctx = step("create tab", lambda: client.create_tab(background=True))
        nav = step(f"navigate {args.url}", lambda: client.navigate(ctx, args.url))
        print(f"      landed on: {nav.get('url')}")
        info = step("script.evaluate", lambda: client.evaluate(
            ctx, "({title: document.title, h1: document.querySelector('h1')?.textContent, "
                 "links: document.links.length, ready: document.readyState})"))
        print(f"      {info}")
        links = step("locateNodes (css a)", lambda: client.locate_nodes(ctx, {"type": "css", "value": "a"}, 5))
        print(f"      first link node: {links[0] if links else None}")
        shot = step("captureScreenshot", lambda: client.capture_screenshot(ctx))
        png = base64.b64decode(shot)
        is_png = png.startswith(b"\x89PNG\r\n\x1a\n")
        print(f"      screenshot: {len(png):,} bytes, PNG={is_png}")
        step("close tab", lambda: client.close_context(ctx))
        remaining = [t["context"] for t in client.get_tree()]
        assert ctx not in remaining, "tab did not close"
        print("smoke test passed")
        return 0
    except bc.BiDiError as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
