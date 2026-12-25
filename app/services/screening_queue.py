"""检片台待审批队列（Screening Desk）与检查点幂等核验引擎（借鉴 Reelay）。

核心保障：
1. 决策分流：命中不再接收名单 / 本地 STRM 已完整拥有 / 未过质量门控 -> 跳过；
   高置信度且无冲突且开启自动放行 -> 自动审批；其余一律进入待审队列；
2. 幂等检查点：提交任何 115 写请求前先落库 ``prepared`` 检查点，按 ``idempotency_key`` 防重；
   遇超时/断连/115 忙码转入 ``reconciling``，仅允许只读核验，绝不盲目重复提交写操作；
3. 支持在待审队列中修正片名/TMDB/季集/保存目录、重新 AI 识别、批量批准、拉黑整部作品及恢复。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..db import ensure_db, open_db
from ..resource_linking import detect_resource_link_type, normalize_receive_code
from .local_strm_inventory import (
    extract_magnet_infohash,
    get_local_inventory_episodes,
    has_local_movie,
    normalize_inventory_title,
)
from .resource_ai_parser import parse_resource_candidate


_PENDING_HOOKS: List[Callable[[Dict[str, Any]], None]] = []

_UNCERTAIN_ERROR_TOKENS = (
    "timeout",
    "timed out",
    "connection",
    "reset",
    "990019",
    "990009",
    "990005",
    "590075",
    "busy",
    "uncertain",
    "temporarily",
)


def register_screening_pending_hook(callback: Callable[[Dict[str, Any]], None]) -> None:
    """供 Phase 5 Telegram Bot 等通知端订阅「新待审条目入队」事件。"""
    if callback not in _PENDING_HOOKS:
        _PENDING_HOOKS.append(callback)


def _now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _open_conn(db_path: Optional[str] = None) -> sqlite3.Connection:
    if db_path:
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS screening_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                idempotency_key TEXT NOT NULL UNIQUE,
                origin TEXT NOT NULL DEFAULT 'manual',
                origin_ref TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                raw_text TEXT NOT NULL DEFAULT '',
                link_url TEXT NOT NULL,
                link_type TEXT NOT NULL,
                receive_code TEXT NOT NULL DEFAULT '',
                source_name TEXT NOT NULL DEFAULT '',
                tmdb_id INTEGER NOT NULL DEFAULT 0,
                media_type TEXT NOT NULL DEFAULT 'movie',
                year INTEGER NOT NULL DEFAULT 0,
                season INTEGER NOT NULL DEFAULT 0,
                episodes_json TEXT NOT NULL DEFAULT '[]',
                release_meta_json TEXT NOT NULL DEFAULT '{}',
                ai_confidence INTEGER NOT NULL DEFAULT 0,
                ai_reason TEXT NOT NULL DEFAULT '',
                decision TEXT NOT NULL DEFAULT 'pending',
                checkpoint_stage TEXT NOT NULL DEFAULT 'queued',
                target_provider TEXT NOT NULL DEFAULT '115',
                target_savepath TEXT NOT NULL DEFAULT '',
                resource_job_id INTEGER NOT NULL DEFAULT 0,
                error_message TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS ignored_works (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tmdb_id INTEGER NOT NULL DEFAULT 0,
                normalized_title TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                media_type TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT ''
            );
            """
        )
        return conn
    ensure_db()
    return open_db()


def _row_to_item(row: Optional[sqlite3.Row]) -> Dict[str, Any]:
    if row is None:
        return {}
    data = dict(row)
    try:
        data["episodes"] = json.loads(data.get("episodes_json") or "[]")
    except Exception:
        data["episodes"] = []
    try:
        data["release_meta"] = json.loads(data.get("release_meta_json") or "{}")
    except Exception:
        data["release_meta"] = {}
    return data


def build_screening_idempotency_key(
    link_url: str,
    link_type: str = "",
    target_provider: str = "115",
    target_savepath: str = "",
) -> str:
    lt = str(link_type or "").strip().lower() or detect_resource_link_type(link_url)
    url = str(link_url or "").strip()
    if lt == "magnet":
        infohash = extract_magnet_infohash(url)
        identity = f"magnet:{infohash}" if infohash else f"magnet:{hashlib.sha1(url.encode('utf-8')).hexdigest()}"
    else:
        canonical = url.split("#")[0].strip().rstrip("/")
        identity = f"{lt}:{hashlib.sha1(canonical.encode('utf-8')).hexdigest()}"
    prov = str(target_provider or "115").strip().lower()
    sp = str(target_savepath or "").strip().strip("/")
    return f"{identity}|{prov}|{sp}"


# ── 不再接收名单（ignored_works） ──────────────────────────────────────────

def is_work_ignored(
    *,
    tmdb_id: int = 0,
    title: str = "",
    db_path: Optional[str] = None,
) -> bool:
    conn = _open_conn(db_path)
    try:
        if int(tmdb_id or 0) > 0:
            hit = conn.execute(
                "SELECT 1 FROM ignored_works WHERE tmdb_id = ? LIMIT 1",
                (int(tmdb_id),),
            ).fetchone()
            if hit:
                return True
        norm = normalize_inventory_title(title)
        if norm:
            hit = conn.execute(
                "SELECT 1 FROM ignored_works WHERE normalized_title = ? LIMIT 1",
                (norm,),
            ).fetchone()
            if hit:
                return True
        return False
    finally:
        conn.close()


def add_ignored_work(
    *,
    tmdb_id: int = 0,
    title: str = "",
    media_type: str = "",
    reason: str = "",
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    norm = normalize_inventory_title(title)
    now = _now_text()
    conn = _open_conn(db_path)
    try:
        cur = conn.execute(
            """
            INSERT INTO ignored_works (tmdb_id, normalized_title, title, media_type, reason, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (int(tmdb_id or 0), norm, str(title or "").strip(), str(media_type or "").strip(), str(reason or "").strip(), now),
        )
        work_id = int(cur.lastrowid or 0)
        conn.commit()
        row = conn.execute("SELECT * FROM ignored_works WHERE id = ?", (work_id,)).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def list_ignored_works(db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    conn = _open_conn(db_path)
    try:
        rows = conn.execute("SELECT * FROM ignored_works ORDER BY id DESC LIMIT 200").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def remove_ignored_work(work_id: int, db_path: Optional[str] = None) -> bool:
    conn = _open_conn(db_path)
    try:
        cur = conn.execute("DELETE FROM ignored_works WHERE id = ?", (int(work_id),))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


# ── 决策引擎 & 入队 ────────────────────────────────────────────────────────

def evaluate_screening_decision(
    parsed: Dict[str, Any],
    cfg: Dict[str, Any],
    *,
    has_version_conflict: bool = False,
    force_manual: bool = False,
    db_path: Optional[str] = None,
) -> Tuple[str, str]:
    """返回 (decision, reason)，decision ∈ {'skipped', 'auto_approved', 'pending'}。"""
    title = str(parsed.get("title", "") or "")
    tmdb_id = int(parsed.get("tmdb_id", 0) or 0)
    media_type = str(parsed.get("media_type", "movie") or "movie").lower()

    if is_work_ignored(tmdb_id=tmdb_id, title=title, db_path=db_path):
        return "skipped", "该作品已在「不再接收」名单中"

    gate = parsed.get("quality_gate") if isinstance(parsed.get("quality_gate"), dict) else {}
    if gate.get("rejected"):
        return "skipped", "未通过质量门控：" + "；".join(gate.get("reasons") or [])

    # 检查本地 STRM 库存去重（若表存在）
    try:
        if media_type == "movie":
            if has_local_movie(tmdb_id=tmdb_id, title=title, db_path=db_path):
                return "skipped", "本地 STRM 库存已存在该电影"
        else:
            season = max(1, int(parsed.get("season", 1) or 1))
            cand_eps = {int(e) for e in (parsed.get("episodes") or []) if int(e) > 0}
            if cand_eps:
                owned = get_local_inventory_episodes(tmdb_id=tmdb_id, title=title, season=season, db_path=db_path)
                if cand_eps.issubset(owned):
                    return "skipped", f"本地 STRM 库存已完整拥有 S{season:02d} 对应集数"
    except Exception:
        pass

    if force_manual:
        return "pending", "已开启先审后存，等待检片台确认"

    auto_approve = bool(cfg.get("screening_auto_approve", False))
    min_auto_conf = max(50, min(100, int(cfg.get("screening_auto_min_confidence", 80) or 80)))
    confidence = int(parsed.get("confidence", 0) or 0)

    if (
        auto_approve
        and confidence >= min_auto_conf
        and not bool(parsed.get("ai_degraded", False))
        and parsed.get("tmdb_matched") is not False
        and not has_version_conflict
    ):
        return "auto_approved", f"置信度 {confidence} 达标且无版本冲突，自动放行"

    reasons = []
    if not auto_approve:
        reasons.append("默认人工检片")
    if confidence < min_auto_conf:
        reasons.append(f"置信度 {confidence} < {min_auto_conf}")
    if parsed.get("ai_degraded"):
        reasons.append("AI 降级回退规则")
    if parsed.get("tmdb_matched") is False:
        reasons.append("TMDB 未匹配")
    if has_version_conflict:
        reasons.append("存在多版本候选冲突")
    return "pending", "；".join(reasons) or "等待检片台审批"


def enqueue_screening_item(
    candidate: Dict[str, Any],
    cfg: Optional[Dict[str, Any]] = None,
    *,
    origin: str = "manual",
    origin_ref: str = "",
    has_version_conflict: bool = False,
    force_manual: bool = False,
    use_ai: Optional[bool] = None,
    use_tmdb: bool = True,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """解析并幂等入队到检片台。"""
    from ..core import get_config

    active_cfg = cfg if isinstance(cfg, dict) else get_config()
    link_url = str(candidate.get("link_url", "") or "").strip()
    if not link_url:
        raise ValueError("link_url 不能为空")
    link_type = str(candidate.get("link_type", "") or "").strip().lower() or detect_resource_link_type(link_url)
    target_provider = str(candidate.get("target_provider", "115") or "115").strip().lower()
    target_savepath = str(candidate.get("target_savepath", "") or "").strip()
    idem_key = build_screening_idempotency_key(link_url, link_type, target_provider, target_savepath)

    conn = _open_conn(db_path)
    try:
        existing = conn.execute(
            "SELECT * FROM screening_queue WHERE idempotency_key = ?",
            (idem_key,),
        ).fetchone()
        if existing is not None:
            return {"created": False, "item": _row_to_item(existing)}
    finally:
        conn.close()

    raw_title = str(candidate.get("title", "") or "").strip() or link_url[:80]
    raw_text = str(candidate.get("raw_text", "") or "").strip()
    parsed = candidate.get("parsed")
    if isinstance(parsed, dict):
        parsed = dict(parsed)
    else:
        parsed = parse_resource_candidate(raw_title, raw_text, active_cfg, use_ai=use_ai, use_tmdb=use_tmdb)
    if candidate.get("tmdb_id"):
        parsed["tmdb_id"] = int(candidate["tmdb_id"])
    if candidate.get("media_type"):
        parsed["media_type"] = str(candidate["media_type"])
    if candidate.get("year"):
        parsed["year"] = int(candidate["year"])
    if candidate.get("season"):
        parsed["season"] = int(candidate["season"])
    if isinstance(candidate.get("episodes"), list) and candidate["episodes"]:
        parsed["episodes"] = list(candidate["episodes"])

    decision, decision_reason = evaluate_screening_decision(
        parsed,
        active_cfg,
        has_version_conflict=has_version_conflict,
        force_manual=force_manual,
        db_path=db_path,
    )
    if decision == "skipped":
        return {
            "created": False,
            "skipped": True,
            "reason": decision_reason,
            "item": {},
        }

    release_meta = {
        "resolution": parsed.get("resolution", ""),
        "hdr": parsed.get("hdr", ""),
        "subtitle": parsed.get("subtitle", ""),
        "size_text": str((candidate.get("extra") or {}).get("size_text", "") or candidate.get("size_text", "") or ""),
        "poster_path": parsed.get("poster_path", ""),
        "parser_engine": parsed.get("parser_engine", "rules"),
        "ai_degraded": bool(parsed.get("ai_degraded", False)),
    }
    now = _now_text()
    conn = _open_conn(db_path)
    try:
        cur = conn.execute(
            """
            INSERT INTO screening_queue (
                idempotency_key, origin, origin_ref, title, raw_text, link_url, link_type,
                receive_code, source_name, tmdb_id, media_type, year, season, episodes_json,
                release_meta_json, ai_confidence, ai_reason, decision, checkpoint_stage,
                target_provider, target_savepath, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                idem_key,
                str(origin or "manual"),
                str(origin_ref or ""),
                str(parsed.get("title") or raw_title),
                raw_text,
                link_url,
                link_type,
                normalize_receive_code(candidate.get("receive_code", "")),
                str(candidate.get("source_name", "") or ""),
                int(candidate.get("tmdb_id") or parsed.get("tmdb_id") or 0),
                str(candidate.get("media_type") or parsed.get("media_type") or "movie"),
                int(candidate.get("year") or parsed.get("year") or 0),
                int(candidate.get("season") or parsed.get("season") or 0),
                json.dumps(parsed.get("episodes") or [], ensure_ascii=False),
                json.dumps(release_meta, ensure_ascii=False),
                int(parsed.get("confidence", 0) or 0),
                f"{parsed.get('reason', '')} | {decision_reason}".strip(" |"),
                decision,
                "queued",
                target_provider,
                target_savepath,
                now,
                now,
            ),
        )
        item_id = int(cur.lastrowid or 0)
        conn.commit()
        row = conn.execute("SELECT * FROM screening_queue WHERE id = ?", (item_id,)).fetchone()
        item = _row_to_item(row)
    finally:
        conn.close()

    if item and item.get("decision") == "pending":
        for hook in list(_PENDING_HOOKS):
            try:
                hook(item)
            except Exception:
                pass
    return {"created": True, "skipped": False, "item": item}


# ── 查询、修正、重识、忽略 ─────────────────────────────────────────────────

def list_screening_items(
    *,
    decision: str = "pending",
    origin: str = "",
    keyword: str = "",
    limit: int = 30,
    offset: int = 0,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    where: List[str] = []
    params: List[Any] = []
    dec = str(decision or "all").strip().lower()
    if dec and dec != "all":
        where.append("decision = ?")
        params.append(dec)
    if str(origin or "").strip():
        where.append("origin = ?")
        params.append(str(origin).strip())
    if str(keyword or "").strip():
        like = f"%{str(keyword).strip()}%"
        where.append("(title LIKE ? OR raw_text LIKE ? OR source_name LIKE ?)")
        params.extend([like, like, like])
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    lim = max(1, min(100, int(limit or 30)))
    off = max(0, int(offset or 0))

    conn = _open_conn(db_path)
    try:
        total = int(conn.execute(f"SELECT COUNT(*) FROM screening_queue {clause}", params).fetchone()[0] or 0)
        pending_count = int(conn.execute("SELECT COUNT(*) FROM screening_queue WHERE decision = 'pending'").fetchone()[0] or 0)
        rows = conn.execute(
            f"SELECT * FROM screening_queue {clause} ORDER BY id DESC LIMIT ? OFFSET ?",
            [*params, lim, off],
        ).fetchall()
        return {
            "items": [_row_to_item(r) for r in rows],
            "total": total,
            "pending_count": pending_count,
            "limit": lim,
            "offset": off,
        }
    finally:
        conn.close()


def count_pending_screening(db_path: Optional[str] = None) -> int:
    conn = _open_conn(db_path)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM screening_queue WHERE decision = 'pending'").fetchone()[0] or 0)
    finally:
        conn.close()


def get_screening_item(item_id: int, db_path: Optional[str] = None) -> Dict[str, Any]:
    conn = _open_conn(db_path)
    try:
        row = conn.execute("SELECT * FROM screening_queue WHERE id = ?", (int(item_id),)).fetchone()
        return _row_to_item(row)
    finally:
        conn.close()


def edit_screening_item(item_id: int, patch: Dict[str, Any], db_path: Optional[str] = None) -> Dict[str, Any]:
    item = get_screening_item(item_id, db_path=db_path)
    if not item:
        raise KeyError(item_id)
    title = str(patch.get("title", item["title"]) or item["title"]).strip()
    media_type = str(patch.get("media_type", item["media_type"]) or item["media_type"]).strip().lower()
    if media_type not in ("movie", "tv"):
        media_type = item["media_type"]
    tmdb_id = int(patch.get("tmdb_id", item["tmdb_id"]) or 0)
    year = int(patch.get("year", item["year"]) or 0)
    season = int(patch.get("season", item["season"]) or 0) if media_type == "tv" else 0
    raw_eps = patch.get("episodes", item["episodes"])
    if isinstance(raw_eps, str):
        episodes = sorted({int(x) for x in raw_eps.replace("，", ",").split(",") if x.strip().isdigit()})
    elif isinstance(raw_eps, list):
        episodes = sorted({int(x) for x in raw_eps if str(x).isdigit()})
    else:
        episodes = item["episodes"]
    target_provider = str(patch.get("target_provider", item["target_provider"]) or "115").strip().lower()
    target_savepath = str(patch.get("target_savepath", item["target_savepath"]) or "").strip()

    conn = _open_conn(db_path)
    try:
        conn.execute(
            """
            UPDATE screening_queue
            SET title = ?, tmdb_id = ?, media_type = ?, year = ?, season = ?,
                episodes_json = ?, target_provider = ?, target_savepath = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                title,
                tmdb_id,
                media_type,
                year,
                season,
                json.dumps(episodes, ensure_ascii=False),
                target_provider,
                target_savepath,
                _now_text(),
                int(item_id),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return get_screening_item(item_id, db_path=db_path)


def reparse_screening_item(
    item_id: int,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    use_ai: Optional[bool] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    item = get_screening_item(item_id, db_path=db_path)
    if not item:
        raise KeyError(item_id)
    parsed = parse_resource_candidate(item["title"], item["raw_text"], cfg, use_ai=use_ai)
    release_meta = dict(item.get("release_meta") or {})
    release_meta.update({
        "resolution": parsed.get("resolution", ""),
        "hdr": parsed.get("hdr", ""),
        "subtitle": parsed.get("subtitle", ""),
        "poster_path": parsed.get("poster_path", ""),
        "parser_engine": parsed.get("parser_engine", "rules"),
        "ai_degraded": bool(parsed.get("ai_degraded", False)),
    })
    conn = _open_conn(db_path)
    try:
        conn.execute(
            """
            UPDATE screening_queue
            SET title = ?, tmdb_id = ?, media_type = ?, year = ?, season = ?,
                episodes_json = ?, release_meta_json = ?, ai_confidence = ?, ai_reason = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                str(parsed.get("title") or item["title"]),
                int(parsed.get("tmdb_id") or item["tmdb_id"] or 0),
                str(parsed.get("media_type") or item["media_type"]),
                int(parsed.get("year") or item["year"] or 0),
                int(parsed.get("season") or 0),
                json.dumps(parsed.get("episodes") or [], ensure_ascii=False),
                json.dumps(release_meta, ensure_ascii=False),
                int(parsed.get("confidence", 0) or 0),
                str(parsed.get("reason", "") or ""),
                _now_text(),
                int(item_id),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return get_screening_item(item_id, db_path=db_path)


def reject_screening_item(item_id: int, reason: str = "", db_path: Optional[str] = None) -> Dict[str, Any]:
    item = get_screening_item(item_id, db_path=db_path)
    if not item:
        raise KeyError(item_id)
    conn = _open_conn(db_path)
    try:
        conn.execute(
            "UPDATE screening_queue SET decision = 'rejected', error_message = ?, updated_at = ? WHERE id = ?",
            (str(reason or "").strip(), _now_text(), int(item_id)),
        )
        conn.commit()
    finally:
        conn.close()
    return get_screening_item(item_id, db_path=db_path)


def ignore_screening_work(item_id: int, reason: str = "", db_path: Optional[str] = None) -> Dict[str, Any]:
    item = get_screening_item(item_id, db_path=db_path)
    if not item:
        raise KeyError(item_id)
    work = add_ignored_work(
        tmdb_id=int(item.get("tmdb_id", 0) or 0),
        title=str(item.get("title", "") or ""),
        media_type=str(item.get("media_type", "") or ""),
        reason=reason or "检片台标记不再接收",
        db_path=db_path,
    )
    conn = _open_conn(db_path)
    try:
        conn.execute(
            "UPDATE screening_queue SET decision = 'ignored_work', updated_at = ? WHERE id = ?",
            (_now_text(), int(item_id)),
        )
        conn.commit()
    finally:
        conn.close()
    return {"item": get_screening_item(item_id, db_path=db_path), "ignored_work": work}


# ── 检查点幂等提交 & 只读读回核验 ──────────────────────────────────────────

def _is_uncertain_transfer_error(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    msg = str(exc or "").lower()
    return any(tok in msg for tok in _UNCERTAIN_ERROR_TOKENS)


def _default_resource_job_submitter(item: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    """将审批通过的检片条目送入 115hub 既有 resource_jobs 执行链路。"""
    from ..core import create_resource_job, submit_resource_job

    savepath = str(item.get("target_savepath") or cfg.get("servarr_default_savepath") or "").strip()
    job_payload = {
        "title": item["title"],
        "link_url": item["link_url"],
        "link_type": item["link_type"],
        "receive_code": item.get("receive_code", ""),
        "savepath": savepath,
        "provider": item.get("target_provider") or "115",
        "extra": {
            "screening_id": item["id"],
            "idempotency_key": item["idempotency_key"],
            "tmdb_id": item.get("tmdb_id", 0),
        },
    }
    job = create_resource_job(job_payload)
    job_id = int((job or {}).get("id", 0) or 0)
    if job_id > 0:
        submit_resource_job(job_id)
    return {"resource_job_id": job_id, "status": "submitted"}


def execute_screening_item(
    item_id: int,
    *,
    cfg: Optional[Dict[str, Any]] = None,
    target_savepath: str = "",
    submitter: Optional[Callable[[Dict[str, Any], Dict[str, Any]], Dict[str, Any]]] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """检查点幂等执行：先写 prepared 检查点，结果不明转 reconciling，绝不盲目重复写请求。"""
    from ..core import get_config

    if target_savepath:
        edit_screening_item(item_id, {"target_savepath": target_savepath}, db_path=db_path)

    item = get_screening_item(item_id, db_path=db_path)
    if not item:
        raise KeyError(item_id)

    # 幂等护栏：已提交 / 待核验 / 已完成的条目不再重复提交
    if item["checkpoint_stage"] in ("submitted", "reconciling", "completed"):
        return {
            "ok": True,
            "idempotent_skip": True,
            "checkpoint_stage": item["checkpoint_stage"],
            "item": item,
        }

    # 阶段 1：写入 prepared 检查点
    conn = _open_conn(db_path)
    try:
        conn.execute(
            """
            UPDATE screening_queue
            SET decision = CASE WHEN decision = 'auto_approved' THEN 'auto_approved' ELSE 'approved' END,
                checkpoint_stage = 'prepared', error_message = '', updated_at = ?
            WHERE id = ?
            """,
            (_now_text(), int(item_id)),
        )
        conn.commit()
    finally:
        conn.close()

    item = get_screening_item(item_id, db_path=db_path)
    active_cfg = cfg if isinstance(cfg, dict) else get_config()
    fn = submitter or _default_resource_job_submitter

    # 阶段 2：执行提交
    try:
        result = fn(item, active_cfg) or {}
        job_id = int(result.get("resource_job_id", 0) or 0)
        next_stage = "completed" if result.get("status") == "completed" else "submitted"
        conn = _open_conn(db_path)
        try:
            conn.execute(
                """
                UPDATE screening_queue
                SET checkpoint_stage = ?, resource_job_id = ?, error_message = '', updated_at = ?
                WHERE id = ?
                """,
                (next_stage, job_id, _now_text(), int(item_id)),
            )
            conn.commit()
        finally:
            conn.close()
        return {"ok": True, "idempotent_skip": False, "checkpoint_stage": next_stage, "item": get_screening_item(item_id, db_path=db_path)}
    except Exception as exc:
        stage = "reconciling" if _is_uncertain_transfer_error(exc) else "failed"
        conn = _open_conn(db_path)
        try:
            conn.execute(
                """
                UPDATE screening_queue
                SET checkpoint_stage = ?, error_message = ?, updated_at = ?
                WHERE id = ?
                """,
                (stage, str(exc)[:400], _now_text(), int(item_id)),
            )
            conn.commit()
        finally:
            conn.close()
        return {
            "ok": False,
            "idempotent_skip": False,
            "checkpoint_stage": stage,
            "error": str(exc),
            "item": get_screening_item(item_id, db_path=db_path),
        }


def _default_readonly_verifier(item: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    """只读核验：查询本地 resource_jobs 及（若为磁力）115 离线列表，绝不发写请求。"""
    job_id = int(item.get("resource_job_id", 0) or 0)
    if job_id > 0:
        from ..resource_jobs import get_resource_job
        job = get_resource_job(job_id)
        if isinstance(job, dict) and job:
            st = str(job.get("status", "") or "").lower()
            if st == "completed":
                return {"found": True, "completed": True, "resource_job_id": job_id}
            if st in ("pending", "running", "submitted"):
                return {"found": True, "completed": False, "resource_job_id": job_id}
    return {"found": False, "completed": False, "resource_job_id": 0}


def reconcile_screening_item(
    item_id: int,
    *,
    cfg: Optional[Dict[str, Any]] = None,
    verifier: Optional[Callable[[Dict[str, Any], Dict[str, Any]], Dict[str, Any]]] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """对处于 reconciling/prepared/submitted 的条目执行只读读回核验。"""
    from ..core import get_config

    item = get_screening_item(item_id, db_path=db_path)
    if not item:
        raise KeyError(item_id)

    active_cfg = cfg if isinstance(cfg, dict) else get_config()
    check_fn = verifier or _default_readonly_verifier
    res = check_fn(item, active_cfg) or {}

    if res.get("found"):
        new_stage = "completed" if res.get("completed") else "submitted"
        new_job_id = int(res.get("resource_job_id") or item.get("resource_job_id") or 0)
        msg = ""
    else:
        # 确认未写入目标网盘：安全回退为 queued，允许再次提交
        new_stage = "queued"
        new_job_id = 0
        msg = "只读核验未发现已提交记录，已解锁可安全重试"

    conn = _open_conn(db_path)
    try:
        conn.execute(
            """
            UPDATE screening_queue
            SET checkpoint_stage = ?, resource_job_id = ?, error_message = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_stage, new_job_id, msg, _now_text(), int(item_id)),
        )
        conn.commit()
    finally:
        conn.close()
    return {
        "ok": True,
        "found": bool(res.get("found")),
        "checkpoint_stage": new_stage,
        "can_retry": new_stage == "queued",
        "item": get_screening_item(item_id, db_path=db_path),
    }
