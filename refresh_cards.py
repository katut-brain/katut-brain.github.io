#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公開済みカードに、取り直しに成功した動画・画像の内容を書き入れる。

背景: 2026-10-06〜10-13 の gemini_unavailable は backfill（手順2.5）で取り直されるが、
select_targets は掲載済み rid を選び直さず、merge_review は追記だけ、check_disclosure --fix は
マーカーを足すだけなので、取れても公開済みカードが書き換わらない。この穴を塞ぐ。

検出（既定・読み取り専用）: ledger の rid グループの最新レコードが video_understood=true・
missing に video_content なし・video_summary あり、かつ reviews の data-rid 一致カードの .vdesc に
未取得マーカーが残っている rid（check_disclosure.recovered_rids を共用）。画像（2026-12-23 追加）は、
一度読み取りに失敗し（image_reason）その後に読めた（image_summary）rid のカードで、まだ追記が
無いもの。画像はスクリプトが読めなかった夜もエージェントが自分で見て書くことがあるので、既に画像の中身に
触れているカードは変えず、described として数えるだけにする。
書き直し（--apply）: そのカードの .vdesc の中身だけを変える。
画像は追記だけで、元の文は1文字も消さない:「後日の取り直しで読めた画像の内容：<要約>」。全部の画像を
読んだと記録から言えないときは「（6枚のうち4枚）」のように読んだ範囲を添える。
動画は「今回は動画の内容を取得できなかった。」（この形だけ）とマーカーを消し、「動画の内容：<要約>」を
末尾に入れる。それ以外の文は残し、「後日の取り直しで読めた動画の内容：<要約>」を足す。要約は外部由来なので HTML エスケープし、
長さは fetch_content.VIDEO_SUMMARY_MAX で切る。カード外のバイトは1つも変えない（newline="" で読み書き）。
書き直せる形のカードだけを先に選び、その rid を --limit 件（既定 5・rid 単位）まで処理する。
書き直せない形は skipped として数え、上限を食わせない。
書き直したファイルの一覧は --files-out（既定 /tmp/card_refresh_files.txt）に書く（手順8が読む）。
LLM は通さない。終了コードは常に0。
"""
import argparse
import glob
import html
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check_disclosure as cd  # noqa: E402
import fetch_content  # noqa: E402

MARKER = cd.MARKERS["video_content"]
LATER = "後日の取り直しで読めた"
IMAGE_ADDED = LATER + "画像の内容"   # 追記済みの目印（この後に読んだ範囲と「：」が続く）
# 動画が読めなかったことだけを述べた文。書き直しで消してよいのはこの形だけ
# （「キャプションの範囲」など、ほかのことも述べた文は残す）
_VIDEO_FAIL_SENTENCE = re.compile(r"今回は(?:添付|紹介)?動画の内容を取得できなかった")
# 画像が読めなかったと書いてあるカード（下の _IMAGE_DESCRIBED より優先して追記する）
_IMAGE_FAIL = re.compile(r"画像[^。]{0,20}(?:未確認|未取得|(?:取得でき|読み取れ|読め)(?:ていない|ていません|なかった|ず))")
# エージェントが画像を自分で見て書いたと読める語
_IMAGE_DESCRIBED = re.compile(
    r"画像の内容：|添付|図解|構成図|」図は|比較図|スクショ|スクリーンショット|写真|画面|レンダー|\d枚")
DEFAULT_LIMIT = 5
DEFAULT_FILES_OUT = "/tmp/card_refresh_files.txt"


def _summary_html(summary):
    """要約をカードに入れる形にする（整形・エスケープ・文末の「。」）。空なら ""。"""
    s = html.escape(fetch_content.clean_video_summary(summary), quote=True)
    return s + ("" if not s or s.endswith(("。", "…")) else "。")


def _split_video_disclosure(inner):
    """(前の文, 消してよい失敗の文があるか)。末尾が動画の未取得マーカーでなければ None。"""
    idx = inner.find(MARKER)
    if idx < 0 or inner[idx + len(MARKER):].strip("。 \t\r\n") != "":
        return None
    head = inner[:idx].rstrip()
    core = head[:-1] if head.endswith("。") else head
    cut = core.rfind("。")
    if _VIDEO_FAIL_SENTENCE.fullmatch(core[cut + 1:]):
        return (core[:cut + 1] if cut >= 0 else ""), True
    return head, False


def new_inner(inner, summary):
    """.vdesc の中身を書き直した文字列。書き直せない形なら None。"""
    parts = None if "<" in inner else _split_video_disclosure(inner)
    s = _summary_html(summary)
    if parts is None or not s:
        return None
    base, dropped = parts
    if not dropped and base and not base.endswith(("。", "！", "？", "」", "）")):
        return None   # 文の途中にマーカーがある。どこまでが本文か決められない
    out = base + ("" if dropped else LATER) + cd.REFRESHED_PREFIX + s
    return None if MARKER in out else out


def image_scope(rec):
    """読んだ範囲の断り。画像を全部読んだと記録から言えるときだけ ""。"""
    read, total = rec.get("image_read"), rec.get("image_total")
    if not isinstance(read, int) or read < 1:
        return "（読めた範囲のみ）"
    if not isinstance(total, int):
        return "（読めた%d枚のみ）" % read
    return "" if read >= total else "（%d枚のうち%d枚）" % (total, read)   # URL を使えない画像を飛ばすので「先頭」とは書かない


def new_inner_image(inner, summary, scope=""):
    """画像の要約を足した .vdesc の中身。書き直せない形なら None、既に画像に触れていれば ""。
    元の文字は1つも消さない（1か所に差し込むだけ）。"""
    s = _summary_html(summary)
    if "<" in inner or not s or MARKER in s:
        return None
    # 動画の未取得の開示が末尾にあれば、その手前に入れる（マーカーは文末に残す）
    parts = _split_video_disclosure(inner)
    if parts is None and MARKER in inner:
        return None
    pos = len(parts[0] if parts else inner.rstrip())
    body = inner[:pos]
    if not _IMAGE_FAIL.search(body) and _IMAGE_DESCRIBED.search(body):
        return ""
    stop = "" if not body or body.endswith(("。", "！", "？", "…")) else "。"
    return body + stop + IMAGE_ADDED + scope + "：" + s + inner[pos:]


def recovered_images(facts_dir):
    """{rid(str): (要約, 読んだ範囲の断り)}。画像の読み取りに失敗した記録があり、その後に読めた rid。"""
    old = cd.ledger.FACTS_DIR
    cd.ledger.FACTS_DIR = facts_dir
    try:
        groups = cd.ledger._build_groups(cd.ledger._load_all_records())
    finally:
        cd.ledger.FACTS_DIR = old
    out = {}
    for key, g in groups.items():
        failed = False
        for r in g["records"]:   # 古い順
            if r.get("image_reason"):
                failed = True
            elif failed and key[0] == "rid" and (r.get("image_summary") or "").strip():
                out[str(key[1])] = (r["image_summary"], image_scope(r))
    return out


def plan(reviews_dir, facts_dir):
    """([(path, rid, card, inner_span, new_inner or None)], described) を返す。
    対象は、動画の未取得マーカーが残る回収済み rid と、画像の内容がまだ無い回収済み rid のカード全部。
    described は、エージェントが既に画像の中身を書いていたので変えないカードの数。"""
    ok = {rid: r["video_summary"] for rid, r in cd.recovered_rids(facts_dir).items()
          if (r.get("video_summary") or "").strip()}
    ok_image = recovered_images(facts_dir)
    items, described = [], 0
    for path in sorted(glob.glob(os.path.join(reviews_dir, "*.html"))):
        try:
            _raw, cards = cd.load_review_cards(path)[:2]
        except Exception as e:
            print("CARD_REFRESH_WARN: %s: %s" % (os.path.basename(path), e))
            continue
        for c in cards:
            rid = c.get("rid")
            text = cd.vdesc_text(c["raw"])
            video = rid in ok and cd._marker_disclosed(text, MARKER)
            image = rid in ok_image and IMAGE_ADDED not in text
            if not video and not image:
                continue
            span = cd._vdesc_span(c["raw"])
            inner = c["raw"][span[0]:span[1]] if span else None
            new = None
            if inner is not None and image:
                new = new_inner_image(inner, *ok_image[rid])
                if new == "":
                    new = None
                    described += 1
                    if not video:
                        continue
            if inner is not None and video:
                new = new_inner(new or inner, ok[rid]) or new
            items.append((path, rid, c["start"], span, new))
    return items, described


def rewrite_file(path, edits):
    """edits=[(card_start, span, new_inner)] を path に適用する。書いたカード数を返す。"""
    raw, cards, _a, _b, malformed = cd.load_review_cards(path)
    if malformed:
        return 0
    pos_edits = sorted((cs + sp[0], cs + sp[1], new) for cs, sp, new in edits)
    out, pos = [], 0
    for a, b, new in pos_edits:
        out.append(raw[pos:a])
        out.append(new)
        pos = b
    out.append(raw[pos:])
    text = "".join(out)
    cards2, bad2 = cd.extract_vcards(text)
    if bad2 or len(cards2) != len(cards):
        return 0
    tmp = path + ".refresh.tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return len(pos_edits)


def _write_files_out(path, files):
    if not path:
        return
    try:
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write("".join(f + "\n" for f in files))
    except OSError as e:
        print("CARD_REFRESH_WARN: files-out を書けない: %s" % e)


def _truncate(path):
    """前の夜の一覧が残って誤って送られないよう、最初に空にする（書けなくても止めない）。"""
    try:
        with open(path, "w", encoding="utf-8"):
            pass
    except OSError:
        pass


def main(argv=None):
    _truncate(DEFAULT_FILES_OUT)
    p = argparse.ArgumentParser()
    p.add_argument("--apply", action="store_true", help="書き直す（既定は検出のみ）")
    p.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="rid 単位の上限")
    p.add_argument("--reviews-dir", default="reviews")
    p.add_argument("--facts-dir", default=cd.ledger.FACTS_DIR)
    p.add_argument("--files-out", default=DEFAULT_FILES_OUT)
    try:
        a = p.parse_args(argv)
    except SystemExit:
        print("CARD_REFRESH_ERROR: 引数が不正")
        return 0
    _truncate(a.files_out)
    limit = max(a.limit, 0)
    described = candidates = skipped = rewritten_rids = cards_written = errors = 0
    files = []
    try:
        items, described = plan(a.reviews_dir, a.facts_dir)
        rids = []
        for _p, rid, _c, _s, _n in items:
            if rid not in rids:
                rids.append(rid)
        can = [r for r in rids if any(i[1] == r and i[4] is not None for i in items)]
        candidates, skipped = len(rids), len(rids) - len(can)
        chosen = can[:limit]
        if a.apply:
            by_file = {}
            for path, rid, cs, span, new in items:
                if rid in chosen and new is not None:
                    by_file.setdefault(path, []).append((cs, span, new, rid))
            done_rids = set()
            for path, edits in sorted(by_file.items()):
                try:
                    n = rewrite_file(path, [e[:3] for e in edits])
                except Exception as e:
                    errors += 1
                    print("CARD_REFRESH_WARN: %s: %s: %s"
                          % (os.path.basename(path), type(e).__name__, e))
                    continue
                if n:
                    cards_written += n
                    done_rids.update(e[3] for e in edits)
                    files.append(path.replace(os.sep, "/"))
            rewritten_rids = len(done_rids)
            chosen = [r for r in chosen if r in done_rids]
    except Exception as e:
        errors += 1
        chosen = []
        print("CARD_REFRESH_WARN: %s: %s" % (type(e).__name__, e))
    if a.apply:
        _write_files_out(a.files_out, files)
    print("CARD_REFRESH: mode=%s candidates=%d skipped=%d limit=%d rewritten=%d cards=%d "
          "errors=%d described=%d rids=%s files=%s"
          % ("apply" if a.apply else "detect", candidates, skipped, limit, rewritten_rids,
             cards_written, errors, described, ",".join(chosen) or "-", ",".join(files) or "-"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
