import tempfile
import unittest
from pathlib import Path

from app import core
from app.services.local_strm_inventory import scan_local_strm_inventory
from app.services.screening_queue import (
    build_screening_idempotency_key,
    count_pending_screening,
    edit_screening_item,
    enqueue_screening_item,
    execute_screening_item,
    get_screening_item,
    ignore_screening_work,
    is_work_ignored,
    list_ignored_works,
    list_screening_items,
    reconcile_screening_item,
    reject_screening_item,
    remove_ignored_work,
)


class ScreeningQueueTest(unittest.TestCase):
    def test_idempotency_key_normalizes_magnet_infohash(self):
        k1 = build_screening_idempotency_key(
            "magnet:?xt=urn:btih:ABCDEF0123456789ABCDEF0123456789ABCDEF01&dn=A",
            "magnet",
            "115",
            "/接收",
        )
        k2 = build_screening_idempotency_key(
            "magnet:?xt=urn:btih:abcdef0123456789abcdef0123456789abcdef01&tr=udp://t",
            "magnet",
            "115",
            "接收/",
        )
        self.assertEqual(k1, k2)

    def test_enqueue_edit_approve_and_idempotent_skip(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "data.db")
            cfg = core.normalize_config({"screening_auto_approve": False})

            res1 = enqueue_screening_item(
                {
                    "title": "沙丘2 (2024) 2160p HDR 中字",
                    "link_url": "https://115cdn.com/s/sw111111111",
                    "link_type": "115share",
                    "receive_code": "ab12",
                    "source_name": "站点:聚影",
                },
                cfg=cfg,
                use_ai=False,
                use_tmdb=False,
                db_path=db_path,
            )
            self.assertTrue(res1["created"])
            item_id = res1["item"]["id"]
            self.assertEqual(res1["item"]["decision"], "pending")
            self.assertEqual(count_pending_screening(db_path=db_path), 1)

            # 幂等重复入队不会产生第二条
            res_dup = enqueue_screening_item(
                {
                    "title": "沙丘2 重复",
                    "link_url": "https://115cdn.com/s/sw111111111",
                    "link_type": "115share",
                },
                cfg=cfg,
                use_ai=False,
                use_tmdb=False,
                db_path=db_path,
            )
            self.assertFalse(res_dup["created"])
            self.assertEqual(res_dup["item"]["id"], item_id)

            # 修正片名与保存目录
            edited = edit_screening_item(
                item_id,
                {"title": "沙丘2", "tmdb_id": 693134, "target_savepath": "/电影/科幻"},
                db_path=db_path,
            )
            self.assertEqual(edited["tmdb_id"], 693134)
            self.assertEqual(edited["target_savepath"], "/电影/科幻")

            # 批准提交 -> 写检查点并进入 submitted
            submit_calls = []

            def fake_submitter(item, c):
                submit_calls.append(item["id"])
                return {"resource_job_id": 99, "status": "submitted"}

            exec1 = execute_screening_item(item_id, cfg=cfg, submitter=fake_submitter, db_path=db_path)
            self.assertTrue(exec1["ok"])
            self.assertEqual(exec1["checkpoint_stage"], "submitted")
            self.assertEqual(exec1["item"]["resource_job_id"], 99)
            self.assertEqual(len(submit_calls), 1)

            # 再次批准同一条目 -> 幂等跳过，绝不二次提交
            exec2 = execute_screening_item(item_id, cfg=cfg, submitter=fake_submitter, db_path=db_path)
            self.assertTrue(exec2["idempotent_skip"])
            self.assertEqual(len(submit_calls), 1)

    def test_timeout_transitions_to_reconciling_and_readonly_reconcile(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "data.db")
            cfg = core.normalize_config({})
            res = enqueue_screening_item(
                {
                    "title": "测试电影 2025 1080p",
                    "link_url": "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
                    "link_type": "magnet",
                },
                cfg=cfg,
                use_ai=False,
                use_tmdb=False,
                db_path=db_path,
            )
            item_id = res["item"]["id"]

            def timeout_submitter(item, c):
                raise TimeoutError("115 API timed out after write")

            exec_res = execute_screening_item(item_id, cfg=cfg, submitter=timeout_submitter, db_path=db_path)
            self.assertFalse(exec_res["ok"])
            self.assertEqual(exec_res["checkpoint_stage"], "reconciling")

            # 处于 reconciling 时直接再调 execute 会被幂等护栏拦住，防止盲目重发写请求
            blocked = execute_screening_item(item_id, cfg=cfg, submitter=timeout_submitter, db_path=db_path)
            self.assertTrue(blocked["idempotent_skip"])

            # 场景 A：只读核验未发现 115 任务 -> 回退 queued 允许安全重试
            rec_miss = reconcile_screening_item(
                item_id,
                cfg=cfg,
                verifier=lambda item, c: {"found": False, "completed": False},
                db_path=db_path,
            )
            self.assertTrue(rec_miss["can_retry"])
            self.assertEqual(rec_miss["checkpoint_stage"], "queued")

            # 场景 B：只读核验发现实际已在 115 完成 -> 直接置 completed
            rec_hit = reconcile_screening_item(
                item_id,
                cfg=cfg,
                verifier=lambda item, c: {"found": True, "completed": True, "resource_job_id": 77},
                db_path=db_path,
            )
            self.assertEqual(rec_hit["checkpoint_stage"], "completed")
            self.assertEqual(rec_hit["item"]["resource_job_id"], 77)

    def test_ignore_work_blocks_future_enqueue_and_restores(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "data.db")
            cfg = core.normalize_config({})
            res = enqueue_screening_item(
                {
                    "title": "不想看的剧 S01E01 1080p",
                    "link_url": "https://115.com/s/sw222222222",
                    "link_type": "115share",
                    "tmdb_id": 55555,
                },
                cfg=cfg,
                use_ai=False,
                use_tmdb=False,
                db_path=db_path,
            )
            item_id = res["item"]["id"]
            ig = ignore_screening_work(item_id, reason="弃剧", db_path=db_path)
            work_id = ig["ignored_work"]["id"]
            self.assertTrue(is_work_ignored(tmdb_id=55555, db_path=db_path))

            # 同作品新集自动跳过
            skipped = enqueue_screening_item(
                {
                    "title": "不想看的剧 S01E02 1080p",
                    "link_url": "https://115.com/s/sw333333333",
                    "link_type": "115share",
                    "tmdb_id": 55555,
                },
                cfg=cfg,
                use_ai=False,
                use_tmdb=False,
                db_path=db_path,
            )
            self.assertTrue(skipped["skipped"])

            # 恢复不再接收后即可正常入队
            self.assertTrue(remove_ignored_work(work_id, db_path=db_path))
            self.assertFalse(is_work_ignored(tmdb_id=55555, db_path=db_path))
            self.assertEqual(list_ignored_works(db_path=db_path), [])

    def test_local_strm_inventory_skips_already_owned_movie(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "strm"
            db_path = str(Path(tmpdir) / "data.db")
            m_dir = root / "沙丘2 (2024) [tmdbid-693134]"
            m_dir.mkdir(parents=True)
            (m_dir / "沙丘2.mkv.strm").write_text("http://localhost/strm/1", encoding="utf-8")
            scan_local_strm_inventory([str(root)], db_path=db_path)

            res = enqueue_screening_item(
                {
                    "title": "沙丘2 2024 4K",
                    "link_url": "https://115.com/s/sw444444444",
                    "link_type": "115share",
                    "tmdb_id": 693134,
                },
                cfg=core.normalize_config({}),
                use_ai=False,
                use_tmdb=False,
                db_path=db_path,
            )
            self.assertTrue(res["skipped"])
            self.assertIn("本地 STRM 库存", res["reason"])


if __name__ == "__main__":
    unittest.main()
