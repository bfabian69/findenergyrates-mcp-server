from __future__ import annotations

import base64
import hashlib
import hmac
import struct
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone

VERSION = 2
EPOCH = date(2026, 1, 1)
MAC_LEN = 12
KEY_ID_LEN = 6

SOURCES = {"mcp-keyed": 1, "mcp-public": 2, "chatbot": 3, "site": 4}
SOURCE_NAMES = {v: k for k, v in SOURCES.items()}


PLATFORMS = {
    "unknown": 0,
    "other": 1,
    "chatgpt": 2,
    "claude": 3,
    "claude-code": 4,
    "cursor": 5,
    "vscode": 6,
    "mistral": 7,
    "perplexity": 8,
    "gemini": 9,
    "grok": 10,
}
PLATFORM_NAMES = {v: k for k, v in PLATFORMS.items()}

_BODY_V1 = struct.Struct(">B16sB2sHB6s")
_BODY = struct.Struct(">B16sBB2sHB6s")
_BODIES = {1: _BODY_V1, 2: _BODY}


class TokenError(ValueError):
    """Malformed, unsigned, wrongly signed, or unknown-version token."""


@dataclass(frozen=True)
class ReferralToken:
    plan_id: str
    source: str
    state: str | None
    key_id: str | None
    issued: date
    platform: str | None = None


def _today() -> date:
    return datetime.now(timezone.utc).date()


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def _mac(secret: bytes, body: bytes) -> bytes:
    return hmac.new(secret, body, hashlib.sha256).digest()[:MAC_LEN]


def mint(
    secret: bytes,
    plan_id: str,
    source: str,
    state: str | None = None,
    key_id: str | None = None,
    issued: date | None = None,
    platform: str | None = None,
) -> str:
    if not secret or len(secret) < 32:
        raise ValueError("referral token secret must be at least 32 bytes")
    if source not in SOURCES:
        raise ValueError(f"unknown source {source!r}")
    platform = platform or "unknown"
    if platform not in PLATFORMS:
        raise ValueError(f"unknown platform {platform!r}")
    plan = uuid.UUID(str(plan_id)).bytes
    st = (state or "").upper()
    st_b = st.encode("ascii") if len(st) == 2 and st.isalpha() else b"\0\0"
    kid = b""
    if key_id:
        kid = bytes.fromhex(key_id[: KEY_ID_LEN * 2])
        if len(kid) != KEY_ID_LEN:
            raise ValueError("key_id must be at least 12 hex chars")
    day = ((issued or _today()) - EPOCH).days
    if not 0 <= day <= 0xFFFF:
        raise ValueError("issued date out of range")
    body = _BODY.pack(
        VERSION,
        plan,
        SOURCES[source],
        PLATFORMS[platform],
        st_b,
        day,
        len(kid),
        kid.ljust(KEY_ID_LEN, b"\0"),
    )
    return _b64e(body + _mac(secret, body))


def verify(secrets: list[bytes], token: str) -> ReferralToken:
    if not token or len(token) > 80:
        raise TokenError("bad length")
    try:
        raw = _b64d(token)
    except Exception as exc:
        raise TokenError("not base64url") from exc
    fmt = _BODIES.get(raw[0]) if raw else None
    if fmt is None:
        raise TokenError("unsupported version")
    if len(raw) != fmt.size + MAC_LEN:
        raise TokenError("bad size")
    body, mac = raw[: fmt.size], raw[fmt.size :]
    if not any(s and hmac.compare_digest(_mac(s, body), mac) for s in secrets):
        raise TokenError("bad signature")
    if fmt is _BODY_V1:
        ver, plan, src, st_b, day, klen, kid = fmt.unpack(body)
        platform = None
    else:
        ver, plan, src, plat, st_b, day, klen, kid = fmt.unpack(body)
        platform = PLATFORM_NAMES.get(plat, "unknown")
    if src not in SOURCE_NAMES or klen not in (0, KEY_ID_LEN):
        raise TokenError("unsupported payload")
    state = st_b.decode("ascii") if st_b != b"\0\0" else None
    return ReferralToken(
        plan_id=str(uuid.UUID(bytes=plan)),
        source=SOURCE_NAMES[src],
        state=state,
        key_id=kid.hex() if klen else None,
        issued=EPOCH.fromordinal(EPOCH.toordinal() + day),
        platform=platform,
    )


def is_expired(tok: ReferralToken, ttl_days: int, today: date | None = None) -> bool:
    return ((today or _today()) - tok.issued).days > ttl_days


GOLDEN_SECRET = b"golden-vector-secret-not-for-production-use!!"
GOLDEN = [
    (
        "3bc71bce-eb4b-422f-aca0-1588da680fe6",
        "mcp-keyed",
        "TX",
        "a1b2c3d4e5f6",
        date(2026, 10, 6),
        "claude-code",
        "AjvHG87rS0IvrKAViNpoD-YBBFRYARYGobLD1OX2Z9ZlsR_ma80qC_hC",
    ),
    (
        "7bb22c5d-cae6-48d7-963c-82a59c57f818",
        "mcp-public",
        "PA",
        None,
        date(2026, 10, 6),
        "chatgpt",
        "AnuyLF3K5kjXljyCpZxX-BgCAlBBARYAAAAAAAAA71xwtXHQiIbC-JJ3",
    ),
    (
        "3bc71bce-eb4b-422f-aca0-1588da680fe6",
        "mcp-keyed",
        "OH",
        "a1b2c3d4e5f6",
        date(2026, 10, 6),
        "claude",
        "AjvHG87rS0IvrKAViNpoD-YBA09IARYGobLD1OX2G_HBDddpCvjWZpfo",
    ),
    (
        "00000000-0000-0000-0000-000000000001",
        "site",
        None,
        None,
        date(2026, 1, 1),
        "unknown",
        "AgAAAAAAAAAAAAAAAAAAAAEEAAAAAAAAAAAAAAAApEmty7Lf75dMUpN4",
    ),
]

GOLDEN_V1 = [
    (
        "3bc71bce-eb4b-422f-aca0-1588da680fe6",
        "mcp-keyed",
        "TX",
        "a1b2c3d4e5f6",
        date(2026, 10, 5),
        "ATvHG87rS0IvrKAViNpoD-YBVFgBFQahssPU5faGWqOnT3aMZ2OqJg4",
    ),
    (
        "7bb22c5d-cae6-48d7-963c-82a59c57f818",
        "mcp-public",
        "PA",
        None,
        date(2026, 10, 5),
        "AXuyLF3K5kjXljyCpZxX-BgCUEEBFQAAAAAAAABKR7A8AbH92hkthJI",
    ),
    (
        "00000000-0000-0000-0000-000000000001",
        "site",
        None,
        None,
        date(2026, 1, 1),
        "AQAAAAAAAAAAAAAAAAAAAAEEAAAAAAAAAAAAAADQ-QP-W0mYfPl14AY",
    ),
]
