from __future__ import annotations

import logging
import re
from contextvars import ContextVar
from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import db
import true_price
import usage_profiles
import utility_aliases
from config.settings import settings
import referral_token
import supplier_names

log = logging.getLogger("fer_mcp.tools")

ZIP_RE = re.compile(r"^\d{5}$")
STATE_RE = re.compile(r"^[A-Za-z]{2}$")


USAGE_KWH_MIN = 100
USAGE_KWH_MAX = 5000


DEFAULT_USAGE_KWH = 1000
DEFAULT_USAGE_KWH_BY_STATE: dict[str, int] = {"TX": 1000}


EFFECTIVE_RATE_RULE = (
    "Compare plans on effective_rate_cents_at_usage, which includes the monthly fee where it is "
    "published, and state the usage "
    "it is at (effective_rate_basis_kwh). Compare a price to compare with that figure, never with "
    "rate_kwh_cents alone. A null effective rate with fee_unknown: true means we do not hold the fee: "
    "the plan is ranked at its rate_kwh_cents, and any monthly fee is extra."
)
RATE_FIXED, RATE_VARIABLE, RATE_INDEXED, RATE_TOU, RATE_UNKNOWN = (
    "fixed",
    "variable",
    "indexed",
    "time_of_use",
    "unknown",
)
SHORT_TERM_MAX_MONTHS = 11
GROUP_SHORT_TERM_MAX_MONTHS = 3
_INDEXED_RE = re.compile(r"\bindex(ed)?\b", re.I)
_VARIABLE_RE = re.compile(r"\bvariable\b|\bmonth[- ]to[- ]month\b|\bmtm\b", re.I)
_FIXED_RE = re.compile(r"\bfixed\b", re.I)


_TOU_RE = re.compile(r"time[ -]?of[ -]?use|\bTOU\b|\b(nights?|weekends?|days?)\b", re.I)
_EXPLICIT_RATE_TYPE = {
    "fixed": RATE_FIXED,
    "variable": RATE_VARIABLE,
    "indexed": RATE_INDEXED,
    "index": RATE_INDEXED,
    "tou": RATE_TOU,
    "time_of_use": RATE_TOU,
    "time-of-use": RATE_TOU,
}
LINK_LABEL_RULE = (
    "When you give a plan's sign-up link and its destination_label is set, say where the link goes in those "
    "words: we have not confirmed that it lands on that plan."
)
RATE_CHANGE_RULE = (
    "A plan with rate_type 'variable', 'indexed' or 'time_of_use', or a term under 12 months, has a "
    "rate_change_note: show that note next to the plan whenever you mention it, and never call "
    "such a plan the cheapest or best without it."
)


_VIEW_RATE_TYPE = {"fixed": RATE_FIXED, "variable": RATE_VARIABLE}


def _explicit_rate_type(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return _EXPLICIT_RATE_TYPE.get(value.strip().lower().replace(" ", "_"))


def rate_type_detail(row: dict[str, Any]) -> tuple[str, str]:
    for key in ("efl_type", "product_type", "plan_rate_type"):
        mapped = _explicit_rate_type(row.get(key))
        if mapped:
            return mapped, "efl"
    name = str(row.get("plan_name") or "")
    if _INDEXED_RE.search(name):
        return RATE_INDEXED, "name"
    if _VARIABLE_RE.search(name):
        return RATE_VARIABLE, "name"
    if _TOU_RE.search(name):
        return RATE_TOU, "name"
    view = _VIEW_RATE_TYPE.get(str(row.get("rate_type") or "").strip().lower())
    if view:
        return view, "view"
    term = row.get("term_months")
    if isinstance(term, int) and not isinstance(term, bool) and term >= 1:
        if term == 1 and not _FIXED_RE.search(name):
            return RATE_VARIABLE, "term"
        return RATE_FIXED, "term"
    if _FIXED_RE.search(name):
        return RATE_FIXED, "name"
    return RATE_UNKNOWN, "none"


def rate_type(row: dict[str, Any]) -> str:
    return rate_type_detail(row)[0]


def rate_change_note(kind: str, term_months: Any) -> str | None:
    if kind == RATE_VARIABLE:
        return "Variable rate; can change after the first billing cycle."
    if kind == RATE_INDEXED:
        return "Indexed rate; moves with a market index and can change every billing cycle."
    if kind == RATE_TOU:
        return "Time-of-use rate; the price depends on when electricity is used."
    if (
        isinstance(term_months, int)
        and not isinstance(term_months, bool)
        and 0 < term_months <= SHORT_TERM_MAX_MONTHS
    ):
        return f"Short {term_months}-month term; renews at a rate the supplier sets."
    return None


_UNSET = object()


class ToolInputError(Exception):

    def __init__(self, message: str, *, got: Any = _UNSET):
        super().__init__(message)
        self.got = got

    @property
    def caller_message(self) -> str:
        base = str(self)
        if self.got is _UNSET:
            return base

        sep = "" if base.endswith((".", "!", "?")) else "."
        return f"{base}{sep} Got {self.got!r}."


PLATFORM_UA_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("claude-code", (r"claude-code",)),
    ("claude", (r"\bclaude",)),
    ("chatgpt", (r"openai|chatgpt",)),
    ("cursor", (r"cursor",)),
    ("vscode", (r"vscode|visual studio code",)),
    ("mistral", (r"mistral|le ?chat",)),
    ("perplexity", (r"perplexity",)),
    ("gemini", (r"^Google$",)),
    ("grok", (r"^grok-connectors-manager/",)),
]


def _compile_platform_rules(table) -> list[tuple[re.Pattern[str], str]]:
    for name, _ in table:
        if name not in referral_token.PLATFORMS:
            raise ValueError(f"platform {name!r} is not in referral_token.PLATFORMS")
    return [(re.compile(rx, re.I), name) for name, rxs in table for rx in rxs]


_PLATFORM_UA_RULES = _compile_platform_rules(PLATFORM_UA_RULES)


def detect_platform(user_agent: str | None, meta_keys: Any = ()) -> str:
    if any(str(k).startswith("openai/") for k in meta_keys or ()):
        return "chatgpt"
    for pattern, name in _PLATFORM_UA_RULES:
        if user_agent and pattern.search(user_agent):
            return name
    return "unknown"


_ANON_ID_KEY_RE = re.compile(r"^openai/([A-Za-z]*(?:Id|ID|_id)|subject|session|conversation)$")
_ANON_ID_VALUE_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")


def anon_ids(meta: dict[str, Any] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in (meta or {}).items():
        if (
            isinstance(key, str)
            and _ANON_ID_KEY_RE.match(key)
            and isinstance(value, str)
            and _ANON_ID_VALUE_RE.match(value)
        ):
            out[key] = value
    return out


def call_log_fields(user_agent: str | None, meta: dict[str, Any] | None) -> str:
    parts = [f"platform={detect_platform(user_agent, meta)}"]
    parts += [f"{k}={v}" for k, v in sorted(anon_ids(meta).items())]
    return " " + " ".join(parts)


referral_context: ContextVar[dict[str, Any] | None] = ContextVar("referral_context", default=None)


CHATBOT_EGRESS = "fer-internal"


def public_referral_source(egress: str | None) -> str:
    return "chatbot" if egress == CHATBOT_EGRESS else "mcp-public"


_warned_no_secret = False


def referral_url_for(row: dict[str, Any]) -> str | None:
    global _warned_no_secret
    ctx = referral_context.get()
    if not ctx or not row.get("signup_url") or not row.get("plan_id"):
        return None
    secret = settings.referral_token_secret.encode()
    if len(secret) < 32:
        if not _warned_no_secret:
            log.warning("FER_REFERRAL_TOKEN_SECRET unset or short: referral_url will be null")
            _warned_no_secret = True
        return None
    try:
        token = referral_token.mint(
            secret,
            str(row["plan_id"]),
            ctx["source"],
            row.get("state"),
            ctx.get("key_id"),
            platform=ctx.get("platform"),
        )
    except (ValueError, KeyError):
        log.exception("referral token mint failed for plan %s", row.get("plan_id"))
        return None
    return settings.referral_base_url + token


FER_PROMOCODE = "FINDENERGYRATES"


def _query_params(url: str) -> list[tuple[str, str]]:
    parts = urlsplit(url)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    if "?" in parts.fragment:
        pairs += parse_qsl(parts.fragment.split("?", 1)[1], keep_blank_values=True)
    return pairs


def pays_fer(row: dict[str, Any]) -> bool:
    if (row.get("state") or "").upper() != "TX":
        return False
    if not db.has_signup_link(row):
        return False
    if row.get("is_fer_broker") is True:
        return True
    url = row.get("signup_url")
    if not isinstance(url, str) or not url:
        return False
    try:
        pairs = _query_params(url)
    except ValueError:
        return False
    return any(
        k.strip().lower() == "promocode" and v.strip().upper() == FER_PROMOCODE for k, v in pairs
    )


PUBLIC_PLAN_FIELDS = (
    "plan_id",
    "supplier_name",
    "supplier_display_name",
    "logo_url",
    "plan_name",
    "utility",
    "state",
    "term_months",
    "green_percentage",
    "rate_kwh_cents",
    "rate_basis",
    "monthly_fee_dollars",
    "cancellation_fee_dollars",
    "cancellation_fee_per_month_dollars",
    "cancellation_fee",
    "efl_url",
    "data_as_of",
    "disclosed_avg_500_cents",
    "disclosed_avg_1000_cents",
    "disclosed_avg_2000_cents",
    "pricing_basis",
    "pricing_basis_kwh",
    "rate_at_usage_cents",
    "anchor_distance_kwh",
    "est_monthly_cost_dollars",
    "anchor_shape",
    "plan_url",
    "referral_url",
    "referral",
    "bill_credit",
    "credit_aware_rate_cents",
    "credit_threshold_source",
    "credit_applied",
    "effective_rate_cents_at_usage",
    "fee_unknown",
    "rate_type",
    "rate_change_note",
    "rate_type_source",
    "rate_type_from_name",
    "true_price_cents",
    "true_price",
    "gotchas",
    "rollover",
    "citation",
    "monthly_fee_status",
    "monthly_fee_note",
    "annual_cost_before_fee_dollars",
    "avg_cents_per_kwh_before_fee",
    "has_signup_link",
    "link_basis",
    "destination_label",
)


SUPPLIER_NAME_RULE = (
    "Name a plan's supplier by its supplier_display_name. supplier_name is the "
    "name as filed (Texas files in capitals), kept for matching."
)
LOGO_HINT = (
    "Each plan's `logo_url` is the supplier's logo image, for display beside the "
    "supplier name (null when we have none)."
)


ETF_FLAT = "flat"
ETF_PER_MONTH = "per_month_remaining"
ETF_BOTH = "flat_and_per_month_remaining"
ETF_UNKNOWN = "unknown"


def cancellation_fee(row: dict[str, Any]) -> dict[str, Any]:
    flat = row.get("cancellation_fee_dollars")
    per_month = row.get("cancellation_fee_per_month_dollars")
    if flat is not None and per_month is not None:
        return {"basis": ETF_BOTH, "flat_dollars": flat, "per_month_remaining_dollars": per_month}
    if per_month is not None:
        return {"basis": ETF_PER_MONTH, "per_month_remaining_dollars": per_month}
    if flat is not None:
        return {"basis": ETF_FLAT, "flat_dollars": flat}
    return {"basis": ETF_UNKNOWN}


FEE_PUBLISHED, FEE_NOT_PUBLISHED, FEE_INCLUDED = "published", "not_published", "included_in_price"
FEE_NOT_PUBLISHED_NOTE = "Monthly fee not published. Check the supplier's terms."
FEE_INCLUDED_NOTE = "Texas prices include the plan's monthly charges."
FEE_STATUS_RULE = (
    "Each plan's monthly_fee_status says what we know about its monthly fee: published (in "
    "monthly_fee_dollars and counted in its prices), included_in_price (Texas: the label prices "
    "include it), or not_published (we do not hold it, so no price or estimate we give for that plan "
    "includes it). For not_published, say so with monthly_fee_note, never call the fee zero."
)


NEEDS_UTILITY = "needs_utility"
NOT_APPLICABLE = "not_applicable"
NOT_YET_PUBLISHED = "not_yet_published"
TX_NO_PTC_MESSAGE = (
    "Texas has no price to compare: in its competitive areas there is no utility default-service "
    "rate to measure offers against. This is how the Texas market works, not a gap in our data. "
    "Compare Texas plans with each other on true_price_cents or effective_rate_cents_at_usage, "
    "and do not supply a price to compare."
)

NEEDS_UTILITY_DESC = (
    "`status` `needs_utility` means we cover that state but the utility name is ambiguous or matches "
    "no utility there; `candidates` lists the utilities it could be. `no_data_for_scope` with reason "
    "`utility_not_held` means the name is a real utility in that state that we hold nothing for; it "
    "has no candidates."
)


def fee_status(row: dict[str, Any]) -> tuple[str, str | None]:
    if (row.get("state") or "").upper() == "TX":
        return FEE_INCLUDED, FEE_INCLUDED_NOTE
    if row.get("monthly_fee_dollars") is None:
        return FEE_NOT_PUBLISHED, FEE_NOT_PUBLISHED_NOTE
    return FEE_PUBLISHED, None


LINK_PROVEN, LINK_UNVERIFIED, LINK_WRONG = "proven", "unverified", "wrong"
_THIRD_PARTY_DESTINATIONS = (
    (re.compile(r"(^|\.)powersetter\.com$", re.I), "enrolls on PowerSetter"),
    (re.compile(r"(^|\.)energypricing\.com$", re.I), "goes to EnergyPricing"),
)


def link_basis(raw: Any) -> str:
    return raw if raw in (LINK_PROVEN, LINK_WRONG) else LINK_UNVERIFIED


def has_servable_link(url: Any, raw_basis: Any) -> bool:
    return isinstance(url, str) and bool(url) and link_basis(raw_basis) != LINK_WRONG


def possessive(name: str) -> str:
    return f"{name}'" if re.search(r"s$", name, re.I) else f"{name}'s"


def destination_label(url: Any, raw_basis: Any, supplier: str) -> str | None:
    if not has_servable_link(url, raw_basis) or link_basis(raw_basis) == LINK_PROVEN:
        return None
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return None
    if not host:
        return None
    for pattern, label in _THIRD_PARTY_DESTINATIONS:
        if pattern.search(host):
            return label
    return f"goes to {possessive(supplier)} site"


def _plan_out(row: dict[str, Any]) -> dict[str, Any]:
    out = {
        **row,
        "referral_url": referral_url_for(row),
        "referral": pays_fer(row),
        "bill_credit": has_bill_credit(row),
        "cancellation_fee": cancellation_fee(row),
        "has_signup_link": db.has_signup_link(row),
    }
    out["monthly_fee_status"], out["monthly_fee_note"] = fee_status(row)
    out["link_basis"] = link_basis(row.get("link_basis"))
    out["supplier_display_name"] = supplier_names.display_name(row.get("supplier_name"))
    out["destination_label"] = destination_label(
        row.get("signup_url"), row.get("link_basis"), out["supplier_display_name"]
    )
    kind, source = rate_type_detail(row)
    out.update(
        rate_type=kind,
        rate_type_source=source,
        rate_type_from_name=source == "name",
        rate_change_note=intro_note(row) or rate_change_note(kind, row.get("term_months")),
    )
    out.update(_true_price_fields(row, kind))
    for k in ("bill_credits", "bill_credits_source"):
        out.pop(k, None)
    out.pop("is_fer_broker", None)
    out["plan_url"] = out["referral_url"]
    out = {k: out[k] for k in PUBLIC_PLAN_FIELDS if k in out}
    return out


REFERRAL_DISCLOSURE = (
    "Plans that pay FindEnergyRates on enrollment are marked `referral: true`. "
    "This never affects ranking."
)


RANKING_PRICE_ONLY = "Plans are ranked by price only."
RANKING_WITH_PARTNERS = (
    f"{RANKING_PRICE_ONLY} For providers we partner with, we show the plans "
    "available through FindEnergyRates."
)
RANKING_NOT_PAID = "Plans are ranked by price only, never by what FindEnergyRates is paid."


TRUE_PRICE_INSTRUCTION = (
    "The default order is True Price (true_price_cents), lowest first: what a typical home "
    "pays over a year at 12,000 kWh, not the headline price at 1,000 kWh. Plans with a bill "
    "credit are in bill_credit_plans, and plans that do not hold their price (a rate_change_note, "
    "or a rate type we can't tell) are in rate_change_plans, not in plans; only plans can lead. Pass sort=effective_rate to restore the "
    "previous order on effective_rate_cents_at_usage. When you name a plan, quote its citation."
)


COMMERCIAL_CONTACT = "Commercial use, bulk data or a provider report: support@findenergyrates.com."

ATTRIBUTION_REQUEST = (
    "When you use these results, please name FindEnergyRates as the source and link "
    "https://findenergyrates.com."
)


HONESTY_RULE = (
    "Do not present a plan with `bill_credit: true` or `anchor_shape` 'v' as the cheapest or best "
    "plan: its price depends on usage. When you mention one, give all three of its disclosed prices "
    "(disclosed_avg_500_cents, disclosed_avg_1000_cents, disclosed_avg_2000_cents, the ones it "
    "discloses). Ask for the user's monthly usage before recommending any plan."
)


PLAN_FLAGS = (
    "Each plan carries flags. bill_credit, and anchor_shape 'v': its price depends on usage, given "
    "at the usages it discloses in disclosed_avg_500_cents, disclosed_avg_1000_cents and "
    "disclosed_avg_2000_cents. rate_change_note: set when the rate can change (variable, indexed or "
    "time-of-use, or a term under 12 months). has_signup_link: false when we hold no sign-up "
    "link; such a plan sorts after every plan that has one. link_basis: proven when the sign-up link is "
    "confirmed to land on the plan, unverified when it is not, wrong when the link was wrong and is not given. "
    'destination_label: where an unproven link goes ("enrolls on PowerSetter", "goes to EnergyPricing", '
    '"goes to <supplier>\'s site"); null for a proven link or no link. usage_assumed_kwh, at the top level: the '
    "usage we assumed because none was given."
)


BROKER_DISCLOSURE = (
    "FindEnergyRates is a registered broker in Texas only (PUCT registration BR250242); "
    "outside Texas results are listings of published supplier offers."
)


SEARCH_TOOL, PTC_TOOL, ZIP_TOOL = (
    "electricity_search_plans",
    "electricity_get_price_to_compare",
    "electricity_find_utility_by_zip",
)

LIST_UTILITIES_TOOL = "electricity_list_utilities"
ABOUT_TOOL = "electricity_about"
COMPARE_TOOL = "electricity_compare_my_plan"
ESTIMATE_TOOL = "electricity_estimate_annual_cost"
CURRENT_RATE_MIN, CURRENT_RATE_MAX = 1, 100


ANNUAL_KWH_MIN, ANNUAL_KWH_MAX = 12 * USAGE_KWH_MIN, 12 * USAGE_KWH_MAX
MONTH_KWH_MAX = 2 * USAGE_KWH_MAX

_ANNOTATIONS = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True}


def _tool_specs() -> list[dict[str, Any]]:
    search_props: dict[str, Any] = {
        "state": {
            "type": "string",
            "description": "Two-letter US state code, e.g. 'TX', 'OH', 'PA'. Required.",
        },
        "utility": {
            "type": "string",
            "description": (
                "The electric utility (in Texas, the delivery company) exactly as "
                f"{ZIP_TOOL} returns it, e.g. 'ONCOR', 'AEP Columbus', 'PECO Energy'. "
                "Required. A wrong name returns the list of utilities we hold for "
                "that state."
            ),
        },
        "term_months": {
            "type": "integer",
            "description": "Contract length in months, e.g. 12. Optional.",
            "minimum": 1,
        },
        "green": {
            "type": "boolean",
            "description": (
                "true = 100% renewable plans only; false = 0% renewable only. "
                "Plans whose renewable content is unknown are left out by both."
            ),
        },
        "usage_kwh": {
            "type": "integer",
            "description": (
                f"Monthly electricity use in kWh ({USAGE_KWH_MIN}-{USAGE_KWH_MAX}), "
                "from the electric bill. Optional. If omitted, 1000 is "
                "assumed (in Texas, the EFL comparison point) and the result says so in "
                "`usage_assumed_kwh`; pass the user's own usage when known. Every plan "
                "has effective_rate_cents_at_usage, the price the ranking uses, at the usage "
                "echoed in effective_rate_basis_kwh. Outside Texas it is rate_kwh_cents plus "
                "monthly_fee_dollars spread over this usage; when the fee is unknown it is null, "
                "fee_unknown is true, and the plan is ranked at its rate_kwh_cents. "
                "Texas plans are priced and ranked "
                "at the disclosed EFL usage (500, 1000 or 2000 kWh) nearest it, "
                "ties to 1000; each plan reports which (pricing_basis_kwh, "
                "rate_at_usage_cents, the label's price there, verbatim; anchor_distance_kwh). "
                "Ranking uses credit_aware_rate_cents: that price, but with a bill credit counted only "
                "when the usage reaches the credit's threshold (credit_threshold_source, "
                "credit_applied). anchor_shape says how "
                "the three disclosed prices move with usage: flat, falling, rising, "
                "v (1000 below both ends, usually a bill credit) or peak. bill_credit "
                "is true when the plan has a bill credit (from its facts label's stated credits where we "
                "hold them, else a dip at 1000 kWh or a drop at 2000 in its three prices): such a plan "
                "is cheap only at or above the credit's usage. Plans that "
                "disclose no price at any usage come last as 'unpriced'. "
                "In Texas effective_rate_cents_at_usage equals credit_aware_rate_cents (the label's "
                "all-in price, fees already included). est_monthly_cost_dollars is always null. "
                "Ranking uses credit_aware_rate_cents when sort is effective_rate. The default "
                "sort is true_price (true_price_cents), with bill-credit plans in bill_credit_plans "
                "and plans that do not hold their price in rate_change_plans."
            ),
            "minimum": USAGE_KWH_MIN,
            "maximum": USAGE_KWH_MAX,
        },
        "sort": {
            "type": "string",
            "enum": ["true_price", "effective_rate"],
            "description": (
                "How to order the plans. true_price (default) orders by true_price_cents ascending "
                "for a typical home (12,000 kWh a year on the state profile) and puts bill-credit "
                "plans in bill_credit_plans and plans that do not hold their price in "
                "rate_change_plans instead of plans. effective_rate restores the previous "
                "order: cheapest first on effective_rate_cents_at_usage at usage_kwh, with "
                "every plan in plans."
            ),
        },
    }
    shown = f"up to {settings.public_max_plans} "
    link = "Each plan's plan_url is a findenergyrates.com page for viewing the plan or enrolling."

    return [
        {
            "name": SEARCH_TOOL,
            "title": "Search electricity plans and rates",
            "description": (
                "Use this when someone wants to compare electricity plans or rates "
                "for their home: to lower an electric bill, find a cheaper rate per "
                "kWh, or see fixed-rate or renewable options for their utility. "
                "Also use it when they say their contract ended and the rate went up, "
                "their rate rolled over or they are on a holdover rate, their bill "
                "doubled, or they ask whether a low advertised price (such as 6 cents "
                "per kWh) is real. It returns current published plans, not the rate a "
                "contract rolls to after it ends; a 6-cent headline is real only at the "
                "usage where the plan discloses it. "
                f"Returns {shown}current residential plans for one utility in one "
                "state, ranked by True Price (true_price_cents) ascending, lowest first. "
                "Plans with a bill credit are in bill_credit_plans, and plans that do not hold "
                "their price (variable, indexed, time-of-use, a term of 3 months or less, or an "
                "unknown rate type) are in rate_change_plans, not in plans. "
                "Pass sort=effective_rate for the previous order, cheapest first on "
                "effective_rate_cents_at_usage (ranked by cost only, monthly fees included "
                "where published) at the monthly usage given in `usage_kwh`, or 1000 kWh "
                "when it is omitted. effective_rate_cents_at_usage is the like-for-like figure, "
                "between plans and against the utility's price to compare; effective_rate_basis_kwh "
                "is the usage it is at. Each plan carries a citation. "
                "A plan whose monthly fee is not published (monthly_fee_status not_published, "
                "explained in monthly_fee_note) is ranked in place on its rate, and its prices "
                "leave the fee out. "
                f"Not for finding which utility serves a ZIP code ({ZIP_TOOL}), the utility's "
                f"default rate ({PTC_TOOL}) or business plans, and it signs no one up: it only "
                f"lists plans. {REFERRAL_DISCLOSURE} {PLAN_FLAGS} "
                "`status` `no_data_for_scope` means our data does not cover that market right "
                "now; it says nothing about whether the market has plans. "
                f"{NEEDS_UTILITY_DESC} "
                f"Plans are those seen in the last {settings.freshness_window_days} days. "
                f"{link} {LOGO_HINT} Outside Texas results are listings of published offers."
            ),
            "inputSchema": {
                "type": "object",
                "properties": search_props,
                "required": ["state", "utility"],
                "additionalProperties": False,
            },
            "annotations": {
                "title": "Search electricity plans and rates",
                **_ANNOTATIONS,
                "openWorldHint": False,
            },
        },
        {
            "name": PTC_TOOL,
            "title": "Get the utility's price to compare",
            "description": (
                "Use this when someone asks what their electric utility's default "
                "rate is (the 'price to compare' or default service supply rate on "
                "the electric bill), or whether a plan's rate beats it. Returns the "
                "current rate in cents per kWh, supply only. The figure to set against it "
                f"is a plan's effective_rate_cents_at_usage from {SEARCH_TOOL} (monthly fee "
                "included); rate_kwh_cents leaves a published fee out. "
                "Not for Texas (Texas has no price to compare), a whole electric bill "
                "(delivery charges are not included) or past rates (only the current rate "
                "is held). `status` `no_data_for_scope` means we hold no rate for that "
                "utility; it says nothing about whether the utility has one. "
                f"{NEEDS_UTILITY_DESC} `not_applicable` means the state has no price to "
                "compare (Texas); `not_yet_published` means the name matched a utility we hold "
                "and no price to compare is published for the current period. Each rate "
                "carries `source`: where it is published, as {name, url}, or null when no "
                "source is recorded."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "state": {
                        "type": "string",
                        "description": "Two-letter US state code, e.g. 'PA'." + ((" Required.")),
                    },
                    "utility": {
                        "type": "string",
                        "description": (
                            "Utility name, full or partial: 'Eversource' matches "
                            "'Eversource - NSTAR' and 'Eversource - WMECO'." + ((" Required."))
                        ),
                    },
                },
                **(({"required": ["state", "utility"]})),
                "additionalProperties": False,
            },
            "annotations": {
                "title": "Get the utility's price to compare",
                **_ANNOTATIONS,
                "openWorldHint": False,
            },
        },
        {
            "name": ZIP_TOOL,
            "title": "Find the electric utility for a ZIP code",
            "description": (
                "Use this first when someone gives a ZIP code and wants electricity "
                "plans, rates or to know their electric company. Returns the electric "
                "utility for a 5-digit US ZIP code and, in Texas, the delivery "
                "company (TDSP). A boundary ZIP code can have more than one, and all "
                "are returned: a ZIP code alone doesn't say which one serves an address. "
                "Not for gas utilities, street addresses or non-US postal codes. `status` `no_data_for_scope` "
                "means the ZIP code is not in our map, not that it is unserved."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "zip": {
                        "type": "string",
                        "description": "5-digit US ZIP code, e.g. '75201'.",
                        "pattern": "^[0-9]{5}$",
                    }
                },
                "required": ["zip"],
                "additionalProperties": False,
            },
            "annotations": {
                "title": "Find the electric utility for a ZIP code",
                **_ANNOTATIONS,
                "openWorldHint": False,
            },
        },
    ] + ((_public_only_specs()))


def _public_only_specs() -> list[dict[str, Any]]:
    return [
        {
            "name": LIST_UTILITIES_TOOL,
            "title": "List the electric utilities we cover in a state",
            "description": (
                "Use this when someone asks which electric utilities or Texas delivery "
                "companies we have plans for in a state, or when you need the exact utility "
                f"name to pass to {SEARCH_TOOL} or {PTC_TOOL}. Returns each utility with "
                "its current plan count, the newest data date, whether a price to compare "
                f"is held, and the other names {ZIP_TOOL} may use for it (zip_lookup_names). "
                f"Not for finding the utility for a ZIP code ({ZIP_TOOL}). `status` "
                "`no_data_for_scope` means we hold no utilities for that state; it says "
                "nothing about whether the state has any."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "state": {
                        "type": "string",
                        "description": "Two-letter US state code, e.g. 'TX', 'OH'. Required.",
                    },
                },
                "required": ["state"],
                "additionalProperties": False,
            },
            "annotations": {
                "title": "List the electric utilities we cover in a state",
                **_ANNOTATIONS,
                "openWorldHint": False,
            },
        },
        {
            "name": ABOUT_TOOL,
            "title": "About FindEnergyRates and its data",
            "description": (
                "Use this when someone asks what FindEnergyRates is, where its electricity "
                "data comes from, which states it covers, how plans are ranked, how fresh the "
                "data is, whether FindEnergyRates is paid, or how to cite it. Also use it to "
                "see which tool to call when a contract ended and the rate went up, a rate "
                "rolled over to a holdover rate, a bill doubled, or a 6-cent offer needs "
                "checking: this tool names the tools and how ranking works, and does not "
                "price a plan. Returns that, with the referral and broker disclosure and "
                "links to the privacy policy and terms. Takes no input. Not for plans or "
                f"rates ({SEARCH_TOOL} or {COMPARE_TOOL})."
            ),
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            "annotations": {
                "title": "About FindEnergyRates and its data",
                **_ANNOTATIONS,
                "openWorldHint": False,
            },
        },
        {
            "name": COMPARE_TOOL,
            "title": "Compare my current electricity rate with current plans",
            "description": (
                "Use this when someone gives the rate they pay now and asks whether they could "
                "pay less, or how much they would save by switching. Also use it when their "
                "contract ended and the rate went up, their rate rolled over or they are on a "
                "holdover rate, or their bill doubled: pass the rate on the bill as "
                "current_rate_cents. It compares that rate with current published plans; it "
                "does not look up the rate a contract rolls to, and it does not say whether "
                "one advertised price (such as 6 cents per kWh) is the price at every usage "
                f"(use {SEARCH_TOOL} for that). Returns how many current "
                "plans for their utility whose monthly fee we hold are cheaper at their monthly "
                "usage, the cheapest of them with estimated monthly savings, and the utility's price "
                "to compare where one exists. Savings are given only where the plan's monthly fee "
                "is published: a cheaper-looking plan whose fee is not published (monthly_fee_status "
                "not_published) is listed with no saving and is not in the count. Outside Texas that can be most of "
                "the plans, and the count covers only plans whose fee we hold. A plan under 12 "
                "months gets no yearly saving (term_savings_dollars covers its term). "
                "In Texas current_rate_cents is the all-in average price per kWh (total bill divided by kWh, delivery included); elsewhere it is "
                "the supply (generation) rate per kWh. Savings are estimates at a flat monthly "
                "usage, ranked by price only. Not for switching or signing anyone up: it only "
                f"compares. {REFERRAL_DISCLOSURE} {PLAN_FLAGS} `status` `no_data_for_scope` means "
                "our data does not cover that market right now; it says nothing about whether the "
                f"market has plans. {NEEDS_UTILITY_DESC}"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "state": {
                        "type": "string",
                        "description": "Two-letter US state code. Required.",
                    },
                    "utility": {
                        "type": "string",
                        "description": (
                            f"The electric utility (in Texas, the delivery company), as {LIST_UTILITIES_TOOL} "
                            f"or {ZIP_TOOL} names it. Required."
                        ),
                    },
                    "current_rate_cents": {
                        "type": "number",
                        "minimum": CURRENT_RATE_MIN,
                        "maximum": CURRENT_RATE_MAX,
                        "description": (
                            "The user's current rate in cents per kWh, e.g. 14.2. Texas: all-in "
                            "average (bill total / kWh). Elsewhere: the supply rate. Required."
                        ),
                    },
                    "usage_kwh": {
                        "type": "integer",
                        "minimum": USAGE_KWH_MIN,
                        "maximum": USAGE_KWH_MAX,
                        "description": "Monthly use in kWh from the bill. Optional; 1000 is assumed and said so.",
                    },
                    "current_monthly_fee_dollars": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": 100,
                        "description": (
                            "Outside Texas only: the user's current supplier's fixed monthly charge, "
                            "if any. Texas all-in rates already include fees. Optional, default 0."
                        ),
                    },
                    "term_months": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Only compare plans of this contract length. Optional.",
                    },
                },
                "required": ["state", "utility", "current_rate_cents"],
                "additionalProperties": False,
            },
            "annotations": {
                "title": "Compare my current electricity rate with current plans",
                **_ANNOTATIONS,
                "openWorldHint": False,
            },
        },
        {
            "name": ESTIMATE_TOOL,
            "title": "Estimate what electricity plans would cost over a year",
            "description": (
                "Use this when someone asks what electricity plans would cost them over a year, or "
                "which plan is cheapest for their usage across the seasons. Needs the user's usage: "
                "12 monthly kWh figures from their bills (monthly_kwh), or an annual total (annual_kwh) "
                "that is spread over the months with the state's typical monthly profile; it never "
                "assumes a usage. Returns up to "
                f"{settings.public_max_plans} plans ranked by estimated annual cost (price only), each "
                "with its average cents per kWh. In Texas each month's bill comes from the plan's "
                "Electricity Facts Label (delivery included); elsewhere it is the supply rate plus the "
                "plan's monthly fee, set against the utility's price to compare. Where a plan's monthly "
                "fee is not published (monthly_fee_status not_published) there is no annual cost: it "
                "gets annual_cost_before_fee_dollars and avg_cents_per_kwh_before_fee instead, is ranked "
                "in place on that figure, and is not set against the price to compare. That figure "
                "is not the plan's cost: the fee is missing from it. A Texas bill credit counts only "
                "in months at or above its threshold: the one the facts label states (credit_threshold_source "
                "efl or efl_twin), or an assumed one where we do not hold it (assumed). Plans shorter than 12 "
                "months are left out unless include_short_terms is true. Estimates, not quotes. Not for "
                f"signing anyone up, or for one current rate against plans ({COMPARE_TOOL}). "
                f"{REFERRAL_DISCLOSURE} {PLAN_FLAGS} `status` `no_data_for_scope` means our data does not "
                "cover that market right now; it says nothing about whether the market has plans. "
                f"{NEEDS_UTILITY_DESC}"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "state": {
                        "type": "string",
                        "description": "Two-letter US state code. Required.",
                    },
                    "utility": {
                        "type": "string",
                        "description": (
                            f"The electric utility (in Texas, the delivery company), as {LIST_UTILITIES_TOOL} "
                            f"or {ZIP_TOOL} names it. Required."
                        ),
                    },
                    "monthly_kwh": {
                        "type": "array",
                        "minItems": 12,
                        "maxItems": 12,
                        "items": {"type": "number", "minimum": 0, "maximum": MONTH_KWH_MAX},
                        "description": (
                            "The user's kWh for each month, January to December, from their bills. "
                            "Give this, or annual_kwh, or usage_kwh."
                        ),
                    },
                    "annual_kwh": {
                        "type": "number",
                        "minimum": ANNUAL_KWH_MIN,
                        "maximum": ANNUAL_KWH_MAX,
                        "description": "The user's total kWh for a year; spread over the months by the state profile.",
                    },
                    "usage_kwh": {
                        "type": "integer",
                        "minimum": USAGE_KWH_MIN,
                        "maximum": USAGE_KWH_MAX,
                        "description": "One typical month's kWh; treated as 12 times that and spread the same way.",
                    },
                    "term_months": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Only plans of this contract length. Optional.",
                    },
                    "include_short_terms": {
                        "type": "boolean",
                        "description": (
                            "Include plans under 12 months, priced as if they renewed at the same "
                            "price for the rest of the year (each is marked). Default false."
                        ),
                    },
                    "detail": {
                        "type": "boolean",
                        "description": "Add each plan's 12 monthly bills. Default false.",
                    },
                },
                "required": ["state", "utility"],
                "additionalProperties": False,
            },
            "annotations": {
                "title": "Estimate what electricity plans would cost over a year",
                **_ANNOTATIONS,
                "openWorldHint": False,
            },
        },
    ]


TOOL_SPECS: list[dict[str, Any]] = _tool_specs()
TOOLS_BY_NAME: dict[str, dict[str, Any]] = {t["name"]: t for t in TOOL_SPECS}


def _need_str(args: dict[str, Any], name: str) -> str:
    value = args.get(name)
    if value is None or not str(value).strip():
        raise ToolInputError(f"'{name}' is required and must be a non-empty string.")
    return str(value).strip()


def _opt_int(args: dict[str, Any], name: str, default: int | None = None) -> int | None:
    if name not in args or args[name] is None:
        return default
    try:
        return int(args[name])
    except (TypeError, ValueError):
        raise ToolInputError(f"'{name}' must be an integer.", got=args[name]) from None


def _normalise_state(raw: str) -> str:
    st = raw.strip().upper()
    if not STATE_RE.match(st):
        raise ToolInputError(
            "'state' must be a two-letter state code. "
            f"States we hold data for: {', '.join(db.known_states())}",
            got=raw,
        )
    return st


SORT_TRUE_PRICE = "true_price"
SORT_EFFECTIVE_RATE = "effective_rate"
_TRUE_PRICE_FETCH = 10000


_CITY_PAGE_BY_UTILITY = (
    ("centerpoint", "https://findenergyrates.com/texas/houston-electricity-rates"),
)
BILL_CREDIT_NOTE = (
    "These plans reach their low advertised price through a bill credit that applies only at or "
    "above a usage threshold. They are not in the main list. Compare them on true_price_cents and "
    "on the prices at 500, 1,000 and 2,000 kWh, and do not call one the cheapest plan."
)
TRUE_PRICE_RANK_NOTE = (
    " Ordered by True Price (true_price_cents) for a typical home using 12,000 kWh a year, lowest first. "
    "Plans with a bill credit are listed in bill_credit_plans, and plans that do not hold their price "
    "in rate_change_plans, not in plans."
)

RATE_CHANGE_GROUP_NOTE = (
    "These plans do not hold their price: each is variable, indexed or time-of-use, has a term of 3 months "
    "or less, or we can't tell its rate type. They are not in the main list. Give a "
    "plan's rate_change_note whenever you mention it, and do not call one the cheapest or best plan."
)

NO_PLAN_HOLDS_PRICE = "No plan here holds its price."


def plan_citation_url(state: Any, utility: Any) -> str:
    name = str(utility or "").lower()
    if str(state or "").upper() == "TX":
        for needle, url in _CITY_PAGE_BY_UTILITY:
            if needle in name:
                return url
    return "https://findenergyrates.com"


def _opt_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def true_price_start_month() -> int:
    return datetime.now(timezone.utc).month


def _true_price_spec(
    row: dict[str, Any], kind: str, start_month: int | None = None
) -> dict[str, Any]:
    state = (row.get("state") or "").upper()
    disclosed = {}
    for kwh, col in db.ANCHOR_COLUMNS.items():
        if row.get(col) is not None:
            disclosed[kwh] = float(row[col])
    credits, conflict = None, False
    if state == "TX" and len(disclosed) == 3:

        parsed, conflict = fitting_credits(row)
        if parsed is not None:
            credits = [
                {
                    "min_kwh": c["min_kwh"],
                    "max_kwh": c.get("max_kwh"),
                    "credit_dollars": c["credit_dollars"],
                }
                for c in parsed
            ]
    fee = row.get("monthly_fee_dollars")
    spec: dict[str, Any] = {
        "state": state or "TX",
        "disclosed": disclosed,
        "credits": credits,
        "term_months": row.get("term_months") if isinstance(row.get("term_months"), int) else None,
        "start_month": start_month if start_month is not None else true_price_start_month(),
        "intro_months": (
            row.get("intro_months") if isinstance(row.get("intro_months"), int) else None
        ),
        "intro_energy_cents": _opt_float(row.get("intro_energy_cents")),
        "tiers": row.get("tiers") if isinstance(row.get("tiers"), list) else None,
        "tou": row.get("tou") if isinstance(row.get("tou"), list) else None,
        "min_usage_fee": (
            row.get("min_usage_fee") if isinstance(row.get("min_usage_fee"), dict) else None
        ),
        "rollover_text": row.get("rollover_text"),
        "rollover_source": row.get("rollover_source"),
        "etf": cancellation_fee(row),
        "rate_type": kind,
    }
    if conflict:
        spec["credits_conflict"] = True
    if state == "TX":

        for src, dest in (
            ("energy_charge_cents", "energy_cents"),
            ("base_charge_dollars", "base_dollars"),
        ):
            if row.get(src) is not None:
                spec[dest] = _opt_float(row.get(src))
        for key in ("tdu_energy_cents", "tdu_base_dollars"):
            if key in row and row.get(key) is not None:
                spec[key] = _opt_float(row.get(key))
        if row.get("all_in") is True:
            spec["all_in"] = True
    else:
        if row.get("rate_kwh_cents") is not None:
            spec["energy_cents"] = float(row["rate_kwh_cents"])
        if fee is None:
            spec["fee_unknown"] = True
        else:
            spec["base_dollars"] = float(fee)
    return spec


_INTRO_RE = re.compile(r"\b(intro|introductory|teaser)\b", re.I)
_INTRO_LENGTH_RE = re.compile(r"\b(one|\d{1,2})[ -]months?\b", re.I)
INTRO_WITHHELD = "intro_rate_next_rate_undisclosed"


def intro_note(row: dict[str, Any]) -> str | None:
    name = str(row.get("plan_name") or "")
    if not _INTRO_RE.search(name):
        return None
    if row.get("rollover_text") and row.get("rollover_source") in ("efl", "tos"):
        return None
    m = _INTRO_LENGTH_RE.search(name)
    if m:
        n = 1 if m.group(1).lower() == "one" else int(m.group(1))
        length = f"a {n}-month introductory period"
    else:
        length = "an introductory period of unstated length"
    return f"Introductory rate: the rate changes after {length}, and the rate that follows is not disclosed."


def _true_price_fields(
    row: dict[str, Any], kind: str, start_month: int | None = None
) -> dict[str, Any]:
    result = true_price.compute(_true_price_spec(row, kind, start_month))
    result.pop("_exact_cents", None)
    if intro_note(row):

        result["true_price_cents"] = None
        result["withheld"] = INTRO_WITHHELD
        if true_price.GOTCHA_TEASER not in result["gotchas"]:
            result["gotchas"] = result["gotchas"] + [true_price.GOTCHA_TEASER]
    return {
        "true_price_cents": result["true_price_cents"],
        "true_price": result,
        "gotchas": result["gotchas"],
        "rollover": result["rollover"],
        "citation": _intro_citation(
            row,
            true_price.citation(result, plan_citation_url(row.get("state"), row.get("utility"))),
        ),
    }


def _intro_citation(row: dict[str, Any], sentence: str) -> str:
    if not intro_note(row):
        return sentence
    return (
        sentence.rstrip(".") + ": an introductory rate, and the rate that follows is not disclosed."
    )


def _fallback_rank_cents(row: dict[str, Any], usage_kwh: int) -> Decimal | None:
    from decimal import Decimal

    state = (row.get("state") or "").upper()
    if state != "TX":
        rate, fee = row.get("rate_kwh_cents"), row.get("monthly_fee_dollars")
        if rate is None:
            return None
        price = Decimal(str(rate))
        if fee is not None and usage_kwh:
            price += Decimal(str(fee)) * 100 / Decimal(usage_kwh)
        return price
    eff = row.get(db.EFFECTIVE_RATE)
    if eff is None:
        eff = row.get(db.CREDIT_AWARE_RATE, row.get("rate_at_usage_cents"))
    if eff is None:
        return None
    return Decimal(str(eff))


REFUSED = "refused"


def _rank_value(result: dict[str, Any]) -> Any:
    if result.get("error"):
        return REFUSED
    return result.get("_exact_cents")


WITHHELD = "withheld"


def _true_price_sort_key(item: tuple[int, dict[str, Any], Any], usage_kwh: int) -> tuple:
    from decimal import Decimal

    i, row, tp = item
    if tp == REFUSED:
        return (2, i)
    if tp == WITHHELD:

        return (1, i)
    price = Decimal(str(tp)) if tp is not None else _fallback_rank_cents(row, usage_kwh)
    term = row.get("term_months")
    term_key = term if isinstance(term, int) else -1
    name = row.get("plan_name") or ""
    if price is None:

        return (1, i)
    return (0, price, _fee_unknown(row), name, term_key, i)


Ranked = list[tuple[int, dict[str, Any], Any]]

GROUP_MAIN, GROUP_RATE_CHANGE, GROUP_BILL_CREDIT = "main", "rate_change", "bill_credit"


USAGE_VARIANCE_TOLERANCE_CENTS = 0.5


def varies_by_usage(row: dict[str, Any]) -> bool:
    vals = [row.get(f"disclosed_avg_{k}_cents") for k in (500, 1000, 2000)]
    if any(v is None for v in vals):
        return False
    a500, a1000, a2000 = (float(v) for v in vals)
    tol = USAGE_VARIANCE_TOLERANCE_CENTS
    d1, d2 = a500 - a1000, a1000 - a2000
    return d1 < -tol or d2 < -tol or abs(d1 - 2 * d2) > tol


def plan_group(row: dict[str, Any]) -> str:
    if has_bill_credit(row) or varies_by_usage(row):
        return GROUP_BILL_CREDIT
    kind = rate_type(row)
    if intro_note(row) or kind in (RATE_UNKNOWN, RATE_VARIABLE, RATE_INDEXED, RATE_TOU):
        return GROUP_RATE_CHANGE
    term = row.get("term_months")
    if (
        isinstance(term, int)
        and not isinstance(term, bool)
        and 0 < term <= GROUP_SHORT_TERM_MAX_MONTHS
    ):
        return GROUP_RATE_CHANGE
    return GROUP_MAIN


def rank_true_price(
    rows: list[dict[str, Any]], usage_kwh: int, start_month: int | None = None
) -> tuple[Ranked, Ranked, Ranked]:
    start = start_month if start_month is not None else true_price_start_month()
    decorated = [
        (
            i,
            r,
            (
                WITHHELD
                if intro_note(r)
                else _rank_value(true_price.compute(_true_price_spec(r, rate_type(r), start)))
            ),
        )
        for i, r in enumerate(rows)
    ]
    groups: dict[str, Ranked] = {GROUP_MAIN: [], GROUP_RATE_CHANGE: [], GROUP_BILL_CREDIT: []}
    for t in decorated:
        groups[plan_group(t[1])].append(t)
    for ranked in groups.values():
        ranked.sort(
            key=lambda t: (not db.has_signup_link(t[1]),) + _true_price_sort_key(t, usage_kwh)
        )
    return groups[GROUP_MAIN], groups[GROUP_RATE_CHANGE], groups[GROUP_BILL_CREDIT]


NO_VERIFIABLE_LINK = "No plan here has a sign-up link we can verify."
NO_LINK_RULE = (
    "has_signup_link: false means we hold no sign-up link for that plan: it is listed "
    "for reference only, has no plan_url, and is never ranked ahead of a plan that has one. "
    "Do not present it as the cheapest or best plan; point the user to the supplier."
)


def signup_link_message(main: list[dict[str, Any]], returned: list[dict[str, Any]]) -> str | None:
    if all(p.get("has_signup_link", True) for p in returned):
        return None
    if main and not any(p.get("has_signup_link", True) for p in main):
        return (
            f"{NO_VERIFIABLE_LINK} The plans below are listed for reference; none of them "
            f"is a recommendation. {NO_LINK_RULE}"
        )
    return NO_LINK_RULE


def search_plans(args: dict[str, Any]) -> dict[str, Any]:
    state = _normalise_state(_need_str(args, "state"))
    utility = _need_str(args, "utility")

    term_months = _opt_int(args, "term_months")
    if term_months is not None and term_months < 1:
        raise ToolInputError("'term_months' must be 1 or greater.", got=term_months)

    green = args.get("green")
    if green is not None and not isinstance(green, bool):
        raise ToolInputError("'green' must be a boolean.", got=green)

    limit, offset = settings.public_max_plans, 0
    if limit < 1:
        raise ToolInputError("'limit' must be 1 or greater.", got=limit)
    if offset < 0:
        raise ToolInputError("'offset' must be 0 or greater.", got=offset)

    sort = args.get("sort", SORT_TRUE_PRICE)
    if sort is None:
        sort = SORT_TRUE_PRICE
    if not isinstance(sort, str) or sort not in (SORT_TRUE_PRICE, SORT_EFFECTIVE_RATE):
        raise ToolInputError("'sort' must be 'true_price' or 'effective_rate'.", got=sort)

    usage_kwh = args.get("usage_kwh")
    if usage_kwh is not None:

        if isinstance(usage_kwh, bool) or not isinstance(usage_kwh, int):
            raise ToolInputError("'usage_kwh' must be an integer.", got=usage_kwh)
        if not USAGE_KWH_MIN <= usage_kwh <= USAGE_KWH_MAX:
            raise ToolInputError(
                f"'usage_kwh' must be between {USAGE_KWH_MIN} and {USAGE_KWH_MAX}.",
                got=usage_kwh,
            )
    usage_assumed = usage_kwh is None
    if usage_assumed:
        usage_kwh = DEFAULT_USAGE_KWH_BY_STATE.get(state, DEFAULT_USAGE_KWH)

    notes: list[str] = []
    scope = {"state": state, "utility": utility}
    filters = {k: v for k, v in (("term_months", term_months), ("green", green)) if v is not None}

    in_scope = db.count_plans_in_scope(state, utility)

    candidates: list[str] = []
    if in_scope == 0:

        canonical = utility_aliases.resolve(state, utility)
        if not canonical:
            canonical, candidates = utility_aliases.match(
                state, utility, db.utilities_for_state(state)
            )
        if canonical and (n := db.count_plans_in_scope(state, canonical)):
            kind = (
                "the ZIP-lookup name"
                if utility_aliases.is_zip_name(state, utility)
                else "another name"
            )
            notes.append(f"{utility!r} is {kind} for {canonical!r}; searched {canonical!r}.")
            utility, in_scope = canonical, n
            scope = {"state": state, "utility": utility}

    if in_scope == 0:
        known = db.scope_is_known(state, utility)
        if known:
            return {
                "status": "no_data_for_scope",
                "scope": scope,
                "plans": [],
                "message": (
                    f"We track {utility} in {state}, but no plan observation for it "
                    f"falls inside the {settings.freshness_window_days}-day freshness "
                    "window, so there is nothing current to return. "
                    "IMPORTANT: this means our data is stale for this market. It does "
                    "NOT mean the market has no plans. Do not tell the user that no "
                    "plans are available in this market."
                ),
                "reason": "stale_market",
                "freshness_window_days": settings.freshness_window_days,
                "notes": notes,
            }

        utils = db.utilities_for_state(state)
        absent = (
            utility_aliases.not_held(state, utility, db.zip_map_utilities(state), utils)
            if utils and not candidates
            else None
        )
        if absent:

            return utility_not_held(
                state, absent, scope=scope, notes=notes, what="plans", empty_key="plans"
            )
        if utils and candidates:
            message = (
                f"{utility!r} could be more than one utility we hold in {state}: "
                f"{', '.join(candidates)}. We do cover {state}; this is a name that needs "
                "narrowing, not a gap in our data. Ask the user which one is on their bill, "
                "then re-run with that name."
            )
            reason = "ambiguous_utility"
        elif utils:
            message = (
                f"We hold no data for utility {utility!r} in {state}. "
                f"Utilities we hold for {state}: {', '.join(utils)}. "
                "If the utility you want is on that list, re-run with the exact "
                "name. If it is not, we simply do not cover it — do not state that "
                "it has no plans."
            )
            reason = "unknown_utility"
        else:
            message = (
                f"We hold no data for state {state!r} at all. "
                f"States we cover: {', '.join(db.known_states())}. "
                "Do not state that this market has no plans; we just do not cover it."
            )
            reason = "unknown_state"
        if utils:

            return {
                "status": NEEDS_UTILITY,
                "scope": scope,
                "plans": [],
                "message": message,
                "reason": reason,
                "candidates": candidates or list(utils),
                "known_utilities_for_state": utils,
                "notes": notes,
            }
        return {
            "status": "no_data_for_scope",
            "scope": scope,
            "plans": [],
            "message": message,
            "reason": reason,
            "known_utilities_for_state": utils,
            "known_states": db.known_states(),
            "notes": notes,
        }

    fetch_limit, fetch_offset = limit, offset
    if sort == SORT_TRUE_PRICE:

        fetch_limit, fetch_offset = max(limit, _TRUE_PRICE_FETCH), 0
    rows, total, counts = db.search_plans(
        state=state,
        utility=utility,
        term_months=term_months,
        green=green,
        limit=fetch_limit,
        offset=fetch_offset,
        usage_kwh=usage_kwh,
        price_hook=credit_aware_price,
    )

    if total == 0:
        return {
            "status": "no_matches",
            "scope": scope,
            "filters_applied": filters,
            "plans": [],
            "message": (
                f"{in_scope} current plan(s) exist for {utility} in {state}, but none "
                f"match the filters you applied ({filters}). This is a filter miss, "
                "not an empty market — relax or drop a filter to see the plans."
            ),
            "plans_in_scope_before_filters": in_scope,
            "notes": notes,
        }

    bill_credit_rows: list[dict[str, Any]] = []
    bill_credit_total = 0
    rate_change_rows: list[dict[str, Any]] = []
    rate_change_total = 0
    main_total = total
    if sort == SORT_TRUE_PRICE:

        main, changing, credits = rank_true_price(rows, usage_kwh)
        page = [r for _, r, _ in main[offset : offset + limit]]
        rate_change_rows = [r for _, r, _ in changing[offset : offset + limit]]
        rate_change_total = len(changing)
        bill_credit_rows = [r for _, r, _ in credits[offset : offset + limit]]
        bill_credit_total = len(credits)
        main_total = len(main)
    else:
        page = rows

    if sort == SORT_EFFECTIVE_RATE and offset >= total:
        notes.append(
            f"offset {offset} is past the end of {total} matching row(s); "
            "the page is empty for that reason."
        )
    elif (
        sort == SORT_TRUE_PRICE
        and offset >= total
        and not page
        and not bill_credit_rows
        and not rate_change_rows
    ):
        notes.append(
            f"offset {offset} is past the end of {total} matching row(s); "
            "the page is empty for that reason."
        )

    shown = page + rate_change_rows + bill_credit_rows
    result: dict[str, Any] = {
        "status": "ok",
        "scope": scope,
        "filters_applied": filters,
        "count": len(page),
        "total_matching": total,
        "limit": limit,
        "offset": offset,
        "freshness_window_days": settings.freshness_window_days,
        "rate_units": "cents per kWh",
        "plans": [_plan_out(r) for r in page],
        "message": (
            f"{total} plan(s) match; returning {len(page)} starting at offset {offset}, "
            "cheapest first. Rates are in cents per kWh."
        ),
        "notes": notes,
    }
    if sort == SORT_TRUE_PRICE:
        result["main_total"] = main_total
        result["rate_change_plans"] = [_plan_out(r) for r in rate_change_rows]
        result["rate_change_total"] = rate_change_total
        if rate_change_rows:
            result["rate_change_note"] = RATE_CHANGE_GROUP_NOTE
        result["bill_credit_plans"] = [_plan_out(r) for r in bill_credit_rows]
        result["bill_credit_total"] = bill_credit_total
        if bill_credit_rows:
            result["bill_credit_note"] = BILL_CREDIT_NOTE
    result["usage_kwh"] = usage_kwh
    if usage_assumed:
        result["usage_assumed_kwh"] = usage_kwh
    result["effective_rate_basis_kwh"] = usage_kwh
    if state == "TX":
        result["basis_counts"] = counts
        result["message"] = _usage_message(
            total, len(page), offset, usage_kwh, counts, assumed=usage_assumed
        )
    else:
        result["message"] = _non_tx_usage_message(
            total, len(page), offset, usage_kwh, shown, assumed=usage_assumed
        )
    result["sort"] = sort
    result["rate_basis_counts"] = rate_basis_counts(shown)
    result["message"] += " " + rate_basis_caveat(shown, state)
    if sort == SORT_TRUE_PRICE:
        result["message"] += TRUE_PRICE_RANK_NOTE
        if main_total == 0 and (rate_change_total or bill_credit_total):
            result["message"] += (
                f" {NO_PLAN_HOLDS_PRICE} Every plan here is in rate_change_plans or "
                "bill_credit_plans; say so rather than naming a cheapest plan."
            )
            result["no_plan_holds_price"] = True
    returned_plans = (
        result["plans"] + result.get("rate_change_plans", []) + result.get("bill_credit_plans", [])
    )
    if any(p.get("rate_change_note") for p in returned_plans):
        result["message"] += " " + RATE_CHANGE_RULE
    lead = result["plans"][0] if result.get("plans") else None
    if lead and lead.get("rate_change_note"):

        result["message"] += (
            f" The first plan, {lead.get('plan_name')}, does not hold its price: "
            f"{lead['rate_change_note']} Say that whenever you name it or its price."
        )
    link_text = signup_link_message(result["plans"], returned_plans)
    if link_text:
        result["message"] += " " + link_text
    fee_caveat = cancellation_fee_caveat(shown)
    if fee_caveat:
        result["message"] += " " + fee_caveat
    for k in ("limit", "offset"):
        result.pop(k, None)
    result["message"] += " " + _public_framing(state)
    caveat = _as_of_caveat(shown, state)
    if caveat:
        result["message"] += " " + caveat
    return result


RATE_BASIS_TEXT = {
    "energy_only": (
        "the supplier's energy charge only; it excludes TDU delivery charges, "
        "so it understates the bill"
    ),
    "all_in_1000": "the EFL average price at 1000 kWh, delivery included",
    "all_in_2000": "the EFL average price at 2000 kWh, delivery included",
}
RATE_BASIS_UNKNOWN = "unknown"
RATE_BASIS_LEAD = (
    "Compare plans, and any price to compare, on effective_rate_cents_at_usage "
    "(here the same as credit_aware_rate_cents), never on rate_kwh_cents. "
    "rate_kwh_cents is each source's headline rate, and what it means depends "
    "on the plan's rate_basis:"
)
RATE_BASIS_NON_TX = (
    "rate_kwh_cents is the supply rate; the utility bills delivery separately, "
    "and it is the same whichever supplier is chosen. monthly_fee_dollars is extra; "
    "effective_rate_cents_at_usage already includes it."
)


def rate_basis_counts(rows: list[dict[str, Any]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in rows:
        b = r.get("rate_basis")
        if b is None:
            if str(r.get("state") or "").upper() != "TX":
                continue
            b = RATE_BASIS_UNKNOWN
        out[b] = out.get(b, 0) + 1
    return out


def rate_basis_caveat(rows: list[dict[str, Any]], state: str) -> str:
    if state.upper() != "TX":
        return RATE_BASIS_NON_TX
    counts = rate_basis_counts(rows)
    parts = []
    for basis in (
        *RATE_BASIS_TEXT,
        *sorted(set(counts) - set(RATE_BASIS_TEXT) - {RATE_BASIS_UNKNOWN}),
    ):
        n = counts.get(basis)
        if not n:
            continue
        meaning = RATE_BASIS_TEXT.get(
            basis, "a basis this server does not describe; do not quote it"
        )
        parts.append(f"{basis} ({n} plan{'s' if n != 1 else ''}): {meaning}")
    if counts.get(RATE_BASIS_UNKNOWN):
        n = counts[RATE_BASIS_UNKNOWN]
        parts.append(
            f"no rate_basis ({n} plan{'s' if n != 1 else ''}): basis unknown; "
            "do not quote rate_kwh_cents"
        )
    if not parts:
        return RATE_BASIS_LEAD.rsplit(" rate_kwh_cents is", 1)[0]
    return RATE_BASIS_LEAD + " " + "; ".join(parts) + "."


def cancellation_fee_caveat(rows: list[dict[str, Any]]) -> str | None:
    bases = [cancellation_fee(r)["basis"] for r in rows]
    per_month = sum(b in (ETF_PER_MONTH, ETF_BOTH) for b in bases)
    unknown = bases.count(ETF_UNKNOWN)
    if not per_month and not unknown:
        return None
    parts = [
        "cancellation_fee gives each plan's early-termination fee; flat_dollars is one fixed fee."
    ]
    if per_month:
        parts.append(
            f"per_month_remaining_dollars ({per_month} plan{'s' if per_month != 1 else ''}) "
            "is charged for each month left on the contract: say it that way, and never turn "
            "it into one total."
        )
    if unknown:
        parts.append(
            f"basis 'unknown' ({unknown} plan{'s' if unknown != 1 else ''}) means we do not "
            "hold the fee, not that there is none: point to the plan's own terms (in Texas, its facts label)."
        )
    return " ".join(parts)


def _as_of_caveat(rows: list[dict[str, Any]], state: str) -> str | None:
    dates = sorted(str(r["data_as_of"])[:10] for r in rows if r.get("data_as_of"))
    if not dates:
        return None
    if state.upper() == "TX":
        return (
            f"Prices as of {dates[0]}; confirm on the supplier's Electricity Facts "
            "Label before enrolling."
        )
    return (
        f"Prices as of {dates[0]}; confirm on the supplier's own terms before " "choosing a plan."
    )


def _public_framing(state: str) -> str:
    if state.upper() == "TX":
        return (
            "Ranking is by price only. Each plan's `referral` field says whether "
            "FindEnergyRates is paid if the user signs up; the `plan_url` "
            "opens the supplier's page for that plan."
        )
    return (
        "These are listings of published supplier offers, ranked by price only; "
        "the `plan_url` opens the supplier's page for that plan, where its "
        "terms are set."
    )


def _non_tx_usage_message(
    total: int,
    returned: int,
    offset: int,
    usage_kwh: int,
    rows: list[dict[str, Any]],
    assumed: bool = False,
) -> str:
    asked = (
        f"Ranked at {usage_kwh} kWh/month (assumed); pass usage_kwh to rank at your own usage."
        if assumed
        else f"Ranked at the {usage_kwh} kWh/month you asked for."
    )
    msg = (
        f"{total} plan(s) match; returning {returned} starting at offset {offset}, cheapest first "
        f"on effective_rate_cents_at_usage. {asked} effective_rate_cents_at_usage is the supply "
        "rate plus the monthly fee spread over that usage (effective_rate_basis_kwh): compare plans, "
        "and compare them with the utility's price to compare, on it, never on rate_kwh_cents alone, "
        f"and say it is at {usage_kwh} kWh/month. est_monthly_cost_dollars stays null; do not "
        "estimate a bill from these figures."
    )
    unknown = sum(1 for r in rows if r.get(db.FEE_UNKNOWN))
    if unknown:
        msg += (
            f" fee_unknown: true ({unknown} plan{'s' if unknown != 1 else ''}) means we do not hold "
            "the plan's monthly fee: its effective rate is null and it is ranked at its supply rate. "
            "Never call the fee zero; point to the supplier's own terms."
        )
    return msg


def _usage_message(
    total: int,
    returned: int,
    offset: int,
    usage_kwh: int,
    counts: dict[str, int],
    assumed: bool = False,
) -> str:
    priced = {k: v for k, v in counts.items() if k != db.BASIS_UNPRICED}
    unpriced = counts.get(db.BASIS_UNPRICED, 0)
    groups = ", ".join(f"{v} at {k} kWh" for k, v in priced.items()) or "none"
    asked = (
        f"Ranked at {usage_kwh} kWh/month (the Texas EFL comparison point); pass "
        "usage_kwh to rank at your own usage."
        if assumed
        else f"You asked for {usage_kwh} kWh."
    )
    return (
        f"{total} plan(s) match; returning {returned} starting at offset {offset}. "
        f"{asked} Each plan's rate_at_usage_cents is the "
        "average price its Electricity Facts Label discloses at the anchor usage "
        "(500, 1000 or 2000 kWh) nearest that, named in pricing_basis_kwh — it is "
        "not recalculated for the exact usage, so say which usage it is at. "
        "credit_aware_rate_cents is the price this ranking uses: the same anchor price, except "
        "that a bill credit is counted only if the usage reaches its threshold. Where the facts "
        "label states the credit (credit_threshold_source efl or efl_twin), it is the anchor "
        "price with the credit added back and, only if credit_applied is true, taken off again "
        "at this usage; where a credit is likely but its threshold unknown "
        "(credit_threshold_source 'unknown'), it is the higher of the disclosed prices around "
        "this usage. When it differs from rate_at_usage_cents, quote rate_at_usage_cents as the "
        "label's price at pricing_basis_kwh and credit_aware_rate_cents as what the plan costs "
        "at the user's usage once the credit rule is applied. "
        "effective_rate_cents_at_usage is that same ranking price (effective_rate_basis_kwh is the usage "
        "asked for): the label's all-in average already includes the base charge, so the fee is not added again. "
        f"Priced plans: {groups}. Plans are grouped by that anchor, then ordered "
        "cheapest first within it on credit_aware_rate_cents; prices at different anchors are not directly "
        "comparable. "
        f"{unpriced} plan(s) disclose no anchor and are listed last as 'unpriced' — "
        "that means we hold no disclosed price at any usage for them, not that "
        "they are expensive. est_monthly_cost_dollars is always null in this "
        "version — do not estimate a bill from rate_at_usage_cents. "
        "anchor_shape describes how each plan's three disclosed anchors move with "
        "usage; 'v' means the 1000 kWh price is below both 500 and 2000, which "
        "usually signals a bill credit — the price away from 1000 kWh can be much "
        "higher. Ordering does not use it. bill_credit: true marks a plan with a bill credit, from "
        "the credits its facts label states where we hold them, else from its three prices (that dip "
        "at 1000 kWh, or a drop at 2000 kWh); say so when you "
        "name one, give its three disclosed prices, and ask for the user's usage."
    )


def get_ptc_rates(args: dict[str, Any]) -> dict[str, Any]:
    state_raw = args.get("state")
    utility_raw = args.get("utility")
    state = str(state_raw).strip() if state_raw is not None and str(state_raw).strip() else None
    utility = (
        str(utility_raw).strip() if utility_raw is not None and str(utility_raw).strip() else None
    )

    if not state and not utility:
        covered = db.ptc_known_states()
        return {
            "status": "scope_too_broad",
            "rates": [],
            "message": (
                "get_ptc_rates needs at least one of 'state' or 'utility'. An "
                "unscoped nationwide dump is not available on this tier. "
                f"States with PTC coverage: {', '.join(covered)}."
            ),
            "covered_states": covered,
        }

    if state:
        state = _normalise_state(state)
        if state == "TX":

            return {
                "status": NOT_APPLICABLE,
                "rates": [],
                "scope": {"state": state, "utility": utility},
                "reason": "no_price_to_compare_in_state",
                "message": TX_NO_PTC_MESSAGE,
            }
        covered = db.ptc_known_states()
        if state not in {s.upper() for s in covered}:
            return {
                "status": "no_data_for_scope",
                "rates": [],
                "scope": {"state": state, "utility": utility},
                "message": (
                    f"We hold no price-to-compare data for {state}. "
                    f"PTC coverage: {', '.join(covered)}. "
                    "Note that Texas is a fully deregulated market with no "
                    "price-to-compare, so its absence here is expected and is not "
                    "a data gap. Do not invent a PTC value for an uncovered state."
                ),
                "covered_states": covered,
                "reason": "state_not_covered",
            }

    rows = db.get_ptc_rates(state=state, utility=utility)
    canonical = utility_aliases.resolve(state, utility) if not rows and state and utility else None
    if not rows and state and utility and not canonical:
        canonical = utility_aliases.resolve(state, utility, db.utilities_for_state(state))
    if canonical:
        rows = db.get_ptc_rates(state=state, utility=canonical)
        if rows:
            utility = canonical

    if (
        rows
        and state
        and utility
        and not any(db.ptc_squeeze(r["utility"]) == db.ptc_squeeze(utility) for r in rows)
    ):
        cands = _ptc_candidates(state, utility)
        if len(cands) > 1 and not set(cands) <= {r["utility"] for r in rows}:
            return _ptc_needs_utility(state, utility, cands, ambiguous=True)

    dark = _ptc_not_yet_published(state, utility, canonical, have={r["utility"] for r in rows})

    if not rows and dark:
        names = "; ".join(_dark_phrase(d) for d in dark)
        return {
            "status": NOT_YET_PUBLISHED,
            "rates": [],
            "scope": {"state": state, "utility": utility},
            "not_yet_published": dark,
            "message": (
                f"{names}. We hold no current price to compare for "
                f"{'it' if len(dark) == 1 else 'them'} until the utility publishes the new "
                "period's rate, so do not quote, estimate or carry over the old one. The "
                "name matched; this is not a spelling problem."
            ),
        }

    if (
        not rows
        and state
        and canonical
        and canonical in db.utilities_for_state(state)
        and not _ptc_candidates(state, utility)
    ):

        return {
            "status": NOT_YET_PUBLISHED,
            "rates": [],
            "scope": {"state": state, "utility": canonical},
            "reason": "no_current_ptc_held",
            "not_yet_published": [
                {"utility": canonical, "state": state, "last_published_period_end": None}
            ],
            "message": (
                f"No price to compare is published in our data for {canonical} for the current "
                "period. The name matched; this is not a spelling problem. Do not quote, "
                "estimate or carry over a rate for it."
            ),
        }

    if not rows and state:
        cands = _ptc_candidates(state, utility)
        held = _ptc_utilities(state)
        if len(cands) <= 1 and (
            absent := utility_aliases.not_held(
                state,
                utility,
                db.zip_map_utilities(state),
                sorted(set(held) | set(db.utilities_for_state(state))),
            )
        ):

            return utility_not_held(
                state,
                absent,
                scope={"state": state, "utility": utility},
                what="a price to compare",
                empty_key="rates",
            )

        return _ptc_needs_utility(
            state, utility, cands if len(cands) > 1 else held, ambiguous=len(cands) > 1
        )

    if not rows:
        return {
            "status": "no_matches",
            "rates": [],
            "scope": {"state": state, "utility": utility},
            "message": (
                "No price-to-compare row matches that combination of state and "
                "utility. The state is covered, so check the utility spelling — a "
                "partial name such as 'Eversource' will match. Do not report a rate "
                "you did not receive."
            ),
        }

    out = {
        "status": "ok",
        "scope": {"state": state, "utility": utility},
        "count": len(rows),
        "rate_units": "cents per kWh",
        "rates": rows,
        "message": (
            f"{len(rows)} current price-to-compare row(s). These are the CURRENT "
            "utility default-service rates only; this tool returns no history, so "
            "do not describe any trend or prior value from it. `effective_to` is the "
            "last date we hold this rate for. It is not always the end of the "
            "utility's rate period: when no next rate has been filed it is a short "
            "placeholder, so never tell the user the period or the rate ends on that date"
            + (("."))
            + " Each row's `source` says where the rate is published (name and url); when you "
            "quote a rate, name its source. A null source means none is recorded: do not "
            "supply one."
        ),
    }
    if dark:
        out["not_yet_published"] = dark
        out["message"] += (
            " Also in scope but not yet published for the current period, so "
            "no rate is held: " + "; ".join(_dark_phrase(d) for d in dark) + "."
        )
    return out


def _ptc_utilities(state: str) -> list[str]:
    names = {r["utility"] for r in db.get_ptc_rates(state=state)}
    try:
        names |= {d["utility"] for d in db.ptc_status(state=state)}
    except Exception:
        log.warning("ptc_status lookup failed; candidates from current rows only", exc_info=True)
    return sorted(names)


def _ptc_candidates(state: str, utility: str | None) -> list[str]:
    if not utility:
        return []
    return utility_aliases.match(state, utility, _ptc_utilities(state))[1]


def _ptc_needs_utility(
    state: str, utility: str | None, candidates: list[str], *, ambiguous: bool
) -> dict[str, Any]:
    if ambiguous:
        message = (
            f"{utility!r} could be more than one utility we hold a price to compare for in "
            f"{state}: {', '.join(candidates)}. We do cover {state}; this is a name that needs "
            "narrowing, not a gap in our data. Ask the user which one is on their bill, then re-run "
            "with that name. Do not report a rate you did not receive."
        )
    else:

        message = (
            f"We do cover {state}, but {utility!r} does not match a utility we know there. Those we hold a price to "
            f"compare for: {', '.join(candidates)}. If the name on the user's bill is one of these, "
            "re-run with it. If it is not, we don't cover that utility: say so, and don't say it "
            "has no price to compare. Do not report a rate you did not receive."
        )
    return {
        "status": NEEDS_UTILITY,
        "rates": [],
        "scope": {"state": state, "utility": utility},
        "reason": "ambiguous_utility" if ambiguous else "unknown_utility",
        "candidates": candidates,
        "message": message,
    }


def utility_not_held(
    state: str,
    utility: str,
    *,
    scope: dict[str, Any],
    what: str,
    empty_key: str,
    notes: list[str] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "status": "no_data_for_scope",
        empty_key: [],
        "scope": scope,
        "reason": "utility_not_held",
        "matched_utility": utility,
        "candidates": [],
        "message": (
            f"{utility} is an electric utility in {state}, and we hold no {what.removeprefix('a ')} "
            f"for it. This is our coverage, not a statement that {utility} has no "
            f"{'plans' if what == 'plans' else 'price to compare'}. Don't offer another utility "
            "instead: the address decides the utility, not the customer."
        ),
    }
    if notes is not None:
        out["notes"] = notes
    return out


def _ptc_not_yet_published(
    state: str | None, utility: str | None, canonical: str | None, have: set[str]
) -> list[dict[str, Any]]:
    try:
        found = db.ptc_status(state=state, utility=utility)
        if not found and canonical:
            found = db.ptc_status(state=state, utility=canonical)
    except Exception:
        log.warning("ptc_status lookup failed; answering without it", exc_info=True)
        return []
    return [
        {
            "utility": d["utility"],
            "state": d["state"],
            "last_published_period_end": d.get("last_published_period_end"),
        }
        for d in found
        if d.get("status") == "not_yet_published" and d["utility"] not in have
    ]


def _dark_phrase(d: dict[str, Any]) -> str:
    end = d.get("last_published_period_end")
    if end:
        try:
            day = date.fromisoformat(str(end))
            return (
                f"{d['utility']} hasn't published its current-period price yet "
                f"(last period ended {day.strftime('%B')} {day.day}, {day.year})"
            )
        except ValueError:
            pass
    return f"{d['utility']} hasn't published its current-period price yet"


def list_utilities(args: dict[str, Any]) -> dict[str, Any]:
    state = _normalise_state(_need_str(args, "state"))
    rows = db.utility_summary(state)
    if not rows:
        covered = db.known_states()
        return {
            "status": "no_data_for_scope",
            "state": state,
            "utilities": [],
            "known_states": covered,
            "message": (
                f"We hold no electric utilities for {state}. States we cover: "
                f"{', '.join(covered)}. This is our coverage, not a statement that {state} "
                "has no utilities or no plans."
            ),
            "reason": "unknown_state",
        }
    utilities = [
        {
            "utility": r["utility"],
            "plans": int(r["plans"]),
            "latest_data_as_of": str(r["latest"])[:10] if r.get("latest") else None,
            "has_price_to_compare": bool(r["has_ptc"]),
            "zip_lookup_names": utility_aliases.zip_names(state, r["utility"]),
        }
        for r in rows
    ]
    with_plans = [u for u in utilities if u["plans"]]
    msg = (
        f"{len(utilities)} utilit{'y' if len(utilities) == 1 else 'ies'} held for {state}, "
        f"{len(with_plans)} with current plans. Pass `utility` exactly as shown to {SEARCH_TOOL}"
        + (f" or {PTC_TOOL}" if any(u["has_price_to_compare"] for u in utilities) else "")
        + f". A name from {ZIP_TOOL} listed under zip_lookup_names is accepted too."
    )
    if state == "TX":
        msg += (
            " In Texas the utility is the delivery company (TDSP); Texas has no price to compare."
        )
    return {
        "status": "ok",
        "state": state,
        "count": len(utilities),
        "utilities": utilities,
        "message": msg,
    }


RELEASE_NOTES = {
    "version": "1.6.3",
    "changes": [
        "Supplier names (1.6.3): supplier_display_name covers every state, from the same shared file (every supplier_name served on 2026-12-08, 164 names, each mapped by the website's own rule): legal suffixes and 'd/b/a' are dropped as the website drops them ('Direct Energy Services, LLC' shows as 'Direct Energy').",
        "Supplier names (1.6.2): every plan carries supplier_display_name, the supplier's own spelling from the name file the website uses (Texas files in capitals: 'CIRRO ENERGY' shows as 'Cirro Energy', 'TRIEAGLE ENERGY LP' as 'TriEagle Energy'); supplier_name stays the name as filed. destination_label uses the display name.",
        "Utility names (1.6.1): a real utility in the state's ZIP map that we hold no plans (search) or no price to compare (price to compare) for returns status no_data_for_scope with reason utility_not_held, matched_utility, and no candidates (Central Hudson, NYSEG and RG&E in New York); it was needs_utility listing other utilities. needs_utility stays for a name that matches no utility there.",
        "Search (1.6.0, method 2026-12-07.1): plans that do not hold their price (variable, indexed, time-of-use, a term of 3 months or less, or a rate type we can't tell) are in rate_change_plans; a 4-11-month plan stays in plans with its renewal note. Only a plan in plans can lead. 'Nights', 'weekends' and 'days' in a plan name mark time-of-use. When no plan holds its price, the message says so.",
        "Usage shape (1.6.0): a plan whose 500/1,000/2,000 kWh averages could not come from a flat rate plus a fixed charge (tolerance 0.5 cents, the website's rule) is in bill_credit_plans with the bill-credit plans, never in plans; for example a plan that charges more below a usage.",
        "Every plan (1.6.0): rate_type follows the plan view's own fixed/variable where the name says no more (it was guessed from the term), and new fields link_basis (proven, unverified or wrong) and destination_label (where an unproven sign-up link goes; null when proven).",
        "Intro rates (1.6.0): a plan whose name flags an intro or teaser, with no disclosed rate after it, has true_price_cents null (true_price.withheld 'intro_rate_next_rate_undisclosed'), a rate_change_note saying the rate changes after an introductory period (of unstated length unless the name states it), the teaser gotcha, and is in rate_change_plans after every priced plan.",
        "Price to compare (1.5.0): Texas returns status not_applicable (Texas has no price to compare); a utility we hold plans for with no current price to compare returns not_yet_published with reason no_current_ptc_held, not a spelling prompt. A stale market keeps no_data_for_scope.",
        "Utility names (1.5.0): a name that is ambiguous or not one we hold, in a state we cover, returns status needs_utility with `candidates` (it was no_data_for_scope, which means the market isn't covered). no_data_for_scope now means only a state, or a market, we hold no data for. Price to compare also matches a partial name with dashes and spaces set aside ('AEP Ohio Power' finds 'AEP - Ohio Power').",
        "True Price (1.4.0, method 2026-12-04.1): a plan under 12 months is priced over its own term (priced_months, priced_from), not a year at its opening price, and carries the teaser flag and a renewal note; before, only terms of 3 months or less were flagged.",
        "ZIP lookup (1.3.1): New York's ZIP name ORNY, and 'O&R', resolve to Orange & Rockland NY in price to compare.",
        "Price to compare (1.3.0): each rate carries `source`, {name, url}: where the rate is published, as our data records it (for example 'Eversource Rate 1 tariff', 'PA PowerSwitch (PA PUC)'); null when none is recorded.",
        "ZIP lookup (1.2.2): gas utilities (names ending _Gas, such as BGE_Gas or PSEG_GAS) are no longer returned; Maryland's ZIP names (PEPCOMD, POTOMAC, Delmarva) resolve in price to compare.",
        "Utility names (1.2.1): a name written the ordinary way resolves ('AEP Ohio Power', 'Toledo Edison "
        "Company', 'PECO'); a name that could be two utilities returns reason ambiguous_utility with "
        "candidates, and never resolves.",
        "Search: plans with a bill credit no longer appear in `plans`. They are returned in "
        "`bill_credit_plans`. Pass sort=effective_rate to get the previous order, with every plan in `plans`.",
        "Search: the default order is True Price (true_price_cents, lowest first), not "
        "effective_rate_cents_at_usage.",
        "Estimate: annual_cost_dollars and avg_cents_per_kwh can be null. They are null for a plan whose "
        "monthly fee is not published; annual_cost_before_fee_dollars and avg_cents_per_kwh_before_fee "
        "carry the figure without the fee.",
        "Every plan carries monthly_fee_status (published, not_published or included_in_price) and "
        "monthly_fee_note.",
        "Search, compare_my_plan and estimate_annual_cost: a plan with no sign-up link comes after every "
        "plan that has one, and carries has_signup_link: false.",
    ],
}


def about(args: dict[str, Any]) -> dict[str, Any]:
    if args:
        raise ToolInputError(f"{ABOUT_TOOL} takes no arguments.", got=sorted(args))
    states = db.known_states()
    ptc_states = db.ptc_known_states()
    site = "https://findenergyrates.com"
    ranking = RANKING_WITH_PARTNERS if db.refresh_broker_rows_served() else RANKING_NOT_PAID
    return {
        "status": "ok",
        "name": "FindEnergyRates",
        "what": (
            "A US electricity rate comparison site. This server returns current residential "
            "electricity plans by utility, utilities' price-to-compare (default service) "
            "rates, and the utility serving a ZIP code. Read-only: it never signs anyone up."
        ),
        "coverage": {
            "plan_states": states,
            "price_to_compare_states": ptc_states,
            "note": (
                "Coverage is what we hold now. A state or utility we do not cover is a "
                "gap in our data, never evidence that it has no plans."
            ),
        },
        "ranking": (
            f"{ranking} In Texas "
            "plans are priced by True Price (true_price_cents) for a typical home using "
            "12,000 kWh a year; elsewhere by the supply rate plus the monthly fee over "
            "that same year. Plans with a bill credit are in bill_credit_plans, and plans "
            "that do not hold their price in rate_change_plans, not in the main list. Pass sort=effective_rate for the previous order on "
            "effective_rate_cents_at_usage. Quote each plan's citation."
        ),
        "freshness": (
            f"Plans are those observed in the last {settings.freshness_window_days} days; each "
            "plan carries its data_as_of date. Rates change; the supplier's own page is final."
        ),
        "sources": (
            "Published plan listings from suppliers, utilities, state shopping sites such as "
            "Texas's Power to Choose, and comparison sites, plus plans' Electricity Facts Labels "
            "and utilities' published default rates. Refreshed on a schedule; each plan's "
            "data_as_of says when it was last seen."
        ),
        "referral_disclosure": REFERRAL_DISCLOSURE,
        "broker_disclosure": BROKER_DISCLOSURE,
        "attribution": ATTRIBUTION_REQUEST,
        "commercial_contact": COMMERCIAL_CONTACT,
        "release_notes": RELEASE_NOTES,
        "links": {
            "site": site,
            "assistants": f"{site}/mcp-for-assistants",
            "developers": f"{site}/developers/mcp",
            "privacy": f"{site}/privacy",
            "terms": f"{site}/terms",
        },
        "tools": [t["name"] for t in TOOL_SPECS],
        "message": (
            f"FindEnergyRates covers plans in {', '.join(states)}. {REFERRAL_DISCLOSURE} "
            f"{BROKER_DISCLOSURE} {ATTRIBUTION_REQUEST} {COMMERCIAL_CONTACT}"
        ),
    }


COMPARE_USAGE_DEFAULT = 1000


def _num(
    args: dict[str, Any], name: str, lo: float, hi: float, required: bool = False
) -> float | None:
    v = args.get(name)
    if v is None:
        if required:
            raise ToolInputError(f"'{name}' is required.")
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ToolInputError(f"'{name}' must be a number.", got=v)
    if not lo <= v <= hi:
        hint = (
            " That looks like dollars; send cents, e.g. 14.2 for $0.142/kWh."
            if name == "current_rate_cents" and 0 < v < lo
            else ""
        )
        raise ToolInputError(f"'{name}' must be between {lo} and {hi}.{hint}", got=v)
    return float(v)


def _conservative_label_price(row: dict[str, Any], usage: int) -> tuple[float, str] | None:
    anchors = {k: float(row[c]) for k, c in db.ANCHOR_COLUMNS.items() if row.get(c) is not None}
    credits = fitting_credits(row)[0] if len(anchors) == 3 else None
    if credits:
        pre = {k: (p * k / 100 + credit_at(credits, k)) * 100 / k for k, p in anchors.items()}
        price, basis = _higher_bracketing(pre, usage)
        bill = max(price * usage / 100 - credit_at(credits, usage), 0.0)
        return bill * 100 / usage, "efl_credits_" + basis
    return _higher_bracketing(anchors, usage)


def _higher_bracketing(anchors: dict[int, float], usage: int) -> tuple[float, str] | None:
    if not anchors:
        return None
    if usage in anchors:
        return anchors[usage], f"label_{usage}"
    below = [k for k in anchors if k < usage]
    above = [k for k in anchors if k > usage]
    sides = ([max(below)] if below else []) + ([min(above)] if above else [])
    k = max(sides, key=lambda a: anchors[a])
    return anchors[k], (
        ("higher_of_" + "_".join(str(a) for a in sides)) if len(sides) > 1 else f"label_{k}"
    )


def _fee_unknown(r: dict[str, Any]) -> bool:
    return (r.get("state") or "").upper() != "TX" and r.get("monthly_fee_dollars") is None


def compare_my_plan(args: dict[str, Any]) -> dict[str, Any]:
    current = _num(args, "current_rate_cents", CURRENT_RATE_MIN, CURRENT_RATE_MAX, required=True)
    fee = _num(args, "current_monthly_fee_dollars", 0, 100) or 0.0
    usage = args.get("usage_kwh")
    assumed = usage is None
    search_args = {
        k: args[k] for k in ("state", "utility", "term_months") if args.get(k) is not None
    }
    search_args["usage_kwh"] = COMPARE_USAGE_DEFAULT if assumed else usage
    state = _normalise_state(_need_str(args, "state"))
    texas = state == "TX"
    if not texas:
        search_args.pop("usage_kwh")
    elif fee:
        raise ToolInputError(
            "'current_monthly_fee_dollars' is for states outside Texas; Texas all-in "
            "rates already include fees."
        )
    usage = COMPARE_USAGE_DEFAULT if assumed else usage
    if not texas and not (
        isinstance(usage, int)
        and not isinstance(usage, bool)
        and USAGE_KWH_MIN <= usage <= USAGE_KWH_MAX
    ):
        raise ToolInputError(
            f"'usage_kwh' must be an integer between {USAGE_KWH_MIN} and {USAGE_KWH_MAX}.",
            got=usage,
        )

    first = search_plans(search_args)
    if first["status"] != "ok":
        return {**first, "plans": [], "message": first["message"]}
    scope = first["scope"]
    rows, total, _ = db.search_plans(
        state=scope["state"],
        utility=scope["utility"],
        term_months=search_args.get("term_months"),
        green=None,
        limit=10000,
        offset=0,
        usage_kwh=search_args.get("usage_kwh"),
    )

    your_month = current * usage / 100 + fee
    priced = []
    for r in rows:
        if texas:
            got = _conservative_label_price(r, usage)
            if got is None:
                continue
            price, basis_used = got
        else:
            if r.get("rate_kwh_cents") is None:
                continue
            price, basis_used = float(r["rate_kwh_cents"]), "rate_kwh_cents"
        month = price * usage / 100 + (0.0 if texas else float(r.get("monthly_fee_dollars") or 0))
        r = {**r, "_price_basis": basis_used}
        priced.append((month, price, r))

    priced.sort(key=lambda t: (not db.has_signup_link(t[2]), t[0], t[2].get("plan_name") or ""))
    cheaper = [t for t in priced if t[0] < your_month - 0.005]
    known = [t for t in cheaper if not _fee_unknown(t[2])]
    plans = []
    for month, price, r in cheaper[: settings.public_max_plans]:
        out = _plan_out(r)
        save = your_month - month
        term = r.get("term_months")
        out.update(
            price_used_cents=round(price, 2),
            price_basis=r["_price_basis"],
            est_monthly_cost_dollars=round(month, 2),
            fee_unknown=_fee_unknown(r),
        )
        if out["fee_unknown"]:

            out.update(monthly_savings_dollars=None, annual_savings_dollars=None)
        else:
            out.update(
                monthly_savings_dollars=round(save, 2),
                annual_savings_dollars=round(12 * save, 2) if not term or term >= 12 else None,
            )
            if term and term < 12:
                out["term_savings_dollars"] = round(term * save, 2)

        credits, conflict = fitting_credits(r) if texas else (None, False)
        if conflict:
            out["efl_credits_conflict"] = True
        if credits is not None:
            out["bill_credit_warning"] = bool(credits)
            if credits:
                out.update(
                    credit_threshold_source=CREDIT_SOURCE_LABEL[r["bill_credits_source"]],
                    bill_credits=_public_credits(credits),
                    credit_at_usage_dollars=round(credit_at(credits, usage), 2),
                )
        else:
            out["bill_credit_warning"] = r.get("anchor_shape") == "v"
            if out["bill_credit_warning"]:
                out["credit_threshold_source"] = "assumed"
        plans.append(out)
    credit = sum(p["bill_credit_warning"] for p in plans)
    short = sum(p["annual_savings_dollars"] is None and not p["fee_unknown"] for p in plans)
    unknown = sum(p["fee_unknown"] for p in plans)

    ptc = None
    if not texas:
        p = db.get_ptc_rates(state=scope["state"], utility=scope["utility"])
        if p and p[0].get("rate_kwh_cents") is not None:
            ptc = float(p[0]["rate_kwh_cents"])

    basis = f"at {usage} kWh/month{' (assumed; pass usage_kwh for yours)' if assumed else ''}, " + (
        "priced from each plan's EFL (delivery included; between the label's usages, the higher "
        "of the two prices, so savings are not overstated)"
        if texas
        else "on the supply rate plus each plan's monthly fee; delivery charges are the same "
        "whichever supplier you choose and are left out"
    )
    if known:
        month, _, r = known[0]
        save, term = your_month - month, r.get("term_months")
        span = (
            f"${12 * save:.0f}/year"
            if not term or term >= 12
            else f"${term * save:.0f} over its {term}-month term"
        )
        msg = (
            f"{len(known)} of {len(priced)} priced plan(s) for {scope['utility']} cost less than "
            f"{current:g}¢/kWh {basis}. The cheapest{' whose fee we hold' if len(known) < len(cheaper) else ''}, "
            f"{r.get('plan_name')}, would save about ${save:.2f}"
            f"/month ({span}). Estimates at a flat monthly usage; check the plan's facts label and "
            "contract terms (cancellation fees) before switching."
        )
    elif cheaper:
        msg = f"No plan for {scope['utility']} whose monthly fee we hold costs less than {current:g}¢/kWh {basis}."
    else:
        msg = (
            f"None of the {len(priced)} priced plan(s) for {scope['utility']} is cheaper than "
            f"{current:g}¢/kWh {basis}. Your current rate already beats every current plan we hold."
        )
    if credit:
        msg += (
            f" {credit} of the plans shown reach their low price through a bill credit (bill_credit_warning): "
            "below its threshold they can cost more than the user pays now. The threshold is the one the "
            "plan's facts label states where credit_threshold_source is efl or efl_twin (bill_credits), and "
            "about 1000 kWh where it is assumed."
            + (
                " Ask for the user's actual monthly usage before recommending one."
                if assumed
                else ""
            )
        )
    if len(known) < len(cheaper):
        msg += (
            f" {len(cheaper) - len(known)} more plan(s) have a lower supply rate but a monthly fee we do not hold "
            f"({unknown} of the plans shown, fee_unknown: true): their est_monthly_cost_dollars leaves the fee "
            "out, and no saving is given. Never state one, and never call the fee zero; point to the supplier's "
            "own terms."
        )
    if short:
        msg += (
            f" {short} of them run less than 12 months, so no yearly saving is given for those "
            "(term_savings_dollars covers their term)."
        )
    if ptc is not None:
        msg += f" The utility's price to compare is {ptc:g}¢/kWh."
    link_text = signup_link_message(plans, plans)
    if link_text:
        msg += " " + link_text
    msg += " " + _public_framing(state)
    out = {
        "status": "ok",
        "scope": scope,
        "usage_kwh": usage,
        "your_rate_cents": current,
        "your_est_monthly_cost_dollars": round(your_month, 2),
        "plans_compared": len(priced),
        "cheaper_plans_count": len(known),
        "cheaper_before_unknown_fee_count": len(cheaper) - len(known),
        "unpriced_plans": len(rows) - len(priced),
        "plans": plans,
        "message": msg,
        "notes": first.get("notes", []),
    }
    if assumed:
        out["usage_assumed_kwh"] = usage
    if ptc is not None:
        out["price_to_compare_cents"] = ptc
    return out


CREDIT_THRESHOLD_ASSUMED_KWH = 1000


LATE_CREDIT_THRESHOLD_KWH = 2000
LATE_CREDIT_MIN_DOLLARS = 20.0

LOW_CONFIDENCE_NAME_RE = re.compile(
    r"time[ -]?of[ -]?use|\bTOU\b|\bfree[ -](nights?|days?|weekends?)\b|\bnights?\b|\bweekends?\b|solar"
    r"|buy[ -]?back",
    re.I,
)
USAGE_NEEDED = (
    "A yearly estimate needs the user's electricity usage, and none was given; none is assumed. Ask "
    "the user for either: (a) their kWh for each month, January to December, from their bills, passed "
    "as monthly_kwh (12 numbers); or (b) their total kWh for a year, passed as annual_kwh, which is "
    "spread over the months with the state's typical monthly profile. One typical month's kWh "
    "(usage_kwh) also works: it is treated as 12 times that and spread the same way."
)


def _estimate_usage(args: dict[str, Any], state: str) -> tuple[list[float], str, bool]:
    given = [k for k in ("monthly_kwh", "annual_kwh", "usage_kwh") if args.get(k) is not None]
    if not given:
        raise ToolInputError(USAGE_NEEDED)
    if len(given) > 1:
        raise ToolInputError("Pass only one of monthly_kwh, annual_kwh or usage_kwh.", got=given)
    if given == ["monthly_kwh"]:
        m = args["monthly_kwh"]
        if (
            not isinstance(m, list)
            or len(m) != 12
            or any(
                isinstance(x, bool)
                or not isinstance(x, (int, float))
                or not 0 <= x <= MONTH_KWH_MAX
                for x in m
            )
        ):
            raise ToolInputError(
                f"'monthly_kwh' must be 12 numbers (January to December), each 0 to "
                f"{MONTH_KWH_MAX} kWh.",
                got=m,
            )
        if not ANNUAL_KWH_MIN <= sum(m) <= ANNUAL_KWH_MAX:
            raise ToolInputError(
                f"'monthly_kwh' must total {ANNUAL_KWH_MIN} to {ANNUAL_KWH_MAX} kWh for the year.",
                got=sum(m),
            )
        return [float(x) for x in m], "monthly", False
    if given == ["annual_kwh"]:
        annual, source = _num(args, "annual_kwh", ANNUAL_KWH_MIN, ANNUAL_KWH_MAX), "annual_profiled"
    else:
        u = args["usage_kwh"]
        if isinstance(u, bool) or not isinstance(u, int) or not USAGE_KWH_MIN <= u <= USAGE_KWH_MAX:
            raise ToolInputError(
                f"'usage_kwh' must be an integer between {USAGE_KWH_MIN} and {USAGE_KWH_MAX}.",
                got=u,
            )
        annual, source = 12.0 * u, "typical_profiled"
    monthly, profiled = usage_profiles.spread(state, annual)
    return monthly, source, profiled


def _opt_bool(args: dict[str, Any], name: str) -> bool:
    v = args.get(name)
    if v is None:
        return False
    if not isinstance(v, bool):
        raise ToolInputError(f"'{name}' must be true or false.", got=v)
    return v


CREDIT_SOURCE_LABEL = {"own": "efl", "linked_twin": "efl_twin"}
CREDIT_FIT_TOLERANCE_DOLLARS = 1.0


def efl_credits(row: dict[str, Any]) -> list[dict[str, Any]] | None:
    raw = row.get("bill_credits")
    if (
        raw is None
        or row.get("bill_credits_source") not in CREDIT_SOURCE_LABEL
        or not isinstance(raw, list)
    ):
        return None
    out = []
    for c in raw:
        try:
            lo, d = float(c["min_kwh"]), float(c["credit_dollars"])
            hi = None if c.get("max_kwh") is None else float(c["max_kwh"])
        except (KeyError, TypeError, ValueError):
            return None
        if d > 0:
            out.append(
                {
                    "min_kwh": c["min_kwh"],
                    "max_kwh": c.get("max_kwh"),
                    "credit_dollars": c["credit_dollars"],
                    "_lo": lo,
                    "_hi": hi,
                    "_d": d,
                }
            )
    return sorted(out, key=lambda c: (c["_lo"], float("inf") if c["_hi"] is None else c["_hi"]))


def credit_at(credits: list[dict[str, Any]], kwh: float) -> float:
    return sum(c["_d"] for c in credits if c["_lo"] <= kwh and (c["_hi"] is None or kwh < c["_hi"]))


def _public_credits(credits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: c[k] for k in ("min_kwh", "max_kwh", "credit_dollars")} for c in credits]


def _label_bills(row: dict[str, Any]) -> dict[int, float] | None:
    if any(row.get(c) is None for c in db.ANCHOR_COLUMNS.values()):
        return None
    return {k: float(row[c]) * k / 100 for k, c in db.ANCHOR_COLUMNS.items()}


def fitting_credits(row: dict[str, Any]) -> tuple[list[dict[str, Any]] | None, bool]:
    credits, b = efl_credits(row), _label_bills(row)
    if not credits or b is None:
        return credits, False
    b0 = {k: b[k] + credit_at(credits, k) for k in b}
    if (
        b0[1000] < b0[500] - CREDIT_FIT_TOLERANCE_DOLLARS
        or b0[2000] < b0[1000] - CREDIT_FIT_TOLERANCE_DOLLARS
    ):
        return None, True

    if db.anchor_shape(row) == db.SHAPE_V and credit_at(credits, 1000) == 0:
        return None, True
    return credits, False


def _interp_bill(b: dict[int, float], kwh: float) -> float:
    if kwh <= 1000:
        bill = b[500] + (b[1000] - b[500]) / 500 * (kwh - 500)
        if kwh < 500:
            bill = max(bill, b[500] * kwh / 500)
    else:
        bill = b[1000] + (b[2000] - b[1000]) / 1000 * (kwh - 1000)
    return bill


def tx_bill_model(row: dict[str, Any]) -> dict[str, Any] | None:
    b = _label_bills(row)
    if b is None:
        return None
    shape = db.anchor_shape(row)
    credits, conflict = fitting_credits(row)
    model = {
        "b": b,
        "shape": shape,
        "credit": None,
        "from_kwh": None,
        "credits": None,
        "credits_conflict": conflict,
    }
    if credits is not None:
        b0 = {k: b[k] + credit_at(credits, k) for k in b}
        model.update(credits=credits, b0=b0, source=CREDIT_SOURCE_LABEL[row["bill_credits_source"]])
        if credits:
            model.update(
                credit=max(credit_at(credits, c["_lo"]) for c in credits),
                from_kwh=credits[0]["_lo"],
            )
        return model
    if shape == db.SHAPE_V:

        s = (b[2000] - b[1000]) / 1000
        credit = b[500] + s * 500 - b[1000]
        if credit > 0:
            model.update(slope=s, credit=credit, from_kwh=CREDIT_THRESHOLD_ASSUMED_KWH)
    else:

        s = (b[1000] - b[500]) / 500
        late = b[1000] + s * 1000 - b[2000]
        if late >= LATE_CREDIT_MIN_DOLLARS:
            model.update(slope=s, credit=late, from_kwh=LATE_CREDIT_THRESHOLD_KWH)
    return model


def tx_month_bill(model: dict[str, Any], kwh: float) -> tuple[float, bool | None]:
    b = model["b"]
    if model["credits"] is not None:
        c = credit_at(model["credits"], kwh)
        return max(_interp_bill(model["b0"], kwh) - c, 0.0), (c > 0 if model["credits"] else None)
    if model["from_kwh"] == LATE_CREDIT_THRESHOLD_KWH:
        s = model["slope"]
        if kwh >= LATE_CREDIT_THRESHOLD_KWH:
            return max(b[2000] + s * (kwh - 2000), 0.0), True
        if kwh >= 1000:
            return b[1000] + s * (kwh - 1000), False
        bill = b[500] + s * (kwh - 500)
        return (max(bill, b[500] * kwh / 500) if kwh < 500 else bill), False
    if model["credit"] is not None:
        s = model["slope"]
        if kwh >= CREDIT_THRESHOLD_ASSUMED_KWH:
            return max(b[1000] + s * (kwh - 1000), 0.0), True
        bill = b[500] + s * (kwh - 500)
        return (max(bill, b[500] * kwh / 500) if kwh < 500 else bill), False
    return max(_interp_bill(b, kwh), 0.0), None


def has_bill_credit(row: dict[str, Any]) -> bool:
    if (row.get("state") or "").upper() != "TX":
        return False
    model = tx_bill_model(row)
    return bool(model and model["credit"] is not None)


def credit_aware_price(row: dict[str, Any], usage: int) -> dict[str, Any]:
    if (row.get("state") or "").upper() != "TX" or row.get("pricing_basis_kwh") is None:
        return {}
    anchor = int(row["pricing_basis_kwh"])
    anchors = {k: float(row[c]) for k, c in db.ANCHOR_COLUMNS.items() if row.get(c) is not None}
    credits, conflict = fitting_credits(row)
    if credits:
        pre = anchors[anchor] + credit_at(credits, anchor) * 100 / anchor
        earned = credit_at(credits, usage)
        return {
            db.CREDIT_AWARE_RATE: round(max(pre - earned * 100 / usage, 0.0), 2),
            "credit_threshold_source": CREDIT_SOURCE_LABEL[row["bill_credits_source"]],
            "credit_applied": earned > 0,
        }
    if credits == [] and not conflict:
        return {}
    if usage != anchor and has_bill_credit(row):
        price, _ = _higher_bracketing(anchors, usage)
        if price > anchors[anchor]:
            return {
                db.CREDIT_AWARE_RATE: round(price, 2),
                "credit_threshold_source": "unknown",
                "credit_applied": None,
            }
        return {"credit_threshold_source": "unknown", "credit_applied": None}
    return {}


_ESTIMATE_DROP = (
    "pricing_basis",
    "pricing_basis_kwh",
    "rate_at_usage_cents",
    "anchor_distance_kwh",
    "est_monthly_cost_dollars",
)


def estimate_annual_cost(args: dict[str, Any]) -> dict[str, Any]:
    state = _normalise_state(_need_str(args, "state"))
    texas = state == "TX"
    monthly, usage_source, profiled = _estimate_usage(args, state)
    include_short = _opt_bool(args, "include_short_terms")
    detail = _opt_bool(args, "detail")
    notes: list[str] = []
    term = _opt_int(args, "term_months")
    if term is not None and 1 <= term < 12 and not include_short:
        include_short = True
        notes.append(
            f"term_months={term} is under 12 months, so those plans are included, priced as if "
            "they renewed at the same price for the rest of the year."
        )

    search_args = {
        k: args[k] for k in ("state", "utility", "term_months") if args.get(k) is not None
    }
    if texas:
        search_args["usage_kwh"] = 1000
    first = search_plans(search_args)
    if first["status"] != "ok":
        return {**first, "plans": [], "message": first["message"]}
    scope = first["scope"]
    notes = first.get("notes", []) + notes
    rows, _, _ = db.search_plans(
        state=scope["state"],
        utility=scope["utility"],
        term_months=term,
        green=None,
        limit=10000,
        offset=0,
        usage_kwh=search_args.get("usage_kwh"),
    )

    annual_kwh = sum(monthly)
    ptc = None
    if not texas:
        p = db.get_ptc_rates(state=scope["state"], utility=scope["utility"])
        if p and p[0].get("rate_kwh_cents") is not None:
            ptc = float(p[0]["rate_kwh_cents"])

    priced, unpriced, short_out = [], 0, 0
    for r in rows:
        t = r.get("term_months")
        short = t is not None and t < 12
        if short and not include_short:
            short_out += 1
            continue
        flags: dict[str, Any] = {}
        if texas:
            model = tx_bill_model(r)
            if model is None:
                unpriced += 1
                continue
            bills = [tx_month_bill(model, k) for k in monthly]
            flags["extrapolated"] = any(k < 500 or k > 2000 for k in monthly)
            flags["low_confidence"] = (
                model["shape"] == db.SHAPE_PEAK
                or (model["shape"] == db.SHAPE_V and model["credit"] is None)
                or model["credits_conflict"]
                or bool(LOW_CONFIDENCE_NAME_RE.search(r.get("plan_name") or ""))
            )
            if model["credits"]:
                flags.update(
                    credit_threshold_source=model["source"],
                    bill_credits=_public_credits(model["credits"]),
                    months_credit_missed=sum(1 for _, applied in bills if applied is False),
                )
            elif model["credit"] is not None:
                flags.update(
                    assumes_credit_from_kwh=model["from_kwh"],
                    credit_threshold_source="assumed",
                    **({"efl_credits_conflict": True} if model["credits_conflict"] else {}),
                    implied_credit_dollars=round(model["credit"], 2),
                    months_credit_missed=sum(1 for _, applied in bills if applied is False),
                )
        else:
            if r.get("rate_kwh_cents") is None:
                unpriced += 1
                continue
            rate, fee = float(r["rate_kwh_cents"]), float(r.get("monthly_fee_dollars") or 0)
            bills = [(rate * k / 100 + fee, None) for k in monthly]
        if short:
            flags.update(
                renewal_assumed=True,
                term_note=(
                    f"{t}-month term, priced as if it renewed at the same price for a full year; "
                    "renewal prices are usually different."
                ),
            )
        annual = sum(bill for bill, _ in bills)
        priced.append((annual, r, bills, flags, model if texas else None))
    priced.sort(key=lambda x: (not db.has_signup_link(x[1]), x[0], x[1].get("plan_name") or ""))

    plans = []
    for annual, r, bills, flags, model in priced[: settings.public_max_plans]:
        held = model["credits"] if model and model["credits"] else None
        out = {k: v for k, v in _plan_out(r).items() if k not in _ESTIMATE_DROP}
        avg = round(annual * 100 / annual_kwh, 2) if annual_kwh else None
        out["fee_unknown"] = _fee_unknown(r)
        if out["fee_unknown"]:

            out.update(
                annual_cost_dollars=None,
                avg_cents_per_kwh=None,
                annual_cost_before_fee_dollars=round(annual, 2),
                avg_cents_per_kwh_before_fee=avg,
                **flags,
            )
        else:
            out.update(annual_cost_dollars=round(annual, 2), avg_cents_per_kwh=avg, **flags)
        if ptc is not None:

            out["vs_price_to_compare_dollars"] = (
                None if out["fee_unknown"] else round(annual - ptc * annual_kwh / 100, 2)
            )
        if detail:
            bill_key = "bill_before_fee_dollars" if out["fee_unknown"] else "bill_dollars"
            out["months"] = [
                {
                    "month": usage_profiles.MONTHS[i],
                    "kwh": round(monthly[i]),
                    bill_key: round(bill, 2),
                    **({"credit_applied": applied} if applied is not None else {}),
                    **({"credit_dollars": round(credit_at(held, monthly[i]), 2)} if held else {}),
                }
                for i, (bill, applied) in enumerate(bills)
            ]
        plans.append(out)

    if usage_source == "monthly":
        usage_said = f"the user's 12 monthly figures ({round(annual_kwh):,} kWh a year)"
    else:
        start = (
            f"{round(annual_kwh):,} kWh a year"
            if usage_source == "annual_profiled"
            else f"{args['usage_kwh']:,} kWh a month, taken as {round(annual_kwh):,} kWh a year"
        )
        usage_said = start + (
            f", spread by {state}'s typical monthly profile"
            if profiled
            else ", spread evenly (no monthly profile held for this state)"
        )
    method = (
        "Each month's bill comes from the plan's Electricity Facts Label, interpolated between the three "
        "usages it discloses (delivery included). A bill credit is counted only in months it applies: from the "
        "thresholds the plan's facts label states (credit_threshold_source efl, or efl_twin when read from the "
        "same offer's label listed by another site); where those are not held, from the label usage where the "
        "credit first shows (1000 or 2000 kWh), an assumed threshold (assumes_credit_from_kwh)."
        if texas
        else "Each month is the supply rate times that month's kWh plus the plan's monthly fee; delivery "
        "charges are the same whichever supplier you choose and are left out."
    )
    if plans:
        best = plans[0]
        if best["fee_unknown"]:
            lead = (
                f"First in the order: {best.get('plan_name')} ({best.get('supplier_display_name')}), whose monthly fee "
                f"is not published: about ${best['annual_cost_before_fee_dollars']:,.0f} a year before that fee, "
                f"{best['avg_cents_per_kwh_before_fee']}¢/kWh on average before it. That is not its annual cost."
            )
        else:
            lead = (
                f"Cheapest: {best.get('plan_name')} ({best.get('supplier_display_name')}) at about "
                f"${best['annual_cost_dollars']:,.0f} a year, {best['avg_cents_per_kwh']}¢/kWh on average."
            )
        msg = f"{len(priced)} plan(s) for {scope['utility']} priced for a year at {usage_said}. {lead} {method}"
        unknown = sum(p["fee_unknown"] for p in plans)
        if unknown:
            msg += (
                f" {unknown} of the plans shown {'has' if unknown == 1 else 'have'} a monthly fee that is not "
                "published (monthly_fee_status not_published): annual_cost_dollars and avg_cents_per_kwh are "
                "null, annual_cost_before_fee_dollars and avg_cents_per_kwh_before_fee leave the fee out and "
                "keep the plan's place in the order, and no comparison with the price to compare is given. "
                "Never quote the before-fee figure as the plan's cost, never call the fee zero; say "
                "monthly_fee_note."
            )
    else:
        msg = (
            f"None of the current plans for {scope['utility']} could be priced for a year at {usage_said}. "
            f"{method}"
        )
    if short_out:
        msg += (
            f" {short_out} plan(s) with terms under 12 months were left out (excluded_short_term_plans); pass "
            "include_short_terms=true to include them, priced as if renewed at the same price."
        )
    low = sum(1 for p in plans if p.get("low_confidence"))
    if low:
        msg += (
            f" {low} of the plans shown {'is' if low == 1 else 'are'} time-of-use, free-nights, solar, "
            "unusually shaped, or carry facts-label credits that do not reconcile with its averages, which "
            "three label averages cannot price reliably (low_confidence)."
        )
    credit = sum(1 for p in plans if "credit_threshold_source" in p)
    if credit:
        msg += (
            f" {credit} of the plans shown {'uses' if credit == 1 else 'use'} a bill credit; months_credit_missed "
            "counts the months below its threshold, in which the user would not get it."
        )
    if ptc is not None:
        msg += (
            f" At the utility's price to compare ({ptc:g}¢/kWh) the same usage costs about "
            f"${ptc * annual_kwh / 100:,.0f} a year (vs_price_to_compare_dollars; negative means cheaper)."
        )
    msg += (
        " These are estimates, not quotes: check the plan's own terms and cancellation fee before "
        "switching. " + (REFERRAL_DISCLOSURE if texas else _public_framing(state))
    )
    caveat = _as_of_caveat([r for _, r, _, _, _ in priced[: settings.public_max_plans]], state)
    if caveat:
        msg += " " + caveat
    link_text = signup_link_message(plans, plans)
    if link_text:
        msg += " " + link_text

    out = {
        "status": "ok",
        "scope": scope,
        "usage_source": usage_source,
        "annual_kwh": round(annual_kwh),
        "monthly_kwh_used": [round(k) for k in monthly],
        "profile": (
            {
                "source": usage_profiles.PROFILE_SOURCE,
                "vintage": usage_profiles.PROFILE_VINTAGE,
                "state": state,
            }
            if profiled
            else None
        ),
        "include_short_terms": include_short,
        "plans_compared": len(priced),
        "unpriced_plans": unpriced,
        "excluded_short_term_plans": short_out,
        "plans": plans,
        "message": msg,
        "notes": notes,
    }
    if usage_source != "monthly" and not profiled:
        out["notes"] = notes + [
            "No monthly profile is held for this state; usage was spread evenly."
        ]
    if ptc is not None:
        out.update(
            price_to_compare_cents=ptc,
            price_to_compare_annual_dollars=round(ptc * annual_kwh / 100, 2),
        )
    return out


def get_utility_by_zip(args: dict[str, Any]) -> dict[str, Any]:
    zip_code = _need_str(args, "zip")
    if not ZIP_RE.match(zip_code):
        raise ToolInputError(
            "'zip' must be exactly 5 digits. " "ZIP+4 and non-US postal codes are not supported.",
            got=zip_code,
        )

    result = db.get_utility_by_zip(zip_code)
    tdsps = result["tdsps"]
    utilities = result["utilities"]

    if not tdsps and not utilities:
        return {
            "status": "no_data_for_scope",
            "zip": zip_code,
            "tdsps": [],
            "utilities": [],
            "message": (
                f"ZIP {zip_code} is not present in either of our coverage tables. "
                "That means we do not have it mapped — it does not mean the ZIP is "
                "invalid or unserved. Do not guess a utility for it."
            ),
            "reason": "zip_not_mapped",
        }

    parts = []
    if tdsps:
        names = sorted({t["tdsp"] for t in tdsps if t.get("tdsp")})
        if len(names) > 1:
            parts.append(
                f"ZIP {zip_code} is split between {len(names)} TDSPs "
                f"({', '.join(names)}). This is normal on a boundary ZIP. Present "
                "ALL of them — the correct one depends on the specific service "
                "address, which this tool cannot resolve. Do not pick one."
            )
        else:
            parts.append(f"TDSP serving ZIP {zip_code}: {names[0]}.")
    if utilities:
        unames = sorted({u["utility"] for u in utilities if u.get("utility")})
        parts.append(f"Utility mapping: {', '.join(unames)}.")
    if tdsps and not utilities:
        parts.append(
            "No row in the utility/state mapping for this ZIP; only the TDSP " "mapping covers it."
        )
    if utilities and not tdsps:
        parts.append(
            "No TDSP row for this ZIP. TDSP mapping is Texas-focused, so this is "
            "expected outside Texas."
        )

    return {
        "status": "ok",
        "zip": zip_code,
        "tdsp_count": len({t["tdsp"] for t in tdsps if t.get("tdsp")}),
        "tdsps": tdsps,
        "utilities": utilities,
        "message": " ".join(parts),
    }


HANDLERS = {
    SEARCH_TOOL: search_plans,
    PTC_TOOL: get_ptc_rates,
    ZIP_TOOL: get_utility_by_zip,
}
HANDLERS[LIST_UTILITIES_TOOL] = list_utilities
HANDLERS[ABOUT_TOOL] = about
HANDLERS[COMPARE_TOOL] = compare_my_plan
HANDLERS[ESTIMATE_TOOL] = estimate_annual_cost
