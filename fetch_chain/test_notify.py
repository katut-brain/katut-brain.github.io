import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import notify
from notify import message


def st(**chs):
    return {"channels": {ch: {"methods": [{"method": "m%d" % i, "ok": ok} for i, ok in enumerate(oks)]}
                         for ch, oks in chs.items()}}


def kind(text):
    return next(k for k in ('読めなくなっています', '別の方法で読めています', '試し始めました', '正式に採用しました') if k in text)


class NotifyTest(unittest.TestCase):
    def test_healthy_says_nothing(self):
        self.assertEqual(message(st(x_post=[True, True], youtube=[None, True])), "")  # 使えない(None)は壊れたと数えない

    def test_one_broken_and_all_broken(self):
        self.assertEqual(message(st(x_post=[False, True, True])), "🟡 X：取り方が1つ壊れた（ほかの取り方で読めている）")
        self.assertEqual(message(st(instagram=[False, False])), "🔴 Instagram：全部の取り方が壊れていて、今は読めない")

    def test_replacement_events(self):
        ev = ("added_trial channel=x_post name=x_publish_oembed replaces=x_fxtwitter\n"
              "candidate_failed channel=threads name=t why=x\npromoted channel=youtube name=yt_noembed after=7")
        self.assertEqual(message(st(), ev).splitlines(),
                         ["🔧 X：代わりの取り方を見つけて、試しに使い始めた", "✅ YouTube：試していた代わりの取り方を、正式に使うことにした"])


class DiscordTest(unittest.TestCase):
    status = {'channels': {'x_post': {'level': 'down'}}}
    hooks = {'DISCORD_WEBHOOK_ALERT': 'https://example.invalid/alert',
             'DISCORD_WEBHOOK_LOG': 'https://example.invalid/log'}

    @patch('http.client.HTTPSConnection')
    def test_unconfigured(self, conn):
        notify.send_discord(self.status, 'promoted channel=web', {}, {})
        conn.assert_not_called()

    @patch('time.sleep')
    @patch('http.client.HTTPSConnection')
    def test_delivery(self, conn, sleep):
        limited = Mock(status=429)
        limited.read.return_value = b'{"retry_after":0.75}'
        delivered = Mock(status=200)
        delivered.read.return_value = b'{"id":"123"}'
        conn.return_value.getresponse.side_effect = [limited, delivered, delivered]
        hooks = dict(self.hooks, DISCORD_WEBHOOK_LOG=self.hooks['DISCORD_WEBHOOK_LOG'] + '?thread_id=42')
        with redirect_stderr(io.StringIO()) as log:
            notify.send_discord(self.status, 'promoted channel=web', {}, hooks)
        self.assertEqual(log.getvalue(), '')
        sleep.assert_called_once_with(0.75)
        requests = conn.return_value.request.call_args_list
        self.assertEqual([r.args[1] for r in requests],
                         ['/alert?wait=true', '/alert?wait=true', '/log?thread_id=42&wait=true'])
        for r in requests:
            self.assertTrue(r.args[3]['User-Agent'])
            data = json.loads(r.args[2])
            self.assertEqual(data['allowed_mentions'], {'parse': []})
            self.assertEqual(data.get('flags'), 4096 if r.args[1].startswith('/log?') else None)

    @patch('http.client.HTTPSConnection')
    def test_requires_receipt(self, conn):
        for status, body in [(204, b''), (200, b'{}'), (200, b'not JSON'),
                             (200, b'{"id":null}'), (500, b'{"id":"123"}')]:
            with self.subTest(status=status, body=body), redirect_stderr(io.StringIO()) as log:
                response = conn.return_value.getresponse.return_value
                response.status = status
                response.read.return_value = body
                notify.send_discord(self.status, '', {}, self.hooks)
                self.assertIn('Discord delivery failed', log.getvalue())

    @patch('time.sleep')
    @patch('http.client.HTTPSConnection')
    def test_retry_limit(self, conn, sleep):
        limited = Mock(status=429)
        limited.read.return_value = b'{"retry_after":10.01}'
        conn.return_value.getresponse.return_value = limited
        url = self.hooks['DISCORD_WEBHOOK_ALERT']
        self.assertFalse(notify._post_discord(url, {}))
        sleep.assert_not_called()
        self.assertEqual(conn.return_value.request.call_count, 1)
        limited.read.return_value = b'{"retry_after":10}'
        self.assertFalse(notify._post_discord(url, {}))
        sleep.assert_called_once_with(10)
        self.assertEqual(conn.return_value.request.call_count, 3)

    @patch('http.client.HTTPSConnection')
    def test_failure_isolated(self, conn):
        conn.return_value.getresponse.side_effect = [OSError(self.hooks['DISCORD_WEBHOOK_ALERT']), Mock(status=302)]
        log = io.StringIO()
        with redirect_stderr(log), redirect_stdout(log):
            self.assertIsNone(notify.send_discord(self.status, 'promoted channel=web', {}, self.hooks))
        self.assertEqual(conn.return_value.request.call_count, 2)
        self.assertNotIn('example.invalid', log.getvalue())
        self.assertEqual(len(log.getvalue().splitlines()), 2)
        workflow = Path(__file__).resolve().parents[1] / '.github/workflows/fetch-chain-canary.yml'
        text = workflow.read_text(encoding='utf-8')
        discord = text.split('- name: Notify Discord', 1)[1]
        step, rest = discord.split('- name: Save the record', 1)
        save, slack = rest.split('- name: Notify Slack', 1)
        self.assertIn('python notify.py ../state/status.json ../discover.txt', slack)
        self.assertIn('continue-on-error: true', step)
        self.assertIn('!cancelled()', step)
        self.assertNotIn('steps.discover.outcome ==', step)
        self.assertIn('DISCOVER_OUTCOME: ${{ steps.discover.outcome }}', step)
        self.assertIn('RUN_URL:', step)
        self.assertIn('python notify.py --discord', step)
        self.assertIn('!cancelled()', save)
        self.assertIn('git add discord-alerts.json', save)

    def setUp(self):
        from tempfile import TemporaryDirectory
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.files = (root / 'status.json', root / 'events.txt', root / 'previous.json')
        self.receipts = root / 'discord-alerts.json'
        self.env = dict(self.hooks, DISCOVER_OUTCOME='success', RUN_URL='https://example.invalid/run')
        self.files[0].write_text(json.dumps(dict(self.status, checked_at='today')))
        self.files[1].write_text('')
        self.files[2].write_text(json.dumps(dict(self.status, checked_at='yesterday')))

    @patch('notify._post_discord', return_value=True)
    def test_receipts_and_recovery(self, post):
        notify.discord_main(*self.files, env={})
        post.assert_not_called()
        post.side_effect = [False, True, True]
        with redirect_stderr(io.StringIO()):
            notify.discord_main(*self.files, env=self.env)
        notify.discord_main(*self.files, env=self.env)
        self.assertEqual(json.loads(self.receipts.read_text()), ['x_post'])
        notify.discord_main(*self.files, env=self.env)
        self.assertEqual(post.call_count, 2)
        self.assertIn('[詳しく](<https://example.invalid/run>)', post.call_args.args[1]['content'].splitlines()[0])
        self.files[0].write_text(json.dumps({'checked_at': 'today', 'channels': {'x_post': {'level': 'ok'}}}))
        notify.discord_main(*self.files, env={})
        self.assertEqual(json.loads(self.receipts.read_text()), [])
        self.files[0].write_text(json.dumps(dict(self.status, checked_at='tomorrow')))
        notify.discord_main(*self.files, env=self.env)
        self.assertEqual(post.call_count, 3)

    @patch('notify._post_discord', side_effect=[True, OSError(), True])
    def test_only_retry_unconfirmed_channel(self, post):
        self.files[0].write_text(json.dumps({'checked_at': 'today', 'channels': {
            'x_post': {'level': 'down'}, 'web': {'level': 'down'}}}))
        with redirect_stderr(io.StringIO()):
            notify.discord_main(*self.files, env=self.env)
        self.assertEqual(json.loads(self.receipts.read_text()), ['x_post'])
        notify.discord_main(*self.files, env=self.env)
        self.assertEqual(post.call_count, 3)
        self.assertIn('Web ページ', post.call_args.args[1]['content'])
        self.assertEqual(json.loads(self.receipts.read_text()), ['web', 'x_post'])

    @patch('notify._post_discord', return_value=True)
    def test_stale_missing_or_invalid_report(self, post):
        self.receipts.write_text('["x_post"]')
        self.files[1].write_text('promoted channel=web')
        for body in (self.files[2].read_text(), '{', '{}', None):
            post.reset_mock()
            if body is None:
                self.files[0].unlink()
            else:
                self.files[0].write_text(body)
            notify.discord_main(*self.files, env=self.env)
            post.assert_called_once()
            url, payload = post.call_args.args
            self.assertEqual(url, self.hooks['DISCORD_WEBHOOK_LOG'])
            self.assertEqual(payload['flags'], 4096)
            self.assertIn('点検できませんでした', payload['content'])
            self.assertEqual(json.loads(self.receipts.read_text()), ['x_post'])

    @patch('notify._post_discord', return_value=True)
    def test_discovery_failure_and_duplicate_events(self, post):
        self.files[0].write_text(json.dumps({'checked_at': 'today', 'channels': {
            'x_post': {'level': 'down'}, 'web': {'level': 'degraded'}}}))
        self.files[1].write_text(('added_trial channel=web name=a\nadded_trial channel=web name=b\n'
                                  'promoted channel=web\npromoted channel=x_post\n') * 2)
        notify.discord_main(*self.files, env=dict(self.env, DISCOVER_OUTCOME='failure'))
        self.assertEqual([kind(c.args[1]['content']) for c in post.call_args_list], ['読めなくなっています', '別の方法で読めています'])
        post.reset_mock()
        notify.discord_main(*self.files, env=self.env)
        self.assertEqual([kind(c.args[1]['content']) for c in post.call_args_list], ['別の方法で読めています', '試し始めました', '正式に採用しました', '正式に採用しました'])

    def test_degraded_transitions(self):
        now = {'channels': {'x_post': {'level': 'degraded'}}}
        self.assertEqual(list(notify.discord_messages(now, '', now)), [])
        for level in ('ok', 'down'):
            before = {'channels': {'x_post': {'level': level}}}
            messages = list(notify.discord_messages(now, '', before))
            self.assertEqual([(alert, kind(text)) for alert, text in messages], [(None, '別の方法で読めています')])

    def test_changes(self):
        before = {'channels': {'threads': {'level': 'down'}, 'x_post': {'level': 'ok'}}}
        now = {'channels': {'threads': {'level': 'down'}, 'x_post': {'level': 'down'},
                            'web': {'level': 'degraded'}, 'instagram': {'level': 'ok'}}}
        events = 'added_trial channel=x_post name=m\npromoted channel=youtube\ncandidate_failed channel=web'
        messages = list(notify.discord_messages(now, events, before, {'threads'}))
        self.assertEqual([(alert, kind(text)) for alert, text in messages],
                         [('x_post', '読めなくなっています'), (None, '別の方法で読めています'), (None, '試し始めました'), (None, '正式に採用しました')])
        self.assertIn('AI に「X の取り方を直して」', messages[0][1])
        for _, text in messages:
            self.assertLessEqual(len(text.splitlines()), 5)
            self.assertLessEqual(len(text), 2000)
            self.assertTrue(text.splitlines()[0].endswith('**'))
        self.assertEqual(list(notify.discord_messages(before, '', before, {'threads'})), [])


if __name__ == "__main__":
    unittest.main()
