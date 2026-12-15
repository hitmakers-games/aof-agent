import copy
import io
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from telegram import bot, api as telegram_api
from gateway import models


def message(update_id, text, sender=123):
    return {"update_id": update_id, "message": {"text": text,
            "chat": {"id": sender, "type": "private"},
            "from": {"id": sender, "is_bot": False}}}


class BotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "state.sqlite3"
        self.db = bot.connect(self.path)
        self.addCleanup(self.db.close)

    def handle(self, update, now=10):
        return bot.handle_update(self.db, update, now=now)

    def pair(self):
        with self.db:
            bot.access.configure_admin(self.db, '123')
        self.handle(message(1, '/start'))

    def test_private_admin_grant_downgrade_and_revocation(self):
        self.pair()
        self.handle(message(2, '/grant 456 admin'))
        self.assertEqual(bot.access.role(self.db, 456), 'admin')
        with self.db:
            bot.access.configure_admin(self.db, '123')
        self.handle(message(3, '/grant 789 admin', 456))
        self.assertEqual(bot.access.role(self.db, 789), 'admin')
        self.handle(message(4, '/revoke 123', 456))
        self.handle(message(5, '/grant 123 viewer', 456))
        self.assertEqual(bot.access.role(self.db, 123), 'admin')
        self.handle(message(6, 'pending admin request', 456))
        self.handle(message(7, '/grant 456 developer'))
        self.assertEqual(bot.access.role(self.db, 456), 'developer')
        self.assertEqual(self.db.execute('SELECT status FROM inbox WHERE update_id=6').fetchone(), ('cancelled',))
        self.handle(message(8, '/grant 456 admin', 456))
        self.assertEqual(bot.access.role(self.db, 456), 'developer')
        self.handle(message(9, '/revoke 789'))
        self.assertIsNone(bot.access.role(self.db, 789))

    def test_help_shows_status_with_an_optional_issue_key(self):
        self.pair()
        self.handle(message(2, '/help'))
        reply = self.db.execute('SELECT text FROM outbox ORDER BY id DESC LIMIT 1').fetchone()[0]
        self.assertIn('/status AOF-123',reply)

    def test_public_commands_and_private_membership_round_trip(self):
        self.pair()
        stranger = 456
        for uid, text in enumerate(('/start', '/help', '/status', '/grant 456 admin', 'hello'), 2):
            self.assertIsNone(self.handle(message(uid, text, stranger)))
        self.handle(message(7, '/whoami', stranger))
        api = Mock()
        while bot.deliver_one(self.db, api):
            pass
        self.assertEqual(api.call.call_args.kwargs['text'], 'Telegram ID: 456')
        self.assertEqual(api.call.call_args.kwargs['chat_id'], stranger)
        for uid, text in enumerate(('/grant 456 viewer', '/users', '/grant 456 developer'), 8):
            self.handle(message(uid, text))
        self.handle(message(11, '/help', stranger))
        self.assertNotIn('/tasks', self.db.execute('SELECT text FROM outbox WHERE chat_id=456 AND delivered=0').fetchone()[0])
        self.handle(message(12, '/revoke 456'))
        self.assertIsNone(self.handle(message(13, '/start', stranger)))
        self.assertEqual(self.db.execute('SELECT count(*) FROM inbox').fetchone()[0], 0)
        self.assertIsNone(bot.access.role(self.db, stranger))

    def test_menus_follow_grants_and_revocation_without_a_worker(self):
        self.pair()
        api = Mock()
        bot.sync_menu(self.db, api)
        names = lambda: {item['command'] for item in api.call.call_args.kwargs['commands']}
        self.assertEqual(names(), {'start','help','status','whoami','grant','revoke','users'})
        self.handle(message(2, '/grant 456 developer'))
        bot.sync_menu(self.db, api)
        self.assertEqual(names(), {'start','help','status','whoami'})
        self.assertNotIn('grant', names())
        self.handle(message(3, '/grant 456 viewer'))
        bot.sync_menu(self.db, api)
        self.assertEqual(names(), {'start', 'help', 'status', 'whoami'})
        self.handle(message(4, '/revoke 456'))
        bot.sync_menu(self.db, api)
        api.call.assert_called_with('deleteMyCommands', scope={'type':'chat','chat_id':456})
        self.assertEqual(self.db.execute('SELECT count(*) FROM inbox').fetchone()[0], 0)

    def test_deployed_bot_ignores_groups_edits_and_unknown_callbacks(self):
        self.pair()
        group = message(2, '/users')['message']
        group['chat'] = {'type': 'supergroup', 'id': -1}
        stranger = message(3, '/whoami', 456)['message']
        for uid, payload in enumerate(({'message': group}, {'edited_message': stranger},
                {'callback_query': {'from': stranger['from'], 'message': stranger, 'id': 'x'}}), 2):
            self.assertIsNone(self.handle({'update_id': uid, **payload}))
        self.assertFalse(bot.private_destination(self.db, -1))
        self.assertEqual(self.db.execute('SELECT count(*) FROM outbox').fetchone()[0], 1)

    def test_admin_setup_fails_closed_and_restarts_preserve_grants(self):
        for value in ('', 'admin', '-1', '0', str(2**63)):
            with self.assertRaises(ValueError):
                bot.access.configure_admin(self.db, value)
        self.pair()
        with self.db:
            bot.access.grant(self.db, 123, 456, 'viewer')
            bot.access.configure_admin(self.db, '123')
        self.assertEqual(bot.access.role(self.db, 456), 'viewer')
        with self.db:
            bot.access.configure_admin(self.db, '789')
        self.assertIsNone(bot.access.role(self.db, 123))
        self.assertIsNone(bot.access.role(self.db, 456))
        self.assertEqual(bot.access.role(self.db, 789), 'admin')

    def test_duplicate_updates_do_not_duplicate_inbox_or_add_acknowledgments(self):
        self.pair()
        update = message(2, "Investigate AOF-3350")
        self.handle(update)
        self.handle(copy.deepcopy(update))
        self.assertEqual(self.db.execute("SELECT text, status FROM inbox").fetchall(),
                         [("Investigate AOF-3350", "queued")])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 1)
        self.assertEqual(bot.setting(self.db, "offset"), "3")

    def test_unpaired_or_unauthorized_messages_are_not_saved_or_answered(self):
        self.pair()
        self.handle(message(2, "/start", sender=456))
        self.handle(message(3, "execute something", sender=456))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 1)

    def test_failure_rolls_back_inbox_and_offset_together(self):
        self.pair()
        with patch.object(models, "snapshot", side_effect=sqlite3.OperationalError("disk full")):
            with self.assertRaises(sqlite3.OperationalError):
                self.handle(message(2, "investigate request"))
        self.assertEqual(bot.setting(self.db, "offset"), "2")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0], 0)
        self.handle(message(2, "investigate request"))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0], 1)

    def test_report_is_only_delivered_to_owner_and_retried_after_failure(self):
        self.pair()
        api = Mock()
        api.call.side_effect = bot.TelegramError()
        with self.assertRaises(bot.TelegramError):
            bot.deliver_one(self.db, api)
        self.assertEqual(self.db.execute("SELECT delivered FROM outbox").fetchone()[0], 0)
        api.call.side_effect = None
        self.assertTrue(bot.deliver_one(self.db, api))
        self.assertEqual(api.call.call_args.kwargs["chat_id"], 123)
        self.assertFalse(bot.deliver_one(self.db, api))

    def test_unicode_reports_are_split_without_losing_text(self):
        text = "🙂hello\n" * 1000
        with self.db:
            bot.queue_report(self.db, text)
        chunks = [row[0] for row in self.db.execute("SELECT text FROM outbox ORDER BY id")]
        self.assertEqual("".join(chunks), text)
        self.assertTrue(all(len(part.encode("utf-16-le")) <= 7000 for part in chunks))

    def test_api_error_never_exposes_token_and_respects_rate_limit(self):
        token = "123:" + "x" * 30
        api = bot.Telegram(token)
        error = HTTPError("https://api.telegram.org/bot" + token, 429, "secret url", {},
                          io.BytesIO(b'{"parameters":{"retry_after":12}}'))
        with patch.object(telegram_api, "urlopen", side_effect=error):
            with self.assertRaises(bot.TelegramError) as caught:
                api.call("getMe")
        self.assertNotIn(token, str(caught.exception))
        self.assertEqual(caught.exception.retry_after, 12)
        with patch.object(telegram_api, "urlopen", side_effect=URLError(token)):
            with self.assertRaises(bot.TelegramError) as caught:
                api.call("getMe")
        self.assertNotIn(token, str(caught.exception))

    def test_irrelevant_and_malformed_updates_cannot_bind_owner(self):
        for value in [None, [], {}, {"update_id": 1, "message": None},
                      {"update_id": 2, "message": {"chat": None, "from": None}}]:
            self.handle(value)
        self.assertIsNone(bot.setting(self.db, "owner"))


if __name__ == "__main__":
    unittest.main()
