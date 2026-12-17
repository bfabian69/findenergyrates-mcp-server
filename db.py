from __future__ import annotations

import logging
import re
import socket
import threading
import time
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Callable, Iterable

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from config.settings import settings

log = logging.getLogger("fer_mcp.db")

_pool: ConnectionPool | None = None
_pool_lock = threading.Lock()


def _configure(conn: psycopg.Connection) -> None:
    conn.row_factory = dict_row

    timeout_ms = int(settings.db_statement_timeout_ms)
    with conn.cursor() as cur:
        cur.execute(f"SET statement_timeout = {timeout_ms}")
    conn.commit()


EXIT_CREDENTIALS_REJECTED = 78


class CredentialsRejected(RuntimeError):
    """The database refused the configured credentials. Retrying cannot help."""


def _is_auth_failure(exc: BaseException) -> bool:
    if getattr(exc, "sqlstate", None) in ("28P01", "28000"):
        return True
    msg = str(exc).lower()

    return any(
        m in msg
        for m in (
            "authentication failed",
            "circuit breaker",
            "eauthquery",
            "tenant or user not found",
        )
    )


def probe_once(
    conninfo: str, label: str, *, network_retry_s: float = 60.0, sleep=time.sleep
) -> None:
    params = conninfo_to_dict(conninfo)
    host = params.get("host") or ""
    if host and "hostaddr" not in params and "," not in host and not host.startswith("/"):
        port = int(params.get("port") or 5432)
        addrs = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        v4 = [a for a in addrs if a[0] == socket.AF_INET]
        params["hostaddr"] = (v4 or addrs)[0][4][0]
    params.setdefault("connect_timeout", "10")

    delay = 2.0
    deadline = time.monotonic() + network_retry_s
    while True:
        try:
            with psycopg.connect(make_conninfo(**params)):
                return
        except psycopg.OperationalError as exc:
            if _is_auth_failure(exc):
                raise CredentialsRejected(
                    f"{label}: the database rejected these credentials (one attempt made). "
                    "Not retrying: repeated failed logins can get this host blocked by "
                    "the database provider. Fix the credentials, then start the service once."
                ) from None
            if time.monotonic() + delay > deadline:
                raise
            log.warning(
                "%s: connect failed before login (%s); retrying in %.0fs",
                label,
                type(exc).__name__,
                delay,
            )
            sleep(delay)
            delay = min(delay * 2, 15.0)


def init_pool() -> ConnectionPool:
    global _pool
    with _pool_lock:
        if _pool is not None:
            return _pool
        if not settings.db_url:
            raise RuntimeError("FER_MCP_DB_URL is empty; refusing to build a pool.")
        probe_once(settings.db_url, "plans DB")
        pool = ConnectionPool(
            conninfo=settings.db_url,
            min_size=settings.db_pool_min,
            max_size=settings.db_pool_max,
            configure=_configure,
            open=False,
            name=("fer_mcp_public"),
            timeout=15.0,
            max_idle=300.0,
            check=ConnectionPool.check_connection,
        )
        pool.open(wait=True, timeout=30.0)
        _pool = pool
    return _pool


def get_pool() -> ConnectionPool:
    if _pool is None:
        return init_pool()
    return _pool


def close_pool() -> None:
    global _pool
    with _pool_lock:
        if _pool is not None:
            _pool.close()
            _pool = None


def _query(sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            return cur.fetchall()


def healthcheck() -> dict[str, Any]:
    rows = _query(
        "SELECT current_user AS role, "
        "current_setting('default_transaction_read_only') AS read_only, "
        "current_setting('statement_timeout') AS statement_timeout"
    )
    return rows[0] if rows else {}


def jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if isinstance(value, str):

        return value.strip() if value != value.strip() else value
    return value


def rows_jsonable(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [jsonable(r) for r in rows]


PLANS_REL = "published_plan_public_v1"
PTC_REL = "published_ptc_public_v1"
CREDITS_REL = "published_plan_bill_credits_public_v1"

_registry_lock = threading.Lock()
_registry_cache: dict[str, Any] = {"at": 0.0, "pairs": set(), "by_state": {}}


def _load_registry() -> dict[str, Any]:
    rows = _query("""
        SELECT DISTINCT state, utility FROM {PLANS_REL}
         WHERE state IS NOT NULL AND utility IS NOT NULL
        UNION
        SELECT DISTINCT state, utility FROM {PTC_REL}
         WHERE state IS NOT NULL AND utility IS NOT NULL
        """.format(PLANS_REL=PLANS_REL, PTC_REL=PTC_REL))
    pairs: set[tuple[str, str]] = set()
    by_state: dict[str, list[str]] = {}
    for r in rows:
        st = (r["state"] or "").strip()
        ut = (r["utility"] or "").strip()
        if not st or not ut:
            continue
        pairs.add((st.lower(), ut.lower()))
        by_state.setdefault(st.upper(), []).append(ut)
    for st in by_state:
        by_state[st] = sorted(set(by_state[st]))
    return {"at": time.monotonic(), "pairs": pairs, "by_state": by_state}


def get_registry(force: bool = False) -> dict[str, Any]:
    with _registry_lock:
        stale = (time.monotonic() - _registry_cache["at"]) > settings.registry_ttl_seconds
        if force or stale or not _registry_cache["pairs"]:
            fresh = _load_registry()
            _registry_cache.update(fresh)
            log.info(
                "known-markets registry loaded: %d (state,utility) pairs across %d states",
                len(fresh["pairs"]),
                len(fresh["by_state"]),
            )
        return dict(_registry_cache)


def scope_is_known(state: str, utility: str) -> bool:
    reg = get_registry()
    return (state.strip().lower(), utility.strip().lower()) in reg["pairs"]


def known_states() -> list[str]:
    return sorted(get_registry()["by_state"].keys())


def utilities_for_state(state: str) -> list[str]:
    return get_registry()["by_state"].get(state.strip().upper(), [])


BROKER_STATE_TTL_S = 60.0
BROKER_STATE_RETRY_S = 15.0
_broker_state_lock = threading.Lock()
_broker_state: dict[str, Any] = {"served": False, "next_at": 0.0}


def broker_rows_served() -> bool:
    return _broker_state["served"]


def refresh_broker_rows_served() -> bool:
    if time.monotonic() < _broker_state["next_at"]:
        return _broker_state["served"]
    if not _broker_state_lock.acquire(blocking=False):
        return _broker_state["served"]
    try:
        try:
            rows = _query(
                f"SELECT EXISTS (SELECT 1 FROM {PLANS_REL} "
                "WHERE is_fer_broker AND upper(state) = 'TX') AS served"
            )
            served, wait = bool(rows and rows[0]["served"]), BROKER_STATE_TTL_S
        except Exception as exc:
            log.warning("broker-state query failed, partner text off: %s", type(exc).__name__)
            served, wait = False, BROKER_STATE_RETRY_S
        _broker_state.update(served=served, next_at=time.monotonic() + wait)
        return served
    finally:
        _broker_state_lock.release()


PLAN_COLUMNS = """
plan_name, supplier_name, utility, state, term_months, green_percentage,
rate_kwh_cents, monthly_fee_dollars, cancellation_fee_dollars,
data_as_of, signup_url, plan_id, efl_url,
disclosed_avg_500_cents, disclosed_avg_1000_cents, disclosed_avg_2000_cents,
rate_usage_basis_kwh, rate_basis, cancellation_fee_per_month_dollars, is_fer_broker,
rate_type, link_basis
"""


CREDIT_AWARE_RATE = "credit_aware_rate_cents"

ANCHOR_COLUMNS: dict[int, str] = {
    500: "disclosed_avg_500_cents",
    1000: "disclosed_avg_1000_cents",
    2000: "disclosed_avg_2000_cents",
}
PREFERRED_ANCHOR_KWH = 1000

BASIS_ANCHOR = "disclosed_anchor"
BASIS_UNPRICED = "unpriced"


def _anchor_rank(anchor_kwh: int, usage_kwh: int) -> tuple[int, int, int]:
    return (abs(usage_kwh - anchor_kwh), anchor_kwh != PREFERRED_ANCHOR_KWH, anchor_kwh)


def nearest_anchor(row: dict[str, Any], usage_kwh: int) -> dict[str, Any]:
    candidates = [kwh for kwh, col in ANCHOR_COLUMNS.items() if row.get(col) is not None]
    if not candidates:
        return {
            "pricing_basis": BASIS_UNPRICED,
            "pricing_basis_kwh": None,
            "rate_at_usage_cents": None,
            "anchor_distance_kwh": None,
            "est_monthly_cost_dollars": None,
            "anchor_shape": None,
        }
    kwh = min(candidates, key=lambda a: _anchor_rank(a, usage_kwh))
    return {
        "pricing_basis": BASIS_ANCHOR,
        "pricing_basis_kwh": kwh,
        "rate_at_usage_cents": row[ANCHOR_COLUMNS[kwh]],
        "anchor_distance_kwh": abs(usage_kwh - kwh),
        "est_monthly_cost_dollars": None,
        "anchor_shape": anchor_shape(row),
    }


ANCHOR_SHAPE_TOLERANCE_CENTS = Decimal("0.5")

SHAPE_FLAT = "flat"
SHAPE_FALLING = "falling"
SHAPE_RISING = "rising"
SHAPE_V = "v"
SHAPE_PEAK = "peak"


def _step(delta: Decimal) -> int:
    if abs(delta) <= ANCHOR_SHAPE_TOLERANCE_CENTS:
        return 0
    return 1 if delta > 0 else -1


def anchor_shape(row: dict[str, Any]) -> str | None:
    values = [row.get(ANCHOR_COLUMNS[k]) for k in (500, 1000, 2000)]
    if any(v is None for v in values):
        return None
    a500, a1000, a2000 = (Decimal(str(v)) for v in values)

    if max(a500, a1000, a2000) - min(a500, a1000, a2000) <= ANCHOR_SHAPE_TOLERANCE_CENTS:
        return SHAPE_FLAT

    first, second = _step(a1000 - a500), _step(a2000 - a1000)
    if first == second == 0:

        return SHAPE_RISING if a2000 > a500 else SHAPE_FALLING
    if first <= 0 and second <= 0:
        return SHAPE_FALLING
    if first >= 0 and second >= 0:
        return SHAPE_RISING
    return SHAPE_V if first < 0 else SHAPE_PEAK


def _usage_sort_key(row: dict[str, Any], usage_kwh: int) -> tuple:
    rate = row.get("rate_kwh_cents")
    tail = (rate is None, rate if rate is not None else 0, row.get("plan_name") or "")
    if row["pricing_basis"] == BASIS_UNPRICED:
        return (1, (0, False, 0), 0) + tail
    price = row.get(CREDIT_AWARE_RATE, row["rate_at_usage_cents"])
    return (0, _anchor_rank(row["pricing_basis_kwh"], usage_kwh), price) + tail


EFFECTIVE_RATE = "effective_rate_cents_at_usage"
FEE_UNKNOWN = "fee_unknown"
_CENT = Decimal("0.01")


def non_tx_effective_rate(row: dict[str, Any], usage_kwh: int) -> dict[str, Any]:
    rate, fee = row.get("rate_kwh_cents"), row.get("monthly_fee_dollars")
    if rate is None:
        return {EFFECTIVE_RATE: None, FEE_UNKNOWN: fee is None}
    if fee is None:
        return {EFFECTIVE_RATE: None, FEE_UNKNOWN: True}
    exact = Decimal(str(rate)) + Decimal(str(fee)) * 100 / Decimal(usage_kwh)
    return {
        EFFECTIVE_RATE: float(exact.quantize(_CENT, rounding=ROUND_HALF_UP)),
        FEE_UNKNOWN: False,
    }


def _non_tx_sort_key(row: dict[str, Any], usage_kwh: int) -> tuple:
    rate, fee = row.get("rate_kwh_cents"), row.get("monthly_fee_dollars")
    term = row.get("term_months")
    tail = (fee is None, row.get("plan_name") or "", -1 if term is None else term)
    if rate is None:
        return (1, Decimal(0)) + tail
    price = Decimal(str(rate)) + (
        Decimal(str(fee)) * 100 / Decimal(usage_kwh) if fee is not None else 0
    )
    return (0, price) + tail


def basis_counts(rows: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for r in rows:
        key = (
            BASIS_UNPRICED if r["pricing_basis"] == BASIS_UNPRICED else str(r["pricing_basis_kwh"])
        )
        counts[key] = counts.get(key, 0) + 1
    return counts


def count_plans_in_scope(state: str, utility: str) -> int:
    rows = _query(
        f"SELECT count(*) AS n FROM {PLANS_REL} "
        "WHERE lower(state) = lower(%s) AND lower(utility) = lower(%s)",
        (state, utility),
    )
    return int(rows[0]["n"]) if rows else 0


CREDIT_SOURCES = ("own", "linked_twin")


def attach_bill_credits(rows: list[dict[str, Any]], state: str, utility: str) -> None:
    if not rows or state.upper() != "TX":
        return
    try:
        found = _query(
            f"SELECT plan_id, bill_credits, bill_credits_source FROM {CREDITS_REL} "
            "WHERE lower(state) = lower(%s) AND lower(utility) = lower(%s)",
            (state, utility),
        )
    except psycopg.Error as exc:
        log.warning("bill credits lookup failed for %s/%s: %s", state, utility, type(exc).__name__)
        found = []
    by_plan = {str(f["plan_id"]): f for f in found}
    for r in rows:

        f = None if r.get("is_fer_broker") else by_plan.get(str(r.get("plan_id")))
        credits = f.get("bill_credits") if f else None
        source = f.get("bill_credits_source") if f else None
        if credits is None or source not in CREDIT_SOURCES:
            credits, source = None, None
        r["bill_credits"], r["bill_credits_source"] = jsonable(credits), source


LOGOS_REL = "published_supplier_logo_public_v1"
LOGO_TTL_S = 3600.0
LOGO_RETRY_S = 3600.0
_LOGO_SUFFIXES = (
    " corporation",
    " company",
    " limited",
    " incorporated",
    " inc",
    " llc",
    " corp",
    " ltd",
    " lp",
    " co",
)
_TRAILING_PUNCT = re.compile(r"[.,; ]+$")
_logo_lock = threading.Lock()
_logo_cache: dict[str, Any] = {"next_at": 0.0, "map": {}}


def supplier_key(name: Any) -> str:
    if not name:
        return ""
    s = _TRAILING_PUNCT.sub("", str(name).strip().lower())
    for suf in _LOGO_SUFFIXES:
        if s.endswith(suf):
            s = _TRAILING_PUNCT.sub("", s[: -len(suf)])
            break
    return s


def _logo_map(rows: list[dict[str, Any]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for r in sorted(rows, key=lambda r: str(r.get("supplier_name") or "")):
        url, key = r.get("logo_url"), supplier_key(r.get("supplier_name"))
        if key and isinstance(url, str) and url.startswith("https://") and key not in out:
            out[key] = url
    return out


def supplier_logos(force: bool = False) -> dict[str, str]:
    with _logo_lock:
        if not force and time.monotonic() < _logo_cache["next_at"]:
            return _logo_cache["map"]
        try:
            rows = _query(f"SELECT supplier_name, logo_url FROM {LOGOS_REL}")
            _logo_cache.update(map=_logo_map(rows), next_at=time.monotonic() + LOGO_TTL_S)
        except psycopg.Error as exc:
            log.warning(
                "supplier logo lookup failed (%s): logo_url is null until it is retried",
                type(exc).__name__,
            )
            _logo_cache.update(map={}, next_at=time.monotonic() + LOGO_RETRY_S)
        return _logo_cache["map"]


def attach_logos(rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    logos = supplier_logos()
    for r in rows:
        r["logo_url"] = logos.get(supplier_key(r.get("supplier_name")))


def has_signup_link(row: dict[str, Any]) -> bool:

    url = row.get("signup_url")
    return isinstance(url, str) and bool(url.strip()) and row.get("link_basis") != "wrong"


def _linked_first(key: Callable[[dict[str, Any]], tuple]) -> Callable[[dict[str, Any]], tuple]:
    return lambda r: (not has_signup_link(r),) + key(r)


def _page(rows: list[dict[str, Any]], offset: int, limit: int) -> list[dict[str, Any]]:
    page = rows[offset : offset + limit]
    attach_logos(page)
    return rows_jsonable(page)


def search_plans(
    *,
    state: str,
    utility: str,
    term_months: int | None = None,
    green: bool | None = None,
    limit: int = 20,
    offset: int = 0,
    usage_kwh: int | None = None,
    price_hook: Callable[[dict[str, Any], int], dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], int, dict[str, int] | None]:
    where = ["lower(state) = lower(%s)", "lower(utility) = lower(%s)"]
    params: list[Any] = [state, utility]

    if term_months is not None:
        where.append("term_months = %s")
        params.append(term_months)

    if green is True:
        where.append("green_percentage >= 100")
    elif green is False:
        where.append("green_percentage = 0")

    base = (
        f"SELECT {PLAN_COLUMNS}, count(*) OVER () AS _total "
        f"FROM {PLANS_REL} "
        f"WHERE {' AND '.join(where)} "
        "ORDER BY rate_kwh_cents ASC NULLS LAST, plan_name ASC"
    )

    rows = _query(base, params)
    for r in rows:
        r.pop("_total", None)

    if usage_kwh is None:
        rows.sort(key=lambda r: not has_signup_link(r))
        page = rows[offset : offset + limit]
        attach_bill_credits(page, state, utility)
        attach_logos(page)
        return rows_jsonable(page), len(rows), None

    if state.upper() != "TX":

        for r in rows:
            r.update(non_tx_effective_rate(r, usage_kwh))
        rows.sort(key=_linked_first(lambda r: _non_tx_sort_key(r, usage_kwh)))
        return _page(rows, offset, limit), len(rows), None

    attach_bill_credits(rows, state, utility)
    for r in rows:
        r.update(nearest_anchor(r, usage_kwh))
        if price_hook is not None:
            r[CREDIT_AWARE_RATE] = r["rate_at_usage_cents"]
            if r["pricing_basis"] == BASIS_ANCHOR:
                r.update(price_hook(r, usage_kwh))

        r[EFFECTIVE_RATE] = r.get(CREDIT_AWARE_RATE, r["rate_at_usage_cents"])
        r[FEE_UNKNOWN] = False
    rows.sort(key=_linked_first(lambda r: _usage_sort_key(r, usage_kwh)))
    return _page(rows, offset, limit), len(rows), basis_counts(rows)


PTC_COLUMNS = """
utility, state, rate_kwh_cents, effective_from, effective_to, data_as_of
"""


PTC_SOURCE_COLUMNS = ("source_name", "source_page_url")
PTC_SOURCE_RETRY_S = 3600.0
_ptc_source_state: dict[str, float] = {"retry_at": 0.0}


def get_ptc_rates(*, state: str | None = None, utility: str | None = None) -> list[dict[str, Any]]:
    rows = None
    if time.monotonic() >= _ptc_source_state["retry_at"]:
        sql, params = _ptc_scope(
            f"SELECT {PTC_COLUMNS}, {', '.join(PTC_SOURCE_COLUMNS)} FROM {PTC_REL}", state, utility
        )
        try:
            rows = _query(sql, params)
        except psycopg.errors.UndefinedColumn:
            log.warning(
                "%s has no %s (migration 021 not applied?): source is null until it is retried",
                PTC_REL,
                "/".join(PTC_SOURCE_COLUMNS),
            )
            _ptc_source_state["retry_at"] = time.monotonic() + PTC_SOURCE_RETRY_S
    if rows is None:
        sql, params = _ptc_scope(f"SELECT {PTC_COLUMNS} FROM {PTC_REL}", state, utility)
        rows = _query(sql, params)
    return rows_jsonable(_exact_name_wins([_with_source(r) for r in rows], utility))


def _with_source(row: dict[str, Any]) -> dict[str, Any]:
    label_col, url_col = PTC_SOURCE_COLUMNS
    out = {k: v for k, v in row.items() if k not in PTC_SOURCE_COLUMNS}
    name, url = row.get(label_col), row.get(url_col)
    name = name.strip() if isinstance(name, str) and name.strip() else None
    url = url.strip() if isinstance(url, str) and url.strip().startswith("https://") else None
    out["source"] = {"name": name, "url": url} if (name or url) else None
    return out


def _ptc_scope(select: str, state: str | None, utility: str | None) -> tuple[str, list[Any]]:
    where: list[str] = []
    params: list[Any] = []
    if state:
        where.append("lower(state) = lower(%s)")
        params.append(state.strip())
    if utility:
        where.append("(lower(utility) = lower(%s) OR utility ILIKE %s")
        params.extend([utility.strip(), f"%{utility.strip()}%"])
        squeezed = ptc_squeeze(utility)
        if squeezed:

            where[-1] += f" OR regexp_replace(lower(utility), '{_PTC_SQUEEZE_RE}', '', 'g') LIKE %s"
            params.append("%" + _like_escape(squeezed) + "%")
        where[-1] += ")"
    sql = select
    if where:
        sql += " WHERE " + " AND ".join(where)
    return sql + " ORDER BY state ASC, utility ASC", params


_PTC_SQUEEZE_RE = "[-[:space:]\u2010\u2011\u2013\u2014]+"
_PTC_SQUEEZE_PY = re.compile(r"[-\s\u2010\u2011\u2013\u2014]+")


def ptc_squeeze(name: str | None) -> str:
    return _PTC_SQUEEZE_PY.sub("", (name or "").lower())


def _like_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _exact_name_wins(rows: list[dict[str, Any]], utility: str | None) -> list[dict[str, Any]]:
    if utility:
        exact = [r for r in rows if (r.get("utility") or "").lower() == utility.strip().lower()]
        if not exact:
            exact = [r for r in rows if ptc_squeeze(r.get("utility")) == ptc_squeeze(utility)]
        if exact:
            return exact
    return rows


PTC_STATUS_REL = "published_ptc_status_public_v1"


def ptc_status(*, state: str | None = None, utility: str | None = None) -> list[dict[str, Any]]:
    sql, params = _ptc_scope(
        f"SELECT utility, state, status, last_published_period_end FROM {PTC_STATUS_REL}",
        state,
        utility,
    )
    return rows_jsonable(_exact_name_wins(_query(sql, params), utility))


def utility_summary(state: str) -> list[dict[str, Any]]:
    rows = _query(
        f"""
        WITH p AS (SELECT utility, count(*) AS plans, max(data_as_of) AS latest
                     FROM {PLANS_REL} WHERE lower(state) = lower(%s) AND utility IS NOT NULL
                    GROUP BY utility),
             t AS (SELECT DISTINCT utility FROM {PTC_REL}
                    WHERE lower(state) = lower(%s) AND utility IS NOT NULL)
        SELECT coalesce(p.utility, t.utility) AS utility, coalesce(p.plans, 0) AS plans,
               p.latest, (t.utility IS NOT NULL) AS has_ptc
          FROM p FULL JOIN t ON t.utility = p.utility
         ORDER BY 1
        """,
        (state, state),
    )
    return rows_jsonable(rows)


def ptc_known_states() -> list[str]:
    rows = _query(f"SELECT DISTINCT state FROM {PTC_REL} WHERE state IS NOT NULL " "ORDER BY state")
    return [r["state"] for r in rows]


_GAS_NAME = re.compile(r"_gas$", re.IGNORECASE)


def _electric_only(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in rows if not _GAS_NAME.search(r.get("utility") or "")]


ZIP_MAP_TTL_S = 3600.0
_zip_map_lock = threading.Lock()
_zip_map_cache: dict[str, tuple[float, list[str]]] = {}


def zip_map_utilities(state: str) -> list[str]:
    st = (state or "").strip().upper()
    if not st:
        return []
    now = time.monotonic()
    with _zip_map_lock:
        hit = _zip_map_cache.get(st)
        if hit and now - hit[0] < ZIP_MAP_TTL_S:
            return list(hit[1])
    sql = (
        "SELECT DISTINCT utility FROM published_zip_utility_v1 "
        "WHERE source = 'utility_map' AND upper(state) = %s AND utility IS NOT NULL"
    )
    try:
        rows = _query(sql, (st,))
    except Exception as exc:
        log.warning("zip-map utilities query failed for %s: %s", st, type(exc).__name__)
        return []
    names = sorted(
        {r["utility"].strip() for r in _electric_only(rows) if (r["utility"] or "").strip()}
    )
    with _zip_map_lock:
        _zip_map_cache[st] = (now, names)
    return list(names)


def get_utility_by_zip(zip_code: str) -> dict[str, list[dict[str, Any]]]:
    z = zip_code.strip()

    rows = _query(
        "SELECT zip, state, utility, source FROM published_zip_utility_v1 "
        "WHERE zip = %s ORDER BY source, state, utility",
        (z,),
    )
    return {
        "tdsps": [
            {"zip": r["zip"], "tdsp": r["utility"]} for r in rows if r["source"] == "tx_tdsp"
        ],
        "utilities": [
            {"zip": r["zip"], "state": r["state"], "utility": r["utility"]}
            for r in _electric_only(rows)
            if r["source"] == "utility_map"
        ],
    }

    tdsps = _query(
        "SELECT btrim(zip) AS zip, tdsp, load_zone "
        "FROM published_commercial_zip_tdsp "
        "WHERE btrim(zip) = %s ORDER BY tdsp",
        (z,),
    )
    utilities = _query(
        "SELECT zipcode AS zip, state, utility "
        "FROM utility_state_zip WHERE btrim(zipcode) = %s "
        "ORDER BY state, utility",
        (z,),
    )
    return {
        "tdsps": rows_jsonable(tdsps),
        "utilities": rows_jsonable(_electric_only(utilities)),
    }
