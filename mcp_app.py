from __future__ import annotations

import json
import logging
from contextvars import ContextVar
from typing import Any

import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.concurrency import run_in_threadpool

import calllog
import db
import tools
from config.settings import settings

log = logging.getLogger("fer_mcp.mcp")


current_user_agent: ContextVar[str | None] = ContextVar("current_user_agent", default=None)


current_egress: ContextVar[str | None] = ContextVar("current_egress", default=None)


current_caller: ContextVar[str | None] = ContextVar("current_caller", default=None)

SERVER_NAME = "fer-mcp-server"
SERVER_VERSION = "1.6.3"


PUBLIC_INSTRUCTIONS = f"""\
FindEnergyRates: current US home electricity plans and rates. No sign-in.

Read-only tools: {", ".join(t["name"] for t in tools.TOOL_SPECS)}.
Nothing here writes, enrolls, submits or quotes a bill.
Typical flow: ZIP code -> utility -> plans, and in states that have one, the
utility's price to compare.

Read `status` before answering:
  ok                  use the data in the response
  no_matches          we hold current plans there, but the filters excluded
                      them all; suggest relaxing one
  no_data_for_scope   our data does not cover that market right now. NEVER say
                      the market has no plans or is not deregulated.
  needs_utility       we cover that state, but the utility name is ambiguous or
                      matches no utility there. Ask which of `candidates` is on the
                      user's bill and re-run with that name. Never say the state
                      is not covered. no_data_for_scope with reason
                      utility_not_held is a real utility we hold nothing for: say
                      we don't cover it, and offer no other utility.
  not_applicable      the question does not apply there: Texas has no price to
                      compare. Say so; never supply one.
  not_yet_published   the name matched a utility we hold, but no price to
                      compare is published for the current period. Say that;
                      it is not a spelling problem. Never quote an old rate.

Rates are cents per kWh. Plans are ranked by price only. FindEnergyRates is a
registered broker in Texas only (PUCT registration BR250242); outside Texas
results are listings of published offers. {tools.REFERRAL_DISCLOSURE}
{tools.EFFECTIVE_RATE_RULE}
{tools.HONESTY_RULE}
{tools.RATE_CHANGE_RULE}
{tools.LINK_LABEL_RULE}
{tools.TRUE_PRICE_INSTRUCTION}
{tools.FEE_STATUS_RULE}
{tools.SUPPLIER_NAME_RULE}
"""
INSTRUCTIONS = PUBLIC_INSTRUCTIONS


def public_instructions(partner_plans: bool) -> str:
    if not partner_plans:
        return PUBLIC_INSTRUCTIONS
    return PUBLIC_INSTRUCTIONS.replace(tools.RANKING_PRICE_ONLY, tools.RANKING_WITH_PARTNERS, 1)


class _FerServer(Server):

    def create_initialization_options(self, *args: Any, **kwargs: Any):
        self.instructions = public_instructions(db.broker_rows_served())
        return super().create_initialization_options(*args, **kwargs)


def _tool_from_spec(spec: dict[str, Any]) -> types.Tool:
    ann = spec.get("annotations", {})
    return types.Tool(
        name=spec["name"],
        description=spec["description"],
        inputSchema=spec["inputSchema"],
        annotations=types.ToolAnnotations(
            title=ann.get("title"),
            readOnlyHint=ann.get("readOnlyHint", True),
            destructiveHint=ann.get("destructiveHint", False),
            idempotentHint=ann.get("idempotentHint", True),
            openWorldHint=ann.get("openWorldHint", True),
        ),
    )


def _json_block(payload: dict[str, Any]) -> list[types.ContentBlock]:
    return [types.TextContent(type="text", text=json.dumps(payload, indent=2, default=str))]


def _call_meta(server: Server) -> dict[str, Any]:
    try:
        meta = server.request_context.meta
    except LookupError:
        return {}
    if meta is None:
        return {}
    return meta.model_dump(exclude_none=True)


def build_server() -> Server:
    server: Server = _FerServer(SERVER_NAME, version=SERVER_VERSION, instructions=INSTRUCTIONS)

    @server.list_tools()
    async def handle_list_tools() -> list[types.Tool]:
        log.info("tools/list -> %d tool(s)", len(tools.TOOL_SPECS))
        return [_tool_from_spec(s) for s in tools.TOOL_SPECS]

    @server.call_tool()
    async def handle_call_tool(
        name: str, arguments: dict[str, Any] | None
    ) -> list[types.ContentBlock]:
        args = arguments or {}
        meta = _call_meta(server)
        fields = tools.call_log_fields(current_user_agent.get(), meta)
        return await run_in_threadpool(_call_public, name, args, meta, fields)

    return server


def _call_public(
    name: str, args: dict[str, Any], meta: dict[str, Any], fields: str
) -> list[types.ContentBlock]:
    if name not in tools.HANDLERS:
        raise ValueError(f"Unknown tool {name!r}. Available: {', '.join(sorted(tools.HANDLERS))}")
    tools.referral_context.set(
        {
            "source": tools.public_referral_source(current_egress.get()),
            "platform": tools.detect_platform(current_user_agent.get(), meta),
        }
    )
    try:
        result = tools.HANDLERS[name](args)
    except tools.ToolInputError as exc:
        log.info("input error on %s: %s%s", name, exc, fields)
        _record(name, "input_error", meta, args)
        raise ValueError(exc.caller_message) from None
    except Exception:
        log.exception("tool %s failed", name)
        raise
    log.info("tool %s -> status=%s%s", name, result.get("status"), fields)
    _record(name, result.get("status"), meta, args)
    return _json_block(result)


def _record(name: str, status: str | None, meta: dict[str, Any], args: dict[str, Any]) -> None:
    ua = current_user_agent.get()
    calllog.record(
        endpoint="public",
        tool=name,
        status=status,
        platform=tools.detect_platform(ua, meta),
        args=args,
        user_agent=ua,
        egress=current_egress.get(),
        caller=current_caller.get(),
    )


def build_session_manager(server: Server) -> StreamableHTTPSessionManager:
    return StreamableHTTPSessionManager(
        app=server,
        event_store=None,
        json_response=True,
        stateless=True,
    )
