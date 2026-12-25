import os
import tempfile
import unittest
from pathlib import Path

from app.services.local_strm_inventory import (
    annotate_items_with_local_inventory,
    build_targeted_missing_keywords,
    compute_missing_episodes,
    extract_magnet_infohash,
    get_local_inventory_episodes,
    get_local_inventory_summary,
    has_local_movie,
    is_unsafe_fuse_path,
    scan_local_strm_inventory,
)


class LocalStrmInventoryTest(unittest.TestCase):
    def test_scan_strm_and_nfo_movie_and_tv_episodes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "strm"
            db_path = str(Path(tmpdir) / "data.db")

            # Movie with movie.nfo
            movie_dir = root / "Movies" / "沙丘2 (2024) [tmdbid-693134]"
            movie_dir.mkdir(parents=True)
            (movie_dir / "movie.nfo").write_text(
                "<movie><title>沙丘2</title><year>2024</year><tmdbid>693134</tmdbid></movie>",
                encoding="utf-8",
            )
            (movie_dir / "沙丘2.2024.2160p.mkv.strm").write_text("http://localhost:18080/strm/1", encoding="utf-8")

            # TV show with tvshow.nfo + Season 01 episodes E01, E02, E04
            tv_dir = root / "TV" / "庆余年 (2019) [tmdbid-95480]"
            s1 = tv_dir / "Season 01"
            s1.mkdir(parents=True)
            (tv_dir / "tvshow.nfo").write_text(
                "<tvshow><title>庆余年</title><year>2019</year><tmdbid>95480</tmdbid></tvshow>",
                encoding="utf-8",
            )
            for ep in (1, 2, 4):
                (s1 / f"庆余年 - S01E{ep:02d}.mkv.strm").write_text("http://localhost:18080/strm/ep", encoding="utf-8")

            res = scan_local_strm_inventory([str(root)], db_path=db_path)
            self.assertTrue(res["ok"])
            self.assertEqual(res["added_or_updated"], 4)
            self.assertEqual(res["removed"], 0)

            # 第二次扫描应命中 mtime 增量跳过
            res2 = scan_local_strm_inventory([str(root)], db_path=db_path)
            self.assertEqual(res2["added_or_updated"], 0)
            self.assertEqual(res2["unchanged"], 4)

            # 查询电影与剧集单集
            movies = has_local_movie(tmdb_id=693134, db_path=db_path)
            self.assertEqual(len(movies), 1)
            eps = get_local_inventory_episodes(tmdb_id=95480, season=1, db_path=db_path)
            self.assertEqual(eps, {1, 2, 4})

            summary = get_local_inventory_summary(db_path=db_path)
            self.assertEqual(summary["movie_count"], 1)
            self.assertEqual(summary["tv_series_count"], 1)
            self.assertEqual(summary["tv_episode_count"], 3)

            # 资源搜索结果标注「已在库 / 部分已有」
            annotated = annotate_items_with_local_inventory(
                [
                    {"title": "沙丘2 (2024) 4K HDR", "raw_text": "", "extra": {"tmdb_id": 693134}},
                    {"title": "庆余年 S01E02 2160p", "raw_text": "", "extra": {"tmdb_id": 95480}},
                    {"title": "庆余年 S01E03 2160p", "raw_text": "", "extra": {"tmdb_id": 95480}},
                ],
                db_path=db_path,
            )
            self.assertEqual(annotated[0]["extra"]["local_inventory"]["status"], "owned")
            self.assertEqual(annotated[1]["extra"]["local_inventory"]["status"], "owned")
            self.assertEqual(annotated[2]["extra"]["local_inventory"]["status"], "partial")

            # 删除一集后重新扫描，应从索引移除
            os.remove(s1 / "庆余年 - S01E04.mkv.strm")
            res3 = scan_local_strm_inventory([str(root)], db_path=db_path)
            self.assertEqual(res3["removed"], 1)
            self.assertEqual(get_local_inventory_episodes(tmdb_id=95480, season=1, db_path=db_path), {1, 2})

    def test_missing_episodes_track_and_targeted_keywords(self):
        comp = compute_missing_episodes([1, 2, 5, 6], total_episodes=10, aired_episodes=8)
        self.assertEqual(comp["missing"], [3, 4, 7, 8])
        self.assertEqual(comp["unaired"], [9, 10])
        self.assertEqual(comp["missing_ranges"], ["E03-E04", "E07-E08"])
        self.assertEqual(comp["track"][0]["state"], "owned")
        self.assertEqual(comp["track"][2]["state"], "missing")
        self.assertEqual(comp["track"][8]["state"], "unaired")

        kws = build_targeted_missing_keywords("庆余年", 2, [3, 4])
        self.assertIn("庆余年 S02E03", kws)
        self.assertIn("庆余年 第3集", kws)
        # 缺集超过 5 集时不拼单集词
        self.assertEqual(build_targeted_missing_keywords("庆余年", 2, [1, 2, 3, 4, 5, 6]), [])

    def test_fuse_guard_and_magnet_infohash(self):
        self.assertTrue(is_unsafe_fuse_path("/mnt/clouddrive/115"))
        self.assertTrue(is_unsafe_fuse_path("/data/rclone/115"))
        self.assertFalse(is_unsafe_fuse_path("/app/strm", fuse_prefixes=["/mnt/cd2"]))

        h1 = extract_magnet_infohash("magnet:?xt=urn:btih:ABCDEF0123456789ABCDEF0123456789ABCDEF01&dn=Test")
        h2 = extract_magnet_infohash("magnet:?xt=urn:btih:abcdef0123456789abcdef0123456789abcdef01&tr=udp://a")
        self.assertEqual(h1, h2)
        self.assertEqual(len(h1), 40)


if __name__ == "__main__":
    unittest.main()
