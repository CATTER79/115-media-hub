"""自定义站点检索引擎（原生支持 JSON API 型网盘聚合站与 HTML 列表/详情型磁力混合站）。

核心能力：
- 零额外三方依赖：基于标准库 ``html.parser`` 实现轻量 DOM 与 CSS 选择器；
- 站点级限频（``rate_limit_ms``）与 TTL 结果缓存，降低对目标站点压力；
- 遇 403/429/503 或人机校验页绝不尝试绕过，直接返回 ``challenge_detected`` 与浏览器直达 URL，
  引导配合 115hub 油猴脚本一键推接收夹；
- 统一产出与 ``pansou.py`` 兼容的资源字典结构，无缝融入资源中心与影视订阅链路。
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import html as html_lib
import json
import os
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import requests

from ..resource_identity import dedupe_resource_item_dicts
from ..resource_linking import (
    apply_share_receive_code_to_url,
    detect_resource_link_type,
    guess_resource_quality,
    normalize_receive_code,
    parse_115_share_payload,
    parse_quark_share_payload,
    pick_resource_title,
)
from .discovery_base import DiscoveryProvider, DiscoveryResult
from .site_search_rules import (
    merge_custom_search_site_secrets,
    normalize_custom_search_site,
    normalize_custom_search_sites,
    validate_custom_search_site,
)


CUSTOM_SITE_CACHE_TTL_SECONDS = max(
    0,
    min(3600, int(os.environ.get("CUSTOM_SITE_CACHE_TTL_SECONDS", 600) or 600)),
)
CUSTOM_SITE_CACHE_MAX_ENTRIES = 500
CUSTOM_SITE_DEFAULT_LIMIT = 80
CUSTOM_SITE_MAX_WORKERS = 4

_CACHE_LOCK = threading.Lock()
_SITE_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}

_RATE_LOCK = threading.Lock()
_SITE_LAST_REQUEST_AT: Dict[str, float] = {}

_DEFAULT_LINK_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"magnet:\?xt=urn:btih:[A-Za-z0-9]{32,40}[^\s\"'<>]*", re.IGNORECASE),
    re.compile(r"ed2k://\|file\|[^\s\"'<>]+", re.IGNORECASE),
    re.compile(r"https?://(?:115\.com|115cdn\.com|anxia\.com)/s/[A-Za-z0-9]+[^\s\"'<>]*", re.IGNORECASE),
    re.compile(r"https?://pan\.quark\.cn/s/[A-Za-z0-9]+[^\s\"'<>]*", re.IGNORECASE),
    re.compile(r"https?://(?:www\.)?(?:alipan\.com|aliyundrive\.com)/s/[A-Za-z0-9]+[^\s\"'<>]*", re.IGNORECASE),
    re.compile(r"https?://cloud\.189\.cn/(?:t/|web/share\?code=)[A-Za-z0-9]+[^\s\"'<>]*", re.IGNORECASE),
    re.compile(r"https?://(?:www\.)?(?:123pan\.com|123684\.com|123865\.com|123912\.com)/s/[A-Za-z0-9_-]+[^\s\"'<>]*", re.IGNORECASE),
)

_DEFAULT_CODE_PATTERN = re.compile(
    r"(?:提取码|访问码|密码|pwd|password|code)[：:=\s]*([A-Za-z0-9]{4,8})",
    re.IGNORECASE,
)
_DEFAULT_SIZE_PATTERN = re.compile(
    r"(\d+(?:\.\d+)?)\s*(TB|TiB|GB|GiB|MB|MiB|KB|KiB)",
    re.IGNORECASE,
)
_CHALLENGE_MARKERS = (
    "just a moment...",
    "cf-browser-verification",
    "challenge-platform",
    "cf-turnstile",
    "hcaptcha",
    "g-recaptcha",
    "verify you are human",
    "安全验证",
    "人机验证",
)


# ── 轻量零依赖 HTML DOM + CSS 选择器 ──────────────────────────────────────

_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})


@dataclass
class _HtmlNode:
    tag: str
    attrs: Dict[str, str] = field(default_factory=dict)
    parent: Optional["_HtmlNode"] = None
    children: List["_HtmlNode"] = field(default_factory=list)
    texts: List[str] = field(default_factory=list)

    def text_content(self) -> str:
        parts: List[str] = []
        if self.texts:
            parts.extend(self.texts)
        for child in self.children:
            t = child.text_content()
            if t:
                parts.append(t)
        return re.sub(r"\s+", " ", " ".join(parts)).strip()

    def iter_descendants(self) -> List["_HtmlNode"]:
        out: List[_HtmlNode] = []
        stack = list(reversed(self.children))
        while stack:
            node = stack.pop()
            out.append(node)
            if node.children:
                stack.extend(reversed(node.children))
        return out


class _MiniDOMParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _HtmlNode(tag="__root__")
        self._stack: List[_HtmlNode] = [self.root]

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]):
        tag_l = str(tag or "").lower()
        attr_map = {str(k or "").lower(): str(v or "") for k, v in attrs if k}
        node = _HtmlNode(tag=tag_l, attrs=attr_map, parent=self._stack[-1])
        self._stack[-1].children.append(node)
        if tag_l not in _VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]):
        tag_l = str(tag or "").lower()
        attr_map = {str(k or "").lower(): str(v or "") for k, v in attrs if k}
        node = _HtmlNode(tag=tag_l, attrs=attr_map, parent=self._stack[-1])
        self._stack[-1].children.append(node)

    def handle_endtag(self, tag: str):
        tag_l = str(tag or "").lower()
        for idx in range(len(self._stack) - 1, 0, -1):
            if self._stack[idx].tag == tag_l:
                del self._stack[idx:]
                break

    def handle_data(self, data: str):
        if data and self._stack:
            self._stack[-1].texts.append(data)


def parse_html_dom(html_text: str) -> _HtmlNode:
    parser = _MiniDOMParser()
    parser.feed(html_text or "")
    parser.close()
    return parser.root


_SIMPLE_SEL_TOKEN_RE = re.compile(
    r"^(?P<tag>[a-zA-Z0-9_-]+|\*)?(?P<rest>(?:#[a-zA-Z0-9_-]+|\.[a-zA-Z0-9_-]+|\[[^\]]+\])*)$"
)
_ATTR_SEL_RE = re.compile(r"\[([a-zA-Z0-9_-]+)(?:([*^$]?=)(?:\"([^\"]*)\"|'([^']*)'|([^\]]*)))?\]")


def _matches_simple_selector(node: _HtmlNode, selector: str) -> bool:
    sel = selector.strip()
    if not sel or node.tag == "__root__":
        return False
    m = _SIMPLE_SEL_TOKEN_RE.match(sel)
    if not m:
        return False
    tag = (m.group("tag") or "").lower()
    if tag and tag != "*" and node.tag != tag:
        return False
    rest = m.group("rest") or ""
    for id_match in re.finditer(r"#([a-zA-Z0-9_-]+)", rest):
        if node.attrs.get("id", "") != id_match.group(1):
            return False
    node_classes = set(node.attrs.get("class", "").split())
    for cls_match in re.finditer(r"\.([a-zA-Z0-9_-]+)", rest):
        if cls_match.group(1) not in node_classes:
            return False
    for attr_m in _ATTR_SEL_RE.finditer(rest):
        attr_name = attr_m.group(1).lower()
        op = attr_m.group(2)
        val = attr_m.group(3) if attr_m.group(3) is not None else (
            attr_m.group(4) if attr_m.group(4) is not None else (attr_m.group(5) or "")
        )
        if attr_name not in node.attrs:
            return False
        actual = node.attrs.get(attr_name, "")
        if op == "=" and actual != val:
            return False
        if op == "*=" and val not in actual:
            return False
        if op == "^=" and not actual.startswith(val):
            return False
        if op == "$=" and not actual.endswith(val):
            return False
    return True


def _tokenize_selector_chain(chain: str) -> List[Tuple[str, str]]:
    """返回 [(combinator, simple_selector), ...]；combinator 为 ' ' 或 '>'。"""
    normalized = re.sub(r"\s*>\s*", " > ", chain.strip())
    parts = [p for p in normalized.split() if p]
    tokens: List[Tuple[str, str]] = []
    pending_comb = " "
    for part in parts:
        if part == ">":
            pending_comb = ">"
        else:
            tokens.append((pending_comb, part))
            pending_comb = " "
    return tokens


def select_nodes(root: _HtmlNode, selector: str) -> List[_HtmlNode]:
    """在 DOM 子树中执行轻量 CSS 选择器查询。"""
    raw = str(selector or "").strip()
    if not raw:
        return []
    matched: List[_HtmlNode] = []
    seen_ids = set()
    for branch in [b.strip() for b in raw.split(",") if b.strip()]:
        tokens = _tokenize_selector_chain(branch)
        if not tokens:
            continue
        current_set: List[_HtmlNode] = [root]
        for idx, (comb, simple_sel) in enumerate(tokens):
            next_set: List[_HtmlNode] = []
            next_seen = set()
            for parent in current_set:
                candidates = parent.children if (comb == ">" and idx > 0) else parent.iter_descendants()
                for cand in candidates:
                    if id(cand) in next_seen:
                        continue
                    if _matches_simple_selector(cand, simple_sel):
                        next_seen.add(id(cand))
                        next_set.append(cand)
            current_set = next_set
            if not current_set:
                break
        for node in current_set:
            if id(node) not in seen_ids:
                seen_ids.add(id(node))
                matched.append(node)
    return matched


# ── 工具函数：缓存、限频、代理、优先级、反爬检测 ──────────────────────────

def clear_custom_site_cache() -> int:
    with _CACHE_LOCK:
        count = len(_SITE_CACHE)
        _SITE_CACHE.clear()
    return count


def _cache_key(site: Dict[str, Any], keyword: str) -> str:
    sig = json.dumps(
        {
            "id": site.get("id", ""),
            "base_url": site.get("base_url", ""),
            "search_path": site.get("search_path", ""),
            "adapter_type": site.get("adapter_type", ""),
            "rules": site.get("rules", {}),
            "keyword": str(keyword or "").strip().lower(),
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(sig.encode("utf-8")).hexdigest()


def _get_cached_site_result(key: str) -> Optional[Dict[str, Any]]:
    if CUSTOM_SITE_CACHE_TTL_SECONDS <= 0:
        return None
    now = time.time()
    with _CACHE_LOCK:
        entry = _SITE_CACHE.get(key)
        if not entry:
            return None
        expires_at, payload = entry
        if expires_at <= now:
            _SITE_CACHE.pop(key, None)
            return None
        return payload


def _set_cached_site_result(key: str, payload: Dict[str, Any]) -> None:
    if CUSTOM_SITE_CACHE_TTL_SECONDS <= 0:
        return
    now = time.time()
    with _CACHE_LOCK:
        if len(_SITE_CACHE) >= CUSTOM_SITE_CACHE_MAX_ENTRIES:
            expired = [k for k, (exp, _) in _SITE_CACHE.items() if exp <= now]
            for k in expired:
                _SITE_CACHE.pop(k, None)
            if len(_SITE_CACHE) >= CUSTOM_SITE_CACHE_MAX_ENTRIES:
                oldest_key = next(iter(_SITE_CACHE))
                _SITE_CACHE.pop(oldest_key, None)
        _SITE_CACHE[key] = (now + CUSTOM_SITE_CACHE_TTL_SECONDS, payload)


def _respect_site_rate_limit(site_id: str, rate_limit_ms: int) -> None:
    delay_sec = max(0.0, int(rate_limit_ms or 0) / 1000.0)
    if delay_sec <= 0:
        return
    with _RATE_LOCK:
        last_at = _SITE_LAST_REQUEST_AT.get(site_id, 0.0)
        now = time.monotonic()
        wait = delay_sec - (now - last_at)
        if wait > 0:
            time.sleep(min(wait, 10.0))
        _SITE_LAST_REQUEST_AT[site_id] = time.monotonic()


def _build_requests_proxies(cfg: Dict[str, Any], use_proxy: bool) -> Optional[Dict[str, str]]:
    if not use_proxy or not bool(cfg.get("tg_proxy_enabled", False)):
        return None
    host = str(cfg.get("tg_proxy_host", "") or "").strip()
    port = str(cfg.get("tg_proxy_port", "") or "").strip()
    protocol = str(cfg.get("tg_proxy_protocol", "http") or "http").strip().lower()
    if not host or not port:
        return None
    if protocol not in ("http", "https", "socks5", "socks5h"):
        protocol = "http"
    proxy_url = f"{protocol}://{host}:{port}"
    return {"http": proxy_url, "https": proxy_url}


def _detect_browser_challenge(status_code: int, headers: Dict[str, str], body_text: str) -> bool:
    hdr_lower = {str(k).lower(): str(v).lower() for k, v in (headers or {}).items()}
    if hdr_lower.get("cf-mitigated") == "challenge":
        return True
    sample = (body_text or "")[:8000].lower()
    if status_code in (403, 429, 503):
        if any(marker in sample for marker in _CHALLENGE_MARKERS):
            return True
        if status_code == 403 and ("cloudflare" in hdr_lower.get("server", "") or "captcha" in sample):
            return True
    if status_code == 200 and any(marker in sample for marker in ("cf-browser-verification", "cf-turnstile", "just a moment...")):
        return True
    return False


def resource_link_priority(link_type: str) -> int:
    """统一优先级：115 分享(300) > 跨盘分享(200) > 磁力/电驴(100) > 其它(50)。"""
    lt = str(link_type or "").strip().lower()
    if lt in ("115share", "115"):
        return 300
    if lt in ("quark", "aliyun", "tianyi", "123pan"):
        return 200
    if lt in ("magnet", "ed2k"):
        return 100
    return 50


def parse_size_to_bytes(size_text: Any) -> int:
    if isinstance(size_text, (int, float)) and size_text > 0:
        return int(size_text)
    text = str(size_text or "").strip()
    if not text:
        return 0
    m = _DEFAULT_SIZE_PATTERN.search(text)
    if not m:
        return 0
    num = float(m.group(1))
    unit = m.group(2).upper()
    multipliers = {
        "KB": 1024, "KIB": 1024,
        "MB": 1024 ** 2, "MIB": 1024 ** 2,
        "GB": 1024 ** 3, "GIB": 1024 ** 3,
        "TB": 1024 ** 4, "TIB": 1024 ** 4,
    }
    return int(num * multipliers.get(unit, 1))


def _resolve_dot_path(obj: Any, path: str) -> Any:
    raw = str(path or "").strip()
    if not raw:
        return obj
    cur = obj
    for part in raw.split("."):
        part = part.strip()
        if not part:
            continue
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit():
            idx = int(part)
            cur = cur[idx] if 0 <= idx < len(cur) else None
        else:
            return None
        if cur is None:
            return None
    return cur


def _format_site_url(base_url: str, path_template: str, keyword: str, page: int = 1) -> str:
    encoded_kw = urllib.parse.quote(str(keyword or "").strip())
    rendered = str(path_template or "").replace("{keyword}", encoded_kw).replace("{raw_keyword}", str(keyword or "").strip()).replace("{page}", str(page))
    if rendered.lower().startswith(("http://", "https://")):
        return rendered
    return urllib.parse.urljoin(base_url.rstrip("/") + "/", rendered.lstrip("/"))


def _build_site_headers(site: Dict[str, Any]) -> Dict[str, str]:
    headers: Dict[str, str] = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/html, */*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if site.get("base_url"):
        headers["Referer"] = str(site["base_url"]).rstrip("/") + "/"
    extra_headers = site.get("headers") if isinstance(site.get("headers"), dict) else {}
    for k, v in extra_headers.items():
        headers[str(k)] = str(v)
    cookie = str(site.get("cookie", "") or "").strip()
    if cookie:
        headers["Cookie"] = cookie
    auth_header = str(site.get("auth_header", "") or "").strip()
    if auth_header:
        headers["Authorization"] = auth_header
    return headers


def _extract_links_from_text(text: str, custom_link_regex: str = "") -> List[str]:
    found: List[str] = []
    seen = set()
    cleaned = html_lib.unescape(text or "")
    patterns: List[re.Pattern[str]] = []
    if custom_link_regex:
        try:
            patterns.append(re.compile(custom_link_regex, re.IGNORECASE))
        except re.error:
            pass
    patterns.extend(_DEFAULT_LINK_PATTERNS)
    for pat in patterns:
        for m in pat.finditer(cleaned):
            url = m.group(1) if m.lastindex else m.group(0)
            url = str(url or "").strip().rstrip(".,;)]}\"'<>")
            if url and url not in seen:
                seen.add(url)
                found.append(url)
    return found


def _build_normalized_site_item(
    site: Dict[str, Any],
    *,
    title: str,
    link_url: str,
    raw_text: str = "",
    receive_code: str = "",
    size_text: str = "",
    published_at: str = "",
    detail_url: str = "",
    keyword: str = "",
) -> Optional[Dict[str, Any]]:
    url = str(link_url or "").strip()
    if not url:
        return None
    link_type = detect_resource_link_type(url)
    if not link_type or link_type == "unknown":
        return None
    allowed_types = site.get("link_types") if isinstance(site.get("link_types"), list) else []
    if allowed_types and link_type not in allowed_types:
        return None

    pwd = normalize_receive_code(receive_code)
    text_body = str(raw_text or "").strip()
    if not text_body:
        parts = [p for p in [title, size_text, url, f"提取码: {pwd}" if pwd else ""] if p]
        text_body = "\n".join(parts)

    if link_type == "115share":
        parsed = parse_115_share_payload(url, text_body, pwd)
        url = str(parsed.get("url", "") or url).strip()
        pwd = normalize_receive_code(parsed.get("receive_code", "")) or pwd
        if pwd:
            url = apply_share_receive_code_to_url(url, pwd)
    elif link_type == "quark":
        parsed = parse_quark_share_payload(url, text_body, pwd)
        url = str(parsed.get("url", "") or url).strip()
        pwd = normalize_receive_code(parsed.get("receive_code", "")) or pwd

    clean_title = str(title or "").strip() or pick_resource_title(text_body, fallback_title=url[:80])
    size_bytes = parse_size_to_bytes(size_text or text_body)
    extra: Dict[str, Any] = {
        "site_id": str(site.get("id", "")),
        "site_name": str(site.get("name", "")),
        "site_priority": int(site.get("priority", 100) or 100),
        "link_priority": resource_link_priority(link_type),
        "source_url": str(detail_url or site.get("base_url", "")).strip(),
        "size_text": str(size_text or "").strip(),
        "size_bytes": size_bytes,
        "custom_site_keyword": str(keyword or "").strip(),
    }
    if pwd:
        extra["receive_code"] = pwd

    return {
        "source_type": "custom_site",
        "source_name": f"站点:{site.get('name') or site.get('id')}",
        "channel_name": str(site.get("name") or site.get("id")),
        "title": clean_title,
        "normalized_title": clean_title.lower(),
        "raw_text": text_body,
        "link_url": url,
        "link_type": link_type,
        "message_url": str(detail_url or "").strip(),
        "quality": guess_resource_quality(f"{clean_title}\n{text_body}"),
        "year": "",
        "published_at": str(published_at or "").strip(),
        "receive_code": pwd,
        "extra": extra,
    }


def _http_fetch(
    cfg: Dict[str, Any],
    site: Dict[str, Any],
    url: str,
    *,
    method: str = "GET",
    body_text: str = "",
    http_client: Optional[Callable[..., Any]] = None,
) -> Tuple[int, Dict[str, str], str]:
    _respect_site_rate_limit(str(site.get("id", "")), int(site.get("rate_limit_ms", 0) or 0))
    headers = _build_site_headers(site)
    timeout = int(site.get("timeout_seconds", 12) or 12)
    proxies = _build_requests_proxies(cfg, bool(site.get("use_proxy", False)))

    if http_client is not None:
        resp = http_client(
            method=method,
            url=url,
            headers=headers,
            data=body_text or None,
            timeout=timeout,
            proxies=proxies,
        )
        return int(resp.status_code), dict(resp.headers or {}), str(resp.text or "")

    kwargs: Dict[str, Any] = {
        "headers": headers,
        "timeout": timeout,
        "allow_redirects": True,
    }
    if proxies:
        kwargs["proxies"] = proxies
    if method == "POST" and body_text:
        stripped = body_text.strip()
        if stripped.startswith(("{", "[")):
            headers.setdefault("Content-Type", "application/json")
            kwargs["data"] = stripped.encode("utf-8")
        else:
            headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
            kwargs["data"] = stripped.encode("utf-8")
    resp = requests.request(method, url, **kwargs)
    if not resp.encoding or resp.encoding.lower() == "iso-8859-1":
        resp.encoding = resp.apparent_encoding or "utf-8"
    return int(resp.status_code), dict(resp.headers or {}), str(resp.text or "")


def _search_json_api_site(
    cfg: Dict[str, Any],
    site: Dict[str, Any],
    keyword: str,
    *,
    http_client: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    rules = site.get("rules") if isinstance(site.get("rules"), dict) else {}
    search_url = _format_site_url(site.get("base_url", ""), site.get("search_path", ""), keyword, page=1)
    method = str(site.get("method", "GET") or "GET").upper()
    body_tpl = str(site.get("post_body_template", "") or "")
    body_rendered = body_tpl.replace("{keyword}", str(keyword or "").strip()).replace("{page}", "1") if body_tpl else ""

    status, headers, body = _http_fetch(
        cfg, site, search_url, method=method, body_text=body_rendered, http_client=http_client
    )
    if _detect_browser_challenge(status, headers, body):
        return {
            "items": [],
            "challenge_detected": True,
            "browser_url": search_url,
            "error": "站点触发浏览器校验/访问限制，请在浏览器打开并配合油猴脚本推送接收夹",
        }
    if status >= 400:
        return {
            "items": [],
            "challenge_detected": False,
            "browser_url": search_url,
            "error": f"HTTP {status}",
        }
    try:
        payload = json.loads(body or "{}")
    except json.JSONDecodeError as exc:
        return {
            "items": [],
            "challenge_detected": False,
            "browser_url": search_url,
            "error": f"JSON 解析失败：{exc}",
        }

    raw_list = _resolve_dot_path(payload, str(rules.get("items_path", "") or ""))
    if isinstance(raw_list, dict):
        # 兼容按网盘类型分组的 JSON 字典结构
        flattened: List[Any] = []
        for val in raw_list.values():
            if isinstance(val, list):
                flattened.extend(val)
        raw_list = flattened
    if not isinstance(raw_list, list):
        return {
            "items": [],
            "challenge_detected": False,
            "browser_url": search_url,
            "error": "",
        }

    title_field = str(rules.get("title_field", "title") or "title")
    link_field = str(rules.get("link_field", "url") or "url")
    code_field = str(rules.get("code_field", "") or "")
    size_field = str(rules.get("size_field", "") or "")
    date_field = str(rules.get("date_field", "") or "")
    detail_field = str(rules.get("detail_url_field", "") or "")
    raw_text_field = str(rules.get("raw_text_field", "") or "")

    items: List[Dict[str, Any]] = []
    max_results = int(site.get("max_results", 30) or 30)

    for row in raw_list:
        if len(items) >= max_results:
            break
        if not isinstance(row, dict):
            continue
        title = str(_resolve_dot_path(row, title_field) or "").strip()
        raw_link_val = _resolve_dot_path(row, link_field)
        pwd = str(_resolve_dot_path(row, code_field) or "").strip() if code_field else ""
        size_val = _resolve_dot_path(row, size_field) if size_field else ""
        size_text = str(size_val or "").strip()
        published_at = str(_resolve_dot_path(row, date_field) or "").strip() if date_field else ""
        detail_url = str(_resolve_dot_path(row, detail_field) or "").strip() if detail_field else ""
        if detail_url and not detail_url.lower().startswith(("http://", "https://")) and site.get("base_url"):
            detail_url = urllib.parse.urljoin(site["base_url"].rstrip("/") + "/", detail_url.lstrip("/"))
        raw_text = str(_resolve_dot_path(row, raw_text_field) or "").strip() if raw_text_field else ""

        candidate_links: List[Tuple[str, str]] = []
        if isinstance(raw_link_val, str) and raw_link_val.strip():
            extracted = _extract_links_from_text(raw_link_val)
            for u in (extracted or [raw_link_val.strip()]):
                candidate_links.append((u, pwd))
        elif isinstance(raw_link_val, list):
            for elem in raw_link_val:
                if isinstance(elem, str) and elem.strip():
                    candidate_links.append((elem.strip(), pwd))
                elif isinstance(elem, dict):
                    sub_u = str(elem.get("url") or elem.get("link") or elem.get("href") or "").strip()
                    sub_pwd = str(elem.get("pwd") or elem.get("password") or elem.get("code") or pwd or "").strip()
                    if sub_u:
                        candidate_links.append((sub_u, sub_pwd))
        if not candidate_links and raw_text:
            for u in _extract_links_from_text(raw_text):
                candidate_links.append((u, pwd))

        for url, link_pwd in candidate_links:
            built = _build_normalized_site_item(
                site,
                title=title,
                link_url=url,
                raw_text=raw_text,
                receive_code=link_pwd,
                size_text=size_text,
                published_at=published_at,
                detail_url=detail_url,
                keyword=keyword,
            )
            if built:
                items.append(built)
                if len(items) >= max_results:
                    break

    return {
        "items": items,
        "challenge_detected": False,
        "browser_url": search_url,
        "error": "",
    }


def _extract_code_and_size(text: str, rules: Dict[str, str]) -> Tuple[str, str]:
    code = ""
    size_text = ""
    code_pat = _DEFAULT_CODE_PATTERN
    if rules.get("code_regex"):
        try:
            code_pat = re.compile(rules["code_regex"], re.IGNORECASE)
        except re.error:
            pass
    m_code = code_pat.search(text or "")
    if m_code:
        code = m_code.group(1) if m_code.lastindex else m_code.group(0)

    size_pat = _DEFAULT_SIZE_PATTERN
    if rules.get("size_regex"):
        try:
            size_pat = re.compile(rules["size_regex"], re.IGNORECASE)
        except re.error:
            pass
    m_size = size_pat.search(text or "")
    if m_size:
        size_text = m_size.group(0).strip()
    return code.strip(), size_text


def _collect_links_from_node(node: _HtmlNode, custom_link_regex: str = "") -> List[Tuple[str, str]]:
    """从 DOM 节点中提取 (url, context_text)。"""
    results: List[Tuple[str, str]] = []
    seen = set()
    # 1) 先扫描所有 <a href="...">
    anchors = [node] if node.tag == "a" else select_nodes(node, "a")
    for a in anchors:
        href = html_lib.unescape(a.attrs.get("href", "") or "").strip()
        if not href:
            continue
        link_type = detect_resource_link_type(href)
        if link_type and link_type != "unknown" and href not in seen:
            seen.add(href)
            parent_text = a.parent.text_content() if a.parent else a.text_content()
            results.append((href, f"{a.text_content()} {parent_text}".strip()))
    # 2) 再从纯文本中正则提取
    text_body = node.text_content()
    for url in _extract_links_from_text(text_body, custom_link_regex=custom_link_regex):
        if url not in seen:
            seen.add(url)
            results.append((url, text_body))
    return results


def _search_html_list_detail_site(
    cfg: Dict[str, Any],
    site: Dict[str, Any],
    keyword: str,
    *,
    http_client: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    rules = site.get("rules") if isinstance(site.get("rules"), dict) else {}
    search_url = _format_site_url(site.get("base_url", ""), site.get("search_path", ""), keyword, page=1)
    method = str(site.get("method", "GET") or "GET").upper()
    body_tpl = str(site.get("post_body_template", "") or "")
    body_rendered = body_tpl.replace("{keyword}", str(keyword or "").strip()).replace("{page}", "1") if body_tpl else ""

    status, headers, body = _http_fetch(
        cfg, site, search_url, method=method, body_text=body_rendered, http_client=http_client
    )
    if _detect_browser_challenge(status, headers, body):
        return {
            "items": [],
            "challenge_detected": True,
            "browser_url": search_url,
            "error": "站点触发浏览器校验/访问限制，请在浏览器打开并配合油猴脚本推送接收夹",
        }
    if status >= 400:
        return {
            "items": [],
            "challenge_detected": False,
            "browser_url": search_url,
            "error": f"HTTP {status}",
        }

    dom = parse_html_dom(body)
    list_selector = str(rules.get("list_selector", "") or "").strip()
    title_selector = str(rules.get("item_title_selector", "") or "").strip()
    href_selector = str(rules.get("item_href_selector", "") or "").strip()
    detail_link_selector = str(rules.get("detail_link_selector", "") or "").strip()
    custom_link_regex = str(rules.get("link_regex", "") or "").strip()

    entries = select_nodes(dom, list_selector) if list_selector else []
    if not entries:
        # 兜底：若未匹配到列表选择器，则直接尝试在搜索结果页提取直出链接
        direct_links = _collect_links_from_node(dom, custom_link_regex=custom_link_regex)
        items: List[Dict[str, Any]] = []
        max_results = int(site.get("max_results", 30) or 30)
        for url, ctx_text in direct_links:
            code, size_text = _extract_code_and_size(ctx_text, rules)
            built = _build_normalized_site_item(
                site,
                title=pick_resource_title(ctx_text, fallback_title=keyword),
                link_url=url,
                raw_text=ctx_text,
                receive_code=code,
                size_text=size_text,
                detail_url=search_url,
                keyword=keyword,
            )
            if built:
                items.append(built)
                if len(items) >= max_results:
                    break
        return {
            "items": items,
            "challenge_detected": False,
            "browser_url": search_url,
            "error": "",
        }

    items = []
    max_results = int(site.get("max_results", 30) or 30)
    max_detail_fetch = int(site.get("max_detail_fetch", 8) or 0)
    detail_fetched = 0
    seen_detail_urls = set()

    for entry in entries:
        if len(items) >= max_results:
            break
        title_node = select_nodes(entry, title_selector)[0] if title_selector and select_nodes(entry, title_selector) else None
        entry_title = (title_node.text_content() if title_node else entry.text_content()).strip()
        entry_text = entry.text_content()

        # 1) 如果列表项本身直接包含磁力/网盘链接，无需二跳
        inline_links = _collect_links_from_node(entry, custom_link_regex=custom_link_regex)
        if inline_links:
            for url, ctx_text in inline_links:
                code, size_text = _extract_code_and_size(f"{entry_text}\n{ctx_text}", rules)
                built = _build_normalized_site_item(
                    site,
                    title=entry_title,
                    link_url=url,
                    raw_text=f"{entry_title}\n{ctx_text}",
                    receive_code=code,
                    size_text=size_text,
                    detail_url=search_url,
                    keyword=keyword,
                )
                if built:
                    items.append(built)
                    if len(items) >= max_results:
                        break
            continue

        # 2) 二跳详情页按限量抓取
        if detail_fetched >= max_detail_fetch:
            continue
        href_nodes = select_nodes(entry, href_selector) if href_selector else ([entry] if entry.tag == "a" else select_nodes(entry, "a"))
        href = ""
        for hn in href_nodes:
            candidate_href = str(hn.attrs.get("href", "") or "").strip()
            if candidate_href and not candidate_href.startswith(("#", "javascript:")):
                href = candidate_href
                break
        if not href:
            continue
        detail_url = urllib.parse.urljoin(search_url, href)
        if detail_url in seen_detail_urls:
            continue
        seen_detail_urls.add(detail_url)
        detail_fetched += 1

        try:
            d_status, d_headers, d_body = _http_fetch(
                cfg, site, detail_url, method="GET", http_client=http_client
            )
        except Exception:
            continue
        if _detect_browser_challenge(d_status, d_headers, d_body) or d_status >= 400:
            continue

        detail_dom = parse_html_dom(d_body)
        scope_nodes = select_nodes(detail_dom, detail_link_selector) if detail_link_selector else [detail_dom]
        if not scope_nodes:
            scope_nodes = [detail_dom]
        detail_links: List[Tuple[str, str]] = []
        seen_urls = set()
        for scope in scope_nodes:
            for u, ctx_t in _collect_links_from_node(scope, custom_link_regex=custom_link_regex):
                if u not in seen_urls:
                    seen_urls.add(u)
                    detail_links.append((u, ctx_t))
        # 也从原始 HTML 属性里提取（处理 data-url / onclick 等非 <a> 链接）
        for u in _extract_links_from_text(d_body, custom_link_regex=custom_link_regex):
            if u not in seen_urls:
                seen_urls.add(u)
                detail_links.append((u, entry_title))

        full_detail_text = detail_dom.text_content()
        for u, ctx_t in detail_links:
            code, size_text = _extract_code_and_size(f"{ctx_t}\n{full_detail_text[:2000]}", rules)
            built = _build_normalized_site_item(
                site,
                title=entry_title or pick_resource_title(ctx_t, fallback_title=keyword),
                link_url=u,
                raw_text=f"{entry_title}\n{ctx_t}",
                receive_code=code,
                size_text=size_text,
                detail_url=detail_url,
                keyword=keyword,
            )
            if built:
                items.append(built)
                if len(items) >= max_results:
                    break

    return {
        "items": items,
        "challenge_detected": False,
        "browser_url": search_url,
        "error": "",
    }


def request_single_custom_site_search(
    cfg: Dict[str, Any],
    site: Dict[str, Any],
    keyword: str,
    *,
    bypass_cache: bool = False,
    http_client: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    normalized_site = normalize_custom_search_site(site)
    query = str(keyword or "").strip()
    if not query:
        return {"items": [], "elapsed_ms": 0, "cached": False, "challenge_detected": False, "browser_url": "", "error": ""}

    key = _cache_key(normalized_site, query)
    if not bypass_cache and http_client is None:
        cached = _get_cached_site_result(key)
        if cached is not None:
            return {**cached, "cached": True}

    started = time.perf_counter()
    try:
        if normalized_site["adapter_type"] == "json_api":
            res = _search_json_api_site(cfg, normalized_site, query, http_client=http_client)
        else:
            res = _search_html_list_detail_site(cfg, normalized_site, query, http_client=http_client)
    except Exception as exc:
        res = {
            "items": [],
            "challenge_detected": False,
            "browser_url": _format_site_url(normalized_site.get("base_url", ""), normalized_site.get("search_path", ""), query),
            "error": str(exc),
        }

    elapsed_ms = max(0, int((time.perf_counter() - started) * 1000))
    items = dedupe_resource_item_dicts(res.get("items", []), identity_mode="link")
    items.sort(
        key=lambda item: (
            resource_link_priority(item.get("link_type", "")),
            int((item.get("extra") or {}).get("site_priority", 100) or 100),
            int((item.get("extra") or {}).get("size_bytes", 0) or 0),
        ),
        reverse=True,
    )
    payload = {
        "items": items,
        "elapsed_ms": elapsed_ms,
        "cached": False,
        "challenge_detected": bool(res.get("challenge_detected", False)),
        "browser_url": str(res.get("browser_url", "") or ""),
        "error": str(res.get("error", "") or ""),
    }
    if not payload["error"] and not payload["challenge_detected"] and http_client is None:
        _set_cached_site_result(key, payload)
    return payload


def _item_matches_provider(item: Dict[str, Any], provider_filter: str, include_magnet_for_115: bool) -> bool:
    pf = str(provider_filter or "all").strip().lower()
    lt = str(item.get("link_type", "") or "").strip().lower()
    if pf == "all":
        return True
    if pf == "magnet":
        return lt in ("magnet", "ed2k")
    if pf == "115":
        if lt == "115share":
            return True
        return include_magnet_for_115 and lt in ("magnet", "ed2k")
    if pf in ("quark", "aliyun", "tianyi", "123pan"):
        return lt == pf
    return True


def request_custom_sites_search(
    cfg: Dict[str, Any],
    keyword: str,
    provider_filter: str = "all",
    *,
    include_magnet_for_115: bool = False,
    site_ids: Optional[Sequence[str]] = None,
    total_limit: int = CUSTOM_SITE_DEFAULT_LIMIT,
    bypass_cache: bool = False,
    http_client: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    query = str(keyword or "").strip()
    sites = normalize_custom_search_sites(cfg.get("custom_search_sites", []))
    target_ids = {str(sid).strip() for sid in (site_ids or []) if str(sid).strip()}
    active_sites = [
        site
        for site in sites
        if site.get("enabled", True) and (not target_ids or site["id"] in target_ids)
    ]
    active_sites.sort(key=lambda s: int(s.get("priority", 100) or 100), reverse=True)

    if not query or not active_sites:
        return {
            "items": [],
            "sections": [],
            "errors": (
                [{"channel_id": "custom_sites", "name": "自定义站点", "message": "尚未配置或启用自定义站点，请点击「站点管理」添加"}]
                if query and not active_sites
                else []
            ),
            "searched_sources": len(active_sites),
            "matched_channels": 0,
            "pages_scanned": 0,
            "thread_limit": 1,
            "provider_filter": str(provider_filter or "all"),
            "custom_sites_enabled": bool(active_sites),
            "custom_site_items": 0,
            "custom_site_elapsed_ms": 0,
        }

    started = time.perf_counter()
    all_items: List[Dict[str, Any]] = []
    sections: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []

    def _run_one(site: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        return site, request_single_custom_site_search(
            cfg, site, query, bypass_cache=bypass_cache, http_client=http_client
        )

    workers = max(1, min(CUSTOM_SITE_MAX_WORKERS, len(active_sites)))
    site_results: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    if workers == 1:
        site_results = [_run_one(active_sites[0])]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_run_one, s) for s in active_sites]
            for fut in futures:
                site_results.append(fut.result())

    for site, res in site_results:
        raw_items = res.get("items", []) if isinstance(res, dict) else []
        filtered = [
            item for item in raw_items
            if _item_matches_provider(item, provider_filter, include_magnet_for_115)
        ]
        if res.get("error"):
            err_entry: Dict[str, Any] = {
                "channel_id": f"site:{site['id']}",
                "name": site["name"],
                "message": res["error"],
            }
            if res.get("challenge_detected"):
                err_entry["challenge_detected"] = True
                err_entry["browser_url"] = res.get("browser_url", "")
            errors.append(err_entry)
        if filtered:
            all_items.extend(filtered)
            sections.append({
                "name": site["name"],
                "channel_id": f"site:{site['id']}",
                "section_type": "custom_site",
                "url": str(site.get("base_url", "") or ""),
                "enabled": True,
                "last_sync_at": time.time(),
                "last_error": str(res.get("error", "") or ""),
                "item_count": len(filtered),
                "items": filtered,
                "next_before": "",
                "has_more": False,
                "channel_profile": {
                    "primary_link_type": filtered[0].get("link_type", "unknown"),
                    "dominant_link_types": [],
                    "link_type_counts": {},
                },
                "latest_published_at": "",
                "primary_link_type": filtered[0].get("link_type", "unknown"),
                "dominant_link_types": [],
                "link_type_counts": {},
            })

    deduped = dedupe_resource_item_dicts(all_items, identity_mode="link")
    deduped.sort(
        key=lambda item: (
            resource_link_priority(item.get("link_type", "")),
            int((item.get("extra") or {}).get("site_priority", 100) or 100),
            int((item.get("extra") or {}).get("size_bytes", 0) or 0),
        ),
        reverse=True,
    )
    if total_limit and total_limit > 0:
        deduped = deduped[:total_limit]

    elapsed_ms = max(0, int((time.perf_counter() - started) * 1000))
    return {
        "items": deduped,
        "sections": sections,
        "errors": errors,
        "searched_sources": len(active_sites),
        "matched_channels": len(sections),
        "pages_scanned": len(active_sites),
        "thread_limit": workers,
        "provider_filter": str(provider_filter or "all"),
        "custom_sites_enabled": True,
        "custom_site_items": len(deduped),
        "custom_site_elapsed_ms": elapsed_ms,
    }


def test_custom_search_site(
    cfg: Dict[str, Any],
    site_payload: Dict[str, Any],
    keyword: str = "流浪地球",
    *,
    http_client: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """测试单个站点配置，保留已保存凭据且不修改线上配置。"""
    existing_sites = cfg.get("custom_search_sites", [])
    merged_list = merge_custom_search_site_secrets(existing_sites, [site_payload])
    site = normalize_custom_search_site(merged_list[0] if merged_list else site_payload)
    validation_errors = validate_custom_search_site(site)
    if validation_errors:
        return {
            "ok": False,
            "error": "；".join(validation_errors),
            "elapsed_ms": 0,
            "item_count": 0,
            "items": [],
            "challenge_detected": False,
            "browser_url": "",
        }
    query = str(keyword or "流浪地球").strip() or "流浪地球"
    res = request_single_custom_site_search(
        cfg, site, query, bypass_cache=True, http_client=http_client
    )
    items = res.get("items", [])
    ok = not bool(res.get("error")) and not bool(res.get("challenge_detected"))
    return {
        "ok": ok,
        "error": res.get("error", ""),
        "elapsed_ms": res.get("elapsed_ms", 0),
        "item_count": len(items),
        "items": items[:10],
        "challenge_detected": bool(res.get("challenge_detected", False)),
        "browser_url": res.get("browser_url", ""),
    }


class CustomSiteDiscoveryProvider(DiscoveryProvider):
    """接入 DiscoveryRegistry 的自定义站点提供者。"""

    name = "custom_sites"
    label = "自定义站点"

    def search(self, keyword: str, **kwargs) -> List[DiscoveryResult]:
        from ..core import get_config

        cfg = get_config()
        provider_filter = str(kwargs.get("provider_filter", "all") or "all").strip()
        include_magnet = bool(kwargs.get("include_magnet_for_115", False))
        limit = int(kwargs.get("limit", CUSTOM_SITE_DEFAULT_LIMIT) or CUSTOM_SITE_DEFAULT_LIMIT)
        meta = request_custom_sites_search(
            cfg,
            keyword,
            provider_filter=provider_filter,
            include_magnet_for_115=include_magnet,
            total_limit=limit,
        )
        out: List[DiscoveryResult] = []
        for item in meta.get("items", []):
            out.append(
                DiscoveryResult(
                    title=str(item.get("title", "") or ""),
                    link_url=str(item.get("link_url", "") or ""),
                    link_type=str(item.get("link_type", "") or ""),
                    source_name=str(item.get("source_name", "") or "自定义站点"),
                    quality=str(item.get("quality", "") or ""),
                    year=str(item.get("year", "") or ""),
                    receive_code=str(item.get("receive_code", "") or ""),
                    extra=dict(item.get("extra") or {}),
                )
            )
        return out

    def validate(self) -> bool:
        from ..core import get_config

        cfg = get_config()
        sites = normalize_custom_search_sites(cfg.get("custom_search_sites", []))
        return any(s.get("enabled", True) for s in sites)

    @property
    def config_fields(self) -> List[Dict[str, Any]]:
        return [
            {"key": "custom_search_sites", "label": "自定义站点列表", "type": "list"},
        ]
