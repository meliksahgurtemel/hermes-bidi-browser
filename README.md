# hermes-bidi-browser

Drive **Zen, Firefox and LibreWolf** from [Hermes Agent](https://github.com/NousResearch/hermes-agent)
over the W3C **WebDriver BiDi** standard, with deterministic local **reflexes** that handle the
routine chores (cookie banners, spinners, bot walls) that otherwise cost the agent a full LLM turn.

Hermes's built-in `browser_exec` speaks Chrome DevTools Protocol, so it only drives Chromium. Firefox
dropped CDP in version 129 and now speaks only BiDi. This plugin fills that gap with zero extra
drivers to install.

| | Chromium (Chrome, Brave) | Gecko (Zen, Firefox, LibreWolf) |
|---|---|---|
| Hermes `browser_exec` (CDP) | built in | not supported |
| `bidi_exec` (this plugin) | experimental, needs `chromedriver` | built in, nothing to install |

> **Looking for the product story, tradeoffs, and A/B eval data?** Read [TEARDOWN.md](TEARDOWN.md)
> (including why Chromium and a local 2B decision model were cut from v1, and what the live evals
> revealed about where browser agents actually spend tokens).

## Demo

Hermes driving Firefox over WebDriver BiDi to compare summer JFK to Barcelona flights across multiple sites (10x speed):

https://github.com/user-attachments/assets/570a2096-cf5e-4b88-9906-97dba8233009

## How it works

```mermaid
flowchart LR
    LLM["Hermes agent<br/>(frontier model)"] -- "bidi_exec(steps)" --> T["tools.py<br/>step runner"]
    T --> S["session.py<br/>Gecko session & tab lifecycle"]
    S -- "W3C WebDriver BiDi<br/>ws://127.0.0.1:9222" --> B["Zen / Firefox / LibreWolf<br/>(dedicated profile)"]
    T --> R["reflexes.py<br/>rules & telemetry"]
    R -- telemetry.jsonl --> E["evals/run_eval.py"]
```

- **One batched tool.** The model sends a list of steps (`goto`, `fill`, `click`, `page_text`, ...)
  and gets every result back in one call, so a search-and-read task is one turn instead of four.
  Steps are JSON, not code: nothing the model sends is executed in the Hermes process.
- **Deterministic reflexes.** After each navigation the tool checks the page locally:
  - **Cookie banner:** rejected (or closed), never accepted unless you set `cookie_policy: accept`.
  - **Still loading:** waits and re-checks (up to 8 s) instead of handing back a spinner.
  - **CAPTCHA, bot wall or error page:** stops the batch and says so plainly.
- **Zero extra models or drivers.** 15 consent platforms, generic, shadow-DOM and nested-iframe
  banners, CAPTCHA widgets, HTTP status and spinners. When the rules can't tell, the reflex does
  nothing and the agent sees the page as it is.
- **Single runtime dependency:** `websockets`. Everything else is Python stdlib.

## Quickstart (2 minutes)

```bash
# 1. Install and enable the plugin
hermes plugins install meliksahgurtemel/hermes-bidi-browser --enable

# 2. Start Zen with its own automation profile (your everyday Zen keeps running)
~/.hermes/plugins/bidi-browser/launchers/launch_zen.sh

# 3. Ask Hermes
hermes chat -q "Using the Zen browser tools, open wikipedia.org, search for WebDriver BiDi and summarize the article"
```

Firefox and LibreWolf: use `launch_firefox.sh` or `launch_librewolf.sh` instead.

## Tools

**`bidi_exec(steps, timeout_s=60)`**: up to 40 steps per call, run in order, stopping at the first failure.

| Step | Example |
|---|---|
| navigate | `{"goto": "https://example.com"}`, `{"back": {}}`, `{"reload": {}}` |
| read | `{"page_text": {"max_chars": 8000}}`, `{"interactive_elements": {"filter": "price"}}`, `{"screenshot": {}}` |
| act | `{"click": 7}`, `{"fill": {"target": 4, "text": "…", "submit": true}}`, `{"select": {"target": "#size", "value": "L"}}`, `{"press": "Control+a"}`, `{"scroll": "down"}` |
| wait | `{"wait_for": {"text": "Order confirmed"}}`, `{"wait": 500}` |
| other | `{"js": "document.title"}`, `{"dialog": {"accept": true}}` |
| tabs | `{"tabs": {}}`, `{"new_tab": "https://…"}`, `{"switch_tab": 2}`, `{"close_tab": 2}` |

Targets: an element number from `interactive_elements`, or `"text:Sign in"`, `"role:button:Sign in"`,
`"css:#email"` / `"#email"`, `"xpath://a"`.

**`bidi_status()`**: whether the browser is reachable, which one, its tabs and the reflex settings,
plus the command to start or restart the browser.

The bundled skill `bidi-browser:bidi-browser` teaches the agent batching and recipes.

## Settings

Set with `hermes config set plugins.entries.bidi-browser.settings.<key> <value>`, or in the Desktop
app's plugin settings.

| Key | Default | Description |
|---|---|---|
| `reflexes` | `on` | `on` or `off` |
| `cookie_policy` | `reject` | `reject` (reject or close, never accept), `accept`, `off` |
| `loading_wait_s` | `8` | longest wait for a loading page |
| `connection_mode` | `direct` | `direct` (Gecko BiDi socket) or `webdriver` (experimental: any WebDriver BiDi server) |
| `ws_url` | `ws://127.0.0.1:9222/session` | Gecko's BiDi socket (use `127.0.0.1`, not `localhost`) |
| `webdriver_url` | `http://127.0.0.1:4444` | for `webdriver` mode |
| `idle_release_s` | `300` | release the browser after this many idle seconds |
| `focus_tabs` | `false` | bring the browser window and tab to the front on `new_tab` / `switch_tab` |

## Things worth knowing

- **One automation session per Gecko browser.** Gecko allows one BiDi session at a time and never
  drops it on its own, and Hermes's gateway exits without running cleanup. The plugin therefore
  gives the browser back at the end of every conversation turn (and after 5 idle minutes). If a
  Hermes process is killed mid-step, `bidi_status` reports `locked: true`. Run the launcher with
  `--restart` (this closes the automation window's tabs).
- **Tab and element ids change between turns.** Gecko issues new ids per session. The plugin keeps
  the current tab by position and URL, and element numbers are re-listed each turn.
- **Dialogs stay open.** Gecko would silently dismiss `alert`/`confirm`. The plugin leaves them open,
  reports them, and the agent answers with the `dialog` step.
- **Chromium:** `webdriver` mode can drive Chrome or Brave through a matching `chromedriver`, but it
  is untested and unsupported. Use Hermes's own `browser_exec` for Chromium.

## Disclosure

- **Network:** connects only to `127.0.0.1` (the browser's BiDi port). The browser itself visits
  whatever the agent navigates to.
- **Local processes:** the launchers start the browser in the background (`--stop` ends it). The
  plugin never starts processes itself.
- **Data written:** under `~/.hermes/plugin-data/bidi-browser/`: the automation browser profiles,
  launcher logs, screenshots taken by the `screenshot` step, and `telemetry.jsonl` (per reflex check:
  host name, rule verdicts, timings, button pressed, and no page text). Nothing is sent anywhere.
- **Credentials:** none. The automation profile has no saved logins unless you sign in there.
  Password field values are never echoed back to the model.
- **URL policy:** only `http`, `https` and `data` URLs. Cloud metadata, link-local, and unspecified
  addresses are blocked.

## Evaluation

`evals/run_eval.py` runs ten tasks (`evals/tasks.json`) through real Hermes chats with reflexes
`off` and `on` (clearing cookies between chats via BiDi `storage.deleteCookies` by default): five on
a local fixture site (consent walls, slow apps, control page) and five read-only tasks on real sites
(Amazon, Google Flights, Booking, Allrecipes, the Guardian).

- **Fixture suite (10 chats/arm):** `reflexes: on` cut LLM calls by **-13%** and prompt tokens by
  **-15%** with 10/10 success and zero overhead on the clean Wikipedia control.
- **Live suite takeaway:** complex multi-step flows (Google Flights 13–24 calls, Booking 7–11 calls)
  spend most of their turns on UI widgets (date pickers, autocomplete), not chores.

See [TEARDOWN.md](TEARDOWN.md) and [evals/benchmark.md](evals/benchmark.md) for the full analysis
and per-task numbers.

```bash
python evals/run_eval.py --runs 2
```

## Roadmap: hybrid System 1 -> System 2 loop

Two decision-model prototypes were built and benchmarked off `main`:

- **`experiment/decider` (local 2B fallback):** `Liquid d1-2B` via `llama.cpp` as a reflex fallback
  classifier was accurate on labelled pages (14/15) but rarely changed an outcome (2 of 19 calls)
  while adding a 1.1 GB model and background server, so it was cut from `main`.
- **`experiment/cloud-decider` (hosted System-One loop):** A full `jev-ultrafast`-style action loop
  over OpenRouter's Decisions API (`liquid/d1.2`, `liquid/d1.2-ultra`, `typesafe/jev-1.14`,
  `pplx-decider-v1.3:free`) ran standard search/read/banner tasks **5–14x faster** than `gpt-6.1-sol`
  (`0.8–5.0 s`, `~$0.0003–$0.001/task`), while coupled date-picker widgets (Google Flights, Booking)
  still required stateful frontier planning even with Set-of-Mark vision.

See [TEARDOWN.md](TEARDOWN.md) for the full benchmark tables and the resulting 3-tier roadmap
(local reflexes -> text-only cloud decider fast-path -> frontier LLM escalation).

## Development

```bash
python -m unittest discover -s tests                     # offline tests (51 tests, no browser needed)
bash -n launchers/*.sh                                   # launcher syntax check
./launchers/launch_zen.sh --headless
BIDI_LIVE=1 python -m unittest tests.test_live_zen tests.test_live_reflexes   # live, against Zen
hermes plugins doctor . --ci && hermes plugins validate .
```

`hermes plugins validate .` passes all checks (manifest, schema, isolated capability probe, tool/hook
registration parity, security scan, no core overrides).

## License

MIT
