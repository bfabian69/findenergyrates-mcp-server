from __future__ import annotations

import re

ZIP_NAMES: dict[str, dict[str, tuple[str, ...]]] = {
    "DC": {"Pepco DC": ("PEPCODC",)},
    "DE": {"Delmarva Power DE": ("DelmarvaDE",)},
    "MD": {
        "Pepco MD": ("PEPCOMD",),
        "Delmarva Power MD": ("Delmarva",),
        "Potomac Edison": ("POTOMAC",),
    },
    "MA": {
        "Eversource - NSTAR": ("NSTAR", "NSTAR - Boston", "NSTAR - Cambridge"),
        "Eversource - WMECO": ("WMECO",),
        "National Grid - MA": ("NatGrid",),
        "Unitil MA": ("UNITIL",),
    },
    "ME": {
        "Central Maine Power": ("CMP",),
        "Versant Power - Bangor Hydro": ("BHE",),
    },
    "NH": {
        "Eversource - NH": ("EversourceNH",),
        "Unitil NH": ("UnitilNH",),
    },
    "NJ": {
        "Atlantic City Electric": ("ACE",),
        "Rockland Electric": ("ORNJ",),
    },
    "NY": {
        "Con Edison": ("ConEdison - NY",),
        "Orange & Rockland NY": ("ORNY",),
    },
    "OH": {
        "AEP Columbus": ("ColumbusPower",),
        "AEP - Ohio Power": ("OhioPower",),
        "AES Ohio": ("DPL",),
        "Duke Energy": ("Duke",),
        "Ohio Edison": ("OhioEdison",),
        "The Illuminating Company": ("ClevelandIlluminating",),
        "Toledo Edison": ("ToledoEdison",),
    },
    "PA": {
        "Duquesne Light": ("Duquesne",),
        "Met-Ed": ("Meted",),
        "PECO Energy": ("PECO",),
        "Penn Power": ("PennPower",),
        "PPL Electric": ("PPL",),
        "West Penn Power": ("WestPennPower",),
    },
    "TX": {
        "AEP Texas Central": ("AEPTCC", "AEP TEXAS CENTRAL COMPANY"),
        "AEP Texas North": ("AEPTNC", "AEP TEXAS NORTH COMPANY"),
        "CenterPoint Energy": ("CENTERPOINT", "CNPT"),
        "Lubbock Power & Light": ("LPL",),
        "Texas-New Mexico Power": ("TNMP", "TEXAS-NEW MEXICO POWER COMPANY"),
    },
}


OTHER_NAMES: dict[str, dict[str, tuple[str, ...]]] = {
    "CT": {
        "Eversource - CT": ("Connecticut Light and Power", "CL&P"),
        "United Illuminating": ("UI",),
    },
    "IL": {"ComEd": ("Commonwealth Edison",), "Ameren": ("Ameren Illinois",)},
    "MA": {"Eversource - WMECO": ("Western Massachusetts Electric",)},
    "ME": {
        "Versant Power - Bangor Hydro": ("Bangor Hydro", "Bangor Hydro Electric", "Versant Power")
    },
    "NH": {"New Hampshire Electric Cooperative": ("NHEC", "New Hampshire Electric Co-op")},
    "NJ": {
        "JCPL": ("Jersey Central Power and Light",),
        "PSEG": ("Public Service Electric and Gas",),
        "Rockland Electric": ("Orange and Rockland", "O&R"),
    },
    "NY": {"Con Edison": ("Con Ed", "Consolidated Edison"), "Orange & Rockland NY": ("O&R",)},
    "OH": {
        "Duke Energy": ("Duke Energy Ohio",),
        "AES Ohio": ("Dayton Power and Light", "DP&L"),
        "The Illuminating Company": ("Cleveland Electric Illuminating", "CEI"),
        "AEP Columbus": ("Columbus Southern Power",),
    },
    "PA": {
        "Met-Ed": ("Metropolitan Edison",),
        "Penelec": ("Pennsylvania Electric",),
        "PPL Electric": ("Pennsylvania Power and Light",),
    },
    "TX": {"Nueces Electric Cooperative": ("Nueces Electric Coop", "Nueces Electric Co-op")},
}

_LOOKUP: dict[str, dict[str, str]] = {}
for _names in (ZIP_NAMES, OTHER_NAMES):
    for _st, _m in _names.items():
        for _canonical, _aliases in _m.items():
            for _alias in _aliases:
                _LOOKUP.setdefault(_st, {})[_alias.lower()] = _canonical


def is_zip_name(state: str, name: str) -> bool:
    n = name.strip().lower()
    return any(
        n == a.lower() for aliases in ZIP_NAMES.get(state.upper(), {}).values() for a in aliases
    )


def zip_names(state: str, utility: str) -> list[str]:
    return list(ZIP_NAMES.get(state.upper(), {}).get(utility, ()))


_STATE_NAMES = {
    "CT": "connecticut",
    "DC": "district of columbia",
    "DE": "delaware",
    "IL": "illinois",
    "MA": "massachusetts",
    "ME": "maine",
    "NH": "new hampshire",
    "NJ": "new jersey",
    "NY": "new york",
    "OH": "ohio",
    "PA": "pennsylvania",
    "RI": "rhode island",
    "TX": "texas",
}
_CORP = {"company", "co", "inc", "incorporated", "corp", "corporation", "llc"}

_TRAILING_OK = {"electric", "energy", "utilities", "utility", "delivery", "power", "and", "light"}


def _tokens(name: str, state: str) -> tuple[str, ...]:
    s = name.lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    t = s.split()
    if t and t[0] == "the":
        t = t[1:]
    while t and t[-1] in _CORP:
        t = t[:-1]
    st = state.upper()
    sname = _STATE_NAMES.get(st, "").split()
    if len(t) > 1 and t[-1] == st.lower():
        t = t[:-1]
    elif sname and len(t) > len(sname) and t[-len(sname) :] == sname:
        t = t[: -len(sname)]
    return tuple(t)


def _compact(t: tuple[str, ...]) -> str:
    return "".join(w for w in t if w != "and")


def match(
    state: str, name: str, known: list[str] | tuple[str, ...] = ()
) -> tuple[str | None, list[str]]:
    st = state.upper()
    exact = _LOOKUP.get(st, {}).get(name.strip().lower())
    if exact:
        return exact, []
    q = _tokens(name, st)
    if not q:
        return None, []

    spell: dict[str, set[tuple[str, ...]]] = {u: {_tokens(u, st)} for u in known}
    for alias, u in _LOOKUP.get(st, {}).items():
        spell.setdefault(u, {_tokens(u, st)}).add(_tokens(alias, st))
    for step, test in enumerate(
        (
            lambda t: _compact(t) == _compact(q),
            lambda t: len(q) < len(t) and t[: len(q)] == q,
            lambda t: len(q) > len(t) and q[: len(t)] == t and set(q[len(t) :]) <= _TRAILING_OK,
        )
    ):
        hits = sorted(u for u, ts in spell.items() if any(test(t) for t in ts if t))
        if len(hits) == 1:
            u = hits[0]
            if step == 1:

                others = [
                    o
                    for o, ts in spell.items()
                    if o != u
                    and any(any(t[i : i + len(q)] == q for i in range(len(t))) for t in ts)
                ]
                if others:
                    return None, sorted([u, *others])
            return u, []
        if len(hits) > 1:
            return None, hits
    return None, []


def resolve(state: str, name: str, known: list[str] | tuple[str, ...] = ()) -> str | None:
    return match(state, name, known)[0]


NOT_HELD_NAMES: dict[str, dict[str, tuple[str, ...]]] = {
    "NY": {
        "Central Hudson": (
            "Central Hudson Gas and Electric",
            "Central Hudson Gas & Electric",
            "CHG&E",
        ),
        "NYSEG": ("New York State Electric and Gas", "New York State Electric & Gas"),
        "RGE": ("RG&E", "Rochester Gas and Electric", "Rochester Gas & Electric"),
    },
}


UNSETTLED_ZIP_NAMES: dict[str, frozenset[str]] = {"NY": frozenset({"ConEdWest"})}


def not_held(
    state: str, name: str, zip_map: list[str] | tuple[str, ...], held: list[str] | tuple[str, ...]
) -> str | None:
    st = state.upper()
    if not name or not name.strip():
        return None
    unsettled = UNSETTLED_ZIP_NAMES.get(st, frozenset())
    held_l = {h.lower() for h in held}
    uncovered = sorted(
        z
        for z in zip_map
        if z not in unsettled
        and z.lower() not in held_l
        and _LOOKUP.get(st, {}).get(z.lower()) is None
        and match(st, z, held) == (None, [])
    )
    if not uncovered:
        return None
    if match(st, name, held) != (None, []):
        return None
    n = name.strip().lower()
    for z, aliases in NOT_HELD_NAMES.get(st, {}).items():
        if z in uncovered and any(n == a.lower() for a in aliases):
            return z

    hit, cands = match(st, name, uncovered)
    if hit in uncovered and not cands:
        return hit
    return None
