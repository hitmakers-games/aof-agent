"""One durable thread per authority and workspace. Only idle chat clients are cached."""
from collections import OrderedDict
from dataclasses import dataclass, field
import shutil
import threading
import time
import uuid

from telegram.storage import put, setting


@dataclass
class Session:
    db: object
    actor: int
    chat: int
    role: str
    request: object
    work_id: str | None = None
    token: str = field(default_factory=lambda: uuid.uuid4().hex)
    continuation: str | None = None
    instructions: str = ''

    def __post_init__(self):
        epoch = setting(self.db, f'access-epoch:{self.actor}', '0')
        self.key = f'codex-thread:{self.chat}:{self.actor}:{self.role}:{epoch}:{self.work_id or "chat"}'

    def can_persist(self, environment):
        # Account state shares this volume. Leave headroom for authentication
        # and runtime metadata without deleting existing transcripts.
        if environment.get('CODEX_HOME'):
            disk = shutil.disk_usage(environment['CODEX_HOME'])
            return disk.free > min(disk.total // 5, 256 * 1024 * 1024)
        return True

    def bind(self, token):
        # A crash during a turn must never resume incomplete tool calls. The
        # next request can still reconstruct context from the durable inbox.
        with self.db:
            self.db.execute('DELETE FROM settings WHERE key=?', (self.key,))
            if not self.work_id:
                put(self.db, 'codex-active:'+token, self.request)

    def finish(self, token, thread=None):
        with self.db:
            if not self.work_id:
                self.db.execute('DELETE FROM settings WHERE key=?', ('codex-active:'+token,))
            if thread:
                put(self.db, self.key, thread)
                if not self.work_id:
                    put(self.db, f'chat-recent:{self.chat}:{self.actor}', time.time())


@dataclass
class Idle:
    client: object
    thread: str
    token: str
    model: str
    effort: str
    instructions: str
    since: float = field(default_factory=time.monotonic)


class Pool:
    def __init__(self, limit=2, ttl=300):
        self.limit, self.ttl = limit, ttl
        self.idle = OrderedDict()
        self.lock = threading.Lock()

    def take(self, session, thread, model, effort):
        with self.lock:
            entry = self.idle.pop(session.key, None)
        if entry:
            if (entry.thread == thread and entry.model == model and entry.effort == effort
                    and time.monotonic()-entry.since < self.ttl and entry.client.process.poll() is None):
                return entry
            entry.client.close()
        return None

    def save(self, key, entry):
        with self.lock:
            old = self.idle.pop(key, None)
            self.idle[key] = entry
            if len(self.idle) > self.limit:
                old = self.idle.popitem(last=False)[1]
        if old:
            old.client.close()

    def expire(self, all_clients=False):
        now = time.monotonic()
        with self.lock:
            keys = [k for k, v in self.idle.items() if all_clients or now-v.since >= self.ttl]
            retired = [self.idle.pop(k) for k in keys]
        for entry in retired:
            entry.client.close()


pool = Pool()
