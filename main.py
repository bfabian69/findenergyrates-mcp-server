from __future__ import annotations

import json
import logging
import os
import sys


from config.settings import settings

logging.basicConfig(
    level=getattr(logging, settings.log_level, logging.INFO),
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S%z",
    stream=sys.stdout,
    force=True,
)

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from rich.console import Console
from rich.panel import Panel

import calllog
import db
import discovery
import ratelimit
import tools
from mcp_app import (
    SERVER_NAME,
    SERVER_VERSION,
    build_server,
    build_session_manager,
    current_caller,
    current_egress,
    current_user_agent,
)

log = logging.getLogger("fer_mcp.main")


class _DropQueryString(logging.Filter):

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
            record.args = (args[0], args[1], args[2].split("?", 1)[0], args[3], args[4])
        return True


logging.getLogger("uvicorn.access").addFilter(_DropQueryString())
console = Console()

_mcp_server = build_server()
_session_manager = build_session_manager(_mcp_server)


def _auth_description() -> str:
    return "none (public endpoint; per-IP limits)"


def _banner(db_info: dict) -> None:
    body = (
        f"[bold]{SERVER_NAME}[/bold] v{SERVER_VERSION}   env={settings.env}\n"
        f"bind      : {settings.host}:{settings.port}  (loopback only)\n"
        f"mcp path  : {settings.mcp_path}   transport=streamable-http (stateless)\n"
        f"db role   : {db_info.get('role')}  read_only={db_info.get('read_only')} "
        f"timeout={db_info.get('statement_timeout')}\n"
        f"auth      : {_auth_description()}\n"
        f"tools     : {', '.join(t['name'] for t in tools.TOOL_SPECS)}"
    )
    console.print(Panel(body, title="FindEnergyRates MCP", border_style="cyan"))


def _exit_credentials_rejected(exc: BaseException) -> None:
    log.critical("FATAL DB CREDENTIALS: %s", exc)
    logging.shutdown()

    os._exit(db.EXIT_CREDENTIALS_REJECTED)


@asynccontextmanager
async def lifespan(app: FastAPI):
    problems = settings.validate()
    if problems:
        for p in problems:
            log.critical("FATAL CONFIG: %s", p)
        raise RuntimeError("Refusing to start with invalid configuration: " + "; ".join(problems))

    try:
        if calllog.configure():
            log.info(
                "call log: %s (caller ids %s)",
                settings.call_log_path,
                "on" if len(settings.call_log_salt) >= 32 else "OFF: salt unset or short",
            )
        else:
            log.warning(
                "call log: FER_MCP_CALL_LOG unset; per-call lines go to the process log only"
            )
    except OSError as exc:
        log.error("call log: cannot open %s: %s", settings.call_log_path, exc)

    try:
        db.init_pool()
    except db.CredentialsRejected as exc:
        _exit_credentials_rejected(exc)
    db_info = db.healthcheck()
    log.info(
        "db ready: role=%s read_only=%s statement_timeout=%s",
        db_info.get("role"),
        db_info.get("read_only"),
        db_info.get("statement_timeout"),
    )

    reg = db.get_registry(force=True)
    log.info(
        "known markets: %d (state,utility) pairs, states=%s",
        len(reg["pairs"]),
        ",".join(sorted(reg["by_state"])),
    )

    log.info(
        "public mode: no API keys; %d platform egress range set(s) loaded", len(_limiter.platforms)
    )

    _banner(db_info)
    log.info("fer-mcp-server listening on %s:%s%s", settings.host, settings.port, settings.mcp_path)

    async with _session_manager.run():
        yield

    db.close_pool()
    log.info("fer-mcp-server shut down")


app = FastAPI(
    title="FindEnergyRates MCP Server",
    version=SERVER_VERSION,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


def _read_deploy_version(path: str | None = None) -> dict:
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION")
    try:
        with open(path, encoding="utf-8") as fh:
            pairs = dict(line.strip().split("=", 1) for line in fh if "=" in line)
    except OSError:
        return {"commit": None, "branch": None, "dirty": None, "deployed_at": None}
    return {
        "commit": pairs.get("commit"),
        "branch": pairs.get("branch"),
        "dirty": pairs.get("dirty") == "true",
        "deployed_at": pairs.get("deployed_at"),
    }


DEPLOY_VERSION = _read_deploy_version()


@app.get("/health")
async def health() -> JSONResponse:
    try:
        info = await run_in_threadpool(db.healthcheck)
        return JSONResponse(
            {
                "status": "ok",
                "service": SERVER_NAME,
                "version": SERVER_VERSION,
                "deploy": DEPLOY_VERSION,
                "db_role": info.get("role"),
                "db_read_only": info.get("read_only"),
                "mode": settings.mode,
                "auth": _auth_description(),
                "tools": [t["name"] for t in tools.TOOL_SPECS],
            }
        )
    except Exception as exc:
        log.exception("health check failed")
        return JSONResponse({"status": "error", "detail": type(exc).__name__}, status_code=503)


async def _send_method_not_allowed(send) -> None:
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": None,
            "error": {
                "code": -32000,
                "message": "Method Not Allowed: this stateless server offers no SSE stream; POST JSON-RPC to this URL.",
            },
        }
    ).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 405,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"allow", b"POST"),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


_DOC_HEADERS = {"Cache-Control": "public, max-age=3600", "Access-Control-Allow-Origin": "*"}


@app.get("/.well-known/mcp/server-card.json")
async def server_card() -> JSONResponse:
    return JSONResponse(discovery.server_card(), headers=_DOC_HEADERS)


_WELL_KNOWN_MCP_JSON = discovery.well_known_mcp_json()


@app.get(discovery.WELL_KNOWN_MCP_JSON_PATH)
async def well_known_mcp_json() -> JSONResponse:
    return JSONResponse(_WELL_KNOWN_MCP_JSON, headers=_DOC_HEADERS)


@app.get("/mcp/public/about")
async def public_about() -> JSONResponse:
    return JSONResponse(discovery.public_about(), headers={"Cache-Control": "no-store"})


_limiter = ratelimit.Limiter(
    ip_per_minute=settings.public_ip_per_minute,
    ip_per_day=settings.public_ip_per_day,
    platform_per_minute=settings.public_platform_per_minute,
    platform_per_day=settings.public_platform_per_day,
    subject_per_day=settings.public_subject_per_day,
    platforms=(ratelimit.load_platforms(settings.platform_egress_file)),
)


def _client_ip(scope, headers: dict[str, str]) -> str | None:
    client = (scope.get("client") or (None,))[0]
    if client in ("127.0.0.1", "::1") and headers.get("x-real-ip"):
        return headers["x-real-ip"].strip()
    return client


def _tool_calls(body: bytes) -> tuple[int, str | None]:
    try:
        msg = json.loads(body or b"null")
    except ValueError:
        return 0, None
    msgs = msg if isinstance(msg, list) else [msg]
    calls = [m for m in msgs if isinstance(m, dict) and m.get("method") == "tools/call"]
    subject = None
    for m in calls:
        meta = (m.get("params") or {}).get("_meta") or {}
        if isinstance(meta, dict) and isinstance(meta.get("openai/subject"), str):
            subject = meta["openai/subject"][:128]
            break
    return len(calls), subject


def _log_str(value, limit: int) -> str:
    return json.dumps(str(value)[:limit] if value is not None else "")


def _initialize_lines(body: bytes, user_agent: str | None) -> list[str]:
    try:
        msg = json.loads(body or b"null")
    except ValueError:
        return []
    out = []
    for m in msg if isinstance(msg, list) else [msg]:
        if not (isinstance(m, dict) and m.get("method") == "initialize"):
            continue
        params = m.get("params") if isinstance(m.get("params"), dict) else {}
        info = params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else {}
        out.append(
            "initialize client_name=%s client_version=%s ua=%s platform=%s"
            % (
                _log_str(info.get("name"), 100),
                _log_str(info.get("version"), 50),
                _log_str(user_agent, 300),
                tools.detect_platform(user_agent, ()),
            )
        )
    return out


async def _send_plain(send, status: int, payload: dict, extra: list | None = None) -> None:
    body = json.dumps(payload).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"cache-control", b"no-store"),
                *(extra or []),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


async def public_asgi(scope, receive, send) -> None:
    if scope["type"] != "http":
        return
    if scope.get("method") == "GET":
        await _send_method_not_allowed(send)
        return
    headers: dict[str, str] = {}
    for raw_name, raw_value in scope.get("headers", []):
        headers[raw_name.decode("latin-1")] = raw_value.decode("latin-1")

    chunks: list[bytes] = []
    size = 0
    more = True
    while more:
        message = await receive()
        if message["type"] == "http.disconnect":
            return
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > settings.public_max_body_bytes:
            await _send_plain(send, 413, {"status": "error", "error": "Request body too large."})
            return
        chunks.append(chunk)
        more = message.get("more_body", False)
    body = b"".join(chunks)

    calls, subject = _tool_calls(body) if scope.get("method") == "POST" else (0, None)
    initializing = False
    if scope.get("method") == "POST":
        for line in _initialize_lines(body, headers.get("user-agent")):
            log.info("%s", line)
            initializing = True
    ip = _client_ip(scope, headers)
    decision = _limiter.check(ip, subject, calls)
    if not decision.allowed:
        log.warning("public rate limit: %d tools/call refused (%s)", calls, decision.scope)
        await _send_plain(
            send,
            429,
            {
                "status": "rate_limited",
                "error": decision.message,
                "retry_after_seconds": decision.retry_after,
            },
            [(b"retry-after", str(decision.retry_after).encode())],
        )
        return

    if initializing:
        await run_in_threadpool(db.refresh_broker_rows_served)

    replayed = False

    async def replay():
        nonlocal replayed
        if not replayed:
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    ua_token = current_user_agent.set(headers.get("user-agent"))
    egress_token = current_egress.set(_limiter.platform_for(ip))
    caller_token = current_caller.set(calllog.caller_id(ip))
    try:
        await _session_manager.handle_request(scope, replay, send)
    finally:
        current_caller.reset(caller_token)
        current_egress.reset(egress_token)
        current_user_agent.reset(ua_token)


class MCPPathMiddleware:

    def __init__(self, app) -> None:
        self.app = app
        self._path = settings.mcp_path.rstrip("/") or "/mcp"

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and scope.get("path", "").rstrip("/") == self._path:
            await public_asgi(scope, receive, send)
            return
        await self.app(scope, receive, send)


app.add_middleware(MCPPathMiddleware)
