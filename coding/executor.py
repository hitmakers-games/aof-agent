"""Credential-separated coding process; no GitHub, Telegram, DB, or Kube access."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import os
from pathlib import Path
import threading
import time

from coding.config import task_directory, repositories
from coding.publish import qa_gap, result as read_result
from coding.sandbox import options
from coding.verify import check
from worker.run import TaskCancelled, TaskError, child_environment, command, run_codex


def run_checked(args, prompt, root, names, environment, cancelled):
    """Keep independent QA and its repair in the original sandbox and time budget."""
    deadline = time.monotonic() + 1800
    request = prompt
    previous = ()
    for attempt in range(2):
        if cancelled():
            raise TaskCancelled('Cancelled before verification')
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TaskError('QA timed out; workspace preserved.')
        output = run_codex(args, request, remaining, environment, cancelled=cancelled, include_commands=True)
        report = read_result(output['response'])
        if report['outcome'] == 'blocked':
            return output['response']
        try:
            gap = qa_gap(report)
            if gap:
                raise TaskError('\n'.join([gap, *report['limitations']])[:2000])
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TaskError('QA timed out; workspace preserved.')
            check(root, names, output['commands'], timeout=min(remaining, 120), previous=previous)
            return output['response']
        except TaskError as error:
            if attempt:
                raise
            previous = output['commands']
            request = (prompt + '\nThe previous implementation is already in this workspace. '
                       'Independent QA reported: ' + str(error) + '\nInspect the existing diff, '
                       'reproduce and fix in-scope failures and rerun the affected checks. '
                       'Keep the original scope, approvals and restrictions.')


class Execution:
    def __init__(self):
        self.lock = threading.Lock()
        self.cancel = threading.Event()
        self.run_id = None
        self.state = 'idle'
        self.output = None

    def start(self, value):
        if set(value)-{'model_options'} != {'run_id', 'task_id', 'attempt', 'repositories', 'prompt'}:
            raise ValueError('Invalid request')
        root = task_directory(value['task_id'], value['attempt'])
        from gateway.models import validate,DEFAULT
        value['model_options']=validate(value.get('model_options',DEFAULT))
        names = repositories(value['repositories'])
        if len(value['run_id']) != 32 or not isinstance(value['prompt'], str) or len(value['prompt'].encode()) > 128*1024:
            raise ValueError('Invalid request')
        for name in names:
            path = root / name
            if path.is_symlink() or not path.is_dir() or root.resolve() not in path.resolve().parents:
                raise ValueError('Invalid checkout')
        with self.lock:
            if self.run_id == value['run_id']:
                return
            if self.state == 'running':
                raise ValueError('Executor busy')
            self.run_id, self.state, self.output = value['run_id'], 'running', None
            self.cancel.clear()
            threading.Thread(target=self.run, args=(root, value), daemon=True).start()

    def run(self, root, value):
        try:
            args = command(root, 'workspace-write',model=value['model_options']['model'])
            index=args.index('--sandbox')
            del args[index:index+2]
            args[-1:-1] = ['--skip-git-repo-check', '--output-schema', '/opt/aof-agent/coding/result.schema.json']
            args[-1:-1] = ['-c','model_reasoning_effort='+json.dumps(value['model_options']['effort'])]
            shell_env = {'HTTPS_PROXY': 'http://aof-agent-coding-controller:8888',
                         'HTTP_PROXY': 'http://aof-agent-coding-controller:8888',
                         'NO_PROXY': 'localhost,127.0.0.1', 'NODE_OPTIONS': '--max-old-space-size=1536',
                         'MAVEN_OPTS': '-Xmx1024m -Dmaven.repo.local='+str(root/'.m2'), 'MAKEFLAGS': '-j1',
                         'npm_config_cache':str(root/'.npm')}
            shell_toml = '{' + ','.join(key + '=' + json.dumps(value) for key,value in shell_env.items()) + '}'
            args[-1:-1] = [*options(root,value['repositories'],network=True),
                           '-c', 'shell_environment_policy.set=' + shell_toml,
                           '-c', 'web_search="disabled"', '-c', 'features.view_image=false']
            environment = child_environment(os.environ)
            self.output = run_checked(args, value['prompt'], root, value['repositories'], environment, self.cancel.is_set)
            self.state = 'completed'
        except TaskError as error:
            self.output, self.state = str(error), 'cancelled' if self.cancel.is_set() else 'failed'
        except (OSError, ValueError):
            self.output, self.state = 'Executor failed; private details omitted.', 'failed'


execution = Execution()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def handle_request(self):
        expected = Path('/run/secrets/executor/token').read_text().strip()
        if not hmac.compare_digest(self.headers.get('Authorization', ''), 'Bearer ' + expected):
            self.send_error(403)
            return
        try:
            if self.command == 'POST':
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 160 * 1024:
                    raise ValueError('Invalid request size')
                value = json.loads(self.rfile.read(size))
                if self.path == '/run':
                    execution.start(value)
                elif self.path == '/cancel' and value.get('run_id') == execution.run_id:
                    execution.cancel.set()
                else:
                    raise ValueError('Invalid action')
            elif self.path != '/status':
                raise ValueError('Invalid action')
            body = json.dumps({'run_id': execution.run_id, 'state': execution.state, 'output': execution.output}).encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (ValueError, KeyError, TypeError):
            self.send_error(400)

    do_GET = do_POST = handle_request


def main():
    os.umask(0o077)
    # This preflight checks actual filesystem enforcement before accepting tasks.
    from worker.check_sandbox import check
    check()
    from coding.sandbox import preflight
    preflight()
    Path('/tmp/executor-ready').touch()
    print('Coding executor ready; sandbox verified', flush=True)
    ThreadingHTTPServer(('0.0.0.0', 8080), Handler).serve_forever()


if __name__ == '__main__':
    main()
