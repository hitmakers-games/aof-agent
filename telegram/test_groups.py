"""Group mentions never activate other users or disclose private history."""
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock

from gateway import access
from telegram.delivery import deliver_one
from telegram.storage import connect, put
from telegram.updates import handle_update


class GroupTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db=connect(Path(self.temp.name)/'state.sqlite3')
        self.addCleanup(self.db.close)
        self.number=0
        with self.db:
            put(self.db,'owner',123)
            put(self.db,'bot_username','AofAgentBot')
            put(self.db,'bot_id',777)
            access.ensure_owner(self.db)
            access.grant(self.db,123,456,'viewer')

    def message(self,text,actor=123,chat=-900,reply=None):
        self.number+=1
        handle_update(self.db,{'update_id':self.number,'message':{'text':text,'from':{'id':actor,'is_bot':False},
            'chat':{'id':chat,'type':'supergroup' if chat<0 else 'private'},'reply_to_message':reply}})

    def test_groups_are_silent_even_for_admin_and_existing_enabled_chats(self):
        with self.db:
            put(self.db, 'group:-900:enabled', 1)
        for actor in (123, 456, 999):
            for text in ('/whoami', '/users', '@AofAgentBot explain this'):
                self.message(text, actor=actor)
        for table in ('inbox', 'outbox', 'telegram_messages'):
            self.assertEqual(self.db.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 0)

    def test_preexisting_group_results_and_typing_are_suppressed(self):
        from telegram.bot import refresh_typing
        from telegram.storage import queue_report
        from time import time
        with self.db:
            put(self.db, 'group:-900:enabled', 1)
            put(self.db, 'engine_state', 'gateway')
            put(self.db, 'engine_heartbeat', time())
            put(self.db, 'typing-request:1', 1)
            self.db.execute("INSERT INTO inbox(update_id,text,status,chat_id,requested_by) VALUES (1,'old','running',-900,123)")
            queue_report(self.db, 'old group result', -900, authorized_by=123)
        api = Mock()
        refresh_typing(self.db, api)
        self.assertTrue(deliver_one(self.db, api))
        api.call.assert_not_called()
