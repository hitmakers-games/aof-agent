"""Continuity across turns, client retirement, interruption and role boundaries."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from developer.server import Developer
from gateway import access, tasks
from telegram.storage import connect, setting, put
from worker import app_server, chat, sessions
from worker.run import TaskError


class SessionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, CODEX_HOME=temp.name))
        self.db = connect(self.root/'fixture.db')
        self.addCleanup(self.db.close)
        with self.db:
            put(self.db, 'owner', 10)
            access.grant(self.db, 10, 11, 'developer')
        self.pool = sessions.Pool()
        self.addCleanup(self.pool.expire, True)
        self.enterContext(patch.object(app_server,'pool',self.pool))
        self.clients = self.enterContext(patch.object(app_server,'Client',side_effect=self.client))
        self.enterContext(patch('developer.session.workspace',return_value=self.root))
        self.calls = []
        self.inputs = []
        self.error = {}
        self.shell = False

    def client(self, command, environment):
        client = Mock(notifications=[])
        client.process.poll.return_value=None
        def request(method, params, **kwargs):
            self.calls.append(method)
            if method in self.error:
                raise self.error.pop(method)
            if method in ('thread/start','thread/resume'):
                return {'thread':{'id':params.get('threadId','stable')}}
            if method == 'turn/start':
                self.inputs.append(params['input'][0]['text'])
                tid = str(len(self.inputs))
                if self.shell:
                    client.notifications.append({'method':'item/started','params':{'item':{'type':'commandExecution'}}})
                client.notifications.extend([
                    {'method':'item/completed','params':{'turnId':tid,'item':{'type':'agentMessage','text':'reply '+tid}}},
                    {'method':'item/completed','params':{'turnId':'old','item':{'type':'agentMessage','text':'stale'}}},
                    {'method':'turn/completed','params':{'turn':{'id':tid,'status':'completed'}}}])
                return {'turn':{'id':tid}}
            return {}
        client.request.side_effect = request
        return client

    def ask(self, session, **kwargs):
        return app_server.run([], {}, self.root,'test','low','full input',session=session,**kwargs)

    def test_followup_reuses_process_and_restart_resumes_thread(self):
        for uid in (1,2,3):
            with self.db:
                tasks.enqueue(self.db, uid, 'unique marker' if uid==1 else 'follow up', actor=10)
                put(self.db, 'chat-ready:'+str(uid),0)
            self.assertTrue(chat.process_one(self.db))
            self.assertEqual(tasks.task(self.db,uid)['response'],'reply '+str(uid))
            if uid==2:
                self.assertEqual(self.clients.call_count,1)
                self.pool.expire(True)
        self.assertNotIn('unique marker',self.inputs[1])
        self.assertLess(len(self.inputs[1]), len(self.inputs[0]))
        self.assertIn('unique marker',self.inputs[2])
        self.assertEqual(self.calls,['initialize','thread/start','turn/start','turn/start',
                                     'initialize','thread/resume','turn/start'])

    def test_instruction_refresh_and_model_switch(self):
        s=sessions.Session(self.db,10,10,'admin',1,continuation='short',instructions='one')
        self.ask(s)
        s.instructions='two'
        self.ask(s)
        self.assertEqual(self.inputs,['full input','full input'])
        app_server.run([], {}, self.root,'changed','low','full input',session=s)
        self.assertIn('thread/resume',self.calls)
        self.assertEqual(self.clients.call_count,2)

    def test_missing_rollout_falls_back_but_uncertain_turn_never_replays(self):
        s = sessions.Session(self.db,10,10,'admin',1)
        with self.db:
            put(self.db,s.key,'gone')
        self.error['thread/resume']=app_server.RequestRejected('no rollout found for thread id')
        self.ask(s)
        self.assertEqual(self.calls.count('thread/start'),1)
        self.error['turn/start']=TaskError('timeout')
        with self.assertRaises(TaskError):
            self.ask(s)
        self.assertEqual(self.calls.count('turn/start'),2)
        self.assertFalse(self.pool.idle)
        self.assertIsNone(setting(self.db,s.key))
        self.assertIsNone(setting(self.db,'codex-active:'+s.token))

    def test_task_uses_own_thread_with_fresh_process_for_new_attempt(self):
        a,b = [sessions.Session(self.db,0,0,'jira',key,key) for key in ('a'*32,'b'*32)]
        self.ask(a)
        self.ask(b)
        self.ask(a)
        self.assertFalse(self.pool.idle)
        self.assertEqual(self.calls.count('thread/start'),2)
        self.assertEqual(self.calls.count('thread/resume'),1)
        self.assertEqual(self.clients.call_count,3)

    def test_shell_retirement_and_low_disk_fallback(self):
        self.shell=True
        s=sessions.Session(self.db,10,10,'admin',1)
        self.ask(s)
        self.assertFalse(self.pool.idle)
        self.assertEqual(setting(self.db,s.key),'stable')
        with patch.object(s,'can_persist',return_value=False):
            self.ask(s)
        self.assertIsNone(setting(self.db,s.key))
        self.assertNotIn('thread/resume',self.calls)

    def test_request_binding_changes_and_revocation_invalidates_access(self):
        service=Developer.__new__(Developer)
        service.db, service.actor, service.chat = self.db,11,11
        s=sessions.Session(self.db,11,11,'developer',1)
        self.assertNotEqual(s.key, sessions.Session(self.db,11,-11,'developer',1).key)
        self.assertNotEqual(s.key, sessions.Session(self.db,11,11,'viewer',1).key)
        with patch.dict(os.environ, AOF_MCP_SESSION=s.token, AOF_MCP_ROLE='developer'):
            for uid in (1,2):
                with self.db:
                    self.db.execute("""INSERT INTO inbox(update_id,text,status,chat_id,requested_by)
                        VALUES (?,'test','running',11,11)""",(uid,))
                current=sessions.Session(self.db,11,11,'developer',uid)
                current.bind(s.token)
                self.assertEqual(service.active_request(),str(uid))
                if uid==2:
                    with self.db:
                        access.revoke(self.db,10,11)
                    with self.assertRaises(ValueError):
                        service.active_request()
                current.finish(s.token)
                with self.assertRaises(ValueError):
                    service.active_request()
            with self.db:
                access.grant(self.db,10,11,'developer')
            self.assertNotEqual(s.key,sessions.Session(self.db,11,11,'developer',3).key)
