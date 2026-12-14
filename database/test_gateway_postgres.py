"""Explicit synthetic-only security/workflow checks against real PostgreSQL."""
import os
from pathlib import Path
import threading
import time
import unittest
import uuid
from unittest.mock import patch

from database.errors import StorageError
from database.postgres import Connection, initialize
from gateway import access, buttons, commands, notices, work
from telegram.storage import put
from worker.chat import prompt_for


def connect():
    if os.environ.get('AOF_DATABASE_NAME')!='aof_agent_gateway_test':
        raise RuntimeError('Refusing to test outside the explicitly named disposable database')
    return Connection(Path(os.environ['AOF_DATABASE_DSN_FILE']).read_text().strip(),
                      os.environ['AOF_DATABASE_CA_FILE'],'aof_agent_gateway_test')


class GatewayPostgresTests(unittest.TestCase):
    def setUp(self):
        self.db=connect()
        self.addCleanup(self.db.close)
        self.assertEqual(self.db.execute('SELECT current_database(),current_user').fetchone(),('aof_agent_gateway_test','aof_agent'))
        initialize(self.db)
        with self.db:
            self.db.execute('''TRUNCATE callback_tokens,message_handles,notice_items,notice_batches,task_drafts,
                work_items,audit_events,members,settings,inbox,outbox RESTART IDENTITY CASCADE''')
            put(self.db,'owner',123)
            access.ensure_owner(self.db)
            access.grant(self.db,123,456,'viewer')
            access.grant(self.db,123,789,'developer')

    def parallel(self,fn):
        barrier=threading.Barrier(2)
        results,errors=[],[]
        def run():
            db=connect()
            try:
                barrier.wait(timeout=5)
                results.append(fn(db))
            except BaseException as error:
                errors.append(type(error).__name__)
            finally:
                db.close()
        threads=[threading.Thread(target=run) for _ in range(2)]
        for thread in threads:thread.start()
        for thread in threads:thread.join(10)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors,[])
        return results

    def create_batch(self, recipient):
        with self.db:
            put(self.db, f'watch:{recipient}', 'on')
            for number in range(1,11):
                work.create(self.db,123,f'Task {number}','Details',shared=True,notify=True)

    def prepare_batch(self, recipient=123):
        self.create_batch(recipient)
        notices.flush(self.db,time.time()+31)
        row=self.db.execute('SELECT reply_markup,message_key FROM outbox').fetchone()
        import json
        with self.db:
            self.db.execute('INSERT INTO message_handles VALUES (?,?,?)',(recipient,row[1],42))
        return json.loads(row[0])['inline_keyboard'][0][0]['callback_data']

    def test_session_binding_and_recall_survive_connection_replacement(self):
        import json
        from gateway import tasks
        from worker.sessions import Session
        from telegram.storage import setting
        with self.db:
            tasks.enqueue(self.db,44,'Пока не заливай AOF-42',actor=789,chat_id=-74)
            put(self.db,'chat-ready:44',0)
            work.create(self.db,None,'Клавиатура','',source='jira',issue_key='AOF-42')
        self.assertEqual(tasks.claim(self.db,'model')['update_id'],44)
        session=Session(self.db,789,-74,'developer',44)
        session.bind(session.token)
        other=connect()
        self.addCleanup(other.close)
        self.assertEqual(setting(other,'codex-active:'+session.token),'44')
        session.finish(session.token,'saved-thread')
        tasks.finish(self.db,44,'Проверка клавиатуры не прошла')
        with self.db:
            for uid in range(45,60):
                self.db.execute("""INSERT INTO inbox(update_id,text,status,response,chat_id,requested_by)
                    VALUES (?,'later','completed','done',-74,789)""",(uid,))
        self.assertEqual(setting(other,session.key),'saved-thread')
        self.assertIsNone(setting(other,'codex-active:'+session.token))
        for query in ('AOF-42','Что с клавиатурой?'):
            recall=json.loads(prompt_for(other,query,789,-74).split('\n')[-1])['recall']
            self.assertEqual(recall['reminders'][0]['kind'],'hold')
            self.assertEqual(recall['work'][0]['issue'],'AOF-42')
            self.assertEqual(recall['related'][0]['actor'],789)
        self.assertNotIn('не прошла',prompt_for(other,'AOF-42',789,-75))

    def test_concurrent_callback_replay_approves_exact_batch_once(self):
        token=self.prepare_batch()
        def approve(db):
            with db:
                return buttons.handle(db,123,token,42)
        results=self.parallel(approve)
        self.assertEqual(sum('Already' in result for result in results),1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM work_items WHERE state='queued'").fetchone()[0],10)
        self.assertEqual(self.db.execute("SELECT count(*) FROM audit_events WHERE action='button.approve'").fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM outbox').fetchone()[0],2)

    def test_concurrent_notification_flush_creates_one_digest(self):
        self.create_batch(123)
        self.parallel(lambda db:notices.flush(db,time.time()+31))
        self.assertEqual(self.db.execute('SELECT count(*) FROM outbox').fetchone()[0],1)

    def test_concurrent_draft_registration_creates_tasks_once(self):
        from gateway import drafts
        with self.db:
            proposal=drafts.propose(self.db,123,[{'title':'First'},{'title':'Second'}],notify=False)
        def register(db):
            with db:
                return drafts.confirm(db,123,proposal['id'],proposal['revision'],'register_run')
        self.parallel(register)
        self.assertEqual(self.db.execute('SELECT count(*) FROM work_items').fetchone()[0],2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM work_items WHERE state='queued'").fetchone()[0],2)

    def test_private_chat_and_viewer_permissions_on_real_backend(self):
        with self.db:
            commands.dispatch(self.db,1,'/ask owner-secret',123)
            self.db.execute("UPDATE inbox SET status='completed',response='owner-result' WHERE update_id=1")
            commands.dispatch(self.db,2,'/ask colleague-secret',789)
            self.db.execute("UPDATE inbox SET status='completed',response='colleague-result' WHERE update_id=2")
        self.assertNotIn('owner-secret',prompt_for(self.db,'new',789))
        self.assertNotIn('colleague-secret',prompt_for(self.db,'new',123))
        with self.assertRaises(ValueError):commands.dispatch(self.db,3,'/report 1',789)
        with self.assertRaises(ValueError):commands.dispatch(self.db,4,'/task forbidden',456)
        self.assertEqual('Telegram bot online.',commands.dispatch(self.db,5,'/status',456))

    def test_denied_batch_rolls_back_all_prior_items(self):
        from telegram.updates import action
        token=self.prepare_batch(789)
        last=self.db.execute('SELECT id FROM work_items ORDER BY id DESC LIMIT 1').fetchone()[0]
        with self.db:
            self.db.execute("UPDATE work_items SET visibility='private',requester_id=123 WHERE id=?",(last,))
            response=action(self.db,lambda:buttons.handle(self.db,789,token,42))
        self.assertIn('access denied',response)
        self.assertEqual(self.db.execute("SELECT count(*) FROM work_items WHERE state='queued'").fetchone()[0],0)

    def old_schema(self):
        name='upgrade_'+uuid.uuid4().hex
        self.db.execute('CREATE SCHEMA '+name)
        self.db.execute('SET search_path TO '+name)
        self.addCleanup(lambda:self.db.raw.execute('DROP SCHEMA '+name+' CASCADE'))
        self.db.execute(Path('/opt/aof-agent/database/schema.sql').read_text())
        with self.db:
            put(self.db,'owner',123)
            self.db.execute("INSERT INTO inbox(update_id,text,status) VALUES (17,'Synthetic saved conversation','completed')")
            self.db.execute("INSERT INTO outbox(text,delivered) VALUES ('Synthetic pending report',0)")

    def test_version_one_upgrade_preserves_history_pairing_and_pending_reports(self):
        self.old_schema()
        before=self.db.execute('SELECT update_id,text,status,created_at FROM inbox').fetchall()
        initialize(self.db)
        self.assertEqual(self.db.execute('SELECT update_id,text,status,created_at FROM inbox').fetchall(),before)
        self.assertEqual(self.db.execute('SELECT chat_id,requested_by FROM inbox').fetchone(),(123,123))
        self.assertEqual(self.db.execute('SELECT text,delivered,chat_id FROM outbox').fetchone(),('Synthetic pending report',0,123))
        self.assertEqual(self.db.execute('SELECT max(version) FROM schema_migrations').fetchone()[0],4)
        initialize(self.db)
        self.assertEqual(self.db.execute('SELECT update_id,text,status,created_at FROM inbox').fetchall(),before)

    def test_failed_upgrade_rolls_back_ddl_and_migration_record(self):
        self.old_schema()
        original=self.db.execute
        def fail(query,parameters=None):
            if query==Path('/opt/aof-agent/database/gateway.sql').read_text():
                raise RuntimeError('synthetic DDL failure')
            return original(query,parameters)
        with patch.object(self.db,'execute',side_effect=fail):
            with self.assertRaises(RuntimeError):initialize(self.db)
        self.assertEqual(self.db.execute('SELECT max(version) FROM schema_migrations').fetchone()[0],1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema=current_schema() AND table_name='inbox' AND column_name='chat_id'").fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT text FROM inbox').fetchone()[0],'Synthetic saved conversation')

    def test_concurrent_coding_claims_execute_once(self):
        from coding import queue
        with self.db:
            put(self.db,'coding_enabled',1)
            item=work.create(self.db,123,'Synthetic code change','Details',repositories=['aof-agent'])
            work.approve(self.db,123,item['id'])
        results=self.parallel(queue.claim)
        self.assertEqual(sum(result is not None for result in results),1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM coding_runs').fetchone()[0],1)

    def test_jira_assignment_survives_duplicate_poll_claim_and_late_completion(self):
        from unittest.mock import Mock
        from coding import queue
        from gateway import jira_intake
        from gateway.test_jira_intake import issue

        jira = Mock(config={'projectKey': 'AOF', 'accountId': 'assigned-service'})
        jira.request.return_value = {'issues': [issue()], 'isLast': True}
        self.parallel(lambda db: jira_intake.poll(db, jira, auto=True))
        self.assertEqual(self.db.execute('SELECT count(*) FROM work_items').fetchone(), (1,))
        self.assertEqual(self.db.execute("SELECT count(*) FROM audit_events WHERE action='jira.queued'").fetchone(), (1,))
        attempts = self.parallel(lambda db: queue.claim(db, jira=True))
        original, = [item for item in attempts if item]
        self.assertIsNone(original['approved_by'])
        self.assertIsNone(original['requester_id'])

        jira.request.return_value = {'issues': [], 'isLast': True}
        jira_intake.poll(self.db, jira, auto=True)
        self.assertTrue(queue.cancelled(self.db, original))
        queue.finish(self.db, original, 'ready_for_review', 'obsolete')
        self.assertEqual(work.get(self.db, 'AOF-1')['state'], 'cancelled')
        jira.request.return_value = {'issues': [issue()], 'isLast': True}
        jira_intake.poll(self.db, jira, auto=True)
        current = queue.claim(self.db, jira=True)
        self.assertEqual(current['attempt'], 2)
        queue.finish(self.db, original, 'ready_for_review', 'late')
        self.assertEqual(work.get(self.db, 'AOF-1')['state'], 'running')
        queue.finish(self.db, current, 'checking_jira', 'verified')
        queue.recover(self.db)
        jira.execute.return_value = issue()
        self.parallel(lambda db: jira_intake.poll(db, jira, auto=True))
        self.assertEqual(work.get(self.db, 'AOF-1')['result'], 'verified')
        self.assertIsNone(queue.claim(self.db, jira=True))
        self.assertEqual(self.db.execute('SELECT attempt,phase FROM coding_runs ORDER BY attempt').fetchall(),
                         [(1, 'cancelled'), (2, 'ready_for_review')])
        (actor, event, text), = self.db.execute('SELECT chat_id,event_key,text FROM outbox').fetchall()
        self.assertEqual((actor,event), (123, 'assignment:'+current['id']+':2:result:0'))
        self.assertIn('verified',text)
        self.assertNotIn('obsolete',text)

    def test_revoke_cancels_coding_and_regrant_does_not_restore_approval(self):
        from coding import queue
        with self.db:
            put(self.db,'coding_enabled',1)
            with self.assertRaisesRegex(ValueError, 'admin'):
                work.create(self.db,789,'Synthetic code change','Details',repositories=['aof-agent'])
            item=work.create(self.db,789,'Synthetic code change','Details',repositories=['aof-front'])
            work.approve(self.db,789,item['id'])
        claimed=queue.claim(self.db)
        with self.db:access.revoke(self.db,123,789)
        self.assertTrue(queue.cancelled(self.db,claimed))
        queue.finish(self.db,claimed,'cancelled','Stopped')
        with self.db:access.grant(self.db,123,789,'developer')
        self.assertIsNone(queue.claim(self.db))


if __name__=='__main__':
    unittest.main(verbosity=2)
