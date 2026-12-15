"""Small stdio client for Codex turns, including live follow-up messages."""
import json
import queue
import subprocess
import threading
import time

from gateway.redaction import redact
from telegram.storage import setting
from worker.sessions import Idle, pool
from worker.run import TaskError, TaskCancelled, terminate, MAX_EVENT_BYTES, MAX_EVENTS_BYTES


class RequestRejected(TaskError):
    pass


class Client:
    def __init__(self, command, environment):
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=environment, start_new_session=True)
        self.incoming = queue.Queue(maxsize=256)
        self.notifications = []
        self.sequence = 0
        self.bytes_read = 0
        self.closed = threading.Event()
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def offer(self, value):
        while not self.closed.is_set():
            try:
                self.incoming.put(value,timeout=0.2)
                return
            except queue.Full:
                pass

    def read(self):
        try:
            while not self.closed.is_set():
                line = self.process.stdout.readline(MAX_EVENT_BYTES+1)
                if not line:
                    break
                self.bytes_read += len(line)
                if len(line)>MAX_EVENT_BYTES or self.bytes_read>MAX_EVENTS_BYTES:
                    raise TaskError('Codex exceeded the event limit')
                self.offer(json.loads(line))
        except Exception:
            self.offer({'error': {'message': 'Codex event stream failed'}})
        finally:
            self.offer(None)

    def send(self, message):
        self.process.stdin.write((json.dumps(message)+'\n').encode())
        self.process.stdin.flush()

    def receive(self, timeout=0.2):
        try:
            value = self.incoming.get(timeout=timeout)
        except queue.Empty:
            return {}
        if value is None:
            raise TaskError('Codex stopped before completing the turn')
        # Approval is governed by the configured never policy. Do not hang on
        # unexpected interactive requests or grant additional permissions here.
        if 'method' in value and 'id' in value:
            self.send({'id': value['id'], 'error': {'code': -32601,
                'message': 'Interactive requests are unavailable; ask the user in your reply.'}})
            return {}
        return value

    def request(self, method, params, timeout=60):
        self.sequence += 1
        request_id = self.sequence
        self.send({'id': request_id, 'method': method, 'params': params})
        deadline = time.monotonic()+timeout
        while time.monotonic()<deadline:
            value = self.receive()
            if value.get('id') == request_id:
                if 'error' in value:
                    raise RequestRejected(redact(value['error'].get('message','Codex request failed'))[:1000])
                return value.get('result', {})
            if value:
                self.notifications.append(value)
        raise TaskError('Codex '+method+' timed out')

    def close(self):
        self.closed.set()
        terminate(self.process)
        self.reader.join(timeout=1)
        self.process.stdin.close()
        self.process.stdout.close()


def run(command, environment, root, model, effort, prompt, timeout=3600,
        cancelled=None, followups=None, accepted=None, released=None, progress=None, output_schema=None, interim=None,
        responding=None, review_qa=None, session=None):
    persistent = bool(session and session.can_persist(environment))
    thread = setting(session.db, session.key) if persistent else None
    cached = pool.take(session, thread, model, effort) if session and not session.work_id else None
    client = cached.client if cached else Client(command, environment)
    token = cached.token if cached else session.token if session else None
    keep = False
    bound = False
    try:
        if cached:
            client.bytes_read = 0
            if session.continuation and session.instructions == cached.instructions:
                prompt = session.continuation
        else:
            client.request('initialize', {'clientInfo': {'name':'aof_agent','title':'AOF Agent','version':'1'}})
            client.send({'method':'initialized','params':{}})
            options = {'cwd':str(root), 'model':model, 'approvalPolicy':'never'}
            if thread:
                try:
                    resumed = client.request('thread/resume', dict(options, threadId=thread, excludeTurns=True))
                    if resumed['thread']['id'] != thread:
                        raise TaskError('Unexpected Codex thread')
                except RequestRejected as error:
                    if 'no rollout found' not in str(error).lower():
                        raise
                    thread = None
            if not thread:
                thread = client.request('thread/start', dict(options, ephemeral=not persistent))['thread']['id']
        if cancelled and cancelled():
            raise TaskCancelled('Stopped before model invocation')
        if session:
            session.bind(token)
            bound = True
        reusable = persistent and not session.work_id
        parameters = {'threadId': thread, 'input': [{'type': 'text', 'text': prompt}], 'effort': effort}
        if output_schema:
            parameters['outputSchema'] = output_schema
        turn = client.request('turn/start', parameters)['turn']['id']
        deadline = time.monotonic()+timeout
        response = ''
        next_interim = 0
        next_poll = 0
        while time.monotonic()<deadline:
            # Stream deltas can arrive much faster than a human can steer a turn.
            now = time.monotonic()
            poll = not followups or now >= next_poll
            if poll:
                next_poll = now + 0.2
            if poll and cancelled and cancelled():
                client.request('turn/interrupt', {'threadId': thread, 'turnId': turn}, timeout=10)
                stopped_by=time.monotonic()+10
                while time.monotonic()<stopped_by:
                    value=client.notifications.pop(0) if client.notifications else client.receive()
                    if value.get('method')=='turn/completed':break
                raise TaskCancelled('Stopped; existing files were preserved')
            if poll and followups:
                messages = followups()
                if messages:
                    text = '\n\n'.join(redact(message['text']) for message in messages)
                    try:
                        client.request('turn/steer', {'threadId': thread, 'expectedTurnId': turn,
                            'input': [{'type': 'text', 'text': text}]}, timeout=30)
                    except RequestRejected:
                        if released: released(messages)
                    else:
                        if accepted: accepted(messages)
                        next_interim = 0
            value = client.notifications.pop(0) if client.notifications else client.receive()
            method, params = value.get('method'), value.get('params', {})
            if params.get('threadId', thread) != thread or params.get('turnId', turn) != turn:
                continue
            if method == 'item/started':
                # Retire shells at the end of their request, including background commands.
                if params.get('item', {}).get('type') == 'commandExecution':
                    reusable = False
                item = params.get('item', {})
                if responding and item.get('type') == 'agentMessage' and item.get('phase') == 'commentary':
                    responding()
            elif method == 'item/completed':
                item = params.get('item', {})
                if item.get('type') == 'agentMessage':
                    if item.get('phase') == 'commentary' and interim:
                        if now >= next_interim and item.get('text'):
                            interim(item['text'])
                            next_interim = now + 45
                    else:
                        response = item.get('text', response)
                elif progress and item.get('type') in {'commandExecution', 'fileChange', 'mcpToolCall'}:
                    progress(item)
            elif method == 'turn/completed':
                result = params['turn']
                if result.get('id', turn) != turn:
                    continue
                if result['status'] != 'completed':
                    raise TaskError('Codex turn ended with '+result['status'])
                if not response.strip():
                    raise TaskError('Codex returned no final reply')
                if review_qa:
                    gap = review_qa(response)
                    review_qa = None  # One internal hand-back. The final verifier still checks the result.
                    if gap:
                        if cancelled and cancelled():
                            raise TaskCancelled('Stopped before QA; existing files were preserved')
                        request = (
                            gap + ' Continue QA on the existing changes in this same workspace. '
                            'Run missing checks, repair in-scope failures and rerun affected checks. '
                            'Report actual checks and results. If you need human action, return blocked '
                            'with the specific blocker. Keep existing approval boundaries. Check the '
                            'status of prior external actions before publishing any verified fix.'
                        )
                        repair = {**parameters, 'input': [{'type': 'text', 'text': request}]}
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TaskError('Codex turn timed out before QA; workspace preserved')
                        turn = client.request('turn/start', repair, timeout=min(60, remaining))['turn']['id']
                        response = ''
                        continue
                if session:
                    session.finish(token, thread if persistent else None)
                    bound = False
                    if reusable:
                        pool.save(session.key, Idle(client, thread, token, model, effort, session.instructions))
                        keep = True
                return response
            elif method == 'error' and not params.get('willRetry', False):
                error=params.get('error',{})
                raise TaskError(redact(error.get('message',params.get('message','Codex failed')))[:1000])
        raise TaskError('Codex turn timed out; workspace preserved')
    finally:
        if not keep:
            client.close()
        if bound:
            session.finish(token)
