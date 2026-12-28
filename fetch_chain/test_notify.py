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
        conn.return_value.getresponse.side_effect = [limited, Mock(status=204), Mock(status=200)]
        notify.send_discord(self.status, 'promoted channel=web', {}, self.hooks)
        sleep.assert_called_once_with(0.75)
        requests = conn.return_value.request.call_args_list
        self.assertEqual([r.args[1] for r in requests], ['/alert', '/alert', '/log'])
        for r in requests:
            self.assertTrue(r.args[3]['User-Agent'])
            data = json.loads(r.args[2])
            self.assertEqual(data['allowed_mentions'], {'parse': []})
            self.assertEqual(data.get('flags'), 4096 if r.args[1] == '/log' else None)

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
        slack, discord = text.split('- name: Notify Discord', 1)
        self.assertIn('python notify.py ../state/status.json ../discover.txt', slack)
        step = discord.split('- name:', 1)[0]
        self.assertIn('continue-on-error: true', step)
        self.assertIn('!cancelled()', step)
        self.assertIn('python notify.py --discord', step)

    @patch('notify.os')
    @patch('http.client.HTTPSConnection')
    def test_stale_report_and_recovery(self, conn, env):
        env.environ = self.hooks
        conn.return_value.getresponse.return_value.status = 204
        current, events, previous = Mock(), Mock(), Mock()
        current.read_text.return_value = json.dumps(dict(self.status, checked_at='today'))
        events.read_text.return_value = 'promoted channel=web'
        previous.read_text.return_value = current.read_text.return_value
        notify.discord_main(current, events, previous)
        conn.assert_not_called()
        previous.read_text.return_value = json.dumps({'checked_at': 'yesterday',
                                                      'channels': {'x_post': {'level': 'ok'}}})
        notify.discord_main(current, events, previous)
        self.assertEqual(conn.return_value.request.call_count, 2)

    def test_changes(self):
        before = {'channels': {'threads': {'level': 'down'}, 'x_post': {'level': 'ok'}}}
        now = {'channels': {'threads': {'level': 'down'}, 'x_post': {'level': 'down'},
                            'web': {'level': 'degraded'}, 'instagram': {'level': 'ok'}}}
        events = 'added_trial channel=x_post name=m\npromoted channel=youtube\ncandidate_failed channel=web'
        messages = list(notify.discord_messages(now, events, before))
        self.assertEqual([(alert, text[0]) for alert, text in messages],
                         [(True, '🔴'), (False, '🟡'), (False, '🔧'), (False, '✅')])
        self.assertIn('AI に「X の取り方を直して」', messages[0][1])
        for _, text in messages:
            self.assertLessEqual(len(text.splitlines()), 5)
            self.assertLessEqual(len(text), 2000)
            self.assertTrue(text.splitlines()[0].endswith('**'))
        self.assertEqual(list(notify.discord_messages(before, '', before)), [])


if __name__ == "__main__":
    unittest.main()
