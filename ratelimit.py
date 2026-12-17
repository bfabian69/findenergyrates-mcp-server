from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone

log = logging.getLogger("fer_mcp.ratelimit")

WINDOW_SECONDS = 60.0
_MAX_KEYS = 100_000


@dataclass(frozen=True)
class Decision:
    allowed: bool
    scope: str = ""
    retry_after: int = 0
    message: str = ""


def load_platforms(path: str) -> list[tuple[str, list[ipaddress._BaseNetwork]]]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        log.error("platform egress config unreadable (%s): every caller limited per IP", exc)
        return []
    out = []
    for p in data.get("platforms", []):
        nets = [ipaddress.ip_network(c, strict=False) for c in p.get("cidrs", [])]
        out.append((str(p["platform"]), nets))
    return out


class Limiter:
    def __init__(
        self,
        *,
        ip_per_minute: int,
        ip_per_day: int,
        platform_per_minute: int,
        platform_per_day: int,
        subject_per_day: int,
        platforms: list[tuple[str, list[ipaddress._BaseNetwork]]] | None = None,
        clock=time.time,
    ):
        self.ip_per_minute = ip_per_minute
        self.ip_per_day = ip_per_day
        self.platform_per_minute = platform_per_minute
        self.platform_per_day = platform_per_day
        self.subject_per_day = subject_per_day
        self.platforms = platforms or []
        self._clock = clock
        self._lock = threading.Lock()
        self._windows: dict[str, deque[float]] = {}
        self._days: dict[str, int] = {}
        self._day = ""
        self._hash_key = secrets.token_bytes(32)

    def platform_for(self, ip: str | None) -> str | None:
        try:
            addr = ipaddress.ip_address(ip or "")
        except ValueError:
            return None
        for name, nets in self.platforms:
            if any(addr in n for n in nets):
                return name
        return None

    def _ip_key(self, ip: str | None) -> str:
        return (
            "ip:"
            + hmac.new(self._hash_key, (ip or "unknown").encode(), hashlib.sha256).hexdigest()[:24]
        )

    def _roll_day(self, now: float) -> None:
        day = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
        if day != self._day:
            self._day = day
            self._days.clear()

    def _seconds_to_midnight(self, now: float) -> int:
        dt = datetime.fromtimestamp(now, timezone.utc)
        return max(1, 86400 - (dt.hour * 3600 + dt.minute * 60 + dt.second))

    def check(self, ip: str | None, subject: str | None = None, calls: int = 1) -> Decision:
        if calls <= 0:
            return Decision(True)
        now = self._clock()
        with self._lock:
            self._roll_day(now)
            platform = self.platform_for(ip)
            if platform:
                limits = [
                    (
                        f"platform:{platform}",
                        self.platform_per_minute,
                        self.platform_per_day,
                        "platform",
                    )
                ]
                if subject:
                    limits.append(
                        (f"subject:{platform}:{subject}", None, self.subject_per_day, "user")
                    )
            else:
                limits = [(self._ip_key(ip), self.ip_per_minute, self.ip_per_day, "ip")]

            for key, per_min, per_day, label in limits:
                if per_min is not None:
                    w = self._windows.get(key)
                    if w is not None:
                        while w and now - w[0] >= WINDOW_SECONDS:
                            w.popleft()
                    if (len(w) if w else 0) + calls > per_min:
                        retry = int(WINDOW_SECONDS - (now - w[0])) + 1 if w else 1
                        return Decision(
                            False,
                            f"{label}_minute",
                            max(1, retry),
                            f"Too many requests: the limit is {per_min} tool calls "
                            f"per minute. Try again in {max(1, retry)} seconds.",
                        )
                if self._days.get(key, 0) + calls > per_day:
                    retry = self._seconds_to_midnight(now)
                    return Decision(
                        False,
                        f"{label}_day",
                        retry,
                        f"Daily limit reached: {per_day} tool calls per day. "
                        "It resets at 00:00 UTC.",
                    )

            for key, per_min, per_day, _ in limits:
                if per_min is not None:
                    w = self._windows.setdefault(key, deque())
                    w.extend([now] * calls)
                self._days[key] = self._days.get(key, 0) + calls

            if len(self._windows) > _MAX_KEYS:
                stale = [
                    k for k, w in self._windows.items() if not w or now - w[-1] >= WINDOW_SECONDS
                ]
                for k in stale:
                    del self._windows[k]
        return Decision(True)
