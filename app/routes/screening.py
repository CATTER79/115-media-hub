"""检片台待审批队列（Screening Desk）HTTP 路由。"""

from __future__ import annotations

import asyncio
from typing import Any, Dict

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..services.screening_queue import (
    count_pending_screening,
    edit_screening_item,
    enqueue_screening_item,
    execute_screening_item,
    get_screening_item,
    ignore_screening_work,
    list_ignored_works,
    list_screening_items,
    reconcile_screening_item,
    reject_screening_item,
    remove_ignored_work,
    reparse_screening_item,
)


router = APIRouter()


@router.get("/screening/queue")
async def get_screening_queue_endpoint(request: Request) -> Dict[str, Any]:
    decision = str(request.query_params.get("decision", "pending") or "pending").strip()
    origin = str(request.query_params.get("origin", "") or "").strip()
    keyword = str(request.query_params.get("q", "") or "").strip()
    try:
        limit = int(request.query_params.get("limit", 30) or 30)
        offset = int(request.query_params.get("offset", 0) or 0)
    except ValueError:
        limit, offset = 30, 0
    data = await asyncio.to_thread(
        list_screening_items,
        decision=decision,
        origin=origin,
        keyword=keyword,
        limit=limit,
        offset=offset,
    )
    return {"ok": True, **data}


@router.get("/screening/count")
async def get_screening_pending_count_endpoint() -> Dict[str, Any]:
    count = await asyncio.to_thread(count_pending_screening)
    return {"ok": True, "pending_count": count}


@router.post("/screening/enqueue")
async def enqueue_screening_endpoint(request: Request) -> JSONResponse:
    data = await request.json()
    payload = data if isinstance(data, dict) else {}
    try:
        res = await asyncio.to_thread(
            enqueue_screening_item,
            payload,
            origin=str(payload.get("origin", "manual") or "manual"),
            origin_ref=str(payload.get("origin_ref", "") or ""),
            force_manual=bool(payload.get("force_manual", True)),
        )
        return JSONResponse(content={"ok": True, **res})
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})


@router.get("/screening/ignored-works")
async def list_ignored_works_endpoint() -> Dict[str, Any]:
    works = await asyncio.to_thread(list_ignored_works)
    return {"ok": True, "items": works}


@router.delete("/screening/ignored-works/{work_id}")
async def remove_ignored_work_endpoint(work_id: int) -> Dict[str, Any]:
    removed = await asyncio.to_thread(remove_ignored_work, work_id)
    return {"ok": True, "removed": removed}


@router.post("/screening/batch-approve")
async def batch_approve_screening_endpoint(request: Request) -> JSONResponse:
    data = await request.json()
    payload = data if isinstance(data, dict) else {}
    raw_ids = payload.get("ids") if isinstance(payload.get("ids"), list) else []
    results = []
    for raw_id in raw_ids:
        try:
            iid = int(raw_id)
            res = await asyncio.to_thread(execute_screening_item, iid)
            results.append({"id": iid, "ok": bool(res.get("ok")), "stage": res.get("checkpoint_stage", "")})
        except Exception as exc:
            results.append({"id": raw_id, "ok": False, "error": str(exc)})
    return JSONResponse(content={"ok": True, "results": results})


@router.get("/screening/{item_id}")
async def get_screening_item_endpoint(item_id: int) -> JSONResponse:
    item = await asyncio.to_thread(get_screening_item, item_id)
    if not item:
        return JSONResponse(status_code=404, content={"ok": False, "error": "条目不存在"})
    return JSONResponse(content={"ok": True, "item": item})


@router.post("/screening/{item_id}/approve")
async def approve_screening_item_endpoint(item_id: int, request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        body = {}
    payload = body if isinstance(body, dict) else {}
    savepath = str(payload.get("target_savepath", "") or "").strip()
    try:
        res = await asyncio.to_thread(execute_screening_item, item_id, target_savepath=savepath)
        return JSONResponse(content=res)
    except KeyError:
        return JSONResponse(status_code=404, content={"ok": False, "error": "条目不存在"})


@router.post("/screening/{item_id}/reject")
async def reject_screening_item_endpoint(item_id: int, request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        body = {}
    payload = body if isinstance(body, dict) else {}
    reason = str(payload.get("reason", "") or "").strip()
    try:
        item = await asyncio.to_thread(reject_screening_item, item_id, reason=reason)
        return JSONResponse(content={"ok": True, "item": item})
    except KeyError:
        return JSONResponse(status_code=404, content={"ok": False, "error": "条目不存在"})


@router.post("/screening/{item_id}/ignore-work")
async def ignore_screening_work_endpoint(item_id: int, request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        body = {}
    payload = body if isinstance(body, dict) else {}
    reason = str(payload.get("reason", "") or "").strip()
    try:
        res = await asyncio.to_thread(ignore_screening_work, item_id, reason=reason)
        return JSONResponse(content={"ok": True, **res})
    except KeyError:
        return JSONResponse(status_code=404, content={"ok": False, "error": "条目不存在"})


@router.post("/screening/{item_id}/edit")
async def edit_screening_item_endpoint(item_id: int, request: Request) -> JSONResponse:
    body = await request.json()
    payload = body if isinstance(body, dict) else {}
    try:
        item = await asyncio.to_thread(edit_screening_item, item_id, payload)
        return JSONResponse(content={"ok": True, "item": item})
    except KeyError:
        return JSONResponse(status_code=404, content={"ok": False, "error": "条目不存在"})


@router.post("/screening/{item_id}/reparse")
async def reparse_screening_item_endpoint(item_id: int) -> JSONResponse:
    try:
        item = await asyncio.to_thread(reparse_screening_item, item_id)
        return JSONResponse(content={"ok": True, "item": item})
    except KeyError:
        return JSONResponse(status_code=404, content={"ok": False, "error": "条目不存在"})


@router.post("/screening/{item_id}/reconcile")
async def reconcile_screening_item_endpoint(item_id: int) -> JSONResponse:
    try:
        res = await asyncio.to_thread(reconcile_screening_item, item_id)
        return JSONResponse(content=res)
    except KeyError:
        return JSONResponse(status_code=404, content={"ok": False, "error": "条目不存在"})
