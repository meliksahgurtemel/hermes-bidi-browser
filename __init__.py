"""hermes-bidi-browser: WebDriver BiDi browser automation for Hermes Agent.

``register(ctx)`` runs once at startup. It must stay cheap and must not touch the network:
``hermes plugins doctor`` blocks sockets while it runs. The browser connection opens lazily,
on the first tool call.
"""

from __future__ import annotations

import logging
from pathlib import Path

from . import schemas, tools

logger = logging.getLogger(__name__)

TOOLSET = "bidi-browser"


def register(ctx) -> None:
    tools.set_config_reader(lambda key, default=None: ctx.get_config(key, default=default))

    ctx.register_tool(name="bidi_exec", toolset=TOOLSET, schema=schemas.BIDI_EXEC,
                      handler=tools.bidi_exec, check_fn=tools.check_requirements, emoji="🦊")
    ctx.register_tool(name="bidi_status", toolset=TOOLSET, schema=schemas.BIDI_STATUS,
                      handler=tools.bidi_status, check_fn=tools.check_requirements, emoji="🦊")

    # Gecko keeps one BiDi session until its client ends it, and the gateway exits without
    # running atexit, so give the browser back at the end of every turn.
    ctx.register_hook("on_session_end", tools.on_session_end)

    skills_dir = Path(__file__).parent / "skills"
    for child in sorted(skills_dir.iterdir()) if skills_dir.is_dir() else []:
        skill_md = child / "SKILL.md"
        if child.is_dir() and skill_md.exists():
            ctx.register_skill(child.name, skill_md)
