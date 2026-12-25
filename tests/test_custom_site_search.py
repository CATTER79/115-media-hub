import json
import unittest
from dataclasses import dataclass, field
from typing import Any, Dict

from app import core
from app.config_runtime import (
    build_public_settings_payload,
    merge_settings_preserve_sensitive,
    read_sensitive_setting,
)
from app.providers.site_search import (
    clear_custom_site_cache,
    parse_html_dom,
    request_custom_sites_search,
    resource_link_priority,
    select_nodes,
    test_custom_search_site,
)
from app.providers.site_search_rules import (
    normalize_custom_search_site,
    normalize_custom_search_sites,
    validate_custom_search_site,
)


@dataclass
class _FakeResponse:
    status_code: int = 200
    headers: Dict[str, str] = field(default_factory=dict)
    text: str = ""


class CustomSiteSearchTest(unittest.TestCase):
    def setUp(self):
        clear_custom_site_cache()

    def test_css_selector_engine(self):
        html = """
        <div id="main">
          <ul class="movie-list">
            <li class="item"><a href="/detail/1" data-id="1">沙丘2 2024 4K</a></li>
            <li class="item"><a href="/detail/2" data-id="2">流浪地球2 1080p</a></li>
          </ul>
        </div>
        """
        dom = parse_html_dom(html)
        items = select_nodes(dom, "#main ul.movie-list > li.item")
        self.assertEqual(len(items), 2)
        links = select_nodes(items[0], 'a[data-id="1"]')
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0].attrs.get("href"), "/detail/1")

    def test_json_api_site_parses_115_and_quark_with_priority(self):
        site = {
            "id": "juying_test",
            "name": "聚影测试站",
            "enabled": True,
            "adapter_type": "json_api",
            "base_url": "https://juying.example.test",
            "search_path": "/api/search?q={keyword}&page={page}",
            "priority": 120,
            "rate_limit_ms": 0,
            "rules": {
                "items_path": "data.list",
                "title_field": "title",
                "link_field": "url",
                "code_field": "pwd",
                "size_field": "size",
            },
        }
        payload = {
            "code": 0,
            "data": {
                "list": [
                    {
                        "title": "沙丘2 2024 1080p 夸克",
                        "url": "https://pan.quark.cn/s/abcd1234efgh",
                        "pwd": "1234",
                        "size": "8.2 GB",
                    },
                    {
                        "title": "沙丘2 2024 4K Remux 115",
                        "url": "https://115cdn.com/s/sw3abc12345",
                        "pwd": "wxyz",
                        "size": "42.5 GB",
                    },
                ]
            },
        }

        def fake_http(**kwargs):
            return _FakeResponse(status_code=200, text=json.dumps(payload))

        res = request_custom_sites_search(
            {"custom_search_sites": [site]},
            "沙丘2",
            provider_filter="all",
            bypass_cache=True,
            http_client=fake_http,
        )
        self.assertEqual(len(res["items"]), 2)
        # 115 分享优先级高于夸克分享
        self.assertEqual(res["items"][0]["link_type"], "115share")
        self.assertEqual(res["items"][0]["receive_code"], "wxyz")
        self.assertEqual(res["items"][1]["link_type"], "quark")
        self.assertGreater(res["items"][0]["extra"]["size_bytes"], res["items"][1]["extra"]["size_bytes"])

    def test_html_list_detail_site_extracts_magnet_and_share(self):
        site = {
            "id": "seedhub_test",
            "name": "SeedHub测试站",
            "enabled": True,
            "adapter_type": "html_list_detail",
            "base_url": "https://seedhub.example.test",
            "search_path": "/s/{keyword}/",
            "rate_limit_ms": 0,
            "max_detail_fetch": 5,
            "rules": {
                "list_selector": "ul.cover-list li",
                "item_title_selector": "a.title",
                "item_href_selector": "a.title",
                "detail_link_selector": ".downloads",
            },
        }
        list_html = """
        <ul class="cover-list">
          <li><a class="title" href="/movies/101/">沙丘2 (2024) 2160p</a></li>
        </ul>
        """
        detail_html = """
        <div class="downloads">
          <a href="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=Dune2">4K 磁力 22.4 GB</a>
          <p>115网盘: https://115.com/s/sw9xyz88888 提取码: ab12</p>
        </div>
        """

        def fake_http(**kwargs):
            url = kwargs["url"]
            if "/movies/101/" in url:
                return _FakeResponse(status_code=200, text=detail_html)
            return _FakeResponse(status_code=200, text=list_html)

        # 不开启磁力兜底时过滤 115 只保留 115share
        res_115_only = request_custom_sites_search(
            {"custom_search_sites": [site]},
            "沙丘2",
            provider_filter="115",
            include_magnet_for_115=False,
            bypass_cache=True,
            http_client=fake_http,
        )
        self.assertEqual([i["link_type"] for i in res_115_only["items"]], ["115share"])

        # 开启磁力兜底（无需 PanSou）时同时带回 115share 与 magnet，且 115share 排在前面
        res_with_magnet = request_custom_sites_search(
            {"custom_search_sites": [site]},
            "沙丘2",
            provider_filter="115",
            include_magnet_for_115=True,
            bypass_cache=True,
            http_client=fake_http,
        )
        self.assertEqual([i["link_type"] for i in res_with_magnet["items"]], ["115share", "magnet"])

    def test_challenge_detection_returns_browser_fallback_without_bypass(self):
        site = {
            "id": "cf_site",
            "name": "带盾测试站",
            "adapter_type": "html_list_detail",
            "base_url": "https://cf.example.test",
            "search_path": "/s/{keyword}/",
            "rate_limit_ms": 0,
        }

        def fake_http(**kwargs):
            return _FakeResponse(
                status_code=403,
                headers={"cf-mitigated": "challenge"},
                text="<html><title>Just a moment...</title></html>",
            )

        res = test_custom_search_site({}, site, keyword="沙丘2", http_client=fake_http)
        self.assertFalse(res["ok"])
        self.assertTrue(res["challenge_detected"])
        self.assertIn("cf.example.test", res["browser_url"])

    def test_secret_masking_preservation_and_reveal(self):
        existing_cfg = {
            "custom_search_sites": [
                normalize_custom_search_site(
                    {
                        "id": "juying",
                        "name": "聚影",
                        "base_url": "https://juying.test",
                        "search_path": "/api?q={keyword}",
                        "cookie": "sid=secret_cookie_value",
                        "auth_header": "Bearer secret_token_value",
                    }
                )
            ]
        }
        # 1) 公开配置脱敏，绝不回传明文
        public_cfg = build_public_settings_payload(existing_cfg)
        site_pub = public_cfg["custom_search_sites"][0]
        self.assertEqual(site_pub["cookie"], "")
        self.assertEqual(site_pub["auth_header"], "")
        self.assertTrue(site_pub["cookie_configured"])
        self.assertTrue(site_pub["auth_header_configured"])

        # 2) 提交空凭据时保留已保存密钥
        merged = merge_settings_preserve_sensitive(
            existing_cfg,
            {
                "custom_search_sites": [
                    {
                        "id": "juying",
                        "name": "聚影改名",
                        "base_url": "https://juying.test",
                        "search_path": "/api?q={keyword}",
                        "cookie": "",
                        "auth_header": "",
                    }
                ]
            },
        )
        self.assertEqual(merged["custom_search_sites"][0]["cookie"], "sid=secret_cookie_value")
        self.assertEqual(merged["custom_search_sites"][0]["auth_header"], "Bearer secret_token_value")

        # 3) 受鉴权接口按 site_id 可回显
        self.assertEqual(
            read_sensitive_setting(existing_cfg, "custom_site_cookie", site_id="juying"),
            "sid=secret_cookie_value",
        )
        self.assertEqual(
            read_sensitive_setting(existing_cfg, "custom_site_auth_header", site_id="juying"),
            "Bearer secret_token_value",
        )

    def test_search_source_normalization_and_priority_order(self):
        self.assertEqual(core.normalize_resource_search_source("sites"), "sites")
        self.assertEqual(core.normalize_resource_search_source("自定义站点"), "sites")
        self.assertEqual(core.normalize_resource_search_source("all"), "all")
        self.assertEqual(core.normalize_resource_search_source("全部聚合"), "all")
        self.assertEqual(core.normalize_resource_search_source("pansou"), "pansou")
        self.assertEqual(core.normalize_resource_search_source("tg"), "tg")
        self.assertGreater(resource_link_priority("115share"), resource_link_priority("quark"))
        self.assertGreater(resource_link_priority("quark"), resource_link_priority("magnet"))

    def test_validation_rejects_bad_regex_or_missing_url(self):
        errs = validate_custom_search_site({"name": "", "base_url": "", "search_path": "", "adapter_type": "json_api"})
        self.assertTrue(len(errs) >= 2)
        errs2 = validate_custom_search_site(
            {
                "name": "bad",
                "base_url": "https://a.test",
                "search_path": "/s/{keyword}",
                "adapter_type": "html_list_detail",
                "rules": {"link_regex": "[unclosed"},
            }
        )
        self.assertTrue(any("正则无效" in e for e in errs2))


if __name__ == "__main__":
    unittest.main()
