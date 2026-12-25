import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import core
from app.config_runtime import build_public_settings_payload, merge_settings_preserve_sensitive
from app.main import app
from app.routes.mcp import mcp_info_endpoint, mcp_rpc_endpoint
from app.services.agent_tools import AgentTools, TOOL_SPECS
from app.services.local_strm_inventory import scan_local_strm_inventory
from app.services.mcp_server import authenticate_mcp_bearer, handle_mcp_jsonrpc
from app.services.screening_queue import enqueue_screening_item, get_screening_item, is_work_ignored
from app.services.tg_bot import (
    handle_telegram_update,
    is_chat_allowed,
    push_screening_pending_to_telegram,
)


class BotAndMcpTest(unittest.TestCase):
    def _base_cfg(self, **overrides):
        cfg = core.normalize_config(
            {
                "tg_bot_enabled": True,
                "tg_bot_token": "123456:TEST_BOT_TOKEN",
                "tg_bot_allowed_chat_ids": "99887766",
                "mcp_enabled": True,
                "mcp_token": "mh_rw_secret_token_001",
                "mcp_readonly_token": "mh_ro_secret_token_002",
            }
        )
        cfg.update(overrides)
        return cfg

    def test_tg_bot_strict_allowlist_denies_empty_and_unknown_chat(self):
        empty_cfg = self._base_cfg(tg_bot_allowed_chat_ids="")
        self.assertFalse(is_chat_allowed("99887766", empty_cfg))

        cfg = self._base_cfg(tg_bot_allowed_chat_ids="99887766, -10012345")
        self.assertTrue(is_chat_allowed("99887766", cfg))
        self.assertTrue(is_chat_allowed("-10012345", cfg))
        self.assertFalse(is_chat_allowed("11111111", cfg))

        calls = []
        res = handle_telegram_update(
            {"message": {"chat": {"id": 11111111}, "text": "/status"}},
            cfg,
            api_call=lambda m, p: calls.append((m, p)) or {"ok": True},
        )
        self.assertTrue(res.get("denied"))
        self.assertEqual(calls, [])

    def test_tg_bot_pending_push_and_inline_approve_reject_ignore_callbacks(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "data.db")
            cfg = self._base_cfg()

            # 1) 入队 3 条待审条目
            items = []
            for idx, title in enumerate(("沙丘2 2024 4K", "三体 S01E01 1080p", "不喜欢的剧 S01E01 1080p"), start=1):
                enq = enqueue_screening_item(
                    {
                        "title": title,
                        "link_url": f"https://115.com/s/sw90000000{idx}",
                        "link_type": "115share",
                        "source_name": "聚影测试站",
                        "tmdb_id": 7000 + idx,
                    },
                    cfg=cfg,
                    force_manual=True,
                    use_ai=False,
                    use_tmdb=False,
                    db_path=db_path,
                )
                items.append(enq["item"])

            # 2) 推送卡片给白名单会话
            pushed = []
            sent_cnt = push_screening_pending_to_telegram(
                items[0],
                cfg=cfg,
                api_call=lambda m, p: pushed.append((m, p)) or {"ok": True},
            )
            self.assertEqual(sent_cnt, 1)
            self.assertEqual(pushed[0][0], "sendMessage")
            self.assertIn("reply_markup", pushed[0][1])

            # 3) 注入工具并模拟点击「批准」「跳过」「不再接收」
            submitted_ids = []

            def fake_submit(item, _cfg):
                submitted_ids.append(item["id"])
                return {"resource_job_id": 8801}

            tools = AgentTools(cfg=cfg, db_path=db_path, submit_fn=fake_submit)

            # 批准第 1 条
            api_log = []
            r1 = handle_telegram_update(
                {
                    "callback_query": {
                        "id": "cb-1",
                        "data": f"scr:approve:{items[0]['id']}",
                        "message": {
                            "message_id": 101,
                            "chat": {"id": 99887766},
                            "text": "待审卡片 #1",
                        },
                    }
                },
                cfg,
                tools=tools,
                api_call=lambda m, p: api_log.append((m, p)) or {"ok": True},
            )
            self.assertTrue(r1["handled"])
            self.assertEqual(submitted_ids, [items[0]["id"]])
            # 必须编辑原消息清除按钮，防止重复点击
            edit_calls = [p for m, p in api_log if m == "editMessageText"]
            self.assertEqual(len(edit_calls), 1)
            self.assertEqual(edit_calls[0]["reply_markup"]["inline_keyboard"], [])
            self.assertEqual(get_screening_item(items[0]["id"], db_path=db_path)["checkpoint_stage"], "submitted")

            # 跳过第 2 条
            r2 = handle_telegram_update(
                {
                    "callback_query": {
                        "id": "cb-2",
                        "data": f"scr:reject:{items[1]['id']}",
                        "message": {"message_id": 102, "chat": {"id": 99887766}, "text": "待审卡片 #2"},
                    }
                },
                cfg,
                tools=tools,
                api_call=lambda m, p: {"ok": True},
            )
            self.assertTrue(r2["handled"])
            self.assertEqual(get_screening_item(items[1]["id"], db_path=db_path)["decision"], "rejected")

            # 不再接收第 3 条
            r3 = handle_telegram_update(
                {
                    "callback_query": {
                        "id": "cb-3",
                        "data": f"scr:ignore:{items[2]['id']}",
                        "message": {"message_id": 103, "chat": {"id": 99887766}, "text": "待审卡片 #3"},
                    }
                },
                cfg,
                tools=tools,
                api_call=lambda m, p: {"ok": True},
            )
            self.assertTrue(r3["handled"])
            self.assertTrue(is_work_ignored(tmdb_id=7003, db_path=db_path))

    def test_tg_bot_commands_status_pending_missing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "strm"
            tv_dir = root / "测试剧集 (2025) [tmdbid-88001]" / "Season 1"
            tv_dir.mkdir(parents=True)
            (tv_dir / "测试剧集 S01E01.mkv.strm").write_text("http://localhost/1", encoding="utf-8")
            db_path = str(Path(tmpdir) / "data.db")
            scan_local_strm_inventory([str(root)], db_path=db_path)

            cfg = self._base_cfg(
                subscription_tasks=[
                    {
                        "name": "测试剧集",
                        "enabled": True,
                        "media_type": "tv",
                        "tmdb_id": 88001,
                        "season": 1,
                        "total_episodes": 4,
                    }
                ]
            )
            tools = AgentTools(cfg=cfg, db_path=db_path)

            sent = []
            for cmd in ("/status", "/pending", "/missing"):
                r = handle_telegram_update(
                    {"message": {"chat": {"id": 99887766}, "text": cmd}},
                    cfg,
                    tools=tools,
                    api_call=lambda m, p: sent.append((m, p)) or {"ok": True},
                )
                self.assertTrue(r["handled"])
            self.assertEqual(len(sent), 3)
            self.assertIn("运行总览", sent[0][1]["text"])
            self.assertIn("E02", sent[2][1]["text"])

    def test_mcp_dual_token_auth_and_readonly_isolation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "data.db")
            cfg = self._base_cfg()

            # 1) 鉴权测试
            self.assertEqual(authenticate_mcp_bearer("Bearer mh_rw_secret_token_001", cfg)["role"], "readwrite")
            self.assertEqual(authenticate_mcp_bearer("Bearer mh_ro_secret_token_002", cfg)["role"], "readonly")
            self.assertFalse(authenticate_mcp_bearer("Bearer wrong-token", cfg)["ok"])
            self.assertEqual(authenticate_mcp_bearer("", cfg)["status_code"], 401)
            self.assertEqual(
                authenticate_mcp_bearer("Bearer mh_rw_secret_token_001", self._base_cfg(mcp_enabled=False))["status_code"],
                403,
            )

            tools = AgentTools(cfg=cfg, db_path=db_path, submit_fn=lambda item, _c: {"resource_job_id": 9911})

            # 2) 只读令牌：initialize 含反注入提示；tools/list 隐藏所有写工具；调写工具返回 403
            init_body, init_code = handle_mcp_jsonrpc(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                allow_write=False,
                tools=tools,
            )
            self.assertEqual(init_code, 200)
            self.assertIn("不可信外部数据", init_body["result"]["instructions"])

            ro_list, _ = handle_mcp_jsonrpc(
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                allow_write=False,
                tools=tools,
            )
            ro_names = {t["name"] for t in ro_list["result"]["tools"]}
            write_names = {s["name"] for s in TOOL_SPECS if s["write"]}
            self.assertTrue(ro_names.isdisjoint(write_names))
            self.assertIn("get_hub_status", ro_names)

            ro_write_body, ro_write_code = handle_mcp_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "approve_screening_item", "arguments": {"item_id": 1}},
                },
                allow_write=False,
                tools=tools,
            )
            self.assertEqual(ro_write_code, 403)
            self.assertEqual(ro_write_body["error"]["code"], -32003)

            # 3) 读写令牌：可看到全部工具，并完成入队 + 审批闭环
            rw_list, _ = handle_mcp_jsonrpc(
                {"jsonrpc": "2.0", "id": 4, "method": "tools/list"},
                allow_write=True,
                tools=tools,
            )
            rw_names = {t["name"] for t in rw_list["result"]["tools"]}
            self.assertTrue(write_names.issubset(rw_names))

            enq_body, enq_code = handle_mcp_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "enqueue_screening_item",
                        "arguments": {
                            "title": "星际穿越 2014 4K",
                            "link_url": "https://115.com/s/sw888888888",
                            "link_type": "115share",
                        },
                    },
                },
                allow_write=True,
                tools=tools,
            )
            self.assertEqual(enq_code, 200)
            self.assertFalse(enq_body["result"]["isError"])
            item_id = enq_body["result"]["structuredContent"]["item"]["id"]

            app_body, app_code = handle_mcp_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {"name": "approve_screening_item", "arguments": {"item_id": item_id}},
                },
                allow_write=True,
                tools=tools,
            )
            self.assertEqual(app_code, 200)
            self.assertTrue(app_body["result"]["structuredContent"]["ok"])

    def test_mcp_http_route_bypasses_web_session_and_enforces_bearer(self):
        class _FakeReq:
            def __init__(self, payload=None, headers=None):
                self._payload = payload
                self.headers = {k.lower(): v for k, v in (headers or {}).items()}

            async def json(self):
                return self._payload

        # 确认 /mcp 已挂载且不绑定 Web 登录态依赖 require_auth
        mcp_routes = [r for r in app.routes if getattr(r, "path", "") == "/mcp"]
        self.assertTrue(mcp_routes)
        for route in mcp_routes:
            dep_calls = [getattr(d, "dependency", None) for d in getattr(route, "dependencies", [])]
            self.assertNotIn(core.require_auth, dep_calls)

        cfg = self._base_cfg()
        with mock.patch("app.routes.mcp.get_config", return_value=cfg):
            # 无令牌 -> 401
            r401 = asyncio.run(mcp_rpc_endpoint(_FakeReq({"jsonrpc": "2.0", "id": 1, "method": "ping"})))
            self.assertEqual(r401.status_code, 401)

            # 只读令牌 -> ping 200, GET /mcp 返回 role=readonly
            headers = {"Authorization": "Bearer mh_ro_secret_token_002"}
            r_ping = asyncio.run(
                mcp_rpc_endpoint(_FakeReq({"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=headers))
            )
            self.assertEqual(r_ping.status_code, 200)
            self.assertEqual(json.loads(r_ping.body.decode("utf-8"))["result"], {})

            r_info = asyncio.run(mcp_info_endpoint(_FakeReq(headers=headers)))
            self.assertEqual(r_info.status_code, 200)
            self.assertEqual(json.loads(r_info.body.decode("utf-8"))["role"], "readonly")

            # 只读令牌调写工具 -> 403
            r_forbid = asyncio.run(
                mcp_rpc_endpoint(
                    _FakeReq(
                        {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "tools/call",
                            "params": {"name": "ignore_work", "arguments": {"title": "测试"}},
                        },
                        headers=headers,
                    )
                )
            )
            self.assertEqual(r_forbid.status_code, 403)

    def test_phase5_secrets_masked_and_preserved_on_blank_save(self):
        existing = self._base_cfg()
        masked = build_public_settings_payload(existing)
        for key in ("tg_bot_token", "mcp_token", "mcp_readonly_token"):
            self.assertEqual(masked[key], "")
            self.assertTrue(masked["sensitive_configured"][key])

        merged = merge_settings_preserve_sensitive(
            existing,
            {
                "tg_bot_token": "",
                "mcp_token": "",
                "mcp_readonly_token": "",
                "tg_bot_allowed_chat_ids": "12345",
            },
        )
        self.assertEqual(merged["tg_bot_token"], "123456:TEST_BOT_TOKEN")
        self.assertEqual(merged["mcp_token"], "mh_rw_secret_token_001")
        self.assertEqual(merged["mcp_readonly_token"], "mh_ro_secret_token_002")
        self.assertEqual(merged["tg_bot_allowed_chat_ids"], "12345")


if __name__ == "__main__":
    unittest.main()
