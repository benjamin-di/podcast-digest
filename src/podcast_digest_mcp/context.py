"""Per-request caller identity contextvars for bearer-authenticated MCP calls.

Set exclusively by the bearer-authenticated `/mcp` ASGI middleware from trusted
gateway headers (`X-Fleet-Person`, `X-Fleet-Groups`, `X-Fleet-Admin`).
Browser routes in `web.py` NEVER read these headers or contextvars.
"""
from __future__ import annotations

import contextvars

caller_person_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "podcast_mcp_caller_person", default=""
)
caller_groups_var: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar(
    "podcast_mcp_caller_groups", default=frozenset()
)
caller_admin_var: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "podcast_mcp_caller_admin", default=False
)
