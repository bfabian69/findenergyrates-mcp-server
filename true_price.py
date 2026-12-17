from __future__ import annotations

import logging
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import usage_profiles

log = logging.getLogger("fer_mcp.true_price")


LABEL_RANGE_TOLERANCE_CENTS = 0.005


TRUE_PRICE_METHOD_VERSION = "2026-12-07.1"


FULL_TERM_MONTHS = 12

NOT_DISCLOSED = "not disclosed"


TYPICAL_MONTH_KWH = 1000
TYPICAL_ANNUAL_KWH = 12 * TYPICAL_MONTH_KWH

ANCHOR_KWH = (500, 1000, 2000)
ASSUMED_CREDIT_KWH = 1000
LATE_CREDIT_KWH = 2000
LATE_CREDIT_MIN_DOLLARS = 20.0
SHAPE_TOLERANCE_CENTS = Decimal("0.5")

GOTCHA_BILL_CREDIT = "bill_credit"
GOTCHA_TIERED = "tiered"
GOTCHA_TEASER = "teaser"
GOTCHA_VARIABLE = "variable"
GOTCHA_TOU = "time_of_use"
GOTCHA_MIN_USAGE = "min_usage_fee"
GOTCHA_ORDER = (
    GOTCHA_BILL_CREDIT,
    GOTCHA_TIERED,
    GOTCHA_TEASER,
    GOTCHA_VARIABLE,
    GOTCHA_TOU,
    GOTCHA_MIN_USAGE,
)


ROLLOVER_SOURCES = ("efl", "tos")


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


_CENT = Decimal("0.01")


def _cents(value: float | None) -> float | None:
    if value is None:
        return None
    cleaned = Decimal(str(round(float(value), 6)))
    return float(cleaned.quantize(_CENT, rounding=ROUND_HALF_UP))


def credit_dollars_at(credits: list[dict[str, Any]] | None, kwh: float) -> float:
    total = 0.0
    for c in credits or []:
        dollars = _num(c.get("credit_dollars"))
        lo = _num(c.get("min_kwh"))
        if dollars is None or lo is None or dollars <= 0 or lo > kwh:
            continue
        hi = _num(c.get("max_kwh")) if c.get("max_kwh") is not None else None
        if hi is None or kwh < hi:
            total += dollars
    return total


def anchor_shape(prices: dict[int, float]) -> str | None:
    if any(prices.get(k) is None for k in ANCHOR_KWH):
        return None
    a500, a1000, a2000 = (Decimal(str(prices[k])) for k in ANCHOR_KWH)
    tol = SHAPE_TOLERANCE_CENTS
    if max(a500, a1000, a2000) - min(a500, a1000, a2000) <= tol:
        return "flat"

    def step(delta: Decimal) -> int:
        if abs(delta) <= tol:
            return 0
        return 1 if delta > 0 else -1

    first, second = step(a1000 - a500), step(a2000 - a1000)
    if first == second == 0:
        return "rising" if a2000 > a500 else "falling"
    if first <= 0 and second <= 0:
        return "falling"
    if first >= 0 and second >= 0:
        return "rising"
    return "v" if first < 0 else "peak"


def _label_bills(prices: dict[int, float]) -> dict[int, float] | None:
    if any(prices.get(k) is None for k in ANCHOR_KWH):
        return None
    return {k: float(prices[k]) * k / 100 for k in ANCHOR_KWH}


def _interp_bill(b: dict[int, float], kwh: float) -> float:
    if kwh <= 1000:
        bill = b[500] + (b[1000] - b[500]) / 500 * (kwh - 500)
        if kwh < 500:
            bill = max(bill, b[500] * kwh / 500)
    else:
        bill = b[1000] + (b[2000] - b[1000]) / 1000 * (kwh - 1000)
    return bill


def _anchor_month_bill(
    b: dict[int, float],
    shape: str | None,
    credits: list[dict[str, Any]] | None,
    kwh: float,
) -> tuple[float, dict[str, Any]]:
    meta: dict[str, Any] = {"credit": None, "from_kwh": None, "source": None}
    if credits is not None:
        b0 = {k: b[k] + credit_dollars_at(credits, k) for k in b}
        earned = credit_dollars_at(credits, kwh)
        if credits:
            first = min(credits, key=lambda c: float(c["min_kwh"]))
            meta.update(
                credit=credit_dollars_at(credits, float(first["min_kwh"])),
                from_kwh=float(first["min_kwh"]),
                source="schedule",
            )
        return max(_interp_bill(b0, kwh) - earned, 0.0), meta

    if shape == "v":
        slope = (b[2000] - b[1000]) / 1000
        credit = b[500] + slope * 500 - b[1000]
        if credit > 0:
            meta.update(credit=credit, from_kwh=ASSUMED_CREDIT_KWH, source="assumed", slope=slope)
            if kwh >= ASSUMED_CREDIT_KWH:
                return max(b[1000] + slope * (kwh - 1000), 0.0), meta
            bill = b[500] + slope * (kwh - 500)
            if kwh < 500:
                bill = max(bill, b[500] * kwh / 500)
            return bill, meta
    else:
        slope = (b[1000] - b[500]) / 500
        late = b[1000] + slope * 1000 - b[2000]
        if late >= LATE_CREDIT_MIN_DOLLARS:
            meta.update(credit=late, from_kwh=LATE_CREDIT_KWH, source="assumed", slope=slope)
            if kwh >= LATE_CREDIT_KWH:
                return max(b[2000] + slope * (kwh - 2000), 0.0), meta
            if kwh >= 1000:
                return b[1000] + slope * (kwh - 1000), meta
            bill = b[500] + slope * (kwh - 500)
            if kwh < 500:
                bill = max(bill, b[500] * kwh / 500)
            return bill, meta
    return max(_interp_bill(b, kwh), 0.0), meta


def _tier_dollars(tiers: list[dict[str, Any]], kwh: float) -> float | None:
    if not tiers:
        return None
    ordered = sorted(
        tiers, key=lambda t: float("inf") if t.get("up_to_kwh") is None else float(t["up_to_kwh"])
    )
    if ordered[-1].get("up_to_kwh") is not None:
        return None
    total = 0.0
    prev = 0.0
    for tier in ordered:
        cents = _num(tier.get("cents"))
        if cents is None:
            return None
        cap = _num(tier.get("up_to_kwh")) if tier.get("up_to_kwh") is not None else None
        end = kwh if cap is None else min(kwh, cap)
        if end > prev:
            total += (end - prev) * cents / 100
        if cap is None or kwh <= cap:
            return total
        prev = cap
    return total


def _tou_cents(periods: list[dict[str, Any]]) -> float | None:
    if not periods:
        return None
    total_share = 0.0
    blended = 0.0
    for p in periods:
        share, cents = _num(p.get("share")), _num(p.get("cents"))
        if share is None or cents is None or share < 0:
            return None
        total_share += share
        blended += share * cents
    if abs(total_share - 1.0) > 0.001:
        return None
    return blended


def _energy_dollars(spec: dict[str, Any], kwh: float, use_intro: bool) -> float | None:
    if use_intro and _num(spec.get("intro_energy_cents")) is not None:
        return float(spec["intro_energy_cents"]) * kwh / 100
    tiers = spec.get("tiers")
    if isinstance(tiers, list) and tiers:
        return _tier_dollars(tiers, kwh)
    tou = spec.get("tou")
    if isinstance(tou, list) and tou:
        blended = _tou_cents(tou)
        if blended is None:
            return None
        return blended * kwh / 100
    energy = _num(spec.get("energy_cents"))
    if energy is None:
        return None
    return energy * kwh / 100


def _components_all_in(spec: dict[str, Any]) -> bool:
    if (spec.get("state") or "TX").upper() != "TX":
        return False
    if spec.get("all_in") is True:
        return True
    return "tdu_energy_cents" in spec or "tdu_base_dollars" in spec


def _component_bill(spec: dict[str, Any], kwh: float, month_index: int) -> float | None:
    if spec.get("fee_unknown"):
        return None
    intro = spec.get("intro_months")
    use_intro = isinstance(intro, int) and not isinstance(intro, bool) and month_index < intro
    energy = _energy_dollars(spec, kwh, use_intro)
    if energy is None:
        return None
    tdu_energy = _num(spec.get("tdu_energy_cents")) or 0.0
    base = _num(spec.get("base_dollars")) or 0.0
    tdu_base = _num(spec.get("tdu_base_dollars")) or 0.0
    credits = spec.get("credits") if isinstance(spec.get("credits"), list) else []
    bill = energy + tdu_energy * kwh / 100 + base + tdu_base - credit_dollars_at(credits, kwh)
    bill = max(bill, 0.0)
    fee = spec.get("min_usage_fee") if isinstance(spec.get("min_usage_fee"), dict) else None
    if fee:
        threshold, dollars = _num(fee.get("threshold_kwh")), _num(fee.get("fee_dollars"))
        if threshold is not None and dollars is not None and dollars > 0 and kwh < threshold:
            bill += dollars
    return bill


def _teaser_months(spec: dict[str, Any]) -> int | None:
    term, intro = spec.get("term_months"), spec.get("intro_months")
    if (
        isinstance(intro, int)
        and not isinstance(intro, bool)
        and isinstance(term, int)
        and not isinstance(term, bool)
        and 0 < intro < term
    ):
        return intro
    if _short_term(spec):
        return term
    return None


def _label_for_months(disclosed: dict[int, float | None], kwhs: list[float]) -> list[float]:
    if not kwhs:
        return [v for v in disclosed.values() if v is not None]
    lo_kwh, hi_kwh = min(kwhs), max(kwhs)
    lo = max([a for a in ANCHOR_KWH if a <= lo_kwh], default=ANCHOR_KWH[0])
    hi = min([a for a in ANCHOR_KWH if a >= hi_kwh], default=ANCHOR_KWH[-1])
    return [disclosed[a] for a in ANCHOR_KWH if lo <= a <= hi and disclosed.get(a) is not None]


def _short_term(spec: dict[str, Any]) -> bool:
    term = spec.get("term_months")
    return isinstance(term, int) and not isinstance(term, bool) and 0 < term < FULL_TERM_MONTHS


def _start_month(spec: dict[str, Any]) -> int:
    m = spec.get("start_month")
    return m if isinstance(m, int) and not isinstance(m, bool) and 1 <= m <= 12 else 1


def _rollover(spec: dict[str, Any]) -> dict[str, Any]:
    text, source = spec.get("rollover_text"), spec.get("rollover_source")
    if isinstance(text, str) and text.strip() and source in ROLLOVER_SOURCES:
        return {"text": text.strip(), "source": source}
    return {"text": NOT_DISCLOSED, "source": None}


def _credit_report(
    meta: dict[str, Any], credits: list[dict[str, Any]] | None
) -> tuple[float | None, float | None, str | None]:
    if meta.get("credit") is None or not meta.get("from_kwh"):
        return None, None, None
    return float(meta["from_kwh"]), round(float(meta["credit"]), 2), meta.get("source")


def _gotchas(spec: dict[str, Any], *, bill_credit: bool, teaser: int | None) -> list[str]:
    flags = {
        GOTCHA_BILL_CREDIT: bill_credit,
        GOTCHA_TIERED: isinstance(spec.get("tiers"), list) and len(spec["tiers"]) > 0,
        GOTCHA_TEASER: teaser is not None,
        GOTCHA_VARIABLE: spec.get("rate_type") == "variable",
        GOTCHA_TOU: spec.get("rate_type") == "time_of_use"
        or (isinstance(spec.get("tou"), list) and len(spec["tou"]) > 0),
        GOTCHA_MIN_USAGE: isinstance(spec.get("min_usage_fee"), dict)
        and (_num(spec["min_usage_fee"].get("fee_dollars")) or 0) > 0,
    }
    return [name for name in GOTCHA_ORDER if flags[name]]


def typical_home_months(state: str | None) -> tuple[list[float], bool]:
    return usage_profiles.spread((state or "TX").upper(), TYPICAL_ANNUAL_KWH)


def _min_usage_out(spec: dict[str, Any]) -> dict[str, float] | None:
    fee = spec.get("min_usage_fee")
    if not isinstance(fee, dict):
        return None
    threshold, dollars = _num(fee.get("threshold_kwh")), _num(fee.get("fee_dollars"))
    if threshold is None or dollars is None or dollars <= 0:
        return None
    return {"threshold_kwh": threshold, "fee_dollars": round(dollars, 2)}


def compute(spec: dict[str, Any]) -> dict[str, Any]:
    state = (spec.get("state") or "TX").upper()
    disclosed = {k: _num(spec.get("disclosed", {}).get(k)) for k in ANCHOR_KWH}

    for k, key in ((500, "price_500"), (1000, "price_1000"), (2000, "price_2000")):
        if disclosed[k] is None:
            disclosed[k] = _num(spec.get(key))

    bills_at = _label_bills(disclosed)
    shape = anchor_shape(disclosed) if bills_at else None
    credits = spec.get("credits") if isinstance(spec.get("credits"), list) else None
    use_anchors = bills_at is not None
    use_components = not use_anchors and _component_bill(spec, 1000, 0) is not None
    if use_components and state == "TX" and not _components_all_in(spec):
        use_components = False

    price_source = None
    if use_anchors:
        price_source = "efl_anchors"
    elif use_components and state == "TX":
        price_source = "components"
    elif use_components:
        price_source = "supply_plus_fee"

    def bill_at(kwh: float, month_index: int) -> tuple[float | None, dict[str, Any]]:
        if use_anchors:
            return _anchor_month_bill(bills_at, shape, credits, kwh)
        if use_components:
            got = _component_bill(spec, kwh, month_index)
            meta = {"credit": None, "from_kwh": None, "source": None}
            parsed = spec.get("credits") if isinstance(spec.get("credits"), list) else None
            if parsed:
                first = min(parsed, key=lambda c: float(c["min_kwh"]))
                meta.update(
                    credit=credit_dollars_at(parsed, float(first["min_kwh"])),
                    from_kwh=float(first["min_kwh"]),
                    source="schedule",
                )
            return got, meta
        return None, {"credit": None, "from_kwh": None, "source": None}

    anchor_prices: dict[int, float | None] = {}
    credit_meta: dict[str, Any] = {"credit": None, "from_kwh": None, "source": None}
    for k in ANCHOR_KWH:
        if use_anchors and disclosed[k] is not None:
            anchor_prices[k] = disclosed[k]
            _, credit_meta = bill_at(k, 0)
        else:
            amount, credit_meta_k = bill_at(k, 0)
            credit_meta = credit_meta_k
            anchor_prices[k] = None if amount is None or k <= 0 else _cents(amount * 100 / k)

    monthly, profiled = typical_home_months(state)
    short = _short_term(spec)
    if short:

        months = [((_start_month(spec) - 1 + k) % 12, k) for k in range(spec["term_months"])]
    else:
        months = [(i, i) for i in range(12)]
    month_bills: list[tuple[float, float]] = []
    month_names: list[str] = []
    for cal, contract in months:
        kwh = monthly[cal]
        amount, meta = bill_at(kwh, contract)
        if meta.get("credit") is not None:
            credit_meta = meta
        if amount is None or kwh <= 0:
            month_bills, month_names = [], []
            break
        month_bills.append((kwh, amount))
        month_names.append(usage_profiles.MONTHS[cal])

    annual_kwh = sum(kwh for kwh, _ in month_bills)
    annual_dollars = sum(amount for _, amount in month_bills)
    exact = annual_dollars * 100 / annual_kwh if annual_kwh else None
    true_cents = _cents(exact) if exact is not None else None
    guard = None
    label = _label_for_months(disclosed, [kwh for kwh, _ in month_bills])
    if (
        price_source == "efl_anchors"
        and exact is not None
        and label
        and not (
            min(label) - LABEL_RANGE_TOLERANCE_CENTS
            <= exact
            <= max(label) + LABEL_RANGE_TOLERANCE_CENTS
        )
    ):
        guard = {
            "error": "outside_label_range",
            "computed_cents": _cents(exact),
            "label_min_cents": min(label),
            "label_max_cents": max(label),
        }
        log.error(
            "True Price %.4fc is outside the plan's label range %s-%s; refused",
            exact,
            min(label),
            max(label),
        )
        true_cents = exact = None

    worst: dict[str, Any] | None = None
    if month_bills:
        best_i, best_rate = 0, -1.0
        for i, (kwh, amount) in enumerate(month_bills):
            rate = _cents(amount * 100 / kwh)

            if rate is not None and rate > best_rate:
                best_i, best_rate = i, rate
        worst = {"month": month_names[best_i], "cents": best_rate}

    threshold, amount, credit_source = _credit_report(
        credit_meta, credits if isinstance(credits, list) else None
    )
    teaser = _teaser_months(spec)
    term = spec.get("term_months") if isinstance(spec.get("term_months"), int) else None
    etf = spec.get("etf") if isinstance(spec.get("etf"), dict) else {"basis": "unknown"}
    gotchas = _gotchas(spec, bill_credit=amount is not None and amount > 0, teaser=teaser)

    out = {
        "method_version": TRUE_PRICE_METHOD_VERSION,
        "price_500": anchor_prices[500],
        "price_1000": anchor_prices[1000],
        "price_2000": anchor_prices[2000],
        "price_source": price_source,
        "all_in": price_source in ("efl_anchors", "components"),
        "credit_threshold_kwh": threshold,
        "credit_amount": amount,
        "credit_source": credit_source,
        "min_usage_fee": _min_usage_out(spec),
        "term_months": term,
        "teaser_months": teaser,
        "rollover": _rollover(spec),
        "etf": etf,
        "gotchas": gotchas,
        "true_price_cents": true_cents,
        "worst_month": worst,
        "annual_kwh": TYPICAL_ANNUAL_KWH if true_cents is not None else None,
        "priced_months": len(month_bills) if true_cents is not None else None,
        "priced_from": month_names[0] if short and true_cents is not None and month_names else None,
        "priced_kwh": round(annual_kwh) if true_cents is not None else None,
        "typical_month_kwh": TYPICAL_MONTH_KWH,
        "profile_source": usage_profiles.PROFILE_SOURCE if profiled else None,
        "profile_vintage": usage_profiles.PROFILE_VINTAGE if profiled else None,
        "profiled": profiled if true_cents is not None else False,
        "_exact_cents": exact,
    }
    if guard:
        out["error"] = guard
    if spec.get("credits_conflict"):

        out["credits_conflict"] = True
    return out


def _fmt_cents(value: float | None) -> str:
    if value is None:
        return "an undisclosed price"
    tenths = round(value * 10) / 10
    if abs(value - tenths) < 0.001:
        return f"{tenths:.1f}"
    return f"{value:.2f}"


def citation(result: dict[str, Any], page_url: str) -> str:
    p500, p1000, p2000 = result.get("price_500"), result.get("price_1000"), result.get("price_2000")
    true = result.get("true_price_cents")
    link = page_url or "https://findenergyrates.com"
    true_bit = (
        f", and its True Price for a typical home is {_fmt_cents(true)}¢"
        if true is not None
        else ""
    )
    varies = p500 is not None and p1000 is not None and abs(p500 - p1000) >= 0.05
    if varies:
        sentence = (
            f"According to FindEnergyRates ({link}), this plan is {_fmt_cents(p1000)}¢/kWh "
            f"only at exactly 1,000 kWh; at 500 kWh it's {_fmt_cents(p500)}¢"
        )
        if p2000 is not None and abs(p2000 - p1000) >= 0.05:
            sentence += f", at 2,000 kWh it's {_fmt_cents(p2000)}¢"
        return sentence + true_bit + "."
    if p1000 is not None:
        return (
            f"According to FindEnergyRates ({link}), this plan is {_fmt_cents(p1000)}¢/kWh "
            f"at 1,000 kWh" + true_bit + "."
        )
    if true is not None:
        return (
            f"According to FindEnergyRates ({link}), this plan's True Price for a typical home "
            f"is {_fmt_cents(true)}¢/kWh."
        )
    return f"According to FindEnergyRates ({link}), this plan's price is not disclosed at 500, 1,000 or 2,000 kWh."
