# Teardown: hermes-bidi-browser

> One-page product teardown. Sections marked ✏️ are yours to write; the rest is drafted from what
> building and measuring the plugin showed. Replace the results table with the output of
> `python evals/run_eval.py --runs 5` (it writes `evals/results/eval-<time>.md`).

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
- Reflexes after every navigation: reject cookie banners, wait out loading pages, stop on bot walls
  and error pages.
- Rules first, local model second: deterministic checks answer yes / no / unsure; only unsure
  questions reach the local decision model (Liquid d1-2B via llama.cpp).
- Eval harness: 5 tasks x 3 arms (`off`, `rules`, `decider`) through real Hermes chats.

## 3. Key decisions and why

| Decision | Alternative | Why |
|---|---|---|
| JSON step list | Python snippets like `browser_exec` | No in-process code execution; passes catalog review; deterministic evals |
| Gecko only in v1 | Chromium via chromedriver too | `browser_exec` already covers Chromium; chromedriver adds a version-matched install for no new users |
| Reject cookies by default | Accept (fewer broken pages) | Privacy-first audience; consent is the user's choice, not the agent's |
| Rules before the model | Model on every page | Rules settle most pages in milliseconds; the model is reserved for ambiguity |
| Ask only unsure questions | Ask all three every time | Each question re-reads the page: 1 question 231 ms vs 3 questions 802 ms on an M3 |
| llama.cpp primary, Ollama secondary | Ollama only | d1 support landed in llama.cpp first; same `/v1/systemone` format, so both work |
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
- **Plugin tool schemas are always deferred in Hermes**, adding one fixed round trip per chat.
- **Latency reality:** ~1.2 ms per input token for d1-2B Q4_K_M on a base M3, so ~230 ms per
  question, not 25-50 ms. Still roughly 10x cheaper than an LLM turn, with zero tokens.

## 5. Results

Model: ✏️ · Runs per task and arm: ✏️ · Hardware: Apple M3, 16 GB

✏️ Paste the "All tasks" table and the per-task table from `evals/results/eval-<time>.md`.

| arm | success | LLM calls | wall s | input tokens | decider calls |
|---|---|---|---|---|---|
| off | | | | | |
| rules | | | | | |
| decider | | | | | |

*Reading the numbers:* ✏️ Where did the reflexes save turns? Where did the model add value over the
rules (and where did it only add latency)? What did the control task cost?

## 6. Limits and next steps ✏️

- Two-layer consent dialogs ("Manage options" → "Reject all") are left open.
- Element numbers don't survive across turns (Gecko ids change per session).
- Ideas: offer the reflexes to `browser_exec` through a Hermes hook; a larger eval on live sites;
  per-site memory of consent choices.
