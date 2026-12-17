from __future__ import annotations

import json
import os
from functools import lru_cache
from typing import Any

FIXTURE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "fixtures", "supplier_display_names.json"
)


@lru_cache(maxsize=1)
def display_names() -> dict[str, str]:
    with open(FIXTURE, encoding="utf-8") as fh:
        return dict(json.load(fh)["names"])


def display_name(raw: Any) -> str:
    name = str(raw or "").strip()
    return display_names().get(name, name)
