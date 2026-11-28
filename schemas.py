"""Tool schemas: what the model reads to decide when and how to call the tools."""

BIDI_EXEC = {
    "name": "bidi_exec",
    "description": (
        "Drive the user's Gecko browser (Zen, Firefox or LibreWolf) over WebDriver BiDi. Send a list of "
        "steps; they run in order in ONE call and the results come back together, so batch everything you "
        "can predict (e.g. goto → interactive_elements, or fill → fill → click → page_text) instead of "
        "calling once per action. Execution stops at the first failing step.\n\n"
        "Each step is an object with exactly one action key:\n"
        "- {\"goto\": \"https://…\"}  load a URL (waits for load)\n"
        "- {\"page_text\": {\"max_chars\": 8000}}  readable text of the page\n"
        "- {\"interactive_elements\": {\"max\": 60, \"filter\": \"text\"}}  numbered list of visible links, "
        "buttons and inputs; use the numbers as click/fill targets\n"
        "- {\"click\": 3}  click element #3 from the latest interactive_elements\n"
        "- {\"fill\": {\"target\": 5, \"text\": \"…\", \"submit\": false}}  replace an input's text\n"
        "- {\"select\": {\"target\": 7, \"value\": \"…\"}}  choose a <select> option by value or label\n"
        "- {\"press\": \"Enter\"}  key or combo (Tab, Escape, ArrowDown, Control+a …)\n"
        "- {\"scroll\": \"down\"}  down/up/top/bottom\n"
        "- {\"wait_for\": {\"text\": \"…\", \"timeout_ms\": 5000}}  or {\"selector\": \"css\"}\n"
        "- {\"wait\": 500}  milliseconds\n"
        "- {\"js\": \"document.title\"}  evaluate a JS expression in the page, returns JSON\n"
        "- {\"screenshot\": {}}  image of the viewport; use only when text is not enough\n"
        "- {\"tabs\": {}}, {\"new_tab\": \"https://…\"}, {\"switch_tab\": 2}, {\"close_tab\": 2}, "
        "{\"back\": {}}, {\"reload\": {}}, {\"dialog\": {\"accept\": true}}\n\n"
        "Targets: an element number, or a string: \"css:#id\", \"text:Sign in\", "
        "\"role:button:Sign in\", \"xpath://a\" (a bare string is a CSS selector). Element numbers go "
        "stale after navigation; call interactive_elements again. Prefer page_text and "
        "interactive_elements over screenshot.\n\n"
        "After navigations the tool clears cookie banners (reject first) and waits out loading pages "
        "itself; a step may report cookie_banner, waited_ms or still_loading. If a result has "
        "\"blocked\" (CAPTCHA or error page), the batch stopped there: tell the user instead of retrying. "
        "Load the bidi-browser:bidi-browser skill for recipes."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "steps": {
                "type": "array",
                "description": "Actions to run in order, e.g. [{\"goto\": \"https://example.com\"}, "
                               "{\"interactive_elements\": {}}].",
                "items": {"type": "object"},
                "minItems": 1,
                "maxItems": 40,
            },
            "timeout_s": {
                "type": "integer",
                "description": "Max seconds for the whole batch (default 60, max 300).",
                "default": 60,
            },
        },
        "required": ["steps"],
    },
}

BIDI_STATUS = {
    "name": "bidi_status",
    "description": (
        "Check the WebDriver BiDi browser connection: whether a Gecko browser is reachable, which one, "
        "and its open tabs. Call this when bidi_exec reports a connection error, or before the first "
        "browser task of a session if unsure the browser is running. It also returns start_command, "
        "which you can run via your terminal tool if the browser is not running yet."
    ),
    "parameters": {"type": "object", "properties": {}},
}
