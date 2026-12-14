"""Authenticated deployment requests with fake cluster and Jira transports."""
from contextlib import nullcontext
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from coding import queue
from gateway import delegation, jira_intake, work
from operations import client, delegated
from telegram.storage import connect, put
from worker.outcome import deployment_finished


class DelegatedTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.db=connect(self.root/'tasks.db')
        self.addCleanup(self.db.close)
        self.sha='a'*40
        title='[aof-agent] deploy '+self.sha
        author={'accountId':'release-bot'}
        self.comment={'body':title,'author':author,'updateAuthor':author}
        self.fields={'creator':author,'summary':title,'description':'release',
                     'assignee':{'accountId':'agent'},'status':{'statusCategory':{'key':'new'}},
                     'comment':{'comments':[self.comment]}}
        self.jira=Mock(config={'accountId':'agent','agentDelegates':{'release-bot':['deploy']}})
        issue=dict(id='88',key='AOF-88',fields=self.fields)
        self.jira.execute.return_value=issue
        with self.db:
            put(self.db,'owner',10)
            jira_intake.reconcile(self.db,'AOF-88','88',*jira_intake.scope(issue),True)
        self.item=queue.claim(self.db,jira=True)
        self.kube=Mock()
        self.kube.get.side_effect=lambda *a: {'items':[]} if a[0]=='jobs' else {
            'spec':{'template':{'spec':{'containers':[{'image':'agent@sha256:abc'}]}}}}
        self.kube.create.side_effect=lambda obj:dict(metadata=dict(name=obj['metadata']['name'],uid='test'))
        self.route=delegation.request(self.jira,self.fields)

    def launch(self):
        packages={'aof-agent':(self.sha,b'test app'),'aof-infra':('b'*40,b'test infra')}
        with patch.object(client,'Kube',return_value=self.kube),patch.object(client,'ROOT',self.root), \
                patch.object(client,'operation_lock',return_value=nullcontext()), \
                patch.object(delegated,'sources',return_value=packages),patch.object(delegated,'Jira',return_value=self.jira), \
                patch.object(client,'Repositories') as repos:
            delegated.launch(self.db,self.item,self.route)
        repos.assert_not_called()
        return json.loads(self.kube.create.call_args_list[0].args[0]['data']['request.json'])

    def test_exact_authorized_release_once_and_detached_outcome(self):
        request=self.launch()
        self.assertIsNone(request['actor'])
        self.assertEqual(request['aof-agent'],self.sha)
        self.assertEqual(request['dockerfile'],'worker/Dockerfile')
        delegated.authorize(self.db,request)
        for override in ({'action':'apply'},{'aof-agent':'c'*40},{'actor':10},{'chat_id':11}):
            with self.assertRaises(ValueError):
                delegated.authorize(self.db,dict(request,**override))
        with self.assertRaisesRegex(ValueError,'Already submitted'):
            self.launch()
        self.assertEqual(self.kube.create.call_count,2)
        self.assertEqual(work.get(self.db,'AOF-88')['state'],'deploying')
        deployment_finished(self.db,request,True,'Done')
        self.assertEqual(work.get(self.db,'AOF-88')['state'],'completed')
        with self.assertRaises(ValueError):
            delegated.authorize(self.db,request)

    def test_grants_and_confirmations_are_distinct(self):
        for config in ({}, {'release-bot':['develop']}, {'release-bot':'deploy'}):
            with patch.dict(self.jira.config,agentDelegates=config),self.assertRaises(ValueError):
                delegation.request(self.jira,self.fields)
        for bad in ({'body':'yes'}, {'author':{'accountId':'other'}}, {'updateAuthor':{}},
                    {'body':'[aof-agent] deploy '+'d'*40}):
            with patch.dict(self.comment,bad),self.assertRaises(ValueError):
                delegation.request(self.jira,self.fields)
        with patch.dict(self.fields,summary='[aof-agent] deploy master'),self.assertRaises(ValueError):
            delegation.request(self.jira,self.fields)

    def test_quoted_command_has_no_authority(self):
        text = {'type':'text','text':self.fields['summary']}
        paragraph = {'type':'paragraph','content':[text]}
        self.comment['body']={'type':'doc','content':[paragraph]}
        self.assertEqual(delegation.request(self.jira,self.fields),self.route)
        self.comment['body']['content']=[{'type':'blockquote','content':[paragraph]}]
        with self.assertRaises(ValueError):
            delegation.request(self.jira,self.fields)

    def test_assignment_checked_again_after_build(self):
        self.fields['assignee']={'accountId':'another'}
        with self.assertRaises(ValueError):
            self.launch()
        self.kube.create.assert_not_called()

    def test_stale_master_does_not_run_tests_or_deploy(self):
        with patch.object(delegated,'GitHubApp'),patch.object(delegated.git,'run',return_value='b'*40), \
                patch.object(delegated,'check_tree') as check,self.assertRaisesRegex(ValueError,'master'):
            delegated.sources(self.sha)
        check.assert_not_called()
