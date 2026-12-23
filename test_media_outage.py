# -*- coding: utf-8 -*-
"""モデルが使えない（404）障害の回帰テスト。2026-11-04〜12-23 に、固定したモデルが 404 になって
動画・画像の読み取りが全滅し、83件が試行上限に達して取り直しから永久に外れた。

  - ledger: その間の失敗を試行に数えず、候補に戻す。普通の失敗は従来どおり上限で止まる
  - ledger: Instagram の画像投稿（欠損は visual_content）も候補に入る。Threads は入らない
  - backfill: モデル 404・画像側の枠切れでも、1件で残りを止める。--rids で件を絞れる
  - media_health: 数日の全滅とモデル 404 を知らせる。正常な夜・保存の無い夜には鳴らない
標準ライブラリだけ・ネットワークに出ない。Gemini の呼び出し側（404→予備）は test_gemini_retry.py。
"""
import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from unittest.mock import patch

import backfill
import fetch_content
import ledger
import media_health

OLD = "2026-11-04.1"                      # 404 を exception:ClientError:404 と書いた版
C404 = "exception:ClientError:404"
GONE = ledger.MODEL_GONE


def rec(rid, day, video=None, image=None, route="x", missing=None, ver="2026-12-23.1", **kw):
    url = kw.pop("url", None) or ("https://www.instagram.com/p/A%d/" if route == "instagram"
                                  else "https://x.com/a/status/%d") % rid
    if missing is None:
        missing = (["video_content"] if video else []) + (["image_content"] if image else [])
    r = {"url": url, "route": route, "ok": True, "depth": "partial" if missing else "full",
         "missing": missing, "raindrop_id": rid, "rid_source": "exact", "attempt_seq": 1,
         "fetched_at": day + "T19:00:00Z", "fetcher_version": ver,
         "video_reason": video or "", "image_reason": image or ""}
    r.update(kw)
    return r


class Base(unittest.TestCase):
    TARGET = "2026-12-24"

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = t.name
        for p in (patch.dict(os.environ, {"FETCH_FACTS_DIR": self.dir}),
                  patch.object(ledger, "FACTS_DIR", self.dir),
                  patch.object(fetch_content, "FACTS_DIR", self.dir)):
            p.start()
            self.addCleanup(p.stop)

    def put(self, *recs):
        for r in recs:
            path = os.path.join(self.dir, r["fetched_at"][:10] + ".json")
            store = {}
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    store = json.load(f)
            store[r["url"]] = r
            with open(path, "w", encoding="utf-8") as f:
                json.dump(store, f)

    def cands(self):
        return sorted(g["key"][1] for g in ledger.backfill_candidates(self.TARGET))

    def group(self, rid):
        return ledger._build_groups(ledger._load_all_records())[("rid", rid)]


class LedgerTest(Base):
    def test_code_is_the_same_string_in_both_files(self):
        self.assertEqual(ledger.MODEL_GONE, fetch_content.MODEL_GONE)

    def test_past_404_does_not_exhaust(self):
        """この障害の実際の形: 404 が3晩で上限に達していた。"""
        for d in ("2026-12-01", "2026-12-02", "2026-12-03"):
            self.put(rec(1, d, video=C404, ver=OLD), rec(2, d, image=C404, ver=OLD))
        self.assertEqual(self.cands(), [1, 2])
        self.assertEqual(self.group(1)["attempt_count"], 0)

    def test_new_code_does_not_exhaust(self):
        for d in ("2027-05-01", "2027-05-02", "2027-05-03", "2027-05-04"):
            self.put(rec(1, d, video=GONE), rec(2, d, image=GONE))
        self.assertEqual(self.cands(), [1, 2])

    def test_other_failures_still_count(self):
        """404 と混ざっていても、普通の失敗が3回あれば止まる。直した版の ClientError:404
        （Files API など件ごとの 404）も普通の失敗として数える。"""
        for i, d in enumerate(("2026-12-01", "2026-12-02", "2026-12-03")):
            self.put(rec(1, d, video="exception:ServerError:503"), rec(2, d, video=C404))
        self.put(rec(1, "2026-12-04", video=C404, ver=OLD))
        self.assertEqual(self.cands(), [])
        self.assertEqual(self.group(1)["attempt_count"], 3)

    def test_primary_gone_and_fallback_busy_is_not_counted(self):
        busy = dict(primary_reason=GONE, fallback_reason="exception:ServerError:503")
        r = rec(1, "2026-12-01", video="exception:ServerError:503", **busy)
        self.assertTrue(ledger._is_model_outage(r))
        # 主が 404 でも、失敗の理由が Gemini 以外（中継など）なら件のせいなので数える
        self.assertFalse(ledger._is_model_outage(dict(r, video_reason="instagram_relay_unavailable")))
        # 予備で読めた回の失敗でもない
        self.assertFalse(ledger._is_model_outage(rec(1, "2026-12-01", primary_reason=GONE)))

    def test_instagram_photo_post_is_a_candidate(self):
        miss = ["visual_content", "audio_content"]
        self.put(rec(1, "2026-12-01", image=C404, route="instagram", missing=miss, ver=OLD))
        self.put(rec(2, "2026-12-01", route="threads", missing=miss, url="https://www.threads.com/@a/post/B"))
        self.put(rec(3, "2026-12-01", image="too_large", route="instagram", missing=miss))
        self.put(rec(4, "2026-12-01", route="instagram", missing=["audio_content"]))   # 読めた後の形
        self.assertEqual(self.cands(), [1])


class InstagramFactsTest(Base):
    def test_photo_post_records_which_model_answered(self):
        """画像投稿も、読めたモデルと主の失敗理由を facts に残す（media_health と ledger が見る）。"""
        og = ('<meta property="og:title" content="A on Instagram: &quot;cap&quot;">'
              '<meta property="og:description" content="1 likes, 0 comments - a on May 1, 2026: &quot;cap&quot;">')

        def read(*a, **k):
            fetch_content._last.update(model="yobi", primary_reason=GONE, primary_skipped=True)
            return "棚の写真。", ""

        with patch.object(fetch_content, "_get", return_value=(200, og)), \
             patch.object(fetch_content, "_instaloader_fetch", return_value={"ok": True, "images": ["https://x.fbcdn.net/1.jpg"]}), \
             patch.object(fetch_content, "_gemini_image_understanding", side_effect=read):
            r = fetch_content.fetch_instagram("https://www.instagram.com/p/AbC/")
        f = fetch_content._facts(r["url"], 0, r)
        self.assertEqual((f["image_model"], f["primary_reason"], f["image_summary"]), ("yobi", GONE, "棚の写真。"))
        self.assertEqual(f["missing"], ["audio_content"])


class BackfillTest(Base):
    def run_backfill(self, results, limit=5, **kw):
        """results: {rid: 書かせる失敗(rec の引数) か None=成功}。起動した rid の順と STATUS を返す。"""
        calls = []

        def fake(url, timeout, env):
            rid = int(url.rsplit("/", 1)[1])
            calls.append(rid)
            r = rec(rid, self.TARGET, **(results.get(rid) or {}))
            fetch_content.record_facts(r, day=self.TARGET)

        buf = io.StringIO()
        with patch.object(backfill, "RUN_ONE", fake), contextlib.redirect_stdout(buf):
            backfill.run(self.TARGET, limit, 3, False, 30, **kw)
        return calls, dict(re.findall(r"(\w+)=(\S+)", buf.getvalue()))

    def seed(self, n=4):
        self.put(*[rec(i, "2026-12-%02d" % i, video="exception:ServerError:503") for i in range(1, n + 1)])

    def test_model_gone_stops_after_one(self):
        self.seed()
        calls, st = self.run_backfill({i: {"video": GONE} for i in range(1, 5)})
        self.assertEqual(calls, [1])
        self.assertEqual((st["model_stopped"], st["quota_stopped"]), ("3", "0"))
        with open(os.path.join(self.dir, "runs", self.TARGET + ".json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["runs"][-1]["model_stopped"], 3)
        self.assertEqual(self.group(1)["attempt_count"], 1)   # 障害の回は数えない

    def test_image_side_quota_and_model_gone_also_stop(self):
        for reason, key in (("gemini_quota", "quota_stopped"), (GONE, "model_stopped")):
            with self.subTest(reason):
                self.setUp()
                self.seed()
                calls, st = self.run_backfill({i: {"image": reason} for i in range(1, 5)})
                self.assertEqual((calls, st[key]), ([1], "3"))

    def test_ordinary_failure_does_not_stop(self):
        self.seed()
        calls, st = self.run_backfill({1: {"video": "exception:ServerError:503"}})
        self.assertEqual(calls, [1, 2, 3, 4])
        self.assertEqual((st["model_stopped"], st["improved"]), ("0", "3"))

    def test_rids_filter_keeps_candidate_rules(self):
        self.seed()
        for d in ("2026-12-10", "2026-12-11", "2026-12-12"):
            self.put(rec(9, d, video="exception:ServerError:503"))     # 上限に達した件
        calls, st = self.run_backfill({}, rids={2, 4, 9})
        self.assertEqual((calls, st["candidates"]), ([2, 4], "2"))

    def test_new_summary_counts_as_improved_even_if_depth_is_same(self):
        old = rec(1, "2026-12-01", image=C404, missing=["article_body", "image_content"])
        new = rec(1, "2026-12-24", missing=["article_body"], image_summary="図。")
        self.assertTrue(backfill._improved(old, new))
        self.assertFalse(backfill._improved(new, new))


class HealthTest(Base):
    def health(self, today="2026-12-24", *extra):
        out = os.path.join(self.dir, "msg.txt")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = media_health.main(["--facts-dir", self.dir, "--today", today, "--out", out, *extra])
        text = ""
        if os.path.exists(out):
            with open(out, encoding="utf-8") as f:
                text = f.read()
        return rc, buf.getvalue(), text

    def test_three_dead_days_alert_and_two_do_not(self):
        self.put(rec(1, "2026-12-22", video=C404), rec(2, "2026-12-23", video=C404), rec(3, "2026-12-23", video=C404))
        self.assertEqual(self.health()[2], "")
        self.put(rec(4, "2026-12-24", video=C404))
        rc, line, text = self.health()
        self.assertEqual(rc, 0)
        self.assertIn("status=alert video=3/4 image=0/0", line)
        self.assertIn("動画の読み取りが3日続けて全滅（2026-12-22〜2026-12-24・4件）", text)

    def test_images_are_judged_apart_from_videos(self):
        for d in ("2026-12-22", "2026-12-23", "2026-12-24"):
            self.put(rec(1, d, image=C404), rec(2, d, video_summary="読めた。", video_understood=True))
        text = self.health()[2]
        self.assertIn("画像の読み取りが3日続けて全滅", text)
        self.assertNotIn("動画の読み取り", text)

    def test_one_success_resets(self):
        for d in ("2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24"):
            self.put(rec(1, d, video=C404))
        self.put(rec(2, "2026-12-23", video_summary="読めた。", video_understood=True))
        self.assertEqual(self.health()[2], "")

    def test_days_without_media_are_skipped_not_counted(self):
        for d in ("2026-12-18", "2026-12-20", "2026-12-24"):
            self.put(rec(1, d, video=C404))
        self.put(rec(2, "2026-12-22"))                          # 文だけの日
        self.assertIn("3日続けて全滅", self.health()[2])
        self.assertEqual(self.health(today="2027-01-20")[2], "")   # 古い記録だけでは鳴らない

    def test_relay_failures_alone_do_not_alert(self):
        for d in ("2026-12-22", "2026-12-23", "2026-12-24"):
            self.put(rec(1, d, video="instagram_relay_thumbnail_only"))
        self.assertIn("status=ok", self.health()[1])

    def test_model_gone_alerts_on_day_one_even_when_fallback_works(self):
        self.put(rec(1, "2026-12-24", video_summary="予備で読めた。", video_understood=True,
                     video_model="b", primary_reason=GONE))
        rc, line, text = self.health()
        self.assertIn("model_gone=yes", line)
        self.assertIn("_GEMINI_MODEL", text)
        self.put(rec(2, "2026-12-25", video_summary="読めた。", video_understood=True, video_model="a"))
        self.assertEqual(self.health(today="2026-12-25")[2], "")   # 直れば止む

    def test_no_records_is_not_ok(self):
        self.assertEqual(self.health()[0], 2)


if __name__ == "__main__":
    unittest.main()
