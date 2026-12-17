"""Settings for the FindEnergyRates public MCP server.

Every value comes from the process environment (a .env file in the working
directory is loaded if present). Nothing here has a credential as a default:
a missing database URL fails at startup instead of connecting somewhere
unexpected. See .env.example for the variables.
"""

import os

from dotenv import load_dotenv

load_dotenv()


def _int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise RuntimeError(f"{name}={raw!r} is not an integer") from None


class _Settings:
    def __init__(self) -> None:
        self.mode: str = "public"

        # Database: a read-only Postgres role that can SELECT the public views.
        self.db_url: str = os.getenv("FER_MCP_PUBLIC_DB_URL", "").strip()
        self.db_pool_min: int = _int("FER_MCP_DB_POOL_MIN", 1)
        self.db_pool_max: int = _int("FER_MCP_DB_POOL_MAX", 4)
        self.db_statement_timeout_ms: int = _int("FER_MCP_DB_STATEMENT_TIMEOUT_MS", 5000)

        # HTTP: bind to loopback and put a reverse proxy in front.
        self.host: str = os.getenv("FER_MCP_HOST", "127.0.0.1").strip()
        self.port: int = _int("FER_MCP_PORT", 8007)
        self.mcp_path: str = os.getenv("FER_MCP_PATH", "/mcp/public").strip()

        # Per-caller limits on tools/call.
        self.public_ip_per_minute: int = _int("FER_MCP_PUBLIC_IP_PER_MINUTE", 20)
        self.public_ip_per_day: int = _int("FER_MCP_PUBLIC_IP_PER_DAY", 300)
        self.public_platform_per_minute: int = _int("FER_MCP_PUBLIC_PLATFORM_PER_MINUTE", 600)
        self.public_platform_per_day: int = _int("FER_MCP_PUBLIC_PLATFORM_PER_DAY", 20000)
        self.public_subject_per_day: int = _int("FER_MCP_PUBLIC_SUBJECT_PER_DAY", 200)
        self.public_max_body_bytes: int = _int("FER_MCP_PUBLIC_MAX_BODY_BYTES", 16384)
        self.public_max_plans: int = _int("FER_MCP_PUBLIC_MAX_PLANS", 5)
        # AI platforms' published egress ranges, which share a larger allowance.
        self.platform_egress_file: str = os.getenv(
            "FER_MCP_PLATFORM_EGRESS_FILE",
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "platform_egress.json"),
        ).strip()

        # Data semantics.
        self.freshness_window_days: int = _int("FER_MCP_FRESHNESS_WINDOW_DAYS", 7)
        self.registry_ttl_seconds: int = _int("FER_MCP_REGISTRY_TTL_SECONDS", 600)

        # Misc.
        self.log_level: str = os.getenv("FER_MCP_LOG_LEVEL", "INFO").strip().upper()
        self.env: str = os.getenv("FER_MCP_ENV", "production").strip()
        # Signed referral links. Unset or shorter than 32 bytes: referral_url is null.
        self.referral_token_secret: str = os.getenv("FER_REFERRAL_TOKEN_SECRET", "").strip()
        self.referral_base_url: str = os.getenv(
            "FER_REFERRAL_BASE_URL", "https://findenergyrates.com/go/"
        ).strip()
        # Optional per-call log file. The salt hashes caller IPs; under 32 bytes,
        # no caller id is written.
        self.call_log_path: str = os.getenv("FER_MCP_CALL_LOG", "").strip()
        self.call_log_salt: str = os.getenv("FER_MCP_CALL_LOG_SALT", "").strip()

    def validate(self) -> list[str]:
        """Return a list of fatal problems. Empty list means OK."""
        problems: list[str] = []
        if not self.db_url:
            problems.append("FER_MCP_PUBLIC_DB_URL is not set. Refusing to start.")
        if self.host != "127.0.0.1" and os.getenv("FER_MCP_ALLOW_PUBLIC_BIND", "").strip() != "1":
            problems.append(
                f"FER_MCP_HOST={self.host!r}: this server is meant to bind 127.0.0.1 behind "
                "a reverse proxy. Set FER_MCP_ALLOW_PUBLIC_BIND=1 to override."
            )
        if self.db_pool_min < 1 or self.db_pool_max < self.db_pool_min:
            problems.append("FER_MCP_DB_POOL_MIN/MAX are inconsistent.")
        return problems


settings = _Settings()
