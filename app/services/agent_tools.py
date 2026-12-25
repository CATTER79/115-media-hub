"""Telegram Bot 与 MCP Server 共用的统一工具层（Phase 5）。

设计原则：
1. 所有读/写操作集中在此注册并显式标注 ``write`` 与 ``destructive`` 权限标记；
2. MCP 只读令牌只能看到并调用 ``write=False`` 的工具；读写令牌与授权 TG Bot 可调用全部工具；
3. 写操作（审批、直导入、补缺触发）复用检片台幂等检查点与订阅调度器，避免重复提交 115 写请求。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from .local_strm_inventory import (
    get_local_inventory_episodes,
    get_local_inventory_summary,
    get_subscription_missing_track,
    has_local_movie,
    resolve_local_inventory_roots,
    scan_local_strm_inventory,
)
from .screening_queue import (
    add_ignored_work,
    enqueue_screening_item,
    execute_screening_item,
    get_screening_item,
    ignore_screening_work,
    list_screening_items,
    reconcile_screening_item,
    reject_screening_item,
)


TOOL_SPECS: List[Dict[str, Any]] = [
    {
        "name": "get_hub_status",
        "description": "查询 115-media-hub 当前总览状态：网盘启用与 Cookie 健康、检片台待审数、自定义搜索站点数、本地 STRM 单集库存与订阅任务数。",
        "write": False,
        "destructive": False,
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "search_resources",
        "description": "按关键词聚合检索自定义搜索站（聚影/SeedHub等）、TG 公开频道和可选 PanSou 资源，并附带本地 STRM 库存命中标注。",
        "write": False,
        "destructive": False,
        "inputSchema": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "搜索关键词，如片名或剧名"},
                "source": {
                    "type": "string",
                    "enum": ["all", "sites", "tg", "pansou"],
                    "default": "all",
                    "description": "检索来源范围",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10},
            },
            "required": ["keyword"],
            "additionalProperties": False,
        },
    },
    {
        "name": "check_local_inventory",
        "description": "只读查询本地 STRM/NFO 单集库存中是否已有指定电影或剧集分集。",
        "write": False,
        "destructive": False,
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "作品标题"},
                "tmdb_id": {"type": "integer", "default": 0, "description": "TMDB ID（可选，提供时优先精确匹配）"},
                "media_type": {"type": "string", "enum": ["movie", "tv"], "default": "tv"},
                "season": {"type": "integer", "minimum": 1, "default": 1},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "list_missing_episodes",
        "description": "列出全部剧集订阅任务的 35mm 缺集进度轨（已入库集数、缺失集号、定向单集补缺关键词）。",
        "write": False,
        "destructive": False,
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_name": {"type": "string", "description": "可选：只查看指定订阅任务"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "list_screening_queue",
        "description": "查看检片台（Screening Desk）中的候选队列与统计数量。",
        "write": False,
        "destructive": False,
        "inputSchema": {
            "type": "object",
            "properties": {
                "decision": {
                    "type": "string",
                    "enum": ["", "pending", "approved", "auto_approved", "reconciling", "rejected", "ignored", "failed"],
                    "default": "pending",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_screening_item",
        "description": "按 ID 查看检片台单条记录的完整解析元数据、链接与检查点状态。",
        "write": False,
        "destructive": False,
        "inputSchema": {
            "type": "object",
            "properties": {
                "item_id": {"type": "integer", "minimum": 1},
            },
            "required": ["item_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_resource_jobs",
        "description": "查看最近的资源导入任务（115 分享转存、跨盘复制、磁力离线）状态。",
        "write": False,
        "destructive": False,
        "inputSchema": {
            "type": "object",
            "properties": {
                "status_filter": {"type": "string", "default": ""},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 15},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "enqueue_screening_item",
        "description": "将一条资源候选送入检片台待审队列（自动执行质量门控、不再接收检查与本地库存去重）。",
        "write": True,
        "destructive": False,
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "link_url": {"type": "string"},
                "link_type": {"type": "string", "default": ""},
                "receive_code": {"type": "string", "default": ""},
                "source_name": {"type": "string", "default": "agent"},
                "target_provider": {"type": "string", "default": "115"},
                "target_savepath": {"type": "string", "default": ""},
                "tmdb_id": {"type": "integer", "default": 0},
                "media_type": {"type": "string", "default": ""},
                "force_manual": {"type": "boolean", "default": True},
            },
            "required": ["title", "link_url"],
            "additionalProperties": False,
        },
    },
    {
        "name": "approve_screening_item",
        "description": "批准并执行检片台中的指定条目（先写 prepared 检查点，再幂等触发 115 转存/离线）。",
        "write": True,
        "destructive": False,
        "inputSchema": {
            "type": "object",
            "properties": {
                "item_id": {"type": "integer", "minimum": 1},
            },
            "required": ["item_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "reject_screening_item",
        "description": "跳过/拒绝检片台中的指定条目。",
        "write": True,
        "destructive": False,
        "inputSchema": {
            "type": "object",
            "properties": {
                "item_id": {"type": "integer", "minimum": 1},
                "reason": {"type": "string", "default": "人工跳过"},
            },
            "required": ["item_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "ignore_work",
        "description": "将指定作品（按 item_id 或 tmdb_id/title）加入「不再接收」名单，后续不再重复推送。",
        "write": True,
        "destructive": True,
        "inputSchema": {
            "type": "object",
            "properties": {
                "item_id": {"type": "integer", "default": 0},
                "tmdb_id": {"type": "integer", "default": 0},
                "title": {"type": "string", "default": ""},
                "media_type": {"type": "string", "default": ""},
                "reason": {"type": "string", "default": "不再接收"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "reconcile_screening_item",
        "description": "对处于 reconciling（结果不明）状态的检片台条目执行只读核验，绝不重复提交写操作。",
        "write": True,
        "destructive": False,
        "inputSchema": {
            "type": "object",
            "properties": {
                "item_id": {"type": "integer", "minimum": 1},
            },
            "required": ["item_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "create_resource_import_job",
        "description": "提交单条资源链接进行转存或离线导入（经过检片台检查点保护；approve_immediately=true 时直接审批执行）。",
        "write": True,
        "destructive": False,
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "link_url": {"type": "string"},
                "link_type": {"type": "string", "default": ""},
                "receive_code": {"type": "string", "default": ""},
                "target_provider": {"type": "string", "default": "115"},
                "target_savepath": {"type": "string", "default": ""},
                "approve_immediately": {"type": "boolean", "default": False},
            },
            "required": ["title", "link_url"],
            "additionalProperties": False,
        },
    },
    {
        "name": "trigger_missing_episode_search",
        "description": "触发本地 STRM 单集库增量扫描，或立即排队执行指定剧集订阅任务的定向缺集补源。",
        "write": True,
        "destructive": False,
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_name": {"type": "string", "default": "", "description": "要触发补缺的订阅任务名；留空则仅刷新本地 STRM 单集索引"},
                "rescan_inventory": {"type": "boolean", "default": True},
            },
            "additionalProperties": False,
        },
    },
]

TOOL_SPEC_MAP: Dict[str, Dict[str, Any]] = {spec["name"]: spec for spec in TOOL_SPECS}


def list_tool_specs(*, allow_write: bool = True) -> List[Dict[str, Any]]:
    """按权限返回可用工具元数据列表（供 MCP ``tools/list`` 使用）。"""
    out: List[Dict[str, Any]] = []
    for spec in TOOL_SPECS:
        if not allow_write and spec.get("write"):
            continue
        out.append(
            {
                "name": spec["name"],
                "description": spec["description"],
                "inputSchema": spec["inputSchema"],
                "annotations": {
                    "readOnlyHint": not bool(spec.get("write")),
                    "destructiveHint": bool(spec.get("destructive")),
                },
            }
        )
    return out


class AgentTools:
    """统一工具执行器：被 Telegram Bot 与 MCP Server 共同调用。"""

    def __init__(
        self,
        *,
        cfg: Optional[Dict[str, Any]] = None,
        db_path: Optional[str] = None,
        submit_fn: Optional[Callable[[Dict[str, Any], Dict[str, Any]], Dict[str, Any]]] = None,
        readonly_check_fn: Optional[Callable[[Dict[str, Any], Dict[str, Any]], Dict[str, Any]]] = None,
    ) -> None:
        self._cfg_override = cfg
        self._db_path = db_path
        self._submit_fn = submit_fn
        self._readonly_check_fn = readonly_check_fn

    def _get_cfg(self) -> Dict[str, Any]:
        if isinstance(self._cfg_override, dict):
            return self._cfg_override
        from ..core import get_config

        return get_config()

    def execute(
        self,
        name: str,
        arguments: Optional[Dict[str, Any]] = None,
        *,
        allow_write: bool = True,
    ) -> Dict[str, Any]:
        tool_name = str(name or "").strip()
        spec = TOOL_SPEC_MAP.get(tool_name)
        if spec is None:
            raise KeyError(f"未知工具：{tool_name}")
        if spec.get("write") and not allow_write:
            raise PermissionError(f"只读权限无法调用写操作工具：{tool_name}")

        args = arguments if isinstance(arguments, dict) else {}
        handler = getattr(self, f"_tool_{tool_name}", None)
        if handler is None:
            raise KeyError(f"工具未实现：{tool_name}")
        return handler(args)

    # ── Read-only tools ─────────────────────────────────────────────────────

    def _tool_get_hub_status(self, args: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self._get_cfg()
        screening = list_screening_items(decision="pending", limit=1, db_path=self._db_path)
        inv = {}
        try:
            inv = get_local_inventory_summary(db_path=self._db_path)
        except Exception:
            inv = {"total_files": 0, "movie_count": 0, "tv_episode_count": 0}
        sites = cfg.get("custom_search_sites") if isinstance(cfg.get("custom_search_sites"), list) else []
        enabled_sites = [s for s in sites if isinstance(s, dict) and s.get("enabled")]
        subs = cfg.get("subscription_tasks") if isinstance(cfg.get("subscription_tasks"), list) else []
        enabled_subs = [t for t in subs if isinstance(t, dict) and t.get("enabled")]
        return {
            "ok": True,
            "screening_counts": screening.get("counts", {}),
            "pending_screening": int((screening.get("counts") or {}).get("pending", 0)),
            "custom_sites_total": len(sites),
            "custom_sites_enabled": len(enabled_sites),
            "pansou_enabled": bool(cfg.get("pansou_enabled", False)),
            "subscriptions_total": len(subs),
            "subscriptions_enabled": len(enabled_subs),
            "local_inventory": inv,
            "tg_bot_enabled": bool(cfg.get("tg_bot_enabled", False)),
            "mcp_enabled": bool(cfg.get("mcp_enabled", False)),
        }

    def _tool_search_resources(self, args: Dict[str, Any]) -> Dict[str, Any]:
        keyword = str(args.get("keyword", "") or "").strip()
        if not keyword:
            raise ValueError("keyword 不能为空")
        source = str(args.get("source", "all") or "all").strip().lower()
        if source not in ("all", "sites", "tg", "pansou"):
            source = "all"
        limit = max(1, min(30, int(args.get("limit", 10) or 10)))
        cfg = self._get_cfg()
        from ..core import search_aggregated_resource_sources

        res = search_aggregated_resource_sources(keyword, cfg=cfg, source=source, limit=limit)
        items: List[Dict[str, Any]] = []
        for raw in (res.get("items") or [])[:limit]:
            if not isinstance(raw, dict):
                continue
            items.append(
                {
                    "title": str(raw.get("title", "") or ""),
                    "link_url": str(raw.get("link_url", "") or ""),
                    "link_type": str(raw.get("link_type", "") or ""),
                    "receive_code": str(raw.get("receive_code", "") or ""),
                    "source_name": str(raw.get("source_name", "") or raw.get("channel_name", "") or ""),
                    "quality": str(raw.get("quality", "") or ""),
                    "local_owned": bool(raw.get("local_owned", False)),
                    "local_inventory_note": str(raw.get("local_inventory_note", "") or ""),
                }
            )
        return {
            "ok": True,
            "keyword": keyword,
            "source": source,
            "count": len(items),
            "items": items,
            "warnings": res.get("warnings") or [],
        }

    def _tool_check_local_inventory(self, args: Dict[str, Any]) -> Dict[str, Any]:
        title = str(args.get("title", "") or "").strip()
        tmdb_id = int(args.get("tmdb_id", 0) or 0)
        media_type = str(args.get("media_type", "tv") or "tv").strip().lower()
        season = max(1, int(args.get("season", 1) or 1))
        if media_type == "movie":
            rows = has_local_movie(tmdb_id=tmdb_id, title=title, db_path=self._db_path)
            return {
                "ok": True,
                "media_type": "movie",
                "owned": bool(rows),
                "matches": rows[:10],
            }
        eps = sorted(get_local_inventory_episodes(tmdb_id=tmdb_id, title=title, season=season, db_path=self._db_path))
        return {
            "ok": True,
            "media_type": "tv",
            "season": season,
            "owned_episodes": eps,
            "owned_count": len(eps),
        }

    def _tool_list_missing_episodes(self, args: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self._get_cfg()
        filter_name = str(args.get("task_name", "") or "").strip()
        tasks = cfg.get("subscription_tasks") if isinstance(cfg.get("subscription_tasks"), list) else []
        tracks: List[Dict[str, Any]] = []
        for task in tasks:
            if not isinstance(task, dict):
                continue
            if str(task.get("media_type", "movie") or "movie").strip().lower() != "tv":
                continue
            name = str(task.get("name", "") or "").strip()
            if filter_name and name != filter_name:
                continue
            track = get_subscription_missing_track(name, cfg=cfg, db_path=self._db_path)
            tracks.append(track)
        return {"ok": True, "count": len(tracks), "tracks": tracks}

    def _tool_list_screening_queue(self, args: Dict[str, Any]) -> Dict[str, Any]:
        decision = str(args.get("decision", "pending") or "").strip()
        limit = max(1, min(100, int(args.get("limit", 20) or 20)))
        data = list_screening_items(decision=decision, limit=limit, db_path=self._db_path)
        return {"ok": True, **data}

    def _tool_get_screening_item(self, args: Dict[str, Any]) -> Dict[str, Any]:
        item_id = int(args.get("item_id", 0) or 0)
        item = get_screening_item(item_id, db_path=self._db_path)
        if not item:
            raise ValueError(f"检片台条目 #{item_id} 不存在")
        return {"ok": True, "item": item}

    def _tool_list_resource_jobs(self, args: Dict[str, Any]) -> Dict[str, Any]:
        status_filter = str(args.get("status_filter", "") or "").strip()
        limit = max(1, min(50, int(args.get("limit", 15) or 15)))
        from ..core import list_resource_jobs

        jobs = list_resource_jobs(limit=limit, offset=0, status_filter=status_filter)
        compact = [
            {
                "id": j.get("id"),
                "title": j.get("title"),
                "link_type": j.get("link_type"),
                "target_provider": j.get("target_provider"),
                "savepath": j.get("savepath"),
                "status": j.get("status"),
                "detail": j.get("detail"),
                "updated_at": j.get("updated_at"),
            }
            for j in (jobs or [])
            if isinstance(j, dict)
        ]
        return {"ok": True, "count": len(compact), "jobs": compact}

    # ── Write tools ─────────────────────────────────────────────────────────

    def _tool_enqueue_screening_item(self, args: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self._get_cfg()
        return enqueue_screening_item(
            {
                "title": str(args.get("title", "") or ""),
                "link_url": str(args.get("link_url", "") or ""),
                "link_type": str(args.get("link_type", "") or ""),
                "receive_code": str(args.get("receive_code", "") or ""),
                "source_name": str(args.get("source_name", "agent") or "agent"),
                "target_provider": str(args.get("target_provider", "115") or "115"),
                "target_savepath": str(args.get("target_savepath", "") or ""),
                "tmdb_id": int(args.get("tmdb_id", 0) or 0),
                "media_type": str(args.get("media_type", "") or ""),
            },
            cfg=cfg,
            origin="agent",
            force_manual=bool(args.get("force_manual", True)),
            use_tmdb=bool(cfg.get("tmdb_enabled", False)),
            db_path=self._db_path,
        )

    def _tool_approve_screening_item(self, args: Dict[str, Any]) -> Dict[str, Any]:
        item_id = int(args.get("item_id", 0) or 0)
        cfg = self._get_cfg()
        return execute_screening_item(
            item_id,
            cfg=cfg,
            submitter=self._submit_fn,
            db_path=self._db_path,
        )

    def _tool_reject_screening_item(self, args: Dict[str, Any]) -> Dict[str, Any]:
        item_id = int(args.get("item_id", 0) or 0)
        reason = str(args.get("reason", "人工跳过") or "人工跳过")
        item = reject_screening_item(item_id, reason=reason, db_path=self._db_path)
        return {"ok": True, "item": item}

    def _tool_ignore_work(self, args: Dict[str, Any]) -> Dict[str, Any]:
        item_id = int(args.get("item_id", 0) or 0)
        reason = str(args.get("reason", "不再接收") or "不再接收")
        if item_id > 0:
            return ignore_screening_work(item_id, reason=reason, db_path=self._db_path)
        title = str(args.get("title", "") or "").strip()
        tmdb_id = int(args.get("tmdb_id", 0) or 0)
        if not title and tmdb_id <= 0:
            raise ValueError("必须提供 item_id 或 title/tmdb_id")
        work_id = add_ignored_work(
            tmdb_id=tmdb_id,
            title=title,
            media_type=str(args.get("media_type", "") or ""),
            reason=reason,
            db_path=self._db_path,
        )
        return {"ok": True, "work_id": work_id}

    def _tool_reconcile_screening_item(self, args: Dict[str, Any]) -> Dict[str, Any]:
        item_id = int(args.get("item_id", 0) or 0)
        cfg = self._get_cfg()
        return reconcile_screening_item(
            item_id,
            cfg=cfg,
            verifier=self._readonly_check_fn,
            db_path=self._db_path,
        )

    def _tool_create_resource_import_job(self, args: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self._get_cfg()
        approve_immediately = bool(args.get("approve_immediately", False))
        enqueued = enqueue_screening_item(
            {
                "title": str(args.get("title", "") or ""),
                "link_url": str(args.get("link_url", "") or ""),
                "link_type": str(args.get("link_type", "") or ""),
                "receive_code": str(args.get("receive_code", "") or ""),
                "source_name": "agent",
                "target_provider": str(args.get("target_provider", "115") or "115"),
                "target_savepath": str(args.get("target_savepath", "") or ""),
            },
            cfg=cfg,
            origin="agent",
            force_manual=not approve_immediately,
            use_tmdb=bool(cfg.get("tmdb_enabled", False)),
            db_path=self._db_path,
        )
        if enqueued.get("skipped"):
            return {"ok": True, **enqueued}
        item = enqueued.get("item") or {}
        if approve_immediately and item.get("id"):
            exec_res = execute_screening_item(
                int(item["id"]),
                cfg=cfg,
                submitter=self._submit_fn,
                db_path=self._db_path,
            )
            return {"ok": bool(exec_res.get("ok")), "enqueued": enqueued, "execution": exec_res}
        return {"ok": True, **enqueued}

    def _tool_trigger_missing_episode_search(self, args: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self._get_cfg()
        task_name = str(args.get("task_name", "") or "").strip()
        rescan = bool(args.get("rescan_inventory", True))
        scan_result: Optional[Dict[str, Any]] = None
        if rescan:
            roots = resolve_local_inventory_roots(cfg)
            scan_result = scan_local_strm_inventory(roots, db_path=self._db_path)

        queued_task = ""
        if task_name:
            from .subscription import queue_subscription_job

            queue_subscription_job(task_name, "agent")
            queued_task = task_name

        return {
            "ok": True,
            "queued_task": queued_task,
            "scan_result": scan_result,
        }
