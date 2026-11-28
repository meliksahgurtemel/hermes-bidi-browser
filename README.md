# hermes-bidi-browser

Drive **Zen, Firefox and LibreWolf** from [Hermes Agent](https://github.com/NousResearch/hermes-agent)
over the W3C **WebDriver BiDi** standard, with local **reflexes** that handle the routine checks
(cookie banners, spinners, bot walls) that otherwise cost the agent a full LLM turn.

Hermes's built-in `browser_exec` speaks Chrome DevTools Protocol, so it only drives Chromium. Firefox
dropped CDP in version 129 and now speaks only BiDi. This plugin fills that gap.

| | Chromium (Chrome, Brave) | Gecko (Zen, Firefox, LibreWolf) |
|---|---|---|
| Hermes `browser_exec` (CDP) | built in | not supported |
| `bidi_exec` (this plugin) | experimental, needs chromedriver | built in, nothing to install |

## How it works

```mermaid
flowchart LR
    LLM["Hermes agent<br/>(frontier model)"] -- "bidi_exec(steps)" --> T[tools.py<br/>step runner]
    T -- "W3C WebDriver BiDi<br/>ws://127.0.0.1:9222" --> B["Zen / Firefox / LibreWolf<br/>(dedicated profile)"]
    T --> R[reflexes.py<br/>rules after each navigation]
    T -- telemetry.jsonl --> E[evals/run_eval.py]
```

- **One batched tool.** The model sends a list of steps (`goto`, `fill`, `click`, `page_text`, ...)
  and gets every result back in one call, so a search-and-read task is one turn instead of four.
  Steps are JSON, not code: nothing the model sends is executed in the Hermes process.
- **Reflexes.** After each navigation the tool checks the page itself:
  - **Cookie banner:** rejected (or closed); never accepted unless you set `cookie_policy: accept`.
  - **Still loading:** waits and re-checks (up to 8 s) instead of handing back a spinner.
  - **CAPTCHA, bot wall or error page:** stops the batch and says so plainly.
- **Deterministic rules, no model to install.** 15 consent platforms, generic, shadow-DOM and
  iframe banners, CAPTCHA widgets, HTTP status and spinners. When the rules can't tell, the reflex
  does nothing and the agent sees the page as it is.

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

| Key | Default | |
|---|---|---|
| `reflexes` | `on` | `on` or `off` |
| `cookie_policy` | `reject` | `reject` (reject or close, never accept), `accept`, `off` |
| `loading_wait_s` | `8` | longest wait for a loading page |
| `connection_mode` | `direct` | `direct` (Gecko BiDi socket) or `webdriver` (experimental: any WebDriver BiDi server) |
| `ws_url` | `ws://127.0.0.1:9222/session` | Gecko's BiDi socket; use `127.0.0.1`, not `localhost` |
| `webdriver_url` | `http://127.0.0.1:4444` | for `webdriver` mode |
| `idle_release_s` | `300` | release the browser after this many idle seconds |

## Things worth knowing

- **One automation session per Gecko browser.** Gecko allows one BiDi session at a time and never
  drops it on its own, and Hermes's gateway exits without running cleanup. The plugin therefore
  gives the browser back at the end of every conversation turn (and after 5 idle minutes). If a
  Hermes process is killed mid-step, `bidi_status` reports `locked: true`; run the launcher with
  `--restart` (this closes the automation window's tabs).
- **Tab and element ids change between turns.** Gecko issues new ids per session. The plugin keeps
  the current tab by position and URL; element numbers are re-listed each turn.
- **Dialogs stay open.** Gecko would silently dismiss `alert`/`confirm`; the plugin leaves them open,
  reports them, and the agent answers with the `dialog` step.
- **Chromium:** `webdriver` mode can drive Chrome or Brave through a matching chromedriver, but it is
  untested and unsupported; use Hermes's own `browser_exec` for Chromium.

## Disclosure

- **Network:** connects only to `127.0.0.1` (the browser's BiDi port). The browser itself visits
  whatever the agent navigates to.
- **Local processes:** the launchers start the browser in the background (`--stop` ends it). The
  plugin never starts processes itself.
- **Data written:** under `~/.hermes/plugin-data/bidi-browser/`: the automation browser profiles,
  launcher logs, screenshots taken by the `screenshot` step, and `telemetry.jsonl` (per reflex check:
  host name, rule verdicts, timings, button pressed; no page text).
  Nothing is sent anywhere.
- **Credentials:** none. The automation profile has no saved logins unless you sign in there.
  Password field values are never echoed back to the model.
- **URL policy:** only `http`, `https` and `data` URLs; cloud metadata and link-local addresses are blocked.

## Evaluation

`evals/run_eval.py` runs ten tasks (`evals/tasks.json`) through real Hermes chats with the reflexes
`off` and `on`: five on a local fixture site (consent walls, slow apps, a control page) and five
read-only tasks on real sites (Amazon, Google Flights, Booking, Allrecipes, the Guardian). It reports
success, LLM calls, wall time, tokens and the reflex work done locally. See `TEARDOWN.md`.

```bash
python evals/run_eval.py --runs 2
```

## Roadmap: a local decision model

A local "System 1" decision model (Liquid d1-2B via llama.cpp) was built and measured on the
`experiment/decider` branch. As a classifier for the reflexes it was accurate (14/15 on labelled
pages) but rarely changed an outcome (2 of 19 calls in the eval), while adding a 1.1 GB model, a
background server and six settings, so it was left out. The promising direction is a
*decider-first* loop, where the decision model picks each click and the LLM only writes text, as in
Browser Use's [jev-ultrafast](https://github.com/browser-use/jev-ultrafast).

## Development

```bash
python -m unittest discover -s tests                     # offline tests
./launchers/launch_zen.sh --headless
BIDI_LIVE=1 python -m unittest tests.test_live_zen tests.test_live_reflexes   # live, against Zen
hermes plugins doctor . --ci && hermes plugins validate .
```

`hermes plugins validate .` at the current commit:

```
✓ manifest — plugin.yaml parses
✓ manifest fields — name, version, description present
✓ requires_hermes — spec '>=0.21.5' parses
✓ config schema — shape valid
✓ requires_env — all entries UPPER_SNAKE
✓ oauth — not declared
✓ loadable — entry: __init__.py
✓ python dependencies — 1 requirements from manifest
✓ capability probe — register() ran in isolation
✓ declared tools — matches registrations
✓ declared hooks — matches registrations
✓ declared middleware — matches registrations
✓ built-in tool collisions — no collisions
✓ security scan — safe
✓ no core override — no runtime rebinds of Hermes core
◆ Isolation — runs in the plugin host (plugins.isolation: host)

Validation passed.
```

## License

MIT
