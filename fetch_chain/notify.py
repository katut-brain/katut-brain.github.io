"""健康診断の結果を、Slack に流す短い文にする（2026-10-31・本人「全然わからない・もっと簡潔に」）。

  python notify.py <status.json> [<discover の出力>]   # 知らせることが無ければ何も出さない
"""
import http.client
import json
import os
from pathlib import Path
import sys
import time
from urllib.parse import urlsplit

NAMES = {"x_post": "X", "youtube": "YouTube", "instagram": "Instagram", "threads": "Threads", "web": "Web"}


def message(status, events=""):
    lines = []
    for ch, c in status.get("channels", {}).items():
        measured = [m for m in c.get("methods", []) if m.get("ok") is not None]
        bad = [m for m in measured if not m["ok"]]
        if not bad:
            continue
        name = NAMES.get(ch, ch)
        if len(bad) == len(measured):
            lines.append("🔴 %s：全部の取り方が壊れていて、今は読めない" % name)
        else:
            lines.append("🟡 %s：取り方が1つ壊れた（ほかの取り方で読めている）" % name if len(bad) == 1 else
                         "🟡 %s：取り方が%d個壊れた（ほかの取り方で読めている）" % (name, len(bad)))
    for e in events.splitlines():
        parts = dict(p.split("=", 1) for p in e.split()[1:] if "=" in p)
        name = NAMES.get(parts.get("channel"), parts.get("channel", ""))
        if e.startswith("added_trial"):
            lines.append("🔧 %s：代わりの取り方を見つけて、試しに使い始めた" % name)
        elif e.startswith("promoted"):
            lines.append("✅ %s：試していた代わりの取り方を、正式に使うことにした" % name)
    return "\n".join(lines)


def discord_messages(status, events, previous):
    for ch, result in status['channels'].items():
        name = NAMES.get(ch)
        if not name:
            continue
        subject = {'web': 'Web ページ', 'youtube': 'YouTube の動画情報'}.get(ch, f'{name} の投稿')
        if previous.get('channels', {}).get(ch, {}).get('level') == result['level']:
            continue
        if result['level'] == 'down':
            yield True, (f'🔴 **{subject}が読めなくなっています**\n'
                         f'→ AI に「{name} の取り方を直して」と頼んでください')
        elif result['level'] == 'degraded':
            yield False, f'🟡 **{subject}は別の方法で読めています**\n一部の取り方が使えなくなりました'
    for line in events.splitlines():
        fields = line.split()
        parts = dict(p.split('=', 1) for p in fields[1:] if '=' in p)
        name = NAMES.get(parts.get('channel'))
        if not name:
            continue
        if fields[0] == 'added_trial':
            yield False, f'🔧 **{name} の新しい取り方を試し始めました**'
        elif fields[0] == 'promoted':
            yield False, f'✅ **{name} の新しい取り方を正式に採用しました**'


def _post_discord(url, payload):
    target = urlsplit(url)
    if target.scheme != 'https' or not target.hostname:
        return False
    path = target.path + '?' + (target.query + '&' if target.query else '') + 'wait=true'
    headers = {'Content-Type': 'application/json', 'User-Agent': 'FetchChainCanary/1.0'}
    for attempt in range(2):
        conn = http.client.HTTPSConnection(target.hostname, target.port, timeout=5)
        try:
            conn.request('POST', path, json.dumps(payload).encode(), headers)
            response = conn.getresponse()
            if 200 <= response.status < 300:
                try:
                    receipt = json.loads(response.read())
                except ValueError:
                    return False
                return isinstance(receipt, dict) and bool(receipt.get('id'))
            if response.status != 429 or attempt:
                return False
            delay = float(json.loads(response.read())['retry_after'])
            if not 0 <= delay <= 10:
                return False
        finally:
            conn.close()
        time.sleep(delay)


def send_discord(status, events, previous, env):
    for alert, text in discord_messages(status, events, previous):
        url = env.get('DISCORD_WEBHOOK_ALERT' if alert else 'DISCORD_WEBHOOK_LOG')
        if not url:
            continue
        payload = {'content': text[:2000], 'allowed_mentions': {'parse': []}}
        if not alert:
            payload['flags'] = 4096
        try:
            if _post_discord(url, payload):
                continue
        except Exception:
            # Transport exceptions may contain the webhook URL.
            pass
        print('Discord delivery failed', file=sys.stderr)


def discord_main(current, events, previous):
    if not (os.getenv('DISCORD_WEBHOOK_ALERT') or os.getenv('DISCORD_WEBHOOK_LOG')):
        return
    status = json.loads(current.read_text(encoding='utf-8'))
    before = json.loads(previous.read_text(encoding='utf-8')) if previous.exists() else {}
    if status.get('checked_at') and status['checked_at'] == before.get('checked_at'):
        return  # The check did not produce a fresh report.
    send_discord(status, events.read_text(encoding='utf-8'), before, os.environ)


if __name__ == "__main__":
    if sys.argv[1] == '--discord':
        sys.exit(discord_main(*map(Path, sys.argv[2:])))
    sys.stdout.reconfigure(encoding="utf-8")
    status = json.load(open(sys.argv[1], encoding="utf-8"))
    events = open(sys.argv[2], encoding="utf-8").read() if len(sys.argv) > 2 else ""
    print(message(status, events))
