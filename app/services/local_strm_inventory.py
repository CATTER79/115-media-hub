"""本地 .strm / NFO 单集库索引与缺集进度轨（借鉴 Reelay local_library 与 episode_tracker）。

设计边界：
- 只读增量扫描本地 STRM_ROOT（默认 /app/strm）及可选本地实体盘目录，**绝不扫描网盘 FUSE 挂载**，
  全程 0 次 115 API 调用，零风控；
- 精确到单集（tmdb_id + season + episode），用于资源中心「已在库」角标、订阅去重、
  magnet infohash 去重、缺集进度轨渲染与定向单集搜源。
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from ..db import ensure_db, open_db
from ..resource_linking import guess_resource_quality


_SCAN_MEDIA_EXTS = frozenset({
    ".strm", ".mkv", ".mp4", ".avi", ".mov", ".m2ts", ".ts", ".iso", ".webm", ".flv", ".wmv",
})
_FUSE_BLOCK_FS_TYPES = frozenset({
    "fuse.rclone", "fuse.clouddrive", "fuse.clouddrive2", "fuse.alist", "fuse.openlist",
})
_TMDB_TAG_RE = re.compile(r"[\[\{（(]\s*tmdbid\s*[-=:]\s*(\d{2,10})\s*[\]\}）)]|\{tmdb-(\d{2,10})\}", re.IGNORECASE)
_SEASON_DIR_RE = re.compile(r"^(?:Season\s*(\d{1,2})|S(\d{1,2})|第\s*(\d{1,2})\s*季)$", re.IGNORECASE)
_SE_RE = re.compile(r"S(\d{1,2})\s*E(\d{1,3})", re.IGNORECASE)
_EP_CN_RE = re.compile(r"第\s*(\d{1,3})\s*[集话期]")
_EP_PREFIX_RE = re.compile(r"(?<![A-Za-z])EP(\d{1,3})(?!\d)", re.IGNORECASE)
_YEAR_RE = re.compile(r"(?<!\d)(19\d{2}|20[0-3]\d)(?!\d)")
_MAGNET_BTIH_RE = re.compile(r"xt=urn:btih:([A-Fa-f0-9]{40}|[A-Za-z2-7]{32})", re.IGNORECASE)


def _now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def normalize_inventory_title(title: Any) -> str:
    text = str(title or "").strip().lower()
    text = _TMDB_TAG_RE.sub("", text)
    text = re.sub(r"[\(\[（【](?:19\d{2}|20[0-3]\d)[\)\]）】]", "", text)
    text = re.sub(r"[\s._\-:/\\|·'\"!！?？,，。:：]+", "", text)
    return text[:100]


def extract_magnet_infohash(link_url: Any) -> str:
    """提取磁力链规范化 infohash，用于跨站点/多 tracker 精准去重。"""
    m = _MAGNET_BTIH_RE.search(str(link_url or ""))
    return m.group(1).lower() if m else ""


def _read_fuse_mount_prefixes() -> List[str]:
    prefixes: List[str] = []
    try:
        with open("/proc/mounts", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mount_point, fs_type = parts[1], parts[2].lower()
                if fs_type in _FUSE_BLOCK_FS_TYPES or "clouddrive" in fs_type or "rclone" in fs_type:
                    prefixes.append(os.path.abspath(mount_point))
    except Exception:
        pass
    return prefixes


def is_unsafe_fuse_path(path: str, fuse_prefixes: Optional[Sequence[str]] = None) -> bool:
    abs_path = os.path.abspath(str(path or ""))
    lowered = abs_path.lower()
    if any(token in lowered for token in ("/clouddrive", "/cd2/", "/rclone")):
        return True
    for prefix in (fuse_prefixes if fuse_prefixes is not None else _read_fuse_mount_prefixes()):
        if abs_path == prefix or abs_path.startswith(prefix.rstrip("/") + "/"):
            return True
    return False


def _parse_nfo_metadata(nfo_path: Path) -> Dict[str, Any]:
    """轻量解析 Kodi/Emby/Jellyfin 标准 NFO 中的 tmdbid/title/year/season/episode。"""
    info: Dict[str, Any] = {}
    try:
        if not nfo_path.is_file() or nfo_path.stat().st_size > 512 * 1024:
            return info
        tree = ET.parse(str(nfo_path))
        root = tree.getroot()
    except Exception:
        return info

    tag_lower = str(root.tag or "").lower()
    if tag_lower in ("tvshow", "episodedetails", "season"):
        info["media_type"] = "tv"
    elif tag_lower == "movie":
        info["media_type"] = "movie"

    for elem in root.iter():
        ename = str(elem.tag or "").lower()
        etext = str(elem.text or "").strip()
        if not etext:
            continue
        if ename == "tmdbid" and etext.isdigit():
            info["tmdb_id"] = int(etext)
        elif ename == "uniqueid" and str(elem.attrib.get("type", "")).lower() == "tmdb" and etext.isdigit():
            info["tmdb_id"] = int(etext)
        elif ename == "title" and "title" not in info:
            info["title"] = etext
        elif ename == "showtitle":
            info["showtitle"] = etext
        elif ename == "year" and etext.isdigit():
            y = int(etext)
            if 1900 <= y <= 2099:
                info["year"] = y
        elif ename == "season" and etext.isdigit():
            info["season"] = int(etext)
        elif ename == "episode" and etext.isdigit():
            info["episode"] = int(etext)
    return info


def _extract_tmdb_from_path(path: Path) -> int:
    for part in reversed(path.parts):
        m = _TMDB_TAG_RE.search(part)
        if m:
            raw = m.group(1) or m.group(2)
            if raw and raw.isdigit():
                return int(raw)
    return 0


def _strip_media_extensions(name: str) -> str:
    stem = name
    for _ in range(2):
        base, ext = os.path.splitext(stem)
        if ext.lower() in _SCAN_MEDIA_EXTS:
            stem = base
        else:
            break
    return stem


def _parse_file_record(root_path: Path, file_path: Path, dir_nfo_cache: Dict[Path, Dict[str, Any]]) -> Dict[str, Any]:
    rel_path = file_path.relative_to(root_path).as_posix()
    file_ext = file_path.suffix.lower()
    stem = _strip_media_extensions(file_path.name)

    # 1) 读取同级 NFO（单集或电影）与父级 tvshow.nfo / movie.nfo
    ep_nfo = _parse_nfo_metadata(file_path.with_suffix(".nfo"))
    if file_ext == ".strm" and not ep_nfo:
        # 兼容 foo.mkv.strm 对应的 foo.nfo
        ep_nfo = _parse_nfo_metadata(file_path.parent / f"{stem}.nfo")

    parent = file_path.parent
    grandparent = parent.parent if parent != root_path else parent

    def _get_dir_nfo(folder: Path) -> Dict[str, Any]:
        if folder in dir_nfo_cache:
            return dir_nfo_cache[folder]
        merged: Dict[str, Any] = {}
        for candidate_name in ("tvshow.nfo", "movie.nfo"):
            cand = folder / candidate_name
            if cand.is_file():
                merged.update(_parse_nfo_metadata(cand))
                break
        dir_nfo_cache[folder] = merged
        return merged

    parent_nfo = _get_dir_nfo(parent)
    grandparent_nfo = _get_dir_nfo(grandparent) if grandparent != parent else {}

    tmdb_id = (
        int(ep_nfo.get("tmdb_id", 0) or 0)
        or int(parent_nfo.get("tmdb_id", 0) or 0)
        or int(grandparent_nfo.get("tmdb_id", 0) or 0)
        or _extract_tmdb_from_path(file_path)
    )

    season = int(ep_nfo.get("season", 0) or 0)
    episode = int(ep_nfo.get("episode", 0) or 0)

    # 目录名检测 Season NN
    season_from_dir = 0
    m_sdir = _SEASON_DIR_RE.match(parent.name)
    if m_sdir:
        season_from_dir = int(m_sdir.group(1) or m_sdir.group(2) or m_sdir.group(3))

    # 文件名检测 SxxEyy / 第N集 / EPxx
    m_se = _SE_RE.search(stem)
    if m_se:
        if season <= 0:
            season = int(m_se.group(1))
        if episode <= 0:
            episode = int(m_se.group(2))
    else:
        m_cn = _EP_CN_RE.search(stem) or _EP_PREFIX_RE.search(stem)
        if m_cn and episode <= 0:
            episode = int(m_cn.group(1))
    if season <= 0 and season_from_dir > 0:
        season = season_from_dir

    media_type = (
        str(ep_nfo.get("media_type") or "")
        or str(parent_nfo.get("media_type") or "")
        or str(grandparent_nfo.get("media_type") or "")
    )
    if not media_type:
        media_type = "tv" if (season > 0 or episode > 0) else "movie"
    if media_type == "tv" and season <= 0 and episode > 0:
        season = 1

    # 片名推导：优先 tvshow.nfo -> showtitle -> 剧目录名 -> 电影名
    title = ""
    if media_type == "tv":
        title = (
            str(grandparent_nfo.get("title") or "")
            or str(parent_nfo.get("title") or "")
            or str(ep_nfo.get("showtitle") or "")
        )
        if not title:
            show_folder = grandparent.name if (m_sdir and grandparent != root_path) else (parent.name if parent != root_path else stem)
            title = _TMDB_TAG_RE.sub("", show_folder).strip()
    else:
        title = (
            str(ep_nfo.get("title") or "")
            or str(parent_nfo.get("title") or "")
            or _TMDB_TAG_RE.sub("", parent.name if parent != root_path else stem).strip()
        )

    title_clean = re.sub(r"[\(\[（【](?:19\d{2}|20[0-3]\d)[\)\]）】]", "", title).strip(" -_")
    year = (
        int(ep_nfo.get("year", 0) or 0)
        or int(parent_nfo.get("year", 0) or 0)
        or int(grandparent_nfo.get("year", 0) or 0)
    )
    if not year:
        ym = _YEAR_RE.search(title) or _YEAR_RE.search(stem)
        if ym:
            year = int(ym.group(1))

    return {
        "source_root": str(root_path),
        "rel_path": rel_path,
        "tmdb_id": tmdb_id,
        "media_type": media_type,
        "title": title_clean or stem,
        "normalized_title": normalize_inventory_title(title_clean or stem),
        "year": year,
        "season": season if media_type == "tv" else 0,
        "episode": episode if media_type == "tv" else 0,
        "quality": guess_resource_quality(stem),
        "file_ext": file_ext,
        "mtime": float(file_path.stat().st_mtime),
    }


def _open_conn(db_path: Optional[str] = None) -> sqlite3.Connection:
    if db_path:
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS local_media_inventory (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_root TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                tmdb_id INTEGER NOT NULL DEFAULT 0,
                media_type TEXT NOT NULL DEFAULT 'movie',
                title TEXT NOT NULL DEFAULT '',
                normalized_title TEXT NOT NULL DEFAULT '',
                year INTEGER NOT NULL DEFAULT 0,
                season INTEGER NOT NULL DEFAULT 0,
                episode INTEGER NOT NULL DEFAULT 0,
                quality TEXT NOT NULL DEFAULT '',
                file_ext TEXT NOT NULL DEFAULT '',
                mtime REAL NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT '',
                UNIQUE(source_root, rel_path)
            )
            """
        )
        return conn
    ensure_db()
    return open_db()


def resolve_local_inventory_roots(cfg: Optional[Dict[str, Any]] = None) -> List[str]:
    from ..core import STRM_ROOT, get_config

    active_cfg = cfg if isinstance(cfg, dict) else get_config()
    roots: List[str] = []
    if STRM_ROOT and os.path.isdir(STRM_ROOT):
        roots.append(os.path.abspath(STRM_ROOT))
    raw_extra = active_cfg.get("local_inventory_extra_dirs", "")
    extra_items = raw_extra if isinstance(raw_extra, list) else re.split(r"[\r\n,，]+", str(raw_extra or ""))
    for item in extra_items:
        p = str(item or "").strip()
        if p and os.path.isdir(p):
            abs_p = os.path.abspath(p)
            if abs_p not in roots:
                roots.append(abs_p)
    return roots


def scan_local_strm_inventory(
    roots: Optional[Sequence[str]] = None,
    *,
    cfg: Optional[Dict[str, Any]] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """只读增量扫描本地 .strm 与实体媒体库，写入 local_media_inventory。"""
    started = time.perf_counter()
    target_roots = [os.path.abspath(r) for r in (roots if roots is not None else resolve_local_inventory_roots(cfg)) if r]
    fuse_prefixes = _read_fuse_mount_prefixes()

    scanned_roots: List[str] = []
    skipped_fuse_roots: List[str] = []
    added_or_updated = 0
    unchanged = 0
    removed = 0

    conn = _open_conn(db_path)
    try:
        now = _now_text()
        for root_str in target_roots:
            if is_unsafe_fuse_path(root_str, fuse_prefixes=fuse_prefixes):
                skipped_fuse_roots.append(root_str)
                continue
            root_path = Path(root_str)
            if not root_path.is_dir():
                continue
            scanned_roots.append(root_str)

            cur = conn.execute(
                "SELECT rel_path, mtime FROM local_media_inventory WHERE source_root = ?",
                (root_str,),
            )
            existing_mtimes = {str(r[0]): float(r[1] or 0.0) for r in cur.fetchall()}
            seen_rel_paths: Set[str] = set()
            dir_nfo_cache: Dict[Path, Dict[str, Any]] = {}

            for dirpath, _dirnames, filenames in os.walk(root_str):
                for fname in filenames:
                    ext = os.path.splitext(fname)[1].lower()
                    if ext not in _SCAN_MEDIA_EXTS:
                        continue
                    fpath = Path(dirpath) / fname
                    try:
                        rel_path = fpath.relative_to(root_path).as_posix()
                        mtime = float(fpath.stat().st_mtime)
                    except OSError:
                        continue
                    seen_rel_paths.add(rel_path)
                    prev_mtime = existing_mtimes.get(rel_path)
                    if prev_mtime is not None and abs(prev_mtime - mtime) < 0.001:
                        unchanged += 1
                        continue
                    rec = _parse_file_record(root_path, fpath, dir_nfo_cache)
                    conn.execute(
                        """
                        INSERT INTO local_media_inventory (
                            source_root, rel_path, tmdb_id, media_type, title, normalized_title,
                            year, season, episode, quality, file_ext, mtime, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(source_root, rel_path) DO UPDATE SET
                            tmdb_id = excluded.tmdb_id,
                            media_type = excluded.media_type,
                            title = excluded.title,
                            normalized_title = excluded.normalized_title,
                            year = excluded.year,
                            season = excluded.season,
                            episode = excluded.episode,
                            quality = excluded.quality,
                            file_ext = excluded.file_ext,
                            mtime = excluded.mtime,
                            updated_at = excluded.updated_at
                        """,
                        (
                            rec["source_root"],
                            rec["rel_path"],
                            rec["tmdb_id"],
                            rec["media_type"],
                            rec["title"],
                            rec["normalized_title"],
                            rec["year"],
                            rec["season"],
                            rec["episode"],
                            rec["quality"],
                            rec["file_ext"],
                            rec["mtime"],
                            now,
                        ),
                    )
                    added_or_updated += 1

            stale = [rp for rp in existing_mtimes.keys() if rp not in seen_rel_paths]
            for rp in stale:
                conn.execute(
                    "DELETE FROM local_media_inventory WHERE source_root = ? AND rel_path = ?",
                    (root_str, rp),
                )
                removed += 1

        conn.commit()
    finally:
        conn.close()

    elapsed_ms = max(0, int((time.perf_counter() - started) * 1000))
    return {
        "ok": True,
        "scanned_roots": scanned_roots,
        "skipped_fuse_roots": skipped_fuse_roots,
        "added_or_updated": added_or_updated,
        "unchanged": unchanged,
        "removed": removed,
        "elapsed_ms": elapsed_ms,
    }


def get_local_inventory_episodes(
    *,
    tmdb_id: int = 0,
    title: str = "",
    season: int = 1,
    db_path: Optional[str] = None,
) -> Set[int]:
    """查询本地库存中某部剧某一季已拥有的单集集合。"""
    episodes: Set[int] = set()
    conn = _open_conn(db_path)
    try:
        if int(tmdb_id or 0) > 0:
            rows = conn.execute(
                """
                SELECT DISTINCT episode FROM local_media_inventory
                WHERE tmdb_id = ? AND media_type = 'tv' AND season = ? AND episode > 0
                """,
                (int(tmdb_id), max(1, int(season or 1))),
            ).fetchall()
            episodes.update(int(r[0]) for r in rows if int(r[0] or 0) > 0)
        if not episodes and title:
            norm = normalize_inventory_title(title)
            if norm:
                rows = conn.execute(
                    """
                    SELECT DISTINCT episode FROM local_media_inventory
                    WHERE normalized_title = ? AND media_type = 'tv' AND season = ? AND episode > 0
                    """,
                    (norm, max(1, int(season or 1))),
                ).fetchall()
                episodes.update(int(r[0]) for r in rows if int(r[0] or 0) > 0)
    finally:
        conn.close()
    return episodes


def has_local_movie(
    *,
    tmdb_id: int = 0,
    title: str = "",
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """查询本地库存是否已有该电影。"""
    conn = _open_conn(db_path)
    try:
        rows = []
        if int(tmdb_id or 0) > 0:
            rows = conn.execute(
                """
                SELECT source_root, rel_path, title, year, quality, file_ext
                FROM local_media_inventory
                WHERE tmdb_id = ? AND media_type = 'movie'
                """,
                (int(tmdb_id),),
            ).fetchall()
        if not rows and title:
            norm = normalize_inventory_title(title)
            if norm:
                rows = conn.execute(
                    """
                    SELECT source_root, rel_path, title, year, quality, file_ext
                    FROM local_media_inventory
                    WHERE normalized_title = ? AND media_type = 'movie'
                    """,
                    (norm,),
                ).fetchall()
        return [
            {
                "source_root": str(r[0]),
                "rel_path": str(r[1]),
                "title": str(r[2]),
                "year": int(r[3] or 0),
                "quality": str(r[4] or ""),
                "file_ext": str(r[5] or ""),
            }
            for r in rows
        ]
    finally:
        conn.close()


def format_episode_ranges(episodes: Iterable[int]) -> List[str]:
    nums = sorted({int(e) for e in episodes if int(e) > 0})
    if not nums:
        return []
    ranges: List[str] = []
    start = prev = nums[0]
    for ep in nums[1:]:
        if ep == prev + 1:
            prev = ep
        else:
            ranges.append(f"E{start:02d}" if start == prev else f"E{start:02d}-E{prev:02d}")
            start = prev = ep
    ranges.append(f"E{start:02d}" if start == prev else f"E{start:02d}-E{prev:02d}")
    return ranges


def compute_missing_episodes(
    owned_episodes: Iterable[int],
    total_episodes: int,
    *,
    aired_episodes: int = 0,
) -> Dict[str, Any]:
    """生成 Reelay 风格逐集状态轨（owned=绿 / missing=红 / unaired=灰）。"""
    owned_set = {int(e) for e in owned_episodes if int(e) > 0}
    max_owned = max(owned_set) if owned_set else 0
    total = max(int(total_episodes or 0), int(aired_episodes or 0), max_owned)
    aired = int(aired_episodes or 0) if int(aired_episodes or 0) > 0 else total

    missing: List[int] = []
    unaired: List[int] = []
    track: List[Dict[str, Any]] = []
    for ep in range(1, total + 1):
        if ep in owned_set:
            state = "owned"
        elif ep <= aired:
            state = "missing"
            missing.append(ep)
        else:
            state = "unaired"
            unaired.append(ep)
        track.append({"episode": ep, "state": state})

    return {
        "total_episodes": total,
        "aired_episodes": aired,
        "owned": sorted(owned_set),
        "missing": missing,
        "unaired": unaired,
        "owned_count": len(owned_set),
        "missing_count": len(missing),
        "missing_ranges": format_episode_ranges(missing),
        "track": track,
    }


def build_targeted_missing_keywords(
    title: str,
    season: int,
    missing_episodes: Sequence[int],
    *,
    max_missing_trigger: int = 5,
    limit: int = 4,
) -> List[str]:
    """当某季仅缺少量集（1..5 集）时生成精准单集补源关键词，避免盲搜整季包。"""
    clean_title = str(title or "").strip()
    missing = sorted({int(e) for e in missing_episodes if int(e) > 0})
    if not clean_title or not missing or len(missing) > max_missing_trigger:
        return []
    s_num = max(1, int(season or 1))
    keywords: List[str] = []
    for ep in missing[:limit]:
        keywords.append(f"{clean_title} S{s_num:02d}E{ep:02d}")
        if len(keywords) < limit:
            keywords.append(f"{clean_title} 第{ep}集")
    return keywords[:limit]


def get_local_inventory_summary(db_path: Optional[str] = None) -> Dict[str, Any]:
    conn = _open_conn(db_path)
    try:
        movie_count = int(
            conn.execute("SELECT COUNT(*) FROM local_media_inventory WHERE media_type = 'movie'").fetchone()[0] or 0
        )
        tv_episode_count = int(
            conn.execute("SELECT COUNT(*) FROM local_media_inventory WHERE media_type = 'tv'").fetchone()[0] or 0
        )
        tv_series_count = int(
            conn.execute(
                "SELECT COUNT(DISTINCT CASE WHEN tmdb_id > 0 THEN CAST(tmdb_id AS TEXT) ELSE normalized_title END) "
                "FROM local_media_inventory WHERE media_type = 'tv'"
            ).fetchone()[0]
            or 0
        )
        last_updated = str(
            conn.execute("SELECT COALESCE(MAX(updated_at), '') FROM local_media_inventory").fetchone()[0] or ""
        )
        return {
            "movie_count": movie_count,
            "tv_series_count": tv_series_count,
            "tv_episode_count": tv_episode_count,
            "total_items": movie_count + tv_episode_count,
            "last_updated_at": last_updated,
        }
    finally:
        conn.close()


def annotate_items_with_local_inventory(
    items: List[Dict[str, Any]],
    *,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """为资源中心条目批量标注本地 .strm 库存状态（单次查询，0 115 API 调用）。"""
    if not items:
        return items
    conn = _open_conn(db_path)
    try:
        rows = conn.execute(
            "SELECT tmdb_id, normalized_title, media_type, season, episode FROM local_media_inventory"
        ).fetchall()
    finally:
        conn.close()

    if not rows:
        return items

    movies_by_tmdb: Set[int] = set()
    movies_by_title: Set[str] = set()
    tv_eps_by_tmdb: Dict[Tuple[int, int], Set[int]] = {}
    tv_eps_by_title: Dict[Tuple[str, int], Set[int]] = {}

    for tmdb_id, norm_title, media_type, season, episode in rows:
        tid = int(tmdb_id or 0)
        nt = str(norm_title or "")
        if media_type == "movie":
            if tid > 0:
                movies_by_tmdb.add(tid)
            if nt:
                movies_by_title.add(nt)
        else:
            s_num = max(1, int(season or 1))
            ep_num = int(episode or 0)
            if tid > 0:
                tv_eps_by_tmdb.setdefault((tid, s_num), set()).add(ep_num)
            if nt:
                tv_eps_by_title.setdefault((nt, s_num), set()).add(ep_num)

    from .resource_ai_parser import parse_resource_by_rules

    annotated: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        parsed = parse_resource_by_rules(str(item.get("title", "") or ""), str(item.get("raw_text", "") or ""))
        norm_t = normalize_inventory_title(parsed.get("title", ""))
        item_tmdb = int((item.get("extra") or {}).get("tmdb_id", 0) or 0)
        inv_meta: Dict[str, Any] = {"status": "none", "owned_count": 0, "owned_episodes": []}

        if parsed.get("media_type") == "tv":
            s_num = max(1, int(parsed.get("season", 1) or 1))
            owned = set()
            if item_tmdb > 0 and (item_tmdb, s_num) in tv_eps_by_tmdb:
                owned = {e for e in tv_eps_by_tmdb[(item_tmdb, s_num)] if e > 0}
            elif norm_t and (norm_t, s_num) in tv_eps_by_title:
                owned = {e for e in tv_eps_by_title[(norm_t, s_num)] if e > 0}
            if owned:
                cand_eps = set(parsed.get("episodes") or [])
                if cand_eps and cand_eps.issubset(owned):
                    inv_meta = {"status": "owned", "owned_count": len(owned), "owned_episodes": sorted(owned)}
                else:
                    inv_meta = {"status": "partial", "owned_count": len(owned), "owned_episodes": sorted(owned)}
        else:
            if (item_tmdb > 0 and item_tmdb in movies_by_tmdb) or (norm_t and norm_t in movies_by_title):
                inv_meta = {"status": "owned", "owned_count": 1, "owned_episodes": []}

        copied = dict(item)
        extra = dict(copied.get("extra") or {})
        extra["local_inventory"] = inv_meta
        copied["extra"] = extra
        annotated.append(copied)
    return annotated


def get_subscription_missing_track(
    task_name: str,
    *,
    cfg: Optional[Dict[str, Any]] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """合并本地 .strm 库存与订阅台账，返回单任务的缺集进度轨与定向补源关键词。"""
    from ..core import get_config, resolve_subscription_tv_total_episodes

    active_cfg = cfg if isinstance(cfg, dict) else get_config()
    tasks = active_cfg.get("subscription_tasks", []) if isinstance(active_cfg.get("subscription_tasks"), list) else []
    target = next((t for t in tasks if isinstance(t, dict) and str(t.get("name", "")).strip() == str(task_name or "").strip()), None)
    if target is None:
        raise KeyError(task_name)

    media_type = str(target.get("media_type", "movie") or "movie").strip().lower()
    tmdb_id = int(target.get("tmdb_id", 0) or 0)
    title = str(target.get("tmdb_title") or target.get("title") or task_name).strip()
    season = max(1, int(target.get("season", 1) or 1))

    if media_type == "movie":
        hits = has_local_movie(tmdb_id=tmdb_id, title=title, db_path=db_path)
        return {
            "task_name": task_name,
            "media_type": "movie",
            "title": title,
            "tmdb_id": tmdb_id,
            "owned": bool(hits),
            "files": hits,
            "missing_ranges": [],
            "targeted_keywords": [],
            "track": [],
        }

    local_eps = get_local_inventory_episodes(tmdb_id=tmdb_id, title=title, season=season, db_path=db_path)

    # 合并 subscription_episode_ledger 已记录的集数
    ledger_eps: Set[int] = set()
    conn = _open_conn(db_path)
    try:
        rows = conn.execute(
            "SELECT DISTINCT episode_number FROM subscription_episode_ledger WHERE task_name = ? AND episode_number > 0",
            (task_name,),
        ).fetchall()
        ledger_eps.update(int(r[0]) for r in rows if int(r[0] or 0) > 0)
    except Exception:
        pass
    finally:
        conn.close()

    merged_owned = local_eps | ledger_eps
    total_eps = max(0, int(resolve_subscription_tv_total_episodes(target, state_total=0) or 0))
    aired_eps = max(0, int(target.get("tmdb_aired_episodes", 0) or 0))
    computed = compute_missing_episodes(merged_owned, total_eps, aired_episodes=aired_eps)
    targeted = build_targeted_missing_keywords(title, season, computed["missing"])

    return {
        "task_name": task_name,
        "media_type": "tv",
        "title": title,
        "tmdb_id": tmdb_id,
        "season": season,
        "local_owned_count": len(local_eps),
        "ledger_owned_count": len(ledger_eps),
        "targeted_keywords": targeted,
        **computed,
    }
