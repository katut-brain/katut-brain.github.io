# -*- coding: utf-8 -*-
"""モデルが使えない（404）障害の回帰テスト。2026-11-04〜12-23 に、固定したモデルが 404 になって
動画・画像の読み取りが全滅し、83件が試行上限に達して取り直しから永久に外れた。

  - ledger: その間の失敗を試行に数えず、候補に戻す。普通の失敗は従来どおり上限で止まる
  - ledger: Instagram の画像投稿（欠損は visual_content）も候補に入る。Threads は入らない
  - backfill: モデル 404・画像側の枠切れでも、1件で残りを止める。--rids で件を絞れる
  - media_health: 数日の全滅を、最初と7日ごとに知らせる。正常な夜・Gemini に届いていない失敗では鳴らない
  - 手順書: Gemini で画像を読む Instagram の投稿は、1件ずつ timeout 付きで取る
標準ライブラリだけ・ネットワークに出ない。Gemini の呼び出し側（404→予備）は test_gemini_retry.py。
"""
import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from unittest import mock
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

    def test_primary_404_and_fallback_busy_is_counted(self):
        """主だけ 404 で予備が別の失敗なら、普通の失敗として数え、3回で止まる。"""
        for d in ("2026-12-01", "2026-12-02", "2026-12-03"):
            for rid, primary in ((1, C404), (2, GONE)):
                self.put(rec(rid, d, video="exception:ServerError:503", primary_reason=primary,
                             fallback_reason="exception:ServerError:503"))
        self.assertEqual(self.cands(), [])

    def test_old_404_then_new_version_stops_after_three(self):
        """旧版の 404（Files API の分も混ざりうる）は数えない。直した版では3回で必ず止まる。"""
        self.put(rec(1, "2026-12-01", video=C404, ver=OLD, attempt_seq=5))
        for i, d in enumerate(("2026-12-10", "2026-12-11", "2026-12-12")):
            self.assertEqual((self.cands(), self.group(1)["attempt_count"]), ([1], i))
            self.put(rec(1, d, video=C404))
        self.assertEqual((self.cands(), self.group(1)["attempt_count"]), ([], 3))

    def test_attempts_of_the_same_day_are_not_all_forgiven(self):
        """同じ日の記録は1件に畳まれ attempt_seq が増える。両方 404 で免除するのは最後の1回だけ。"""
        self.put(rec(1, "2026-12-10", video=GONE, attempt_seq=1))
        self.assertEqual(self.group(1)["attempt_count"], 0)
        self.put(rec(1, "2026-12-10", video=GONE, attempt_seq=3))
        self.assertEqual((self.cands(), self.group(1)["attempt_count"]), ([1], 2))
        self.put(rec(1, "2026-12-10", video=GONE, attempt_seq=4))
        self.assertEqual((self.cands(), self.group(1)["attempt_count"]), ([], 3))

    def test_instagram_photo_post_is_a_candidate(self):
        miss = ["visual_content", "audio_content"]
        self.put(rec(1, "2026-12-01", image=C404, route="instagram", missing=miss, ver=OLD))
        self.put(rec(2, "2026-12-01", route="threads", missing=miss, url="https://www.threads.com/@a/post/B"))
        self.put(rec(3, "2026-12-01", image="too_large", route="instagram", missing=miss))
        self.put(rec(4, "2026-12-01", route="instagram", missing=["audio_content"]))   # 読めた後の形
        self.assertEqual(self.cands(), [1])


class SummaryLeadTest(unittest.TestCase):
    """カードに載る先頭の文が、前置きでなく中身になる（2026-12-23 の実物2件と10〜11月の記録から）。"""

    def test_preamble_is_dropped(self):
        for pre in ("画像に記載されているテキストの内容は以下の通りです。画像が1枚のみのため、順番通りに全文を書き下します。",
                    "提供された画像は1枚のみであるため、その画像に含まれる情報を上部から下部へ、セクションおよびカード順に逐語で説明します。",
                    "動画の内容および音声について、以下の通り要約します。", "動画の画面と音声の内容をまとめると、以下のようになります。",
                    "提供された画像の内容を日本語で具体的に説明し、文字や数字を書き写します。"):
            self.assertEqual(fetch_content.clean_video_summary(pre), "", pre)
            self.assertEqual(fetch_content.clean_video_summary(pre + "廊下の壁が傷む。"), "廊下の壁が傷む。", pre)

    def test_content_sentence_is_kept(self):
        for s in ("この画像は、4つのポイントがまとめられています。", "Rhino 9の新機能を5つ紹介する内容です。新機能は以下の5点です。",
                  "日影の様子を示しており、以下のような手順が説明・実演されています。",
                  "登壇者はRhino 9の新しい断面表示機能を紹介します。", "動画の講師が、断面の描き方を順に説明します。",
                  "動画では、作者が壁の作り方を日本語字幕つきで紹介します。",
                  "動画では講師が耐震補強の費用と工期を日本語で説明します。",
                  "動画では工事費を約150万円、工期を約2週間と説明しており、作業内容は以下の通りです。最初に壁を撤去します。",
                  "画像の文字は講師が数字を書き写します。", "動画の音声は日本語です。"):
            self.assertEqual(fetch_content.clean_video_summary(s), s)

    def test_preamble_only_answer_is_a_failure_that_is_retried(self):
        """前置きだけの応答を成功にすると、中身が無いまま取り直しから外れる。"""
        pre = "動画の内容および音声について、以下の通り要約します。"
        up = mock.Mock(**{"state.name": "ACTIVE"})
        client = mock.Mock(**{"files.upload.return_value": up})
        for text, want in ((pre, ("", "gemini_empty_response")), (pre + "壁が傷む。", (pre + "壁が傷む。", ""))):
            with mock.patch.object(fetch_content, "_gemini_client", return_value=client), \
                    mock.patch.object(fetch_content, "_gemini_generate", return_value=mock.Mock(text=text)):
                self.assertEqual(fetch_content._upload_and_describe("x.mp4", 4000, fetch_content._new_deadline()), want)
        self.assertEqual(ledger._VIDEO_REASON_KIND["gemini_empty_response"], "transient")


class InstagramFactsTest(Base):
    def test_photo_post_records_which_model_answered(self):
        """画像投稿も、読めたモデルと主の失敗理由を facts に残す（media_health と ledger が見る）。"""
        og = ('<meta property="og:title" content="A on Instagram: &quot;cap&quot;">'
              '<meta property="og:description" content="1 likes, 0 comments - a on May 1, 2026: &quot;cap&quot;">')

        def read(*a, **k):
            fetch_content._last.update(model="yobi", primary_reason=C404)
            return "棚の写真。", ""

        with patch.object(fetch_content, "_get", return_value=(200, og)), \
             patch.object(fetch_content, "_instaloader_fetch", return_value={
                 "ok": True, "images": ["https://x.fbcdn.net/%d.jpg" % i for i in range(5)], "image_total": 6}), \
             patch.object(fetch_content, "_gemini_image_understanding", side_effect=read):
            r = fetch_content.fetch_instagram("https://www.instagram.com/p/AbC/")
        f = fetch_content._facts(r["url"], 0, r)
        self.assertEqual((f["image_model"], f["primary_reason"], f["image_summary"]), ("yobi", C404, "棚の写真。"))
        self.assertEqual((f["image_read"], f["image_total"]), (4, 6))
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

    def test_single_404_does_not_stop(self):
        """主だけ・予備だけの 404 では残りを止めない。"""
        self.seed()
        self.assertEqual(self.run_backfill({1: {"video": C404}})[0], [1, 2, 3, 4])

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
    def health(self, today="2026-12-25"):
        out = os.path.join(self.dir, "msg.txt")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = media_health.main(["--facts-dir", self.dir, "--today", today, "--out", out])
        text = ""
        if os.path.exists(out):
            with open(out, encoding="utf-8") as f:
                text = f.read()
        return rc, buf.getvalue(), text

    def dead(self, *days, **kw):
        for d in days:
            self.put(rec(1, d, video=kw.get("video", C404), image=kw.get("image")))

    def test_message_is_one_plain_line_and_details_go_to_the_log(self):
        self.dead("2026-12-22", "2026-12-23", "2026-12-24", image=C404)
        rc, log, text = self.health()
        self.assertEqual((rc, text), (0, "🔴 動画と画像の読み取りが3日続けて全滅。直すまでカードは投稿文だけになります"))
        self.assertIn("status=alert send=yes video=3/3 image=3/3", log)
        self.assertIn(C404, log)

    def test_two_days_do_not_alert(self):
        self.put(*[rec(i, "2026-12-23", video=C404) for i in range(1, 5)])
        self.dead("2026-12-24")
        self.assertEqual(self.health()[2], "")

    def test_images_are_judged_apart_from_videos(self):
        for d in ("2026-12-22", "2026-12-23", "2026-12-24"):
            self.put(rec(1, d, image=C404), rec(2, d, video_summary="読めた。", video_understood=True))
        self.assertTrue(self.health()[2].startswith("🔴 画像の読み取りが3日"))

    def test_one_success_resets(self):
        self.dead("2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24")
        self.put(rec(2, "2026-12-23", video_summary="読めた。", video_understood=True))
        self.assertIn("status=ok", self.health()[1])

    def test_gap_of_more_than_seven_days_cuts_the_run(self):
        self.dead("2026-12-09", "2026-12-16", "2026-12-23")             # 7日ずつ＝つながる
        self.assertIn("video=3/3", self.health(today="2026-12-24")[1])
        os.remove(os.path.join(self.dir, "2026-12-16.json"))
        self.dead("2026-12-15", "2026-12-24")                           # 15日と23日の間は8日＝切れる
        self.assertIn("status=ok send=no video=2/2", self.health()[1])

    def test_sent_on_the_day_after_and_then_weekly(self):
        days = ["2026-12-%02d" % d for d in range(1, 25)]
        self.dead(*days)                                                # 条件を満たすのは 12-03
        sent = [d for d in days if self.health(today=d)[2]]
        self.assertEqual(sent, ["2026-12-04", "2026-12-11", "2026-12-18"])

    def test_old_records_alone_do_not_alert(self):
        self.dead("2026-12-01", "2026-12-02", "2026-12-03")
        self.assertIn("status=ok", self.health(today="2026-12-11")[1])

    def test_only_failures_that_reached_gemini_are_counted(self):
        for reason in ("instagram_relay_thumbnail_only", "bad_content_type", "image_download_failed",
                       "deadline_skipped", "exception:HTTPError:404", "exception:URLError", "exception:TimeoutError"):
            self.dead("2026-12-22", "2026-12-23", "2026-12-24", video=reason, image=reason)
            self.assertIn("video=0/0 image=0/0", self.health()[1], reason)
        for reason in (GONE, "gemini_unavailable", "gemini_quota", "gemini_timeout", "exception:ServerError:503", "exception:ServerError",
                       "exception:RemoteProtocolError"):
            self.dead("2026-12-22", "2026-12-23", "2026-12-24", video=reason)
            self.assertIn("video=3/3", self.health()[1], reason)

    def test_no_records_is_not_ok(self):
        self.assertEqual(self.health()[0], 2)

    def test_sending_does_not_fail_the_workflow(self):
        """送った後に exit 1 しない。送信の失敗は python の例外でジョブが落ちる。"""
        job = _read(".github/workflows/fetch-chain-canary.yml").split("  media-health:")[1]
        self.assertTrue(job.rstrip().endswith("PY"))
        self.assertIn("urlopen(req, timeout=20)", job)


class PromptTest(unittest.TestCase):
    def test_instagram_posts_are_fetched_one_by_one_with_timeout(self):
        text = _read("cloud_routine_prompt.md")
        a = re.search(r"^   - \*\*グループA（.*$", text, re.M).group(0)
        b = re.search(r"^   - \*\*グループB（それ以外）.*$", text, re.M).group(0)
        self.assertIn("`instagram.com` のURL全般", a)
        self.assertNotIn("nstagram", b)

    def test_404_warning_is_only_expected_where_it_is_visible(self):
        line = next(x for x in _read("cloud_routine_prompt.md").splitlines() if "returned 404" in x)
        self.assertIn("手順4で直接動かした", line)
        self.assertIn("model_stopped", line)


def _read(name):
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), name), encoding="utf-8") as f:
        return f.read()


if __name__ == "__main__":
    unittest.main()
