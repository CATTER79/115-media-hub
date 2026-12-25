import unittest

from app import core
from app.services.resource_ai_parser import (
    clear_resource_ai_parse_cache,
    evaluate_quality_gate,
    filter_items_by_quality_gate,
    parse_resource_by_rules,
    parse_resource_candidate,
    scrub_text_for_ai,
)


class ResourceAiParserTest(unittest.TestCase):
    def setUp(self):
        clear_resource_ai_parse_cache()

    def test_scrub_strips_links_and_receive_codes(self):
        raw = "沙丘2 4K https://115cdn.com/s/sw12345 提取码: abcd magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
        cleaned = scrub_text_for_ai(raw)
        self.assertNotIn("115cdn.com", cleaned)
        self.assertNotIn("abcd", cleaned)
        self.assertNotIn("urn:btih:", cleaned)
        self.assertIn("沙丘2", cleaned)

    def test_rules_parse_tv_episode_range_and_release_tags(self):
        parsed = parse_resource_by_rules(
            "【高清发布】庆余年.2024.S02E05-E08.2160p.DV.HDR.简繁中字.WEB-DL-TestGrp"
        )
        self.assertTrue(parsed["is_media"])
        self.assertFalse(parsed["is_cam"])
        self.assertEqual(parsed["media_type"], "tv")
        self.assertEqual(parsed["season"], 2)
        self.assertEqual(parsed["episodes"], [5, 6, 7, 8])
        self.assertEqual(parsed["year"], 2024)
        self.assertEqual(parsed["resolution"], "2160p")
        self.assertIn("DV", parsed["hdr"])
        self.assertEqual(parsed["subtitle"], "中字")

    def test_quality_gate_rejects_cam_ads_and_custom_keywords(self):
        cfg = core.normalize_config(
            {
                "quality_gate_reject_cam": True,
                "quality_gate_min_resolution": "1080p",
                "quality_gate_require_cn_sub": True,
                "quality_gate_block_keywords": "预告片\n试看版",
            }
        )
        cam_parsed = parse_resource_by_rules("新片.2026.HDTS.抢先版.1080p.中字")
        self.assertTrue(evaluate_quality_gate(cam_parsed, cfg)["rejected"])

        ad_parsed = parse_resource_by_rules("更多无水印高品质资源请访问 www.example.com")
        self.assertTrue(evaluate_quality_gate(ad_parsed, cfg)["rejected"])

        low_res = parse_resource_by_rules("好电影 2025 720p 中字")
        self.assertTrue(evaluate_quality_gate(low_res, cfg)["rejected"])

        no_sub = parse_resource_by_rules("Dune.Part.Two.2024.2160p.BluRay")
        self.assertTrue(evaluate_quality_gate(no_sub, cfg)["rejected"])

        blocked_kw = parse_resource_by_rules("沙丘2 2024 4K 中字 预告片")
        self.assertTrue(evaluate_quality_gate(blocked_kw, cfg)["rejected"])

        good = parse_resource_by_rules("沙丘2 (2024) 2160p HDR 中字")
        self.assertTrue(evaluate_quality_gate(good, cfg)["passed"])

    def test_ai_dual_engine_enriches_and_tmdb_caps_unmatched_confidence(self):
        cfg = core.normalize_config({"resource_ai_parse_enabled": True, "tmdb_enabled": True, "tmdb_api_key": "k"})

        def fake_ai(runtime, messages):
            # 确保发送给 LLM 的内容已剥离外链
            self.assertNotIn("115cdn.com", messages[1]["content"])
            return (
                {
                    "is_media": True,
                    "is_ad": False,
                    "is_cam": False,
                    "title": "凡人修仙传",
                    "year": 2020,
                    "media_type": "tv",
                    "season": 1,
                    "episodes": [125],
                    "resolution": "2160p",
                    "subtitle": "中字",
                    "confidence": 82,
                    "reason": "AI 解析出剧名与第 125 集",
                },
                "",
                {"prompt_tokens": 50, "completion_tokens": 30, "total_tokens": 80},
            )

        # 1) TMDB 命中 -> 提升置信度
        res_matched = parse_resource_candidate(
            "杂乱发布名 FRXXZ 125",
            raw_text="https://115cdn.com/s/sw12345 提取码: 9999",
            cfg=cfg,
            use_ai=True,
            ai_caller=fake_ai,
            tmdb_lookup=lambda c, t, y, m: {
                "matched": True,
                "tmdb_id": 106449,
                "title": "凡人修仙传",
                "year": 2020,
                "media_type": "tv",
                "poster_path": "/p.jpg",
            },
        )
        self.assertEqual(res_matched["parser_engine"], "ai+rules")
        self.assertEqual(res_matched["tmdb_id"], 106449)
        self.assertGreaterEqual(res_matched["confidence"], 85)
        self.assertFalse(res_matched["ai_degraded"])

        # 2) TMDB 未匹配 -> 置信度封顶 45
        res_unmatched = parse_resource_candidate(
            "冷门短片 XYZ",
            cfg=cfg,
            use_ai=True,
            ai_caller=fake_ai,
            tmdb_lookup=lambda c, t, y, m: {"matched": False},
        )
        self.assertFalse(res_unmatched["tmdb_matched"])
        self.assertLessEqual(res_unmatched["confidence"], 45)

    def test_llm_failure_degrades_gracefully_to_rules(self):
        cfg = core.normalize_config({"resource_ai_parse_enabled": True})
        res = parse_resource_candidate(
            "未知标题片段",
            cfg=cfg,
            use_ai=True,
            use_tmdb=False,
            ai_caller=lambda runtime, messages: (None, "AI 超时", {}),
        )
        self.assertTrue(res["ai_degraded"])
        self.assertEqual(res["parser_engine"], "rules")
        self.assertIn("降级", res["reason"])

    def test_filter_items_by_quality_gate(self):
        cfg = core.normalize_config({"quality_gate_reject_cam": True})
        items = [
            {"title": "沙丘2 2024 4K HDR 中字", "raw_text": ""},
            {"title": "沙丘2 2024 HDTC 抢先版", "raw_text": ""},
        ]
        kept, rejected = filter_items_by_quality_gate(items, cfg)
        self.assertEqual(len(kept), 1)
        self.assertEqual(rejected, 1)
        self.assertEqual(kept[0]["extra"]["parsed_meta"]["resolution"], "2160p")


if __name__ == "__main__":
    unittest.main()
