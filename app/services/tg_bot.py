"""Telegram 交互控制 Bot（Phase 5：审批推送 + 命令远程操控）。

特性：
1. 零新增第三方依赖：直接用 ``requests`` 调 Telegram Bot API，自动复用设置页的 TG 网络代理（``tg_proxy_*``）；
2. 强安全白名单：``tg_bot_allowed_chat_ids`` 留空时默认拒绝所有外部消息与回调，不泄露任何状态；
3. 检片台待审推送：订阅 ``screening_queue.register_screening_pending_hook``，自动推送带内联按钮的审批卡片；
4. 按钮防重：点击「批准/跳过/不再接收」后立即回调应答并编辑原消息移除按钮；
5. 命令支持：``/status``、``/pending``、``/search <关键词>``、``/missing``、``/help``。
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import re
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Set

import requests

from ..background import submit_background
from ..resource_tg import build_tg_proxy_url
from .agent_tools import AgentTools
from .screening_queue import register_screening_pending_hook


_TG_API_BASE = "https://api.telegram.org"

# 缓存最近 /search 候选，避免 callback_data 超出 Telegram 64 字节上限
_SEARCH_CACHE_LOCK = threading.Lock()
_SEARCH_CACHE: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_SEARCH_CACHE_MAX = 200

_POLL_STATE_LOCK = threading.Lock()
_LAST_UPDATE_ID: int = 0
_HOOK_REGISTERED: bool = False


def parse_allowed_chat_ids(raw: Any) -> Set[str]:
    """解析允许操控 Bot 的 Chat ID 白名单（支持逗号、空格、换行分隔）。"""
    if isinstance(raw, (list, tuple, set)):
        parts = [str(x).strip() for x in raw]
    else:
        parts = re.split(r"[\s,;，；]+", str(raw or "").strip())
    result: Set[str] = set()
    for p in parts:
        if p and re.fullmatch(r"-?\d+", p):
            result.add(p)
    return result


def is_chat_allowed(chat_id: Any, cfg: Dict[str, Any]) -> bool:
    allowed = parse_allowed_chat_ids(cfg.get("tg_bot_allowed_chat_ids", ""))
    if not allowed:
        return False
    return str(chat_id or "").strip() in allowed


def _build_requests_proxies(cfg: Dict[str, Any]) -> Optional[Dict[str, str]]:
    proxy_url = build_tg_proxy_url(cfg)
    if not proxy_url:
        return None
    return {"http": proxy_url, "https": proxy_url}


def tg_bot_api_request(
    token: str,
    method: str,
    payload: Optional[Dict[str, Any]] = None,
    *,
    cfg: Optional[Dict[str, Any]] = None,
    timeout: int = 15,
) -> Dict[str, Any]:
    clean_token = str(token or "").strip()
    if not clean_token:
        raise ValueError("未配置 Telegram Bot Token")
    url = f"{_TG_API_BASE}/bot{clean_token}/{method}"
    proxies = _build_requests_proxies(cfg or {})
    resp = requests.post(url, json=payload or {}, proxies=proxies, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict):
        raise RuntimeError(f"Telegram API 返回异常格式：{method}")
    if not data.get("ok"):
        raise RuntimeError(str(data.get("description") or f"Telegram API 调用失败：{method}"))
    return data


def _cache_search_candidate(item: Dict[str, Any]) -> str:
    raw_key = f"{item.get('link_url', '')}|{item.get('title', '')}|{time.time_ns()}"
    token = hashlib.sha1(raw_key.encode("utf-8", errors="ignore")).hexdigest()[:12]
    with _SEARCH_CACHE_LOCK:
        _SEARCH_CACHE[token] = dict(item)
        _SEARCH_CACHE.move_to_end(token)
        while len(_SEARCH_CACHE) > _SEARCH_CACHE_MAX:
            _SEARCH_CACHE.popitem(last=False)
    return token


def _get_cached_search_candidate(token: str) -> Optional[Dict[str, Any]]:
    with _SEARCH_CACHE_LOCK:
        item = _SEARCH_CACHE.get(str(token or "").strip())
        return dict(item) if isinstance(item, dict) else None


def format_screening_card(item: Dict[str, Any]) -> Dict[str, Any]:
    """构造单条检片台审批卡片（HTML 文本 + InlineKeyboardMarkup）。"""
    item_id = int(item.get("id", 0) or 0)
    title = html.escape(str(item.get("title", "未命名资源") or "未命名资源"))
    media_type = "剧集" if str(item.get("media_type", "")).lower() == "tv" else "电影"
    year = int(item.get("year", 0) or 0)
    season = int(item.get("season", 0) or 0)
    eps = item.get("episodes") if isinstance(item.get("episodes"), list) else []
    meta = item.get("release_meta") if isinstance(item.get("release_meta"), dict) else {}
    res_tag = html.escape(str(meta.get("resolution", "") or ""))
    sub_tag = html.escape(str(meta.get("subtitle", "") or ""))
    source_name = html.escape(str(item.get("source_name", "") or "自定义站点"))
    link_type = html.escape(str(item.get("link_type", "") or ""))
    conf = int(item.get("ai_confidence", 0) or 0)
    reason = html.escape(str(item.get("ai_reason", "") or "")[:160])

    ep_text = ""
    if media_type == "剧集" and season > 0:
        if eps:
            ep_text = f" S{season:02d} ({len(eps)}集)"
        else:
            ep_text = f" S{season:02d}"

    lines = [
        f"🎬 <b>检片台待审 #{item_id}</b>",
        f"📌 <b>{title}</b>{f' ({year})' if year else ''}{ep_text}",
        f"🏷 类型：{media_type} | 来源：{source_name} | 协议：<code>{link_type}</code>",
    ]
    tags = [t for t in (res_tag, sub_tag) if t]
    if tags:
        lines.append(f"✨ 规格：{' / '.join(tags)}")
    lines.append(f"🎯 置信度：{conf}分")
    if reason:
        lines.append(f"💬 原因：{reason}")

    keyboard = {
        "inline_keyboard": [
            [
                {"text": "✅ 批准转存", "callback_data": f"scr:approve:{item_id}"},
                {"text": "❌ 跳过", "callback_data": f"scr:reject:{item_id}"},
            ],
            [
                {"text": "🚫 不再接收", "callback_data": f"scr:ignore:{item_id}"},
                {"text": "🔍 查看详情", "callback_data": f"scr:detail:{item_id}"},
            ],
        ]
    }
    return {"text": "\n".join(lines), "parse_mode": "HTML", "reply_markup": keyboard}


def push_screening_pending_to_telegram(
    item: Dict[str, Any],
    cfg: Optional[Dict[str, Any]] = None,
    *,
    api_call: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None,
) -> int:
    """把一条新待审条目推送给全部白名单 Chat ID，返回成功发送次数。"""
    from ..core import get_config

    active_cfg = cfg if isinstance(cfg, dict) else get_config()
    if not bool(active_cfg.get("tg_bot_enabled", False)):
        return 0
    token = str(active_cfg.get("tg_bot_token", "") or "").strip()
    allowed = sorted(parse_allowed_chat_ids(active_cfg.get("tg_bot_allowed_chat_ids", "")))
    if not token or not allowed:
        return 0

    card = format_screening_card(item)
    caller = api_call or (lambda m, p: tg_bot_api_request(token, m, p, cfg=active_cfg))
    sent = 0
    for chat_id in allowed:
        try:
            caller("sendMessage", {"chat_id": chat_id, **card})
            sent += 1
        except Exception as exc:
            logging.warning("TG Bot 推送检片台待审卡片失败 chat=%s: %s", chat_id, exc)
    return sent


def _on_screening_item_pending(item: Dict[str, Any]) -> None:
    """检片台待审入队回调钩子：转后台线程异步发推送，绝不阻塞主流程。"""
    try:
        from ..core import get_config

        cfg = get_config()
        if not bool(cfg.get("tg_bot_enabled", False)):
            return
        if not str(cfg.get("tg_bot_token", "") or "").strip():
            return
        submit_background(push_screening_pending_to_telegram, dict(item), cfg, label="tg-bot-screening-push")
    except Exception as exc:
        logging.warning("注册 TG Bot 检片台待审推送失败: %s", exc)


def ensure_tg_bot_hooks_registered() -> None:
    global _HOOK_REGISTERED
    if _HOOK_REGISTERED:
        return
    register_screening_pending_hook(_on_screening_item_pending)
    _HOOK_REGISTERED = True


def _handle_command(
    chat_id: str,
    text: str,
    *,
    tools: AgentTools,
    caller: Callable[[str, Dict[str, Any]], Dict[str, Any]],
) -> Dict[str, Any]:
    raw = str(text or "").strip()
    parts = raw.split(None, 1)
    cmd = parts[0].split("@", 1)[0].lower() if parts else ""
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("/start", "/help"):
        help_text = (
            "🤖 <b>115-media-hub 远程控制 Bot</b>\n"
            "可用命令：\n"
            "• /status — 查看网盘、库存与检片台总览\n"
            "• /pending — 查看待审批检片台卡片\n"
            "• /search &lt;关键词&gt; — 搜资源并一键送检片台/转存\n"
            "• /missing — 查看 35mm 缺集进度轨与一键补缺"
        )
        caller("sendMessage", {"chat_id": chat_id, "text": help_text, "parse_mode": "HTML"})
        return {"handled": True, "action": "help"}

    if cmd == "/status":
        st = tools.execute("get_hub_status")
        inv = st.get("local_inventory") or {}
        msg = (
            "📊 <b>115-media-hub 运行总览</b>\n"
            f"• 检片台待审：<b>{st.get('pending_screening', 0)}</b> 条\n"
            f"• 自定义搜索站：{st.get('custom_sites_enabled', 0)}/{st.get('custom_sites_total', 0)} 启用\n"
            f"• PanSou 开关：{'开启' if st.get('pansou_enabled') else '已关闭（原生模式）'}\n"
            f"• 影视订阅：{st.get('subscriptions_enabled', 0)}/{st.get('subscriptions_total', 0)} 启用\n"
            f"• 本地 STRM 库：{inv.get('total_files', 0)} 文件（电影 {inv.get('movie_count', 0)} / 剧集 {inv.get('tv_episode_count', 0)} 集）"
        )
        caller("sendMessage", {"chat_id": chat_id, "text": msg, "parse_mode": "HTML"})
        return {"handled": True, "action": "status"}

    if cmd == "/pending":
        data = tools.execute("list_screening_queue", {"decision": "pending", "limit": 5})
        items = data.get("items") or []
        if not items:
            caller("sendMessage", {"chat_id": chat_id, "text": "✅ 检片台目前没有待审批条目。"})
            return {"handled": True, "action": "pending", "count": 0}
        for item in items:
            card = format_screening_card(item)
            caller("sendMessage", {"chat_id": chat_id, **card})
        return {"handled": True, "action": "pending", "count": len(items)}

    if cmd == "/search":
        if not arg:
            caller("sendMessage", {"chat_id": chat_id, "text": "用法：/search 片名或关键词"})
            return {"handled": True, "action": "search_usage"}
        res = tools.execute("search_resources", {"keyword": arg, "source": "all", "limit": 5})
        items = res.get("items") or []
        if not items:
            caller("sendMessage", {"chat_id": chat_id, "text": f"🔍 未找到「{arg}」相关资源。"})
            return {"handled": True, "action": "search", "count": 0}
        lines = [f"🔍 <b>「{html.escape(arg)}」搜索结果（Top {len(items)}）</b>"]
        buttons: List[List[Dict[str, str]]] = []
        for idx, it in enumerate(items, start=1):
            token = _cache_search_candidate(it)
            owned_tag = " [本地已有]" if it.get("local_owned") else ""
            lines.append(
                f"{idx}. <b>{html.escape(str(it.get('title') or ''))}</b>"
                f" [{html.escape(str(it.get('link_type') or ''))}/{html.escape(str(it.get('source_name') or ''))}]{owned_tag}"
            )
            buttons.append(
                [
                    {"text": f"📥 #{idx} 送检片台", "callback_data": f"src:queue:{token}"},
                    {"text": f"⚡ #{idx} 直接转存", "callback_data": f"src:import:{token}"},
                ]
            )
        caller(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "\n".join(lines),
                "parse_mode": "HTML",
                "reply_markup": {"inline_keyboard": buttons},
            },
        )
        return {"handled": True, "action": "search", "count": len(items)}

    if cmd == "/missing":
        res = tools.execute("list_missing_episodes")
        tracks = res.get("tracks") or []
        if not tracks:
            caller("sendMessage", {"chat_id": chat_id, "text": "🎞 当前没有启用的剧集订阅缺集记录。"})
            return {"handled": True, "action": "missing", "count": 0}
        lines = ["🎞 <b>35mm 缺集进度轨</b>"]
        buttons = []
        for tr in tracks[:8]:
            name = str(tr.get("task_name") or tr.get("title") or "未命名订阅")
            season = int(tr.get("season", 1) or 1)
            owned_list = tr.get("owned") if isinstance(tr.get("owned"), list) else (tr.get("owned_episodes") or [])
            owned_cnt = len(owned_list)
            total = int(tr.get("total_episodes", 0) or 0)
            missing = tr.get("missing") if isinstance(tr.get("missing"), list) else (tr.get("missing_episodes") or [])
            miss_preview = ", ".join(f"E{int(e):02d}" for e in missing[:8])
            if len(missing) > 8:
                miss_preview += f" 等共{len(missing)}集"
            lines.append(
                f"• <b>{html.escape(name)}</b> S{season:02d}（已有 {owned_cnt}/{total or '?'}）"
                + (f"\n  缺集：<code>{html.escape(miss_preview)}</code>" if missing else " ✅ 已追平")
            )
            if missing:
                cb_name = name[:45]
                buttons.append([{"text": f"🔎 补缺：{cb_name}", "callback_data": f"sub:run:{cb_name}"}])
        payload: Dict[str, Any] = {"chat_id": chat_id, "text": "\n".join(lines), "parse_mode": "HTML"}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        caller("sendMessage", payload)
        return {"handled": True, "action": "missing", "count": len(tracks)}

    caller("sendMessage", {"chat_id": chat_id, "text": "未识别命令，请发送 /help 查看可用指令。"})
    return {"handled": True, "action": "unknown"}


def _handle_callback(
    callback: Dict[str, Any],
    *,
    tools: AgentTools,
    caller: Callable[[str, Dict[str, Any]], Dict[str, Any]],
) -> Dict[str, Any]:
    cb_id = str(callback.get("id", "") or "")
    data = str(callback.get("data", "") or "").strip()
    message = callback.get("message") if isinstance(callback.get("message"), dict) else {}
    chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
    chat_id = str(chat.get("id", "") or "")
    message_id = message.get("message_id")
    orig_text = str(message.get("text", "") or "")

    def _answer(notice: str) -> None:
        if cb_id:
            try:
                caller("answerCallbackQuery", {"callback_query_id": cb_id, "text": notice[:180]})
            except Exception:
                pass

    def _finalize_card(suffix: str) -> None:
        if chat_id and message_id:
            try:
                caller(
                    "editMessageText",
                    {
                        "chat_id": chat_id,
                        "message_id": message_id,
                        "text": f"{orig_text}\n\n{suffix}",
                        "reply_markup": {"inline_keyboard": []},
                    },
                )
            except Exception:
                pass

    parts = data.split(":", 2)
    if len(parts) < 3:
        _answer("无效的操作指令")
        return {"handled": False, "action": "invalid_callback"}

    scope, action, target = parts[0], parts[1], parts[2]

    if scope == "scr":
        item_id = int(target) if target.isdigit() else 0
        if item_id <= 0:
            _answer("无效条目编号")
            return {"handled": False, "action": "invalid_item"}
        if action == "approve":
            res = tools.execute("approve_screening_item", {"item_id": item_id})
            status_note = "✅ 已批准并提交执行" if res.get("ok") else f"⚠️ 状态：{res.get('message') or res.get('error') or '请核验'}"
            _answer(status_note)
            _finalize_card(status_note)
            return {"handled": True, "action": "scr_approve", "result": res}
        if action == "reject":
            res = tools.execute("reject_screening_item", {"item_id": item_id, "reason": "Telegram Bot 跳过"})
            _answer("已跳过该条目")
            _finalize_card("❌ 已通过 Telegram 跳过")
            return {"handled": True, "action": "scr_reject", "result": res}
        if action == "ignore":
            res = tools.execute("ignore_work", {"item_id": item_id, "reason": "Telegram Bot 标记不再接收"})
            _answer("已加入不再接收名单")
            _finalize_card("🚫 已加入「不再接收」名单")
            return {"handled": True, "action": "scr_ignore", "result": res}
        if action == "detail":
            res = tools.execute("get_screening_item", {"item_id": item_id})
            item = res.get("item") or {}
            detail_msg = (
                f"🔍 <b>检片台条目 #{item_id} 详情</b>\n"
                f"片名：{html.escape(str(item.get('title') or ''))}\n"
                f"TMDB：{item.get('tmdb_id') or '未匹配'} | 保存目录：<code>{html.escape(str(item.get('target_savepath') or '默认'))}</code>\n"
                f"阶段：<code>{html.escape(str(item.get('checkpoint_stage') or ''))}</code> | 决定：<code>{html.escape(str(item.get('decision') or ''))}</code>\n"
                f"链接：<code>{html.escape(str(item.get('link_url') or '')[:220])}</code>"
            )
            _answer("已发送详情")
            if chat_id:
                caller("sendMessage", {"chat_id": chat_id, "text": detail_msg, "parse_mode": "HTML"})
            return {"handled": True, "action": "scr_detail", "result": res}

    if scope == "src":
        cand = _get_cached_search_candidate(target)
        if not cand:
            _answer("候选已过期，请重新 /search")
            return {"handled": False, "action": "src_expired"}
        approve_now = action == "import"
        res = tools.execute(
            "create_resource_import_job",
            {
                "title": cand.get("title", ""),
                "link_url": cand.get("link_url", ""),
                "link_type": cand.get("link_type", ""),
                "receive_code": cand.get("receive_code", ""),
                "approve_immediately": approve_now,
            },
        )
        if res.get("skipped"):
            notice = f"已自动跳过：{res.get('reason') or ''}"
        elif approve_now:
            notice = "⚡ 已提交转存/离线任务" if res.get("ok") else "⚠️ 提交异常，已转入核验"
        else:
            item_id = ((res.get("item") or {}).get("id")) or 0
            notice = f"📥 已送入检片台 #{item_id}"
        _answer(notice)
        if chat_id:
            caller("sendMessage", {"chat_id": chat_id, "text": notice})
        return {"handled": True, "action": f"src_{action}", "result": res}

    if scope == "sub" and action == "run":
        res = tools.execute("trigger_missing_episode_search", {"task_name": target, "rescan_inventory": True})
        notice = f"🔎 已触发「{target}」缺集补源与本地库存刷新"
        _answer(notice)
        if chat_id:
            caller("sendMessage", {"chat_id": chat_id, "text": notice})
        return {"handled": True, "action": "sub_run", "result": res}

    _answer("未知按钮操作")
    return {"handled": False, "action": "unknown_callback"}


def handle_telegram_update(
    update: Dict[str, Any],
    cfg: Dict[str, Any],
    *,
    tools: Optional[AgentTools] = None,
    api_call: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """处理单条 Telegram Update（支持单元测试注入 ``tools`` 与 ``api_call``）。"""
    if not isinstance(update, dict):
        return {"handled": False, "reason": "invalid_update"}
    token = str(cfg.get("tg_bot_token", "") or "").strip()
    caller = api_call or (lambda m, p: tg_bot_api_request(token, m, p, cfg=cfg))
    active_tools = tools or AgentTools(cfg=cfg)

    callback = update.get("callback_query")
    if isinstance(callback, dict):
        message = callback.get("message") if isinstance(callback.get("message"), dict) else {}
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        chat_id = str(chat.get("id", "") or "")
        if not is_chat_allowed(chat_id, cfg):
            logging.warning("TG Bot 拒绝未授权回调 chat_id=%s", chat_id)
            return {"handled": False, "denied": True, "reason": "chat_not_allowed"}
        return _handle_callback(callback, tools=active_tools, caller=caller)

    message = update.get("message")
    if isinstance(message, dict):
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        chat_id = str(chat.get("id", "") or "")
        text = str(message.get("text", "") or "").strip()
        if not text:
            return {"handled": False, "reason": "empty_message"}
        if not is_chat_allowed(chat_id, cfg):
            logging.warning("TG Bot 拒绝未授权消息 chat_id=%s", chat_id)
            return {"handled": False, "denied": True, "reason": "chat_not_allowed"}
        return _handle_command(chat_id, text, tools=active_tools, caller=caller)

    return {"handled": False, "reason": "unsupported_update"}


def poll_telegram_updates_once(
    cfg: Dict[str, Any],
    *,
    timeout: int = 20,
    tools: Optional[AgentTools] = None,
    api_call: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None,
) -> int:
    """执行一次 getUpdates 长轮询并分发处理，返回本轮处理的更新数量。"""
    global _LAST_UPDATE_ID
    token = str(cfg.get("tg_bot_token", "") or "").strip()
    if not token or not bool(cfg.get("tg_bot_enabled", False)):
        return 0
    caller = api_call or (lambda m, p: tg_bot_api_request(token, m, p, cfg=cfg, timeout=timeout + 10))
    with _POLL_STATE_LOCK:
        offset = _LAST_UPDATE_ID + 1 if _LAST_UPDATE_ID > 0 else 0
    payload: Dict[str, Any] = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
    if offset > 0:
        payload["offset"] = offset
    res = caller("getUpdates", payload)
    updates = res.get("result") if isinstance(res.get("result"), list) else []
    processed = 0
    for upd in updates:
        if not isinstance(upd, dict):
            continue
        uid = int(upd.get("update_id", 0) or 0)
        if uid > 0:
            with _POLL_STATE_LOCK:
                if uid > _LAST_UPDATE_ID:
                    _LAST_UPDATE_ID = uid
        try:
            handle_telegram_update(upd, cfg, tools=tools, api_call=caller)
            processed += 1
        except Exception as exc:
            logging.warning("TG Bot 处理 update #%s 失败: %s", uid, exc)
    return processed


def send_tg_bot_test_message(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """设置页测试按钮：校验 Bot Token 有效性，并向白名单首个 Chat 发送连通性测试消息。"""
    token = str(cfg.get("tg_bot_token", "") or "").strip()
    if not token:
        raise ValueError("请先填写 Telegram Bot Token")
    me = tg_bot_api_request(token, "getMe", {}, cfg=cfg, timeout=12)
    bot_info = me.get("result") if isinstance(me.get("result"), dict) else {}
    username = str(bot_info.get("username") or bot_info.get("first_name") or "Bot")
    allowed = sorted(parse_allowed_chat_ids(cfg.get("tg_bot_allowed_chat_ids", "")))
    if not allowed:
        return {
            "ok": True,
            "bot_username": username,
            "sent_count": 0,
            "msg": f"Bot @{username} 校验成功，但尚未配置允许的 Chat ID 白名单（为安全起见，留空时不会响应任何对话）。",
        }
    sent = 0
    for chat_id in allowed:
        tg_bot_api_request(
            token,
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": f"✅ <b>115-media-hub Telegram 控制 Bot 已连通</b>\n机器人：@{html.escape(username)}\n发送 /help 查看全部命令。",
                "parse_mode": "HTML",
            },
            cfg=cfg,
            timeout=12,
        )
        sent += 1
    return {
        "ok": True,
        "bot_username": username,
        "sent_count": sent,
        "msg": f"Bot @{username} 连通成功，已向 {sent} 个白名单会话发送测试消息。",
    }


async def tg_bot_watcher() -> None:
    """FastAPI 后台常驻长轮询协程（阻塞请求全部放入 asyncio.to_thread）。"""
    ensure_tg_bot_hooks_registered()
    await asyncio.sleep(5)
    backoff = 2
    while True:
        try:
            from ..core import get_config

            cfg = get_config()
            if not bool(cfg.get("tg_bot_enabled", False)) or not str(cfg.get("tg_bot_token", "") or "").strip():
                backoff = 2
                await asyncio.sleep(8)
                continue
            await asyncio.to_thread(poll_telegram_updates_once, cfg, timeout=20)
            backoff = 2
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logging.warning("TG Bot 长轮询异常（%ss 后重试）: %s", backoff, exc)
            await asyncio.sleep(backoff)
            backoff = min(30, backoff * 2)
