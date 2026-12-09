#!/usr/bin/env python3
"""毎時の点検（AIなし）: Raindrop に「まだ取り込んでいない新しい保存」があるかだけを見る。

あれば GITHUB_OUTPUT に fire=true を書く（ワークフローがクラウドの毎朝の振り返りを軽い回で起動する）。
「新しい」＝Raindrop の最新50件のうち、capture_index.json（取り込み済みの rid の台帳）に無く、
かつ3時間以内に保存されたもの。台帳は取り込みの直後（手順2.1）に更新されるので、
同じ保存で何度も起動しない。夜間の回（JST 3:00〜5:30）は重なるので点検しない。
どんな失敗でも exit 0（無人で動き、Raindrop 側の不調でメールを増やさない）。
"""
import datetime
import json
import os
import subprocess
import sys
import urllib.request

JST = datetime.timezone(datetime.timedelta(hours=9))
QUIET = (datetime.time(3, 0), datetime.time(5, 30))  # 夜間の回（4:00 起動・長くて約35分）と重ねない。cron の遅れ分を見て3:00から
LOOKBACK = datetime.timedelta(hours=3)  # 台帳が更新されない失敗が続いても、同じ保存での起動は最大3回。取りこぼしは翌朝4:00の回が拾う
BUSY = datetime.timedelta(minutes=45)  # この間に作業ブランチへの送信か main の台帳の更新があれば、前の回がまだ動いているとみて今回は見送る（ブランチは取り込み後に消えるので、台帳の更新時刻も見る）


def known_rids(index):
    return {int(r) for d in (index.get("days") or {}).values() for r in d.get("rids", [])}


def recent_publish(branches, now):
    """claude/publish-<UTC YYYYMMDDHHMMSS>-<PID> のうち BUSY 以内のものがあるか。手順2.1が回の始まりの数分で送るので、動いている回の目印になる。"""
    for b in branches:
        try:
            ts = datetime.datetime.strptime(b.rsplit("claude/publish-", 1)[1][:14], "%Y%m%d%H%M%S").replace(tzinfo=datetime.timezone.utc)
        except (IndexError, ValueError):
            continue
        if timedelta_abs(now - ts) <= BUSY:
            return True
    return False


def timedelta_abs(d):
    return d if d >= datetime.timedelta(0) else -d


def decide(items, index, now, branches=(), last_index=None):
    """-> (fire, reason, new_count)。now は timezone 付き datetime。last_index は main で capture_index.json が最後に変わった時刻。"""
    t = now.astimezone(JST).time()
    if QUIET[0] <= t < QUIET[1]:
        return False, "nightly_window", 0
    if recent_publish(branches, now) or (last_index is not None and timedelta_abs(now - last_index) <= BUSY):
        return False, "busy", 0
    seen = known_rids(index)
    n = 0
    for it in items:
        try:
            created = datetime.datetime.fromisoformat(it["created"].replace("Z", "+00:00"))
        except (KeyError, AttributeError, ValueError, TypeError):
            continue  # 保存時刻や ID が読めない1件で、その時間の点検全体を落とさない
        if int(it["_id"]) not in seen and now - created <= LOOKBACK:
            n += 1
    return n > 0, ("new" if n else "none"), n


def main():
    out = os.environ.get("GITHUB_OUTPUT")
    fire, reason, n = False, "error", 0
    try:
        token = os.environ.get("RAINDROP_TOKEN", "")
        if not token:
            reason = "no_token"
        else:
            req = urllib.request.Request(
                "https://api.raindrop.io/rest/v1/raindrops/0?perpage=50&sort=-created",
                headers={"Authorization": "Bearer " + token})
            items = json.load(urllib.request.urlopen(req, timeout=30)).get("items", [])
            index = json.load(open("capture_index.json", encoding="utf-8"))
            try:
                refs = subprocess.run(["git", "ls-remote", "--heads", "origin", "claude/publish-*"],
                                      capture_output=True, text=True, timeout=60).stdout.split()
            except Exception:  # noqa: BLE001  取れなければ「前の回は無い」として進める
                refs = []
            try:
                ct = subprocess.run(["git", "log", "-1", "--format=%ct", "--", "capture_index.json"],
                                    capture_output=True, text=True, timeout=60).stdout.strip()
                last_index = datetime.datetime.fromtimestamp(int(ct), datetime.timezone.utc) if ct else None
            except Exception:  # noqa: BLE001
                last_index = None
            fire, reason, n = decide(items, index, datetime.datetime.now(datetime.timezone.utc), refs, last_index)
    except Exception as e:  # noqa: BLE001
        print("::warning::capture_poll: %s: %s" % (type(e).__name__, e))
    print("POLL: fire=%s reason=%s new=%d" % (str(fire).lower(), reason, n))
    if out:
        with open(out, "a") as f:
            f.write("fire=%s\n" % str(fire).lower())


if __name__ == "__main__":
    main()
    sys.exit(0)
