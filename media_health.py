#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""動画・画像の読み取り（Gemini）が止まっていることを見つけて、知らせる文を作る（読み取り専用）。

なぜ要るか: 読み取りが失敗しても夜間ランは ok のまま完走する。2026-11-04〜12-23 はモデルの 404 で
50日間1件も読めなかったのに、記録（fetch_facts）に残るだけで誰にも届かなかった。

全滅の条件（動画と画像は別々に数える）:
  読み取りを試した日が --days 日（既定3日）続けて成功0件で、失敗が合わせて3件以上。
  試していない日は数えないが、試した日どうしが7日を超えて離れたら、そこで切る。
  最後に試した日が7日より前なら知らせない。
失敗に数えるのは、Gemini に届いた失敗と、鍵やライブラリが無くて呼べなかった失敗（_REACHED）だけ。
後者は 2026-10-06〜13 に1週間気づかれなかった型。中継の不調・ダウンロードの失敗は数えない。

送る日: 全滅の条件を満たした日（記録の日付）の翌日と、その後は7日ごと。記録の日付だけから決まるので、
状態の保存は要らない。翌日にするのは、夜間の回の記録が「昨日」の日付で翌朝に載るため。
GitHub の定期実行がその日に動かなかったら、その回は送られず、次は7日後になる（毎日送るのをやめた代償）。

使い方:
  python3 media_health.py [--facts-dir fetch_facts] [--today YYYY-MM-DD] [--days 3] [--out 文を書くファイル]
出力: MEDIA_HEALTH: status=ok|alert send=yes|no video=<日数>/<件数> image=<…> と、全滅のときの理由の内訳。
      送る日だけ --out に1行の本文を書く（それ以外は空のファイル）。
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

HERE = os.path.dirname(os.path.abspath(__file__))
JST = datetime.timezone(datetime.timedelta(hours=9))
MIN_FAILURES = 3
WEEK = 7
_DAY_RE = re.compile(r"^\d{4}-\d\d-\d\d$")
# Gemini に届いた失敗と、鍵やライブラリが無くて呼べなかった失敗（gemini_unavailable）。exception: は google-genai の型（ClientError / ServerError）と、応答を待つ間に
# 切れた httpx の型だけ。urllib の HTTPError・URLError・TimeoutError は動画や画像のダウンロードの失敗。
_REACHED = re.compile(r"gemini_(?:model_not_found|unavailable|quota|timeout|empty_response)$"
                      r"|exception:(?:ClientError|ServerError|ReadTimeout|RemoteProtocolError)(?::\d+)?$")
KINDS = (("video", "動画"), ("image", "画像"))


def _date(day):
    return datetime.date.fromisoformat(day)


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
    """今まで続いている全滅の [(日付, 理由のリスト)]（古い順）。読めた日か7日を超える空きで切る。"""
    run = []
    for day in sorted(d for d in days if d <= today):
        ok = any(r.get(kind + "_summary") or (kind == "video" and r.get("video_understood"))
                 for r in days[day])
        fails = [r[kind + "_reason"] for r in days[day] if _REACHED.match(r.get(kind + "_reason") or "")]
        if ok:
            run = []
        elif fails:
            if run and (_date(day) - _date(run[-1][0])).days > WEEK:
                run = []
            run.append((day, fails))
    return run


def met_on(run, min_days):
    """全滅の条件を最初に満たした日。まだなら None。"""
    total = 0
    for i, (day, fails) in enumerate(run, 1):
        total += len(fails)
        if i >= min_days and total >= MIN_FAILURES:
            return day
    return None


def judge(days, today, min_days=3):
    """(ログに出す文, 今日送る本文。送らない日は "")。"""
    stats, detail, dead = [], [], []
    for kind, label in KINDS:
        run = streak(days, kind, today)
        reasons = collections.Counter(f for _d, fails in run for f in fails)
        stats.append("%s=%d/%d" % (kind, len(run), sum(reasons.values())))
        met = met_on(run, min_days)
        if met and (_date(today) - _date(run[-1][0])).days <= WEEK:
            dead.append((label, len(run), met))
            detail.append("  %s: %s〜%s・条件を満たした日 %s・%s" % (
                kind, run[0][0], run[-1][0], met, " ".join("%s=%d" % x for x in reasons.most_common())))
    text = ""
    # 動画と画像が両方なら早い方の日を基準にして、1つの障害で送る日を増やさない
    if dead and (_date(today) - _date(min(m for _l, _n, m in dead))).days % WEEK == 1:
        text = "🔴 %sの読み取りが%d日続けて全滅。直すまでカードは投稿文だけになります" % (
            "と".join(x[0] for x in dead), min(x[1] for x in dead))
    line = "MEDIA_HEALTH: status=%s send=%s %s" % (
        "alert" if dead else "ok", "yes" if text else "no", " ".join(stats))
    return "\n".join([line] + detail), text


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
    log, text = judge(days, a.today, a.days)
    print(log)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
