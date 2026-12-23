"""Turn delivery, typing and in-thread QA follow-ups."""
import unittest
from unittest.mock import Mock, patch
from coding.publish import qa_gap, result
from worker import app_server


class RespondingTests(unittest.TestCase):
    def test_commentary_commits_before_completion_but_control_reply_does_not(self):
        for phase, text in [('commentary','Working on it'),('final','[[SILENT]]'),('final','[[REACT:👍]]')]:
            with self.subTest(phase=phase,text=text):
                client=Mock()
                item={'type':'agentMessage','phase':phase,'text':text}
                client.notifications=[
                    {'method':'item/started','params':{'item':{'type':'reasoning'}}},
                    {'method':'item/started','params':{'item':item}},
                    {'method':'item/completed','params':{'item':item}},
                    {'method':'turn/completed','params':{'turn':{'status':'completed'}}}]
                client.request.side_effect=[{}, {'thread':{'id':'thread'}}, {'turn':{'id':'turn'}}]
                responding=Mock()
                with patch.object(app_server,'Client',return_value=client):
                    if phase=='commentary':
                        with self.assertRaisesRegex(app_server.TaskError, 'no final reply'):
                            app_server.run([],{},'.','model','medium','hello',responding=responding)
                    else:
                        self.assertEqual(app_server.run([],{},'.','model','medium','hello',responding=responding),text)
                self.assertEqual(responding.call_count,int(phase=='commentary'))

    def test_incomplete_qa_continues_in_same_thread_before_returning(self):
        client = Mock()
        client.notifications = []
        for reply in ['first report', 'report after QA']:
            client.notifications.extend([
                {'method':'item/completed','params':{'item':{'type':'agentMessage','phase':'final','text':reply}}},
                {'method':'turn/completed','params':{'turn':{'status':'completed'}}},
            ])
        client.request.side_effect = [{}, {'thread':{'id':'one'}}, {'turn':{'id':'first'}}, {'turn':{'id':'second'}}]
        review = Mock(return_value='A required check is missing.')
        interim = Mock()
        schema = {'type':'object'}
        with patch.object(app_server,'Client',return_value=client):
            final = app_server.run([],{},'.','model','medium','original task',review_qa=review,
                                   output_schema=schema,interim=interim)
        self.assertEqual(final,'report after QA')
        review.assert_called_once_with('first report')
        interim.assert_not_called()
        method, params = client.request.call_args.args
        self.assertEqual((method,params['threadId'],params['outputSchema']),('turn/start','one',schema))
        self.assertIn(review.return_value,params['input'][0]['text'])

    def test_blocked_task_does_not_repeat_when_confirmation_is_needed(self):
        client = Mock()
        response = '{"outcome":"blocked","summary":"Confirm the payment change","tests":[],"limitations":[]}'
        client.notifications = [
            {'method':'item/completed','params':{'item':{'type':'agentMessage','phase':'final','text':response}}},
            {'method':'turn/completed','params':{'turn':{'status':'completed'}}},
        ]
        client.request.side_effect = [{}, {'thread':{'id':'one'}}, {'turn':{'id':'first'}}]
        with patch.object(app_server,'Client',return_value=client):
            actual = app_server.run([],{},'.','model','medium','task',review_qa=lambda reply: qa_gap(result(reply)))
        self.assertEqual(actual,response)

    def test_streaming_updates_do_not_poll_for_every_token(self):
        client = Mock()
        client.notifications = [{'method':'item/agentMessage/delta'}] * 500
        for phase, text in [('commentary','Checking'), ('commentary','Still checking'), ('final','Done')]:
            client.notifications.append({'method':'item/completed','params':{'item':{
                'type':'agentMessage','phase':phase,'text':text}}})
        client.notifications.append({'method':'turn/completed','params':{'turn':{'status':'completed'}}})
        client.request.side_effect = [{}, {'thread':{'id':'one'}}, {'turn':{'id':'first'}}]
        interim, followups = Mock(), Mock(return_value=[])
        with patch.object(app_server,'Client',return_value=client), patch.object(app_server.time,'monotonic',return_value=1):
            final = app_server.run([],{},'.','model','medium','hello',interim=interim,followups=followups)
        followups.assert_called_once()
        interim.assert_called_once_with('Checking')
        self.assertEqual(final, 'Done')
