"""Offline recovery of work and earlier evidence without crossing chat boundaries."""
import json
from pathlib import Path
import tempfile
import unittest

from gateway import access, recall, tasks, work
from telegram.storage import connect, put
from worker.chat import prompt_for, CONTEXT


class RecallTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)/'state.db'
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        with self.db:
            put(self.db,'owner',10)
            access.grant(self.db,10,11,'developer')
            access.grant(self.db,10,12,'viewer')

    def exchange(self, uid, text, reply, chat=10, actor=10):
        with self.db:
            self.db.execute("""INSERT INTO inbox(update_id,text,status,chat_id,requested_by)
                VALUES (?,?,'running',?,?)""", (uid,text,chat,actor))
        tasks.finish(self.db,uid,reply)

    def memory(self, text, actor=10, chat=10):
        prompt = prompt_for(self.db,text,actor,chat)
        self.assertLessEqual(len(prompt.encode()),65536)
        return json.loads(prompt.split(CONTEXT)[-1])['recall']

    def test_older_russian_search_holds_and_work_after_restart(self):
        self.exchange(1,'AOF-87 Проверка клавиатуры','PR #15 failed on tablet. token=hidden')
        self.exchange(2,'Пока не заливай','Жду.')
        self.exchange(3,'Когда будет готово?', 'Напишу после проверки')
        for uid in range(4,23):
            self.exchange(uid,'unrelated','ok')
        with self.db:
            item=work.create(self.db,None,'Клавиатура','',source='jira',issue_key='AOF-87')
            work.hold(self.db,10,item['id'])
        self.db=connect(self.path)
        self.addCleanup(self.db.close)
        memory=self.memory('Что с клавиатурой?')
        self.assertIn('PR #15 failed',memory['related'][0]['reply'])
        self.assertNotIn('hidden',str(memory))
        self.assertEqual([x['kind'] for x in memory['reminders']],['hold','promise'])
        self.assertTrue(memory['work'][0]['held'])
        self.assertEqual(self.memory('AOF-87')['related'],memory['related'])
        self.assertFalse(self.memory('AOF-8')['related'])
        self.exchange(23,'Продолжай','Ок')
        self.assertEqual(self.memory('Что дальше?')['reminders'][0]['later'],'Продолжай')

    def test_group_recall_excludes_private_history_private_work_and_other_groups(self):
        self.exchange(1,'Hold private widget','private plan')
        self.exchange(2,'Hold widget','group plan',-1)
        self.exchange(3,'Hold widget','unrelated group',-2)
        with self.db:
            work.create(self.db,10,'widget','',issue_key='AOF-43')
            visible=work.create(self.db,None,'shared widget','',source='jira',issue_key='AOF-44')
        for uid in range(4,20):
            self.exchange(uid,'other','ok',-1)
        for actor in (10,11):
            result=self.memory('widget',actor,-1)
            self.assertEqual([x['issue'] for x in result['work']],['AOF-44'])
            self.assertIn('group plan',str(result))
            self.assertNotIn('private',str(result))
            self.assertNotIn('unrelated group',str(result))
        self.assertFalse(self.memory('widget',12,12))
        with self.db:
            put(self.db,'work-deleted:'+visible['id'],1)
        self.assertFalse(self.memory('widget',10,-1)['work'])

    def test_short_followup_gets_fresh_status_for_same_sender(self):
        with self.db:
            item=work.create(self.db,None,'Layout','',source='jira',issue_key='AOF-99')
        self.exchange(1,'AOF-99','Queued',-3)
        with self.db:
            work.hold(self.db,10,item['id'])
        self.assertTrue(self.memory('А сейчас?',10,-3)['work'][0]['held'])
        self.assertFalse(self.memory('А сейчас?',11,-3)['work'])

    def test_prior_attempts_are_scoped_and_flag_changed_requirements(self):
        with self.db:
            first,second=[work.create(self.db,None,key,source='jira',issue_key=key) for key in ('AOF-1','AOF-2')]
            for item in (first,second):
                self.db.execute("INSERT INTO coding_runs VALUES (?,?,1,'prior','blocked',?,1,1)",
                                (item['id'],item['id'],item['issue_key']))
        entries=recall.attempts(self.db,dict(first, attempt=2))
        self.assertEqual([e['result'] for e in entries], ['AOF-1'])
        self.assertFalse(entries[0]['same_scope'])
