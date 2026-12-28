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


def discord_messages(status, events, previous, delivered=(), run_url=''):
    """Yield (alert channel or None for logs, message)."""
    if status is None:
        yield None, '⚠️ **SNS の取り方を点検できませんでした**'
        return
    for ch, result in status['channels'].items():
        name = NAMES.get(ch)
        if not name:
            continue
        subject = {'web': 'Web ページ', 'youtube': 'YouTube の動画情報'}.get(ch, f'{name} の投稿')
        if result['level'] == 'down' and ch not in delivered:
            link = f' [詳しく](<{run_url}>)' if run_url else ''
            yield ch, (f'🔴 **{subject}が読めなくなっています**{link}\n'
                       f'→ AI に「{name} の取り方を直して」と頼んでください')
        elif result['level'] == 'degraded' and previous.get('channels', {}).get(ch, {}).get('level') != 'degraded':
            yield None, f'🟡 **{subject}は別の方法で読めています**\n一部の取り方が使えなくなりました'
    seen = set()
    for line in events.splitlines():
        fields = line.split()
        parts = dict(p.split('=', 1) for p in fields[1:] if '=' in p)
        ch = parts.get('channel')
        name = NAMES.get(ch)
        if not name or (fields[0], ch) in seen:
            continue
        seen.add((fields[0], ch))
        if fields[0] == 'added_trial':
            yield None, f'🔧 **{name} の新しい取り方を試し始めました**'
        elif fields[0] == 'promoted':
            yield None, f'✅ **{name} の新しい取り方を正式に採用しました**'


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


def _read_json(path, default):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def _save_alerts(path, delivered):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(sorted(delivered)) + '\n', encoding='utf-8')
    tmp.replace(path)


def send_discord(status, events, previous, env, receipts=None):
    delivered = set()
    if status is not None and receipts is not None:
        prior = set(_read_json(receipts, []))
        delivered = {ch for ch in prior if status['channels'].get(ch, {}).get('level') == 'down'}
        if prior != delivered:
            _save_alerts(receipts, delivered)
    for alert, text in discord_messages(status, events, previous, delivered, env.get('RUN_URL')):
        url = env.get('DISCORD_WEBHOOK_ALERT' if alert else 'DISCORD_WEBHOOK_LOG')
        if not url:
            continue
        payload = {'content': text[:2000], 'allowed_mentions': {'parse': []}}
        if not alert:
            payload['flags'] = 4096
        try:
            if _post_discord(url, payload):
                if alert and receipts is not None:
                    delivered.add(alert)
                    _save_alerts(receipts, delivered)
                continue
        except Exception:
            # Transport exceptions may contain the webhook URL.
            pass
        print('Discord delivery failed', file=sys.stderr)


def discord_main(current, events, previous, env=os.environ):
    receipts = current.with_name('discord-alerts.json')
    if not (env.get('DISCORD_WEBHOOK_ALERT') or env.get('DISCORD_WEBHOOK_LOG') or receipts.exists()):
        return
    status = _read_json(current, {})
    before = _read_json(previous, {})
    if not isinstance(before, dict):
        before = {}
    if (not isinstance(status, dict) or not status.get('checked_at')
            or status['checked_at'] == before.get('checked_at')
            or not isinstance(status.get('channels'), dict) or not status['channels']
            or not all(isinstance(c, dict) and c.get('level') in ('ok', 'degraded', 'down')
                       for c in status['channels'].values())):
        send_discord(None, '', before, env)
        return
    changes = ''
    if env.get('DISCOVER_OUTCOME') == 'success' and events.is_file():
        changes = events.read_text(encoding='utf-8')
    send_discord(status, changes, before, env, receipts)


if __name__ == "__main__":
    if sys.argv[1] == '--discord':
        sys.exit(discord_main(*map(Path, sys.argv[2:])))
    sys.stdout.reconfigure(encoding="utf-8")
    status = json.load(open(sys.argv[1], encoding="utf-8"))
    events = open(sys.argv[2], encoding="utf-8").read() if len(sys.argv) > 2 else ""
    print(message(status, events))
