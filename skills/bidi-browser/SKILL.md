---
name: bidi-browser
description: "Drive Zen, Firefox or LibreWolf with bidi_exec: batch steps, number-based targets, recipes."
version: 0.1.0
author: meliksahgurtemel
license: MIT
metadata:
  hermes:
    tags: [browser, zen, firefox, webdriver-bidi, automation]
---

# Driving the browser with `bidi_exec`

`bidi_exec` runs a **list of steps** in one call. Every call costs a model turn, so put every step
you can predict into the same call, and only stop when you need to read a result before deciding.

## The loop

1. **Look:** `[{"goto": "https://site"}, {"interactive_elements": {}}]`. You get numbered lines such as
   `[4] textbox "Search"` and `[7] button "Sign in"`.
2. **Act and check in one call:** `[{"fill": {"target": 4, "text": "zen browser", "submit": true}},
   {"page_text": {"max_chars": 4000}}]`.
3. **Repeat** only when the page changed in a way you could not predict.

Element numbers belong to the latest `interactive_elements` on the current tab. After a navigation
they are cleared. If a step says an element is gone, run `interactive_elements` again.

## Targets

| Form | Example | Use when |
|---|---|---|
| number | `7` | you just listed elements (best) |
| `text:` | `"text:Accept all"` | you know the visible label |
| `role:` | `"role:button:Sign in"` | a button or link with a known accessible name |
| `css:` or bare | `"css:#email"`, `"#email"` | you know a stable id or selector |
| `xpath:` | `"xpath://a[contains(., 'Next')]"` | nothing else fits |

## Reading pages cheaply

- Prefer `page_text` (readable text, trimmed) and `interactive_elements` (what you can act on).
  Pass `{"interactive_elements": {"filter": "price"}}` to see only matching elements.
- Use `{"screenshot": {}}` only for visual questions (layout, charts, images, CAPTCHAs). It costs far
  more tokens than text.
- Use `{"js": "…"}` for precise extraction, e.g.
  `{"js": "[...document.querySelectorAll('h2')].map(h => h.innerText)"}`.

## Recipes

**Search a site**
```json
[{"goto": "https://en.wikipedia.org"},
 {"fill": {"target": "css:input[name=search]", "text": "WebDriver BiDi", "submit": true}},
 {"page_text": {"max_chars": 3000}}]
```

**Wait for something slow**
```json
[{"click": 12}, {"wait_for": {"text": "Order confirmed", "timeout_ms": 15000}}, {"page_text": {}}]
```

**Infinite scroll**
```json
[{"scroll": "down"}, {"wait": 800}, {"scroll": "down"}, {"wait": 800}, {"interactive_elements": {"filter": "article"}}]
```

**Work in a second tab**
```json
[{"new_tab": "https://example.com"}, {"page_text": {}}, {"tabs": {}}]
```
Then use `{"switch_tab": 1}` to go back.

## What the tool already handles

After every navigation, `bidi_exec` checks the page before answering, so you don't have to:

- `"cookie_banner": "dismissed: reject \"Reject all\""` means a consent banner was rejected for you.
  `"left open: ..."` means it only offers "accept" (or nothing recognisable). Leave it unless the
  task needs it gone, since accepting cookies is the user's choice.
- `"waited_ms": 1800` means the page was still loading and the tool waited. `"still_loading": true`
  means it gave up waiting. Use `wait_for` if you know what you're waiting for.
- `"blocked": {"kind": "captcha" | "error", ...}` means the batch stopped there. A CAPTCHA needs the
  user (see Human handoff below), and an error page (404, 403, 5xx) means the URL is wrong or
  unavailable. Don't retry blindly.

## Human handoff (park and continue)

When a page needs the user (a CAPTCHA, bot check, sign-in, or 2FA):

1. **Park the tab quietly.** Keep it open as-is and do not focus it (`focus` is off by default) so
   you never steal the user's window focus.
2. **Finish independent work first.** If the task also involves other sites or tabs, open a
   background `new_tab` and complete those parts before interrupting the user.
3. **Prompt with `clarify`.** Use Hermes's `clarify` tool (when available, otherwise ask in your
   reply) naming the parked tab number and URL, with clear choices such as `"Done, continue"` and
   `"Skip this site"`. If several tabs need the user, bundle them into one prompt.
4. **Resume on that tab.** Once the user confirms, call `switch_tab` (or `tabs` first if tab order
   changed) to return to the parked tab and continue.

## Rules

- The browser is a separate automation profile, not the user's everyday browser. It has no saved
  logins unless the user signed in there.
- Never type passwords, card numbers or other secrets the user did not give you for this task.
  Park the tab and hand off to the user instead.
- Do not try to solve CAPTCHAs. Park the tab and use the human handoff flow above.
- If a step reports `dialog` or `dialog_open`, handle it with `{"dialog": {"accept": true}}` (or
  `false`) before anything else.
- If `bidi_exec` reports a connection error, run its `start_command` (or call `bidi_status` to get it)
  via your terminal tool to start the dedicated automation browser, then retry. Ask the user first if
  you do not have terminal access, and always ask before running `--restart` because it closes tabs.
