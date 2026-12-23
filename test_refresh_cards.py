# refresh_cards.py の回帰テスト。実際の reviews のカードの形（vdesc 末尾の
# 「今回は動画の内容を取得できなかった。※動画の内容は未取得」）で、
# 開示が消えて内容が入ること・他のカードとページの残りが1バイトも変わらないこと・
# 回収できていない rid に触らないこと・上限（rid 単位）を超えないこと・
# 書き直した後に check_disclosure が偽の違反を出さないことを見る。標準ライブラリのみ。
import contextlib
import io
import json
import os
import re
import shutil
import tempfile
import time
import unittest
from unittest import mock

import check_disclosure
import check_review_preserved
import fetch_content
import ledger
import refresh_cards

DISC = "今回は動画の内容を取得できなかった。※動画の内容は未取得"
MARK = "※動画の内容は未取得"


def card(rid, desc):
    return (
        '        <div class="vcard">\r\n'
        '          <a class="vlink" href="https://x.com/u/status/%d?s=12" target="_blank" rel="noopener">\r\n'
        '            <div class="vbody"><div class="vtitle">t%d</div><div class="vdesc">%s</div>'
        '<div class="vsaved">保存 10/4 14:34</div></div>\r\n'
        '          </a>\r\n'
        '          <button class="deepdive" data-rid="%d">AI</button>\r\n'
        '        </div>\r\n' % (rid, rid, desc, rid))


def page(*cards):
    return ('<html><head><style>.a{color:red}</style></head><body>\r\n<p>前文 ☆</p>\r\n'
            + "".join(cards) + '<footer>end</footer>\r\n</body></html>\r\n')


def rec(rid, understood, summary="", missing=None, day="2026-10-14", hour="10"):
    return {"url": "https://x.com/u/status/%d?s=12" % rid, "route": "x", "ok": True,
            "raindrop_id": rid, "fetched_at": "%sT%s:00:00Z" % (day, hour),
            "video_understood": understood, "video_summary": summary,
            "missing": missing if missing is not None else ([] if understood else ["video_content"]),
            "depth": "full" if understood else "partial", "attempt_seq": 1}


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.rv = os.path.join(self.d, "reviews")
        self.ff = os.path.join(self.d, "facts")
        self.fo = os.path.join(self.d, "files.txt")
        os.makedirs(self.rv)
        os.makedirs(self.ff)
        self._old = ledger.FACTS_DIR
        ledger.FACTS_DIR = self.ff

    def tearDown(self):
        ledger.FACTS_DIR = self._old
        shutil.rmtree(self.d, ignore_errors=True)

    def facts(self, *recs, **kw):
        day = kw.get("day", "2026-10-14")
        with open(os.path.join(self.ff, day + ".json"), "w", encoding="utf-8") as f:
            json.dump({r["url"]: r for r in recs}, f, ensure_ascii=False)

    def review(self, name, html):
        p = os.path.join(self.rv, name)
        with open(p, "w", encoding="utf-8", newline="") as f:
            f.write(html)
        return p

    def read(self, p):
        with open(p, encoding="utf-8", newline="") as f:
            return f.read()

    def run_main(self, *extra):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = refresh_cards.main(["--reviews-dir", self.rv, "--facts-dir", self.ff,
                                     "--files-out", self.fo, *extra])
        self.assertEqual(rc, 0)
        line = [l for l in buf.getvalue().splitlines() if l.startswith("CARD_REFRESH:")][-1]
        return dict(kv.split("=", 1) for kv in line.split()[1:])


class RefreshTest(Base):
    def test_disclosure_replaced_rest_untouched(self):
        a = card(1, "本文A。" + DISC)
        b = card(2, "本文B。" + DISC)   # 回収できていない
        c = card(3, "本文C。")
        old = page(a, b, c)
        p = self.review("2026-10-04.html", old)
        self.facts(rec(1, True, "**机の上で**組み立てる様子。<script>x</script>続き。"),
                   rec(2, False), rec(3, True, "x"))
        self.run_main("--apply")
        new = self.read(p)
        pre = old[:old.index("本文A。")]
        post = old[old.index("本文A。" + DISC) + len("本文A。" + DISC):]
        self.assertTrue(new.startswith(pre))
        self.assertTrue(new.endswith(post))
        mid = new[len(pre):len(new) - len(post)]
        self.assertTrue(mid.startswith("本文A。動画の内容：机の上で組み立てる様子。"))
        self.assertNotIn("<", mid)
        self.assertNotIn("未取得", mid)
        self.assertIn(b, new)
        self.assertIn(c, new)
        self.assertFalse(check_review_preserved.missing_cards(old, new))
        card1 = check_disclosure.extract_vcards(new)[0][0]["raw"]
        self.assertFalse(check_disclosure._marker_disclosed(
            check_disclosure.vdesc_text(card1), MARK))

    def test_uncollected_rid_untouched(self):
        old = page(card(2, "本文B。" + DISC))
        p = self.review("2026-10-04.html", old)
        self.facts(rec(2, False))
        self.run_main("--apply")
        self.assertEqual(self.read(p), old)

    def test_understood_but_no_summary_untouched(self):
        old = page(card(2, "本文B。" + DISC))
        p = self.review("2026-10-04.html", old)
        self.facts(rec(2, True, ""))
        self.run_main("--apply")
        self.assertEqual(self.read(p), old)

    def test_summary_present_but_not_understood_untouched(self):
        old = page(card(2, "本文B。" + DISC))
        p = self.review("2026-10-04.html", old)
        self.facts(rec(2, False, "古い要約。", missing=[]))
        self.run_main("--apply")
        self.assertEqual(self.read(p), old)

    def test_missing_video_content_still_untouched(self):
        old = page(card(2, "本文B。" + DISC))
        p = self.review("2026-10-04.html", old)
        self.facts(rec(2, True, "内容。", missing=["video_content"]))
        self.run_main("--apply")
        self.assertEqual(self.read(p), old)

    def test_latest_record_decides(self):
        # 古い成功の後に新しい失敗が来たら書き直さない
        old = page(card(2, "本文B。" + DISC))
        p = self.review("2026-10-04.html", old)
        self.facts(rec(2, True, "内容。", day="2026-10-13"), day="2026-10-13")
        self.facts(rec(2, False, day="2026-10-14", hour="23"), day="2026-10-14")
        out = self.run_main("--apply")
        self.assertEqual(self.read(p), old)
        self.assertEqual(out["candidates"], "0")
        # 逆順（古い失敗の後に新しい成功）なら書き直す
        self.facts(rec(2, False, day="2026-10-13"), day="2026-10-13")
        self.facts(rec(2, True, "内容。", day="2026-10-14", hour="23"), day="2026-10-14")
        self.run_main("--apply")
        self.assertNotIn(MARK, self.read(p))

    def test_limit_counts_rids(self):
        p = self.review("2026-10-04.html", page(*[card(i, "本文。" + DISC) for i in range(1, 9)]))
        self.facts(*[rec(i, True, "内容%d。" % i) for i in range(1, 9)])
        out = self.run_main("--apply", "--limit", "5")
        self.assertEqual((out["rewritten"], out["cards"]), ("5", "5"))
        self.assertEqual(self.read(p).count(MARK), 3)
        self.run_main("--apply", "--limit", "5")
        self.assertEqual(self.read(p).count(MARK), 0)

    def test_limit_is_per_rid_not_per_card(self):
        # rid 1 は2日・複数カードにあるが1件と数え、全部書き直す。rid 2 は上限で残る
        p1 = self.review("2026-10-04.html", page(card(1, "A。" + DISC), card(2, "B。" + DISC)))
        p2 = self.review("2026-10-05.html", page(card(1, "C。" + DISC)))
        self.facts(rec(1, True, "内容1。"), rec(2, True, "内容2。"))
        out = self.run_main("--apply", "--limit", "1")
        self.assertEqual((out["rewritten"], out["cards"]), ("1", "2"))
        self.assertEqual(self.read(p1).count(MARK), 1)
        self.assertEqual(self.read(p2).count(MARK), 0)
        self.assertEqual(sorted(self.read(self.fo).split()),
                         sorted([p1.replace(os.sep, "/"), p2.replace(os.sep, "/")]))

    def test_unrewritable_shapes_do_not_eat_limit(self):
        bad = [card(i, "本文<b>x</b>。" + DISC) for i in range(1, 6)]     # タグ入り=書き直せない
        good = [card(10, "本文。" + DISC), card(11, "本文。" + DISC)]
        p = self.review("2026-10-04.html", page(*(bad + good)))
        self.facts(*[rec(i, True, "内容。") for i in (1, 2, 3, 4, 5, 10, 11)])
        out = self.run_main("--apply", "--limit", "5")
        self.assertEqual((out["candidates"], out["skipped"], out["rewritten"]), ("7", "5", "2"))
        self.assertEqual(self.read(p).count(MARK), 5)

    def test_detect_only_does_not_write(self):
        old = page(card(1, "本文。" + DISC))
        p = self.review("2026-10-04.html", old)
        self.facts(rec(1, True, "内容。"))
        out = self.run_main()
        self.assertEqual(out["candidates"], "1")
        self.assertEqual(self.read(p), old)
        self.assertEqual(self.read(self.fo), "")   # 検出のみでも一覧は空にする

    def test_summary_length_capped(self):
        p = self.review("2026-10-04.html", page(card(1, "本文。" + DISC)))
        self.facts(rec(1, True, "あ" * 600))
        self.run_main("--apply")
        self.assertLessEqual(len(self.read(p)),
                             len(page(card(1, "本文。動画の内容："))) + 100 + 5)

    def test_unknown_shape_skipped(self):
        old = page(card(1, "本文。別の説明" + MARK))
        p = self.review("2026-10-04.html", old)
        self.facts(rec(1, True, "内容。"))
        out = self.run_main("--apply")
        self.assertEqual(self.read(p), old)
        self.assertEqual(out["skipped"], "1")

    def test_marker_added_by_fix_is_rewritten_and_text_kept(self):
        """check_disclosure --fix がマーカーだけ足したカードや、言い回しの違う開示。元の文は残す。"""
        for body in ("船の並ぶ港町を作った事例。", "続きと動画は今回取得できなかった。"):
            p = self.review("2026-10-04.html", page(card(1, body + MARK + "。")))
            self.facts(rec(1, True, "港を歩く。"))
            out = self.run_main("--apply")
            self.assertEqual(self.read(p), page(card(1, body + "後日の取り直しで読めた動画の内容：港を歩く。")))
            self.assertEqual(out["rewritten"], "1")
            self.assertEqual(self.run_main()["candidates"], "0")

    def test_video_sentence_that_says_more_is_kept(self):
        """動画のほかの欠損や範囲も述べた文は消さない（実カードにある言い回し）。"""
        for s in ("今回はログイン壁に阻まれ、キャプション・動画の内容とも取得できなかった。",
                  "今回は動画の内容を取得できなかったため、キャプションの範囲で要約した。",
                  "今回は動画の内容を取得できなかった（キャプションの範囲）。"):
            p = self.review("2026-10-04.html", page(card(1, "本文。" + s + MARK)))
            self.facts(rec(1, True, "港を歩く。"))
            self.run_main("--apply")
            self.assertEqual(self.read(p), page(card(1, "本文。" + s + "後日の取り直しで読めた動画の内容：港を歩く。")))

    def test_files_out_cleared_when_nothing_written(self):
        with open(self.fo, "w", encoding="utf-8") as f:
            f.write("reviews/stale.html\n")
        self.review("2026-10-04.html", page(card(1, "本文。")))
        self.run_main("--apply")
        self.assertEqual(self.read(self.fo), "")

    def test_marker_inside_summary_is_not_written(self):
        old = page(card(1, "本文。" + DISC))
        p = self.review("2026-10-04.html", old)
        self.facts(rec(1, True, "※動画の内容は未取得です"))
        out = self.run_main("--apply")
        self.assertEqual(self.read(p), old)
        self.assertEqual(out["skipped"], "1")

    def test_stale_default_files_out_is_cleared_first(self):
        stale = os.path.join(self.d, "default_files.txt")
        with open(stale, "w", encoding="utf-8") as f:
            f.write("reviews/stale.html\n")
        with mock.patch.object(refresh_cards, "DEFAULT_FILES_OUT", stale):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = refresh_cards.main(["--limit", "x"])   # 引数エラーでも先に空にする
        self.assertEqual(rc, 0)
        self.assertEqual(self.read(stale), "")

    def test_replace_failure_is_contained(self):
        old = page(card(1, "本文。" + DISC))
        p = self.review("2026-10-04.html", old)
        self.facts(rec(1, True, "内容。"))
        with mock.patch("refresh_cards.os.replace", side_effect=PermissionError("locked")):
            out = self.run_main("--apply")
        self.assertEqual(out["errors"], "1")
        self.assertEqual(out["rewritten"], "0")
        self.assertEqual(self.read(p), old)
        self.assertEqual(os.listdir(self.rv), ["2026-10-04.html"])   # .refresh.tmp を残さない
        self.assertEqual(self.read(self.fo), "")


class ImageRefreshTest(Base):
    """画像の読み取りに失敗した投稿が、取り直しで読めたらカードに入る。"""

    def img(self, rid, day, summary="", reason="", **kw):
        r = rec(rid, False, missing=[] if summary and not reason else ["image_content"], day=day)
        r.update(image_summary=summary, image_reason=reason, **kw)
        return r

    def go(self, desc, summary="棒グラフ。売上<3倍", recover=True):
        self.facts(self.img(1, "2026-12-01", reason="gemini_model_not_found"), day="2026-12-01")
        if recover:
            self.facts(self.img(1, "2026-12-24", summary), day="2026-12-24")
        p = self.review("2026-12-01.html", page(card(1, desc), card(2, "他。")))
        out = self.run_main("--apply")
        html = self.read(p)
        self.assertIn(card(2, "他。"), html)
        return re.search(r'vdesc">(.*?)</div>', html).group(1), out

    SUM = "後日の取り直しで読めた画像の内容（読めた範囲のみ）：棒グラフ。売上&lt;3倍。"

    def test_existing_text_is_never_removed(self):
        """点検で見つかった消し過ぎ。どの言い回しでも元の文は残り、追記だけになる。"""
        for desc in ("画像は売上推移を示し本文は未取得。", "本文。添付画像は未確認。",
                     "本文。添付画像の中身は今回取得できなかった。",
                     "要点。記事本文と画像の中身は取得できていない。"):
            got, out = self.go(desc)
            self.assertEqual(got, desc + self.SUM)
            self.assertEqual((out["rewritten"], out["files"].count("html")), ("1", 1))
        desc = "1つ目の特長はレイヤー分け。添付画像6枚の中身は今回は取得できなかった"   # 文末の「。」が無い
        self.assertEqual(self.go(desc)[0], desc + "。" + self.SUM)

    def test_scope_says_how_many_images_were_read(self):
        for read, total, want in ((4, 6, "（6枚のうち先頭4枚）"), (4, None, "（先頭4枚のみ）"),
                                  (2, 2, ""), (None, None, "（読めた範囲のみ）")):
            self.assertEqual(refresh_cards.image_scope({"image_read": read, "image_total": total}), want)
        self.facts(self.img(1, "2026-12-01", reason="x"), day="2026-12-01")
        self.facts(self.img(1, "2026-12-24", "図。", image_read=4, image_total=6), day="2026-12-24")
        p = self.review("2026-12-01.html", page(card(1, "本文。")))
        self.run_main("--apply")
        self.assertIn("本文。後日の取り直しで読めた画像の内容（6枚のうち先頭4枚）：図。</div>", self.read(p))

    def test_no_mention_is_appended_and_second_run_does_nothing(self):
        got, _ = self.go("ツールの紹介。")
        self.assertEqual(got, "ツールの紹介。" + self.SUM)
        self.assertEqual(self.run_main()["candidates"], "0")

    def test_card_already_describing_the_image_is_left_alone(self):
        got, out = self.go("添付図解は3層の構成。")
        self.assertEqual(got, "添付図解は3層の構成。")
        self.assertEqual((out["candidates"], out["described"]), ("0", "1"))

    def test_not_recovered_or_never_failed_is_untouched(self):
        self.assertEqual(self.go("本文。", recover=False)[0], "本文。")
        os.remove(os.path.join(self.ff, "2026-12-01.json"))
        self.facts(self.img(1, "2026-12-24", "最初から読めた。"), day="2026-12-24")
        self.assertEqual(self.run_main()["candidates"], "0")

    def test_partial_download_does_not_count_as_recovered(self):
        self.facts(self.img(1, "2026-12-24", "一部だけ。", reason="partial_download"), day="2026-12-24")
        self.assertEqual(self.go("本文。", recover=False)[0], "本文。")

    def test_video_disclosure_stays_at_the_end(self):
        """動画も未取得のカード。画像を先に入れても、動画の開示マーカーは文末に残る。"""
        got, _ = self.go("本文。" + DISC)
        self.assertEqual(got, "本文。" + self.SUM + DISC)
        self.assertTrue(check_disclosure._marker_disclosed(got, MARK))

    def test_video_and_image_recovered_together(self):
        self.facts(self.img(1, "2026-12-01", reason="gemini_model_not_found"), day="2026-12-01")
        r = dict(self.img(1, "2026-12-24", "図。"), video_understood=True, video_summary="歩く。")
        self.facts(r, day="2026-12-24")
        p = self.review("2026-12-01.html", page(card(1, "本文。" + DISC)))
        self.run_main("--apply")
        self.assertIn('vdesc">本文。後日の取り直しで読めた画像の内容（読めた範囲のみ）：図。動画の内容：歩く。</div>',
                      self.read(p))


class DisclosureAfterRefreshTest(Base):
    """旧日付の fetch_facts には missing=[video_content] が残る。書き直した後に偽の違反を出さない。"""

    def setUp(self):
        Base.setUp(self)
        self.old_rec = rec(1, False, day="2026-10-04")
        self.old_rec["video_reason"] = "gemini_unavailable"
        self.facts(self.old_rec, day="2026-10-04")
        self.p = self.review("2026-10-04.html", page(card(1, "本文A。" + DISC)))

    def violations(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            check_disclosure.main(["--all", "--since", "2026-09-15", "--facts-dir", self.ff,
                                   "--reviews-dir", self.rv])
        m = re.search(r"date=2026-10-04 duty=(\d+) disclosed=(\d+) violation=(\d+) excluded=(\d+)",
                      buf.getvalue())
        return tuple(int(x) for x in m.groups())

    def test_before_recovery_card_is_disclosed(self):
        self.assertEqual(self.violations(), (1, 1, 0, 0))

    def test_after_refresh_no_false_violation(self):
        self.facts(rec(1, True, "**机で**組み立てる様子。", day="2026-10-14"), day="2026-10-14")
        self.run_main("--apply")
        self.assertNotIn(MARK, self.read(self.p))
        self.assertEqual(self.violations(), (0, 0, 0, 1))

    def test_recovered_reason_recorded(self):
        self.facts(rec(1, True, "内容。"))
        self.run_main("--apply")
        r = check_disclosure.process_date(
            "2026-10-04", self.ff, self.rv, {}, {},
            recovered=check_disclosure.recovered_rids(self.ff))
        self.assertEqual((r.violation, r.excluded), (0, 1))
        self.assertEqual(r.excluded_records[0]["reason"], "recovered")

    def test_recovered_but_card_has_neither_content_nor_marker_is_a_violation(self):
        # 書き直しが skipped・要約なし・上限待ちで開示も内容も無いカードは、無開示の違反を隠さない
        self.facts(rec(1, True, "内容。"))
        self.review("2026-10-04.html", page(card(1, "本文A。")))
        self.assertEqual(self.violations(), (1, 0, 1, 0))

    def test_unrelated_heading_text_does_not_count_as_content(self):
        # 見出しだけ（無関係な文）では内容ありとみなさない
        self.facts(rec(1, True, "机の上で組み立てる様子。"))
        self.review("2026-10-04.html", page(card(1, "本文A。動画の内容：未確認")))
        self.assertEqual(self.violations(), (1, 0, 1, 0))

    def test_one_of_several_cards_refreshed_still_a_violation(self):
        # 同じ rid のカードが同日に2枚。1枚だけ書き直し済みで他は無開示 → 違反のまま
        self.facts(rec(1, True, "机の上で組み立てる様子。"))
        self.review("2026-10-04.html", page(card(1, "本文A。動画の内容：机の上で組み立てる様子。"),
                                            card(1, "本文A2。")))
        self.assertEqual(self.violations(), (1, 0, 1, 0))
        # 2枚とも書き直し済みなら除外
        self.review("2026-10-04.html", page(card(1, "本文A。動画の内容：机の上で組み立てる様子。"),
                                            card(1, "本文A2。動画の内容：机の上で組み立てる様子。")))
        self.assertEqual(self.violations(), (0, 0, 0, 1))

    def test_recovered_with_marker_pending_is_excluded(self):
        self.facts(rec(1, True, "内容。"))
        self.assertEqual(self.violations(), (0, 0, 0, 1))

    def test_broken_records_do_not_stop_the_check(self):
        # fetched_at が数値と文字列で混在 → ledger の並べ替えが落ちる。検査は従来どおり走る
        self.facts(dict(rec(1, True, "内容。"), fetched_at=12345), day="2026-10-14")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = check_disclosure.main(["--all", "--facts-dir", self.ff, "--reviews-dir", self.rv])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("DISCLOSURE_WARN: recovered_unavailable (TypeError)", out)
        self.assertIn("DISCLOSURE_CHECK: date=2026-10-04 duty=1 disclosed=1 violation=0", out)

    def test_unrecovered_missing_marker_is_still_a_violation(self):
        # 回収済みでない rid のカードからマーカーが消えていれば、従来どおり違反
        self.review("2026-10-04.html", page(card(1, "本文A。")))
        self.assertEqual(self.violations(), (1, 0, 1, 0))

    def test_later_failure_restores_duty(self):
        self.facts(rec(1, True, "内容。", day="2026-10-13"), day="2026-10-13")
        self.facts(rec(1, False, day="2026-10-14", hour="23"), day="2026-10-14")
        self.review("2026-10-04.html", page(card(1, "本文A。")))
        self.assertEqual(self.violations(), (1, 0, 1, 0))


class FactsPersistenceTest(Base):
    def test_facts_carry_video_summary_and_ledger_reads_it(self):
        d = os.path.join(self.d, "ff2")
        old = fetch_content.FACTS_DIR
        fetch_content.FACTS_DIR = d
        try:
            url = "https://x.com/u/status/1?s=12"
            res = {"ok": True, "type": "x", "video_understood": True, "has_video": True,
                   "text": "cap\n\n動画の内容: この動画は" + "机の上で組み立てる。" * 30,
                   "depth": "full", "missing": []}
            facts = fetch_content._facts(url, time.time(), res)
            fetch_content.record_facts(facts, day="2026-10-14")
        finally:
            fetch_content.FACTS_DIR = old
        self.assertLessEqual(len(facts["video_summary"]), 100)  # 公開リポに出す本文はカードに載る100字まで
        self.assertTrue(facts["video_summary"].startswith("机の上で"))
        ledger.FACTS_DIR = d
        recs = ledger._load_all_records()
        self.assertEqual(recs[0]["video_summary"], facts["video_summary"])
        # 区切りの無い text は空（本文全体を要約として保存しない）
        res3 = dict(res, text="キャプションだけ")
        self.assertEqual(fetch_content._video_summary(res3), "")
        # 動画なしは空
        res2 = dict(res, video_understood=False)
        self.assertEqual(fetch_content._facts(url, time.time(), res2)["video_summary"], "")

    def test_end_to_end_from_real_facts_file(self):
        p = self.review("2026-10-04.html", page(card(1, "本文。" + DISC)))
        url = "https://x.com/u/status/1?s=12"
        old = fetch_content.FACTS_DIR
        fetch_content.FACTS_DIR = self.ff
        try:
            res = {"ok": True, "type": "x", "video_understood": True, "has_video": True,
                   "text": "cap\n\n動画の内容: 机の上で組み立てる。", "depth": "full", "missing": []}
            with mock.patch.object(fetch_content, "_resolve_rid", return_value=(1, "exact")):
                facts = fetch_content._facts(url, time.time(), res)
            fetch_content.record_facts(facts, day="2026-10-14")
        finally:
            fetch_content.FACTS_DIR = old
        self.run_main("--apply")
        self.assertIn("動画の内容：机の上で組み立てる。", self.read(p))


if __name__ == "__main__":
    unittest.main()
