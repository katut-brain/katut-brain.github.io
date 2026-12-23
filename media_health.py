#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""動画・画像の読み取り（Gemini）が止まっていることを見つけて、知らせる文を作る（読み取り専用）。

なぜ要るか: 読み取りが失敗しても夜間ランは ok のまま完走する。2026-11-04〜12-23 はモデルの 404 で
50日間1件も読めなかったのに、記録（fetch_facts）に残るだけで誰にも届かなかった。

知らせる条件（動画と画像は別々に数える。どちらか一方でも当てはまれば知らせる）:
  1. 全滅: 読み取りを試した直近の日が --days 日（既定3日）続けて成功0件で、失敗が合わせて3件以上。
     試していない日は数えない（保存が無い日に鳴らさない）。最後に試した日が7日より前なら鳴らさない。
  2. モデルが使えない: 最後に試した日に、主か予備のモデルの 404（gemini_model_not_found）がある。
     予備で読めていても知らせる（もう片方も止まると全滅するので、その前に直す）。
Reel の中継の不調・許可外ホスト・サイズ超過など、読み取りまで進まなかった件は数えない
（Reel の中継は reel_health.py が見ている）。

使い方:
  python3 media_health.py [--facts-dir fetch_facts] [--today YYYY-MM-DD] [--days 3] [--out 文を書くファイル]
出力: MEDIA_HEALTH: status=ok|alert video=<連続日数>/<件数> image=<…> model_gone=yes|no
      知らせることがあれば --out に本文を書く（無ければ空のファイル）。
終了コード: 判定できたら0。記録が1件も読めなければ2（黙って ok にしない）。
呼び出し元: .github/workflows/fetch-chain-canary.yml の media-health ジョブ（毎日1回・Slack に流す）。
"""
import argparse
import collections
import datetime
import glob
import json
import os
import re
import sys

from ledger import MODEL_GONE

HERE = os.path.dirname(os.path.abspath(__file__))
JST = datetime.timezone(datetime.timedelta(hours=9))
MIN_FAILURES = 3
STALE_DAYS = 7
_DAY_RE = re.compile(r"^\d{4}-\d\d-\d\d$")
# Gemini まで進まなかった失敗
_NOT_READING = {"understanding_disabled", "no_mp4_variant", "host_not_allowed", "too_large",
                "instagram_reel_abandoned", "instagram_relay_unavailable",
                "instagram_relay_not_video", "instagram_relay_thumbnail_only"}
KINDS = (("video", "動画", "video_summary", "video_reason"),
         ("image", "画像", "image_summary", "image_reason"))


def load_days(facts_dir):
    """{日付: [レコード]}。壊れたファイルは飛ばす。"""
    out = {}
    for path in glob.glob(os.path.join(facts_dir, "*.json")):
        day = os.path.basename(path)[:-5]
        if not _DAY_RE.match(day):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                store = json.load(f)
        except (OSError, ValueError):
            print("::warning::media_health: %s を読めない" % path, file=sys.stderr)
            continue
        if isinstance(store, dict):
            out[day] = [r for r in store.values() if isinstance(r, dict)]
    return out


def streak(days, kind, today):
    """(連続で全滅している日付の新しい順のリスト, 理由の Counter)。"""
    _name, _label, ok_key, reason_key = kind
    bad_days, reasons = [], collections.Counter()
    for day in sorted((d for d in days if d <= today), reverse=True):
        ok, fails = 0, []
        for r in days[day]:
            if r.get(ok_key) or (reason_key == "video_reason" and r.get("video_understood")):
                ok += 1
            elif r.get(reason_key) and r[reason_key] not in _NOT_READING:
                fails.append(r[reason_key])
        if ok:
            break
        if fails:
            bad_days.append(day)
            reasons.update(fails)
    return bad_days, reasons


def model_gone(days, today):
    """最後に Gemini を試した日に、主か予備の 404 があるか。"""
    keys = ("video_reason", "image_reason", "primary_reason", "fallback_reason")
    for day in sorted((d for d in days if d <= today), reverse=True):
        tried = [r for r in days[day] if r.get("video_model") or r.get("image_model")
                 or any((r.get(k) or "").startswith(("exception:", "gemini_")) for k in keys)]
        if tried:
            return day if any(r.get(k) == MODEL_GONE for r in tried for k in keys) else ""
    return ""


def judge(days, today, min_days=3):
    """(状態の1行, 知らせる本文。無ければ "")。"""
    limit = (datetime.date.fromisoformat(today) - datetime.timedelta(days=STALE_DAYS)).isoformat()
    lines, stats = [], []
    for kind in KINDS:
        bad, reasons = streak(days, kind, today)
        total = sum(reasons.values())
        stats.append("%s=%d/%d" % (kind[0], len(bad), total))
        if len(bad) >= min_days and total >= MIN_FAILURES and bad[0] >= limit:
            why = "、".join("%s %d件" % x for x in reasons.most_common(3))
            lines.append("🔴 %sの読み取りが%d日続けて全滅（%s〜%s・%d件）。理由: %s"
                         % (kind[1], len(bad), bad[-1], bad[0], total, why))
    gone = model_gone(days, today)
    if gone and gone >= limit:
        lines.append("🔴 Gemini のモデルが使えなくなっている（%s に 404）。"
                     "fetch_content.py の _GEMINI_MODEL / _GEMINI_FALLBACK_MODEL を今あるモデルに替える。"
                     "失敗した分は、直せば夜間の取り直しに戻る" % gone)
    return ("MEDIA_HEALTH: status=%s %s model_gone=%s"
            % ("alert" if lines else "ok", " ".join(stats), "yes" if gone else "no"), "\n".join(lines))


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--facts-dir", default=os.path.join(HERE, "fetch_facts"))
    p.add_argument("--today", default=datetime.datetime.now(JST).date().isoformat())
    p.add_argument("--days", type=int, default=3)
    p.add_argument("--out")
    a = p.parse_args(argv)
    days = load_days(a.facts_dir)
    if not days:
        print("MEDIA_HEALTH: status=no_data dir=%s" % a.facts_dir)
        return 2
    line, text = judge(days, a.today, a.days)
    print(line)
    if text:
        print(text)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
