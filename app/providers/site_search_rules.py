"""自定义站点检索规则归一化、校验、预设模板与敏感凭据保护。"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional, Tuple


CUSTOM_SITE_ADAPTER_TYPES: Tuple[str, ...] = ("json_api", "html_list_detail")
CUSTOM_SITE_HTTP_METHODS: Tuple[str, ...] = ("GET", "POST")
CUSTOM_SITE_LINK_TYPES: Tuple[str, ...] = (
    "115share",
    "quark",
    "aliyun",
    "tianyi",
    "123pan",
    "magnet",
    "ed2k",
)

CUSTOM_SITE_DEFAULT_TIMEOUT_SECONDS = 12
CUSTOM_SITE_MIN_TIMEOUT_SECONDS = 3
CUSTOM_SITE_MAX_TIMEOUT_SECONDS = 30
CUSTOM_SITE_DEFAULT_RATE_LIMIT_MS = 800
CUSTOM_SITE_MAX_RATE_LIMIT_MS = 10000
CUSTOM_SITE_DEFAULT_PRIORITY = 100
CUSTOM_SITE_DEFAULT_MAX_RESULTS = 30
CUSTOM_SITE_DEFAULT_MAX_DETAIL_FETCH = 8

CUSTOM_SITE_PRESETS: Dict[str, Dict[str, Any]] = {
    "juying_like_json": {
        "name": "网盘聚合站（聚影类 JSON API）",
        "adapter_type": "json_api",
        "base_url": "https://example.com",
        "search_path": "/api/search?q={keyword}&page={page}",
        "method": "GET",
        "post_body_template": "",
        "use_proxy": False,
        "timeout_seconds": 12,
        "rate_limit_ms": 800,
        "priority": 120,
        "max_results": 30,
        "max_detail_fetch": 0,
        "link_types": ["115share", "quark", "aliyun"],
        "rules": {
            "items_path": "data.list",
            "title_field": "title",
            "link_field": "url",
            "code_field": "pwd",
            "size_field": "size",
            "date_field": "updated_at",
            "detail_url_field": "detail_url",
            "raw_text_field": "",
        },
    },
    "seedhub_like_html": {
        "name": "磁力与网盘混合站（SeedHub 类 HTML 列表/详情）",
        "adapter_type": "html_list_detail",
        "base_url": "https://example.com",
        "search_path": "/s/{keyword}/",
        "method": "GET",
        "post_body_template": "",
        "use_proxy": False,
        "timeout_seconds": 12,
        "rate_limit_ms": 1000,
        "priority": 90,
        "max_results": 30,
        "max_detail_fetch": 8,
        "link_types": ["115share", "quark", "magnet", "ed2k"],
        "rules": {
            "list_selector": "ul.cover-list li, .movie-list .item, article",
            "item_title_selector": "a, h2, h3, .title",
            "item_href_selector": "a",
            "detail_link_selector": "",
            "link_regex": "",
            "code_regex": r"(?:提取码|访问码|密码)[：:\s]*([A-Za-z0-9]{4,8})",
            "size_regex": r"(\d+(?:\.\d+)?\s*(?:TB|GB|MB|GiB|MiB))",
        },
    },
}


def _normalize_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on", "y"):
        return True
    if text in ("0", "false", "no", "off", "n", ""):
        return False
    return default


def _clamp_int(value: Any, fallback: int, min_val: int, max_val: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = fallback
    return max(min_val, min(max_val, parsed))


def normalize_site_base_url(value: Any) -> str:
    raw = str(value or "").strip().rstrip("/")
    if not raw:
        return ""
    if not raw.lower().startswith(("http://", "https://")):
        raw = f"https://{raw}"
    return raw.rstrip("/")


def normalize_site_id(value: Any, fallback_seed: str = "") -> str:
    raw = str(value or "").strip().lower()
    cleaned = re.sub(r"[^a-z0-9_-]+", "_", raw).strip("_-")
    if cleaned:
        return cleaned[:48]
    digest = hashlib.sha1((fallback_seed or "site").encode("utf-8")).hexdigest()[:8]
    return f"site_{digest}"


def normalize_site_link_types(value: Any) -> List[str]:
    if isinstance(value, str):
        tokens = [t.strip().lower() for t in re.split(r"[,，\s]+", value) if t.strip()]
    elif isinstance(value, (list, tuple, set)):
        tokens = [str(t or "").strip().lower() for t in value if str(t or "").strip()]
    else:
        tokens = []
    aliases = {
        "115": "115share",
        "115share": "115share",
        "quark": "quark",
        "aliyun": "aliyun",
        "alipan": "aliyun",
        "tianyi": "tianyi",
        "123": "123pan",
        "123pan": "123pan",
        "magnet": "magnet",
        "ed2k": "ed2k",
    }
    allowed = set(CUSTOM_SITE_LINK_TYPES)
    result: List[str] = []
    seen = set()
    for token in tokens:
        mapped = aliases.get(token, token)
        if mapped in allowed and mapped not in seen:
            seen.add(mapped)
            result.append(mapped)
    return result


def normalize_site_headers(value: Any) -> Dict[str, str]:
    if not isinstance(value, dict):
        return {}
    result: Dict[str, str] = {}
    for k, v in value.items():
        key = str(k or "").strip()
        val = str(v or "").strip()
        if not key or not val:
            continue
        if key.lower() in ("cookie", "authorization"):
            # 凭据应放在 cookie / auth_header 字段，避免进入普通配置回显
            continue
        result[key[:64]] = val[:512]
    return result


def normalize_site_rules(raw_rules: Any, adapter_type: str) -> Dict[str, str]:
    source = raw_rules if isinstance(raw_rules, dict) else {}
    if adapter_type == "json_api":
        return {
            "items_path": str(source.get("items_path", "") or "").strip(),
            "title_field": str(source.get("title_field", "title") or "title").strip(),
            "link_field": str(source.get("link_field", "url") or "url").strip(),
            "code_field": str(source.get("code_field", "") or "").strip(),
            "size_field": str(source.get("size_field", "") or "").strip(),
            "date_field": str(source.get("date_field", "") or "").strip(),
            "detail_url_field": str(source.get("detail_url_field", "") or "").strip(),
            "raw_text_field": str(source.get("raw_text_field", "") or "").strip(),
        }
    return {
        "list_selector": str(source.get("list_selector", "") or "").strip(),
        "item_title_selector": str(source.get("item_title_selector", "") or "").strip(),
        "item_href_selector": str(source.get("item_href_selector", "") or "").strip(),
        "detail_link_selector": str(source.get("detail_link_selector", "") or "").strip(),
        "link_regex": str(source.get("link_regex", "") or "").strip(),
        "code_regex": str(source.get("code_regex", "") or "").strip(),
        "size_regex": str(source.get("size_regex", "") or "").strip(),
    }


def normalize_custom_search_site(raw: Any, index: int = 0) -> Dict[str, Any]:
    source = raw if isinstance(raw, dict) else {}
    name = str(source.get("name", "") or "").strip()[:80]
    base_url = normalize_site_base_url(source.get("base_url", ""))
    adapter_type = str(source.get("adapter_type", "html_list_detail") or "html_list_detail").strip().lower()
    if adapter_type not in CUSTOM_SITE_ADAPTER_TYPES:
        adapter_type = "html_list_detail"
    method = str(source.get("method", "GET") or "GET").strip().upper()
    if method not in CUSTOM_SITE_HTTP_METHODS:
        method = "GET"
    site_id = normalize_site_id(
        source.get("id", ""),
        fallback_seed=f"{name}|{base_url}|{index}",
    )
    search_path = str(source.get("search_path", "") or "").strip()
    if search_path and not search_path.startswith(("http://", "https://", "/")):
        search_path = "/" + search_path
    return {
        "id": site_id,
        "name": name or site_id,
        "enabled": _normalize_bool(source.get("enabled", True), default=True),
        "adapter_type": adapter_type,
        "base_url": base_url,
        "search_path": search_path,
        "method": method,
        "post_body_template": str(source.get("post_body_template", "") or "").strip(),
        "use_proxy": _normalize_bool(source.get("use_proxy", False), default=False),
        "timeout_seconds": _clamp_int(
            source.get("timeout_seconds", CUSTOM_SITE_DEFAULT_TIMEOUT_SECONDS),
            CUSTOM_SITE_DEFAULT_TIMEOUT_SECONDS,
            CUSTOM_SITE_MIN_TIMEOUT_SECONDS,
            CUSTOM_SITE_MAX_TIMEOUT_SECONDS,
        ),
        "rate_limit_ms": _clamp_int(
            source.get("rate_limit_ms", CUSTOM_SITE_DEFAULT_RATE_LIMIT_MS),
            CUSTOM_SITE_DEFAULT_RATE_LIMIT_MS,
            0,
            CUSTOM_SITE_MAX_RATE_LIMIT_MS,
        ),
        "priority": _clamp_int(
            source.get("priority", CUSTOM_SITE_DEFAULT_PRIORITY),
            CUSTOM_SITE_DEFAULT_PRIORITY,
            0,
            1000,
        ),
        "max_results": _clamp_int(
            source.get("max_results", CUSTOM_SITE_DEFAULT_MAX_RESULTS),
            CUSTOM_SITE_DEFAULT_MAX_RESULTS,
            1,
            100,
        ),
        "max_detail_fetch": _clamp_int(
            source.get("max_detail_fetch", CUSTOM_SITE_DEFAULT_MAX_DETAIL_FETCH),
            CUSTOM_SITE_DEFAULT_MAX_DETAIL_FETCH,
            0,
            20,
        ),
        "link_types": normalize_site_link_types(source.get("link_types", [])),
        "cookie": str(source.get("cookie", "") or "").strip(),
        "auth_header": str(source.get("auth_header", "") or "").strip(),
        "headers": normalize_site_headers(source.get("headers", {})),
        "rules": normalize_site_rules(source.get("rules", {}), adapter_type),
    }


def normalize_custom_search_sites(raw_sites: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw_sites, list):
        return []
    result: List[Dict[str, Any]] = []
    seen_ids = set()
    for idx, item in enumerate(raw_sites):
        if not isinstance(item, dict):
            continue
        site = normalize_custom_search_site(item, index=idx)
        if not site["base_url"] and not site["search_path"]:
            continue
        if site["id"] in seen_ids:
            suffix = 2
            while f"{site['id']}_{suffix}" in seen_ids:
                suffix += 1
            site["id"] = f"{site['id']}_{suffix}"
        seen_ids.add(site["id"])
        result.append(site)
    return result


def validate_custom_search_site(site: Dict[str, Any]) -> List[str]:
    errors: List[str] = []
    if not isinstance(site, dict):
        return ["站点配置必须是对象"]
    name = str(site.get("name", "") or "").strip()
    if not name:
        errors.append("站点名称不能为空")
    base_url = str(site.get("base_url", "") or "").strip()
    search_path = str(site.get("search_path", "") or "").strip()
    if not base_url and not search_path.lower().startswith(("http://", "https://")):
        errors.append("站点基础地址（base_url）不能为空")
    if base_url and not base_url.lower().startswith(("http://", "https://")):
        errors.append("站点基础地址必须以 http:// 或 https:// 开头")
    if not search_path:
        errors.append("搜索路径模板（search_path）不能为空")
    adapter_type = str(site.get("adapter_type", "") or "").strip().lower()
    if adapter_type not in CUSTOM_SITE_ADAPTER_TYPES:
        errors.append(f"不支持的适配器类型：{adapter_type}")
    rules = site.get("rules") if isinstance(site.get("rules"), dict) else {}
    for regex_key in ("link_regex", "code_regex", "size_regex"):
        pattern = str(rules.get(regex_key, "") or "").strip()
        if pattern:
            try:
                re.compile(pattern)
            except re.error as exc:
                errors.append(f"规则 {regex_key} 正则无效：{exc}")
    return errors


def merge_custom_search_site_secrets(existing: Any, incoming: Any) -> Any:
    """保留已保存站点的 cookie / auth_header，提交留空时不覆盖（除非显式清空）。"""
    if not isinstance(incoming, list):
        return incoming
    current = existing if isinstance(existing, list) else []
    saved_map: Dict[str, Dict[str, str]] = {}
    for item in current:
        if not isinstance(item, dict):
            continue
        sid = str(item.get("id") or "").strip()
        if sid:
            saved_map[sid] = {
                "cookie": str(item.get("cookie") or ""),
                "auth_header": str(item.get("auth_header") or ""),
            }
    merged: List[Dict[str, Any]] = []
    for item in incoming:
        if not isinstance(item, dict):
            continue
        entry = dict(item)
        sid = str(entry.get("id") or "").strip()
        saved = saved_map.get(sid, {})
        clear_cookie = _normalize_bool(entry.pop("clear_cookie", False), default=False)
        clear_auth = _normalize_bool(entry.pop("clear_auth_header", False), default=False)
        if clear_cookie:
            entry["cookie"] = ""
        elif not str(entry.get("cookie") or "").strip() and saved.get("cookie"):
            entry["cookie"] = saved["cookie"]
        if clear_auth:
            entry["auth_header"] = ""
        elif not str(entry.get("auth_header") or "").strip() and saved.get("auth_header"):
            entry["auth_header"] = saved["auth_header"]
        merged.append(entry)
    return merged


def mask_custom_search_sites(sites: Any) -> List[Dict[str, Any]]:
    """下发前端前清空每个自定义站点的敏感凭据，只保留 configured 标志。"""
    if not isinstance(sites, list):
        return []
    masked: List[Dict[str, Any]] = []
    for item in sites:
        if not isinstance(item, dict):
            continue
        entry = dict(item)
        entry["cookie_configured"] = bool(str(item.get("cookie") or "").strip())
        entry["auth_header_configured"] = bool(str(item.get("auth_header") or "").strip())
        entry["cookie"] = ""
        entry["auth_header"] = ""
        masked.append(entry)
    return masked


def get_custom_site_presets() -> List[Dict[str, Any]]:
    return [
        {"key": key, **dict(preset)}
        for key, preset in CUSTOM_SITE_PRESETS.items()
    ]
