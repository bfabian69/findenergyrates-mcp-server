from __future__ import annotations

import json
import os
from typing import Any

import tools
from mcp_app import SERVER_VERSION, _tool_from_spec

SITE = "https://findenergyrates.com"
PUBLIC_ENDPOINT = f"{SITE}/mcp/public"
REGISTRY_NAME = "com.findenergyrates/electricity-rates"
TITLE = "FindEnergyRates Electricity Rates"
DESCRIPTION = "Free US electricity rates: compare current plans, check a quoted rate, find your utility. Read-only."
LINKS = {
    "assistants": f"{SITE}/mcp-for-assistants",
    "developers": f"{SITE}/developers/mcp",
    "privacy": f"{SITE}/privacy",
    "terms": f"{SITE}/terms",
}


def _public_tools() -> list[dict[str, Any]]:
    return [
        _tool_from_spec(s).model_dump(mode="json", by_alias=True, exclude_none=True)
        for s in tools.TOOL_SPECS
    ]


def server_card() -> dict[str, Any]:
    return {
        "serverInfo": {"name": REGISTRY_NAME, "title": TITLE, "version": SERVER_VERSION},
        "description": DESCRIPTION,
        "transport": {"type": "streamable-http", "url": PUBLIC_ENDPOINT},
        "authentication": {"required": False, "schemes": []},
        "tools": _public_tools(),
        "resources": [],
        "prompts": [],
        "_meta": {
            "com.findenergyrates": {
                **LINKS,
                "disclosure": tools.REFERRAL_DISCLOSURE,
            }
        },
    }


def public_about() -> dict[str, Any]:
    return {
        "name": TITLE,
        "registry_name": REGISTRY_NAME,
        "version": SERVER_VERSION,
        "endpoint": PUBLIC_ENDPOINT,
        "transport": "streamable-http",
        "usage": "POST JSON-RPC (MCP) to this URL. No key needed.",
        "tools": [s["name"] for s in tools.TOOL_SPECS],
        "links": LINKS,
        "disclosure": tools.REFERRAL_DISCLOSURE,
    }


REGISTRY_SERVER_JSON = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "registry", "server.json"
)
WELL_KNOWN_MCP_JSON_PATH = "/.well-known/mcp.json"


WELL_KNOWN_REGISTRY_FIELDS = (
    "name",
    "title",
    "description",
    "version",
    "websiteUrl",
    "icons",
    "remotes",
)
WELL_KNOWN_REQUIRED = ("name", "version", "description", "remotes")


def well_known_mcp_json(server_json_path: str = REGISTRY_SERVER_JSON) -> dict[str, Any]:
    with open(server_json_path, encoding="utf-8") as fh:
        reg = json.load(fh)
    missing = [f for f in WELL_KNOWN_REQUIRED if not reg.get(f)]
    if missing:
        raise ValueError(f"registry/server.json lacks {', '.join(missing)}")
    doc: dict[str, Any] = {f: reg[f] for f in WELL_KNOWN_REGISTRY_FIELDS if f in reg}
    doc["_meta"] = {
        "com.findenergyrates": {
            "assistants": LINKS["assistants"],
            "developers": LINKS["developers"],
            "privacy": LINKS["privacy"],
            "terms": LINKS["terms"],
            "server_card": f"{SITE}/.well-known/mcp/server-card.json",
            "registry": "https://registry.modelcontextprotocol.io/v0/servers/"
            + reg["name"].replace("/", "%2F")
            + "/versions",
        }
    }
    return doc
