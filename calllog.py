from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import json
import logging
from logging.handlers import WatchedFileHandler
from typing import Any

from config.settings import settings

INTERNAL_UA_PREFIX = "fer-"
INTERNAL_EGRESS = "fer-internal"

_log = logging.getLogger("fer_mcp.calls")
_log.propagate = False
_configured = False


def configure(path: str | None = None) -> bool:
    global _configured
    path = settings.call_log_path if path is None else path
    if _configured or not path:
        return _configured
    handler = WatchedFileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(message)s"))
    _log.addHandler(handler)
    _log.setLevel(logging.INFO)
    _configured = True
    return True


def caller_id(ip: str | None) -> str | None:
    salt = settings.call_log_salt
    if not ip or len(salt) < 32:
        return None
    return hmac.new(salt.encode(), ip.encode(), hashlib.sha256).hexdigest()[:16]


def channel(*, user_agent: str | None, egress: str | None) -> str:
    if (user_agent or "").lower().startswith(INTERNAL_UA_PREFIX):
        return "internal"
    if egress == INTERNAL_EGRESS:
        return "internal"
    return "external"


def _scope(args: dict[str, Any]) -> dict[str, str]:
    out = {}
    for k in ("state", "utility"):
        v = args.get(k)
        if isinstance(v, str) and v.strip():
            out[k] = v.strip()[:80]
    return out


def record(
    *,
    endpoint: str,
    tool: str,
    status: str | None,
    platform: str,
    args: dict[str, Any],
    user_agent: str | None,
    egress: str | None,
    caller: str | None,
) -> None:
    if not _configured:
        return
    line = {
        "ts": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "endpoint": endpoint,
        "tool": tool,
        "status": status or "unknown",
        "platform": platform,
        **_scope(args),
        "channel": channel(user_agent=user_agent, egress=egress),
        "caller": caller,
    }
    try:
        _log.info(json.dumps(line, separators=(",", ":"), ensure_ascii=False))
    except Exception:
        logging.getLogger("fer_mcp.main").exception("call log write failed")
