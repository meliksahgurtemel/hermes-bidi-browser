# Teardown: hermes-bidi-browser

> One-page product teardown. Sections marked ✏️ are yours to write; the rest is drafted from what
> building and measuring the plugin showed. Replace the results table with the output of
> `python evals/run_eval.py --runs 2` (it writes `evals/results/eval-<time>.md`).

## 1. Problem ✏️

Two costs in Hermes's browser automation:

1. **Engine lock-in.** `browser_exec` speaks CDP, so it drives Chromium only. Firefox removed CDP in
   version 129; Zen, Firefox and LibreWolf users (privacy-first, often the users most likely to
   self-host an agent) have no browser tool.
2. **Turns spent on chores.** Cookie banners, spinners and bot walls each cost the frontier model a
   turn: it reads the page, notices the chore, acts, reads again.

*Who has this problem, how often, and what it costs them:* ✏️

## 2. What shipped

- `bidi_exec`: batched JSON steps over W3C WebDriver BiDi (no code execution in the agent process).
- Reflexes after every navigation, all deterministic: reject cookie banners, wait out loading pages,
  stop on bot walls and error pages. Nothing to install beyond the browser.
- Eval harness: 10 tasks (5 local fixtures, 5 read-only live sites), reflexes off vs on, through real
  Hermes chats.

## 3. Key decisions and why

| Decision | Alternative | Why |
|---|---|---|
| JSON step list | Python snippets like `browser_exec` | No in-process code execution; passes catalog review; deterministic evals |
| Gecko only in v1 | Chromium via chromedriver too | `browser_exec` already covers Chromium; chromedriver adds a version-matched install for no new users |
| Reject cookies by default | Accept (fewer broken pages) | Privacy-first audience; consent is the user's choice, not the agent's |
| Rules only, no local model | Rules + a local decision model | Measured: the model rarely changed an outcome and cost a 1.1 GB install (section 5) |
| Release the browser every turn | Hold one session | Gecko keeps one session forever and the gateway exits via `os._exit` |
| Dropped: SearXNG, sidebar UI | Build them | Not needed for the plugin's job; Hermes already has search and chat surfaces |

## 4. What building it revealed

- **Gecko never drops a BiDi session on its own** and allows only one. A crashed or restarted client
  locks the browser until it restarts. Fix: release at the end of every turn.
- **Gecko issues new tab and element ids in every session**, so state can't be carried across turns
  by id. Fix: remember the current tab by position and URL.
- **Gecko silently dismisses `confirm()` dialogs** under default settings, quietly choosing "Cancel".
  Fix: keep dialogs open and report them.
- **Gecko doesn't implement BiDi's `innerText` locator yet.** Fix: text targets resolved in-page.
- **"Interactive" isn't "loading".** News sites hold the load event for slow third-party scripts;
  treating that as loading would add 8 s to every visit.
- **YAML reads `off` as `false`.** `hermes config set ... reflexes off` silently did nothing until the
  plugin learned to read booleans; the eval's per-chat mode check caught it.
- **Plugin tool schemas are always deferred in Hermes**, adding one fixed round trip per chat.
- **Real tasks spend their turns on widgets, not chores.** Google Flights took 20-26 LLM calls and
  ~400k prompt tokens per run; Booking ~13 calls. Date pickers and autocomplete fields dominate.

## 5. The local decider: built, measured, deferred

A local decision model (Liquid d1-2B Q4_K_M via llama.cpp, `/v1/systemone`) answered "cookie
banner?", "CAPTCHA?", "still loading?" whenever the rules were unsure. Code: branch `experiment/decider`.

- **Accurate as a classifier:** 14/15, 15/15 and 14/15 on 15 labelled pages; ~250-310 ms per question
  on an Apple M3 (~1.2 ms per input token; each extra question re-reads the page).
- **Rarely needed:** the rules were never wrong when firm (42/42) and unsure on 3 of 45 answers.
- **Rarely decisive:** in a 40-chat eval it was called 19 times and changed an outcome twice, both on
  a fixture built for it. Overall: LLM calls -1%, wall time +3%, prompt tokens -2% vs rules alone.
- **Cost:** a 1.1 GB model, a background server (~1.5 GB RAM), six settings, its own failure modes.
- **Where it could matter:** a *decider-first* loop (Browser Use's jev-ultrafast design), where the
  decision model picks each click and the LLM only writes text. A quick grounding test with d1-2B
  picked the right element for 9 of 15 intents: promising on speed and cost, not yet on accuracy.

## 6. Results

Model: gpt-6.1-sol (Hermes, Codex sign-in) · 10 tasks x 2 arms x 2 runs = 40 chats, interleaved ·
Hardware: Apple M3, 16 GB · Run: `evals/results/eval-20261128-151027` (re-graded after a grader fix:
the price check missed "EUR")

Totals per suite (sum over the 10 chats of each arm):

| suite | arm | success | LLM calls | wall time | prompt tokens |
|---|---|---|---|---|---|
| fixtures (banners, slow pages, control) | reflexes off | 10/10 | 52 | 144 s | 405k |
| fixtures | reflexes on | 10/10 | **45 (-13%)** | 138 s (-4%) | **345k (-15%)** |
| live sites (read-only) | reflexes off | 10/10 | 75 | 299 s | 844k |
| live sites | reflexes on | 10/10 | 83 (+11%) | 359 s (+20%) | 1,055k (+25%) |

Per task (median LLM calls, off -> on): consent wall 5 -> 4 · slow app 5 -> 4 · slow search 6 -> 5 ·
German consent wall 6 -> 5.5 (known gap) · Wikipedia control 4 -> 4 · Amazon 5.5 -> 6 ·
Google Flights 14 -> 19.5 · Booking 9 -> 7 · Allrecipes 5 -> 5 · Guardian 4 -> 4.

*What the data says (draft):*
- **Where chores exist, the reflexes remove a turn each:** consent wall, slow app and slow search all
  dropped by one LLM call, cutting prompt tokens by 15% on the fixture suite. The control page cost
  nothing extra.
- **On the live sites there were no chores to remove.** No consent banners appeared (the automation
  profile kept the consent choices from earlier runs) and no bot walls. The live difference is run-to-
  run variance, dominated by one Google Flights run that took 24 LLM calls instead of 13-15.
- **Live tasks spend their turns on widgets** (Flights 13-24 calls, Booking 7-11), not on chores.
- **Caveat:** 2 runs per arm is too few for the live suite; site data should be reset before each chat
  so banners reappear (see next steps).

✏️ Your reading of the numbers.

## 7. Limits and next steps ✏️

- Two-layer consent dialogs ("Manage options" -> "Reject all") and banners in unrecognised wording
  are left open.
- Element numbers don't survive across turns (Gecko ids change per session).
- Eval: clear site data before every chat so live banners reappear; more runs on the live suite.
- Ideas: widget helpers (date picker, autocomplete) for the turns real tasks actually spend; a
  decider-first loop with a larger decision model; offering the reflexes to `browser_exec`.
