"""The real queue and delivery boundary with a synthetic Telegram destination."""
import unittest
from unittest.mock import Mock, patch

from coding import queue
from gateway import access, jira_intake, reports, work
from telegram import delivery
from telegram.storage import connect, put


class ReportsTest(unittest.TestCase):
    def setUp(self):
        self.db = connect(':memory:')
        self.addCleanup(self.db.close)
        self.api = Mock()
        self.api.call.return_value={'message_id':17}
        self.issue = {'key':'AOF-123','id':'123','fields':{'summary':'Demo','description':'Details',
            'assignee':{'accountId':'bot'},'status':{'id':'10000','statusCategory':{'key':'new'}}}}
        with self.db:
            access.configure_admin(self.db,'10')
            jira_intake.reconcile(self.db,'AOF-123','123',*jira_intake.scope(self.issue),True)
        self.item = queue.claim(self.db,jira=True)

    def send(self):
        while delivery.deliver_one(self.db,self.api):
            pass
        return [call.kwargs['text'] for call in self.api.call.call_args_list]

    def test_private_reports_follow_last_assignment_and_keep_group_status(self):
        from gateway import subscriptions
        jira = Mock(config={'accountId':'bot'})
        def page(offset, author, last):
            return {'startAt':offset, 'isLast':last, 'values':[{'author':{'accountId':author},
                    'items':[{'fieldId':'assignee','to':'bot'}]}]}
        jira.request.side_effect = [page(0,'me',False), page(1,'other',True)]
        with self.db:
            put(self.db, 'jira-owner-account:10', 'me')
        reports.route(self.db, jira, self.issue, self.item)
        queue.finish(self.db,self.item,'failed','private details')
        self.assertEqual(self.send(), [])
        self.assertEqual(subscriptions.group_text(work.get(self.db,'AOF-123')), 'AOF-123 — ошибка при выполнении')

    def test_verified_assigner_needs_a_private_chat_and_current_access(self):
        from gateway import subscriptions
        jira = Mock(config={'accountId':'bot'})
        jira.request.return_value = {'startAt':0,'isLast':True,'values':[
            {'author':{'accountId':'account:42'},'items':[{'fieldId':'assignee','to':'bot'}]}]}
        with self.db:
            access.grant(self.db,10,20,'developer')
            put(self.db,'jira-owner-account:10','me')
            put(self.db,'jira-assigner:20','account:42')
        reports.route(self.db,jira,self.issue,self.item)
        self.assertIsNone(reports.recipient(self.db,self.item))
        with self.db:
            self.db.execute("INSERT INTO telegram_messages VALUES (20,1,20,'member',0,'hello',0)")
            put(self.db,'telegram:chat:20:title','member')
            put(self.db,'jira-report-group','{"chat":-111}')
            self.db.execute("INSERT INTO telegram_messages VALUES (-111,2,20,'member',0,'hello',0)")
            reports.milestone(self.db,self.item,'Проверил рейтинг.','Скрыть из поиска?','internal detail')
        self.assertEqual(len(self.send()),1)
        self.assertEqual(self.api.call.call_args.kwargs['chat_id'],20)
        queue.finish(self.db,self.item,'blocked','internal detail')
        public = subscriptions.group_text(work.get(self.db,'AOF-123'),self.db)
        self.assertIn('AOF-123 · Demo',public)
        self.assertNotIn('Скрыть из поиска?',public)
        public = subscriptions.group_text(work.get(self.db,'AOF-123'),self.db,now=10**11)
        self.assertIn('@member',public)
        self.assertIn('Скрыть из поиска?',public)
        self.assertEqual(subscriptions.group_title('Проблема {{player123456||Тест}}'), 'Проблема')
        self.assertFalse(subscriptions.group_title('token=secret'))
        self.assertNotIn('internal detail',public)
        with self.db:
            put(self.db,'jira-assigner:20','different')
        self.assertEqual(len(self.send()),1)

    @patch.dict('os.environ',TELEGRAM_GROUP_IDS='-111')
    def test_public_progress_and_answered_question(self):
        from gateway import subscriptions
        import time
        with self.db:
            put(self.db,'jira-report-group','{"chat":-111,"actor":10,"next":0,"previous":{}}')
            put(self.db,'jira-owner-account:10','account')
            put(self.db,'jira-assignment:'+self.item['id'],'1:account')
            reports.milestone(self.db,self.item,'Нашёл причину.','Какой сервер?', 'private note')
            subscriptions.flush_group(self.db,time.time())
        self.assertEqual(len(self.send()),1)
        self.assertEqual(self.api.call.call_args.kwargs['chat_id'],10)
        self.assertIn('Какой сервер?',self.send()[-1])
        with self.db:
            reports.received(self.db,10,{'chat':{'id':10},'reply_to_message':{'message_id':17},'text':'EN'})
            subscriptions.flush_group(self.db,time.time()+1000)
            reports.milestone(self.db,self.item,'Проверил исправление.',None,'private')
            subscriptions.flush_group(self.db,time.time()+1100)
        self.assertEqual(len(self.send()),1)
        queue.finish(self.db,self.item,'completed','Private result')
        with self.db:
            subscriptions.flush_group(self.db,time.time()+1200)
        self.assertEqual(len(self.send()),2)
        self.assertEqual(self.api.call.call_args.kwargs['chat_id'],-111)
        self.assertIn('Проверил исправление.',self.send()[-1])
        self.assertNotIn('private',self.send()[-1].lower())

    def test_private_failure_falls_back_without_private_context(self):
        from gateway import subscriptions
        from telegram.api import TelegramError
        with self.db:
            put(self.db,'jira-report-group','{"chat":-111,"actor":10,"next":0,"previous":{}}')
            put(self.db,'jira-owner-account:10','account')
            put(self.db,'jira-assignment:'+self.item['id'],'1:account')
            reports.milestone(self.db,self.item,'Нашёл причину.','Какой сервер?', 'private note')
        self.api.call.side_effect=TelegramError(403)
        self.send()
        text=subscriptions.group_text(work.get(self.db,'AOF-123'),self.db)
        self.assertIn('Какой сервер?',text)
        self.assertNotIn('private note',text)

    def test_owner_assignment_and_unavailable_history(self):
        jira = Mock(config={'accountId':'bot'})
        self.issue['fields']['creator'] = {'accountId':'other'}
        jira.request.side_effect = [OSError(), {'startAt':0,'isLast':True,'values':[
            {'author':{'accountId':'me'},'items':[{'fieldId':'assignee','to':'bot'}]}]}]
        with self.db:
            put(self.db, 'jira-owner-account:10', 'me')
        reports.route(self.db, jira, self.issue, self.item)
        with self.db:
            reports.note(self.db,work.get(self.db,'AOF-123'),'progress','unknown')
        self.assertEqual(self.send(), [])
        reports.route(self.db, jira, self.issue, self.item)
        queue.finish(self.db,self.item,'blocked','owner result')
        self.assertIn('owner result', self.send()[0])

    def test_quiet_until_completion_with_watch_off(self):
        self.assertEqual(self.send(),[])
        queue.finish(self.db,self.item,'ready_for_review','Локальная правка')
        self.assertEqual(len(self.send()),1)
        self.assertIn('PR не открыт',self.send()[0])
        self.assertEqual(self.api.call.call_args.kwargs['chat_id'],10)

    def test_subscription_sends_only_new_outcomes(self):
        from gateway import subscriptions
        import time
        now = time.time()
        with self.db:
            subscriptions.watch(self.db,10,10,'jira',minutes=5)
            subscriptions.flush(self.db,now+310)
            self.db.execute("UPDATE work_items SET checkpoint='Checking' WHERE id=?", (self.item['id'],))
            subscriptions.flush(self.db,now+620)
        self.assertEqual(self.send(),[])
        with self.db:
            self.db.execute("UPDATE work_items SET state='completed' WHERE id=?", (self.item['id'],))
            subscriptions.flush(self.db,now+930)
            subscriptions.flush(self.db,now+1240)
        self.assertEqual(self.send(),['AOF-123: completed'])

    def test_suppress_progress_and_deliver_failure(self):
        current = work.get(self.db,'AOF-123')
        with self.db:
            reports.note(self.db,current,'progress','Проверяю журнал')
            reports.note(self.db,current,'progress','Проверяю снова')
        self.assertEqual(self.send(),[])
        queue.finish(self.db,self.item,'blocked','Проверка\nLimitations\nНет доступа. token=private')
        messages=self.send()
        self.assertEqual(len(messages),1)
        self.assertIn('Нет доступа',messages[-1])
        self.assertNotIn('private',messages[-1])

    def test_skip_obsolete_progress_and_withdrawn_work(self):
        with self.db:
            reports.note(self.db,work.get(self.db,'AOF-123'),'progress','Долго')
        queue.finish(self.db,self.item,'failed','Ошибка')
        self.assertEqual(len(self.send()),1)
        self.assertIn('Ошибка',self.send()[0])
        self.assertNotIn('Долго',self.send()[0])

    def test_delayed_confirmation_and_new_owner(self):
        queue.finish(self.db,self.item,'checking_jira','Результат')
        self.assertEqual(self.send(),[])
        jira=Mock(config={'accountId':'bot'})
        jira.execute.return_value=self.issue
        for _ in range(2):
            jira_intake.confirm_result(self.db,jira,self.item['id'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM outbox').fetchone()[0],1)
        with self.db:
            put(self.db,'owner',20)
        self.assertEqual(self.send(),[])

    def test_jira_transitions_match_destination_and_assignment(self):
        with patch.object(jira_intake,'Jira') as factory:
            jira = factory.return_value
            jira.config={'accountId':'bot'}
            def execute(action, **kw):
                if action=='get':
                    return self.issue
                if action=='transitions':
                    return {'transitions':[{'id':'22','to':{'id':'3'}}]}
                self.assertEqual(kw['transition_id'],'22')
                self.issue['fields']['status']['id']='3'
            jira.execute.side_effect=execute
            self.assertTrue(jira_intake.transition(self.db,self.item,'3'))
            self.issue['fields']['assignee']=None
            self.assertFalse(jira_intake.transition(self.db,self.item,'10005'))

    def test_operator_retry_keeps_jira_restrictions_and_does_not_duplicate(self):
        from developer.work_tools import execute
        queue.finish(self.db,self.item,'blocked','Need a runner')
        with self.db:
            for _ in range(2):
                reply=execute(self.db,10,10,'start',reference='AOF-123')
                self.assertEqual(reply['state'],'queued')
        retry=queue.claim(self.db,jira=True)
        self.assertTrue(jira_intake.automatic(retry))
        self.assertEqual(retry['attempt'],2)
        self.assertIsNone(queue.claim(self.db,jira=True))
        self.assertEqual(self.send(),[])
