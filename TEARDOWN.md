# Product Teardown: hermes-bidi-browser

A product and engineering teardown of building a Gecko browser automation plugin for [Hermes Agent](https://github.com/NousResearch/hermes-agent), running controlled A/B evals on real chats, cutting an underperforming AI feature, and translating the findings into recommendations for Hermes core.

---

## 1. Problem

Hermes Agent's browser automation has two gaps that directly affect adoption, latency, and token cost:

1. **Engine lock-in.** Hermes's built-in `browser_exec` speaks Chrome DevTools Protocol (CDP), which only drives Chromium. Firefox removed CDP in version 129 and standardized on W3C WebDriver BiDi. Privacy-focused desktop users on **Zen, Firefox, and LibreWolf** (a core segment of the audience most likely to self-host an open-source agent) are locked out of browser automation unless they install and maintain a second Chromium browser.
2. **Frontier-model turns spent on page chores.** Every time an agent lands on a cookie wall, a client-side loading spinner, or a CAPTCHA/404 page, it pays a full LLM round trip: send the unusable page to the model, wait for the model to notice the chore, execute one trivial click or wait, and re-read the page.

---

## 2. What Shipped

- **`bidi_exec` + `bidi_status`:** A batched JSON step runner over W3C WebDriver BiDi (`goto`, `interactive_elements`, `page_text`, `fill`, `click`, `select`, `press`, `wait_for`, `tabs`, `dialog`, `screenshot`, `js`). Nothing the model sends is executed in the Hermes host process, and predictable multi-step flows run in one tool call.
- **Deterministic local reflexes (`reflexes.py`):** Automatic post-navigation checks that reject cookie banners (15 CMPs + generic overlays, shadow DOM, and nested iframes, never accepting by default), wait out loading pages (up to 8 s), and halt batches immediately on CAPTCHAs or 4xx/5xx error pages. Zero extra models or services to install.
- **Zero-friction Gecko launchers:** Dedicated-profile launch scripts for Zen, Firefox, and LibreWolf that run safely alongside the user's everyday browser window.
- **Non-intrusive background execution & human handoff:** Tabs open and run in the background by default (`focus_tabs: false`, backed by `user.js` focus guards) so automation never steals OS or tab focus while the user works elsewhere. When a site hits a CAPTCHA, bot check, or login wall, the agent parks that tab quietly, finishes any independent work in other background tabs first, and then prompts the user through Hermes's `clarify` tool with the parked tab number and URL.
- **Controlled A/B eval harness (`evals/run_eval.py`):** 10 tasks (5 local fixtures + 5 read-only live sites), interleaved across `reflexes: off` vs `on`, measuring task completion, LLM turns, wall-clock latency, prompt/output tokens, and per-check reflex telemetry.

---

## 3. Key Product Decisions & Tradeoffs

| Decision | Alternative considered | Why |
|---|---|---|
| **Gecko-only in v1** | Support Chromium out of the box too | Initially aimed for one cross-engine plugin, but Chromium BiDi still requires a version-matched external driver (`chromedriver`), whereas Gecko speaks BiDi natively with nothing extra to install. Adding driver setup friction to duplicate Hermes's built-in `browser_exec` wasn't worth it. |
| **Structured JSON step list** | Executing Python snippets like `browser_exec` | Eliminates arbitrary code execution in the Hermes host process, passes plugin catalog security checks cleanly, and makes batching/evals deterministic. |
| **Reject cookies by default** | Accept by default (fewer edge cases) | Privacy-first users shouldn't have an agent silently consent to tracking on their behalf. Accept-only banners are left open unless the user sets `cookie_policy: accept`. |
| **Rule-based reflexes only on `main`** | Rules + local 2B decision model | Measured the local 2B fallback model in A/B evals: it barely moved metrics while adding a 1.1 GB install and background server (Section 5). |
| **Release the BiDi session every turn** | Hold one persistent session | Gecko allows one BiDi session at a time, never drops it on its own, and Hermes's gateway exits via `os._exit` without running `atexit`. Releasing per turn prevents orphaned browser locks. |
| **Background tabs + park-and-continue handoff via `clarify`** | Raise the browser window on `new_tab` / CAPTCHA, or block inside a tool call | Stealing OS focus while the user works elsewhere breaks trust in a desktop agent, and blocking inside a browser tool call risks timeouts and prevents working on other tabs. Running silently in the background, parking blocked tabs while finishing independent sites, and prompting via Hermes's `clarify` tool lets the user step in on their own schedule. |
| **Dropped: SearXNG, sidebar UI** | Bundle search & UI surfaces | Out of scope for a browser-control plugin. Hermes already owns search and chat surfaces. |

---

## 4. What Building It Revealed

Building and validating the plugin against real Hermes sessions uncovered both browser-engine quirks and real platform friction in Hermes itself:

- **Gecko session lifecycle is unforgiving.** Only one BiDi session can attach at a time and Gecko never times out a dead client. A crashed process locks the browser until restarted. Releasing at `on_session_end` (with an idle timer backstop) and restoring the active tab by `(index, URL)` across reconnects solved it cleanly.
- **Gecko silently dismisses `confirm()` dialogs** under default capabilities (quietly clicking "Cancel"). Overriding `unhandledPromptBehavior` to keep prompts open and surfacing them via `dialog` prevents silent state corruption.
- **Gecko doesn't implement BiDi's `innerText` locator yet.** Resolved `text:` targets via sandboxed in-page matching across open shadow roots.
- **`readyState === "interactive"` is not "loading".** News sites hold the `load` event for slow third-party ad/analytics scripts. Treating `interactive` pages with real text as loading added an unnecessary 8 s penalty to every visit.
- **Hermes config YAML coercion footgun.** `hermes config set ... reflexes off` writes bare `off`, which YAML 1.1 loads as boolean `False`. That silently broke string comparisons until the plugin handled booleans explicitly (caught by the eval's per-chat mode verification).
- **Deferred plugin schemas add a fixed round-trip tax.** Plugin tool schemas are always deferred in Hermes, adding one mandatory tool-discovery turn to every chat.
- **Real multi-step tasks spend their turns on UI widgets, not chores.** Google Flights took 13–24 LLM calls (~313k–400k prompt tokens) and Booking took 7–11 calls. Date pickers, typeahead autocomplete, and dynamic filters completely dominate total cost.

---

## 5. The Decision Model Experiment: Built, Measured, Deferred

My original idea was a **decider-first loop**: route each browser step through a fast, specialized decision model first (for element grounding, checking page state, and picking clicks) and only escalate to the frontier LLM for planning and text generation, similar to Browser Use's [jev-ultrafast](https://github.com/browser-use/jev-ultrafast) design.

In the first prototype (preserved on branch `experiment/decider`), the decision model (`Liquid d1-2B Q4_K_M` via `llama.cpp`) was wired differently, as a **local fallback classifier inside the reflex layer**, answering "cookie banner?", "CAPTCHA?", or "still loading?" only when deterministic rules were unsure.

What measuring it showed:
- **Good as a classifier:** 14/15, 15/15, and 14/15 accuracy on 15 labelled pages at ~250–310 ms per question on an Apple M3 (~1.2 ms per input token).
- **Rarely needed in the fallback role:** Deterministic rules were 42/42 when firm and unsure on only 3 of 45 checks.
- **Negligible end-to-end impact as a fallback:** Across a 40-chat eval it fired 19 times and changed an outcome twice (both on a synthetic fixture). Overall delta vs. rules alone: **LLM calls -1%, wall time +3%, prompt tokens -2%**.
- **Too heavy for that gain:** Required a 1.1 GB model download, a background server (~1.5 GB RAM), and six extra settings, so it was cut from `main`.
- **Initial signal on the original decider-first idea:** A quick grounding test with local `d1-2B` picked the right element on **9/15 intents**, promising on speed and cost, not yet accurate enough to ship.

**Product takeaway:** What failed wasn't the decider-first concept. It was pairing a small quantized local 2B model with a fallback-only role where rules already covered 90%+ of cases. Testing the true **decider-first loop** with a stronger hosted decision model (for example, larger Liquid `d1` / `jev` models via OpenRouter) removes the 1.1 GB local setup burden and is the most promising next experiment for cutting turns on widget-heavy tasks.

---

## 6. Evaluation Results

Baseline A/B run: **10 tasks × 2 arms × 2 interleaved runs = 40 real Hermes chats** (`gpt-6.1-sol`, Apple M3 16 GB). Full per-task breakdown in [evals/benchmark.md](evals/benchmark.md).

| Suite (10 chats per arm) | Arm | Success | LLM calls | Wall time | Prompt tokens |
|---|---|---:|---:|---:|---:|
| **Fixtures** (banners, slow apps, control) | reflexes off | 10/10 | 52 | 144 s | 405k |
| **Fixtures** | reflexes on | 10/10 | **45 (-13%)** | **138 s (-4%)** | **345k (-15%)** |
| **Live sites** (read-only) | reflexes off | 10/10 | 75 | 299 s | 844k |
| **Live sites** | reflexes on | 10/10 | 83 (+11%) | 359 s (+20%) | 1,055k (+25%) |

### What the numbers actually mean

1. **Where chores exist, deterministic reflexes reliably save a full turn.** On `consent_wall`, `slow_app`, and `slow_search`, reflexes cut median LLM calls by 1 turn each and reduced fixture prompt tokens by **15%**, while adding zero turn overhead on the clean Wikipedia control (`4 -> 4` calls).
2. **The live-site baseline exposed a methodology flaw and a bigger product truth.** Zero cookie banners appeared across all 20 live chats because the automation profile persisted consent choices from earlier runs, and the `+11%` live-suite delta was driven by run-to-run variance on a single Google Flights trajectory (24 calls vs. 13–15). `evals/run_eval.py` now clears browser cookies via BiDi `storage.deleteCookies` between chats so future live runs test first-visit banners cleanly.
3. **The strategic surprise:** Going in, I expected cookie banners and spinners to be the main turn sink in browser automation. The eval proved otherwise on real multi-step workflows: **interactive UI widgets** (flight date pickers, hotel search autocomplete) account for 5–10× more turns and tokens than page chores. Reflexes are worth keeping as cheap, fail-safe hygiene, not as the primary lever for complex-task latency.

---

## 7. Recommendations for Hermes Agent

Building a stateful browser plugin end-to-end surfaced four concrete product opportunities for Hermes core:

1. **P1: Stateful plugin shutdown hook & typed config writes**
   - *Problem:* Gateway restarts call `os._exit`, skipping `atexit` and leaving external resources (browser sessions, sockets, subprocesses) orphaned. Also, `hermes config set` stores bare `off`/`on` as YAML booleans even when `config_schema` declares `type: str`.
   - *Proposal:* Add a bounded `on_shutdown` plugin lifecycle hook before gateway exit and quote string values in `hermes config set` when `config_schema` specifies `str`.
2. **P1: Widget-aware browser primitives (date pickers, comboboxes, autocomplete)**
   - *Problem:* Live travel/e-commerce tasks spend 70%+ of their turns and ~300k–400k prompt tokens fighting custom date pickers and typeahead fields.
   - *Proposal:* Invest in higher-level interaction primitives (or a hosted decider-first grounding loop) for multi-step widgets rather than optimizing single-click chore handlers further.
3. **P2: Converge built-in `browser_exec` onto WebDriver BiDi + core reflexes**
   - *Problem:* CDP locks Hermes core to Chromium while W3C WebDriver BiDi is now the cross-engine standard supported natively in Gecko and via Chrome/WebDriver.
   - *Proposal:* Adopt BiDi as the core browser transport and fold lightweight deterministic reflexes (cookie reject, spinner wait, CAPTCHA/error fast-fail) into the built-in browser tool.
4. **P2: Opt-in eager schemas for active user-enabled plugins**
   - *Problem:* Always deferring plugin tool schemas adds a fixed +1 LLM round trip to every chat that uses a plugin.
   - *Proposal:* Allow users (or explicitly pinned toolsets) to mark high-frequency plugins as eager so first-turn latency matches built-in tools.

---

## 8. Known Limits & Next Steps

- **Two-layer consent flows** ("Manage options" → "Reject all") and unrecognised non-English wording are intentionally left to the agent rather than risking wrong clicks.
- **Element numbers don't survive across turns** because Gecko re-issues node IDs per session when the browser is released between turns.
- **Next benchmark:** Re-run `evals/run_eval.py --runs 3` with the new per-chat `storage.deleteCookies` reset to measure live-site banner dismissal cleanly.
- **Next architecture bet:** Prototype a **decider-first loop** using a hosted decision model (e.g., via OpenRouter) specifically benchmarked on the widget-heavy `live_google_flights` and `live_booking` tasks.
