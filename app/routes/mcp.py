"""MCP Streamable HTTP 路由（`/mcp`），采用独立双令牌 Bearer 鉴权，不走 Web 登录会话。"""

from __future__ import annotations

import asyncio
from typing import Any, Dict

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from ..core import get_config, load_local_version
from ..services.agent_tools import AgentTools
from ..services.mcp_server import (
    MCP_PROTOCOL_VERSION,
    authenticate_mcp_bearer,
    handle_mcp_jsonrpc,
)


router = APIRouter()


def _app_version_text() -> str:
    try:
        info = load_local_version()
        if isinstance(info, dict):
            return str(info.get("version") or "0.16.25-mod")
        return str(info or "0.16.25-mod")
    except Exception:
        return "0.16.25-mod"


def _auth_request(request: Request, cfg: Dict[str, Any]) -> Dict[str, Any]:
    return authenticate_mcp_bearer(
        request.headers.get("authorization", ""),
        cfg,
        fallback_header=request.headers.get("x-mcp-token", ""),
    )


def _auth_error_response(auth: Dict[str, Any]) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if auth.get("status_code") == 401 else {}
    return JSONResponse(
        status_code=int(auth.get("status_code", 401)),
        content={"ok": False, "error": str(auth.get("error") or "Unauthorized")},
        headers=headers,
    )


@router.post("/mcp")
async def mcp_rpc_endpoint(request: Request) -> Response:
    cfg = get_config()
    auth = _auth_request(request, cfg)
    if not auth.get("ok"):
        return _auth_error_response(auth)

    try:
        payload: Any = await request.json()
    except Exception:
        return JSONResponse(
            status_code=400,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
        )

    tools = AgentTools(cfg=cfg)
    body, status_code = await asyncio.to_thread(
        handle_mcp_jsonrpc,
        payload,
        allow_write=bool(auth.get("allow_write", False)),
        tools=tools,
        app_version=_app_version_text(),
    )
    if body is None:
        return Response(status_code=202)
    return JSONResponse(status_code=status_code, content=body)


@router.get("/mcp")
async def mcp_info_endpoint(request: Request) -> JSONResponse:
    cfg = get_config()
    auth = _auth_request(request, cfg)
    if not auth.get("ok"):
        return _auth_error_response(auth)
    return JSONResponse(
        content={
            "ok": True,
            "name": "115-media-hub",
            "version": _app_version_text(),
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "transport": "streamable-http",
            "role": auth.get("role", "readonly"),
        }
    )


@router.delete("/mcp")
async def mcp_close_endpoint(request: Request) -> JSONResponse:
    cfg = get_config()
    auth = _auth_request(request, cfg)
    if not auth.get("ok"):
        return _auth_error_response(auth)
    return JSONResponse(content={"ok": True})
