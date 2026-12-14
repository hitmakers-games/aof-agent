"""Trusted Docker Desktop adapter. No Docker API, build commands or URLs in model tools."""
import argparse
import base64
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import secrets
import subprocess as sp
import tempfile
import time
from urllib.request import build_opener, ProxyHandler, Request

HERE = Path(__file__).resolve().parent
FRONT = ['src','public','.env','.env.dev','.browserslistrc','package.json','package-lock.json',
         'babel.config.js','vue.config.js','postcss.config.js','tsconfig.json','tslint.json']
BACK = ['src','pom.xml']
HTTP = build_opener(ProxyHandler({}))


def validate(payload):
    work, run = payload['work'], payload['run']
    if not all(re.fullmatch('[a-f0-9]{32}',x) for x in (work,run)):
        raise ValueError('Invalid attempt')
    sources = payload['sources']
    if set(sources)!={'aof-front','aof-back'}:
        raise ValueError('Invalid game sources')
    for s in sources.values():
        if not re.fullmatch('[a-f0-9]{40}',s['tree']):
            raise ValueError('Invalid tree')
    return work,run,sources


def wait_ready(check,seconds):
    deadline = time.monotonic()+seconds
    while time.monotonic()<deadline:
        try:
            if check():
                return
        except OSError:
            pass
        time.sleep(2)
    raise RuntimeError('Preview readiness timed out')


def files(worker,work,repo,tree,paths):
    # Git runs inside the unprivileged worker. Only fixed source paths are exported.
    raw = sp.check_output(['docker','exec',worker,'git','--no-replace-objects',
        '-C','/workspace/conversations/task-'+work+'/'+repo,'ls-tree','-rz',tree,'--',*paths],timeout=45)
    result = {}
    for entry in raw.split(b'\0'):
        if not entry:
            continue
        meta, name = entry.decode().split('\t',1)
        mode,kind,oid = meta.split()
        path = Path(name)
        if (kind!='blob' or mode not in {'100644','100755'} or '..' in path.parts
                or path.parts[0] not in paths or not re.fullmatch('[a-f0-9]{40}',oid)):
            raise ValueError('Unsupported source file')
        result[path] = oid
    if {p.parts[0] for p in result} != set(paths):
        raise ValueError('Incomplete game sources')
    return result


def same(path,oid):
    if not path.is_file() or path.is_symlink():
        return False
    h = hashlib.sha1(('blob '+str(path.stat().st_size)+'\0').encode())
    with path.open('rb') as src:
        for chunk in iter(lambda:src.read(1024*1024),b''):
            h.update(chunk)
    return h.hexdigest()==oid


def export(worker, work, repo, tree, paths, dest, expected):
    import tarfile
    cmd = ['docker','exec',worker,'git','--no-replace-objects','-C',
           '/workspace/conversations/task-'+work+'/'+repo,'archive',tree,'--',*paths]
    with sp.Popen(cmd,stdout=sp.PIPE) as proc:
        with tarfile.open(fileobj=proc.stdout,mode='r|') as inputs:
            for member in inputs:
                path = Path(member.name)
                if member.isdir():
                    continue
                if not member.isfile() or path not in expected:
                    raise ValueError('Unexpected archive entry')
                file = dest/path
                file.parent.mkdir(parents=True,exist_ok=True)
                with file.open('xb') as out:
                    shutil.copyfileobj(inputs.extractfile(member),out)
                if not same(file,expected.pop(path)):
                    raise ValueError('Export did not match Git')
        proc.stdout.read()
        if proc.wait() or expected:
            raise ValueError('Incomplete source export')


def initialize(slot,template,cache):
    """Create a private slot from trusted offline dependencies, never copy a DB."""
    if slot.exists() or slot.is_relative_to(cache):
        raise ValueError('Choose an unused directory outside the cache')
    slot.mkdir(mode=0o700)
    for name in ('compose.yaml','nginx.conf'):
        shutil.copyfile(template/name,slot/name)
    for name in ('front','back','runtime','proof'):
        (slot/name).mkdir()
    (slot/'proof').chmod(0o755)
    shutil.copyfile(template/'local.config.js',slot/'front/local.config.js')
    for name in ('front/package.json','front/package-lock.json','back/pom.xml','classpath'):
        shutil.copyfile(cache/name,slot/name)
    for name in ('front/node_modules','repository'):
        shutil.copytree(cache/name,slot/name,symlinks=True)
    (slot/'.env').write_text('PREVIEW_PROJECT=aof-qa-'+secrets.token_hex(8)+'\n'
                             'PREVIEW_PASSWORD='+secrets.token_hex(24)+'\n')


class Slot:
    """One trusted, isolated Compose slot for a single task. Preserve its database on rebuild."""
    def __init__(self, worker, slot):
        self.worker, self.slot = worker,slot
        self.browser = self.current = None

    def compose(self,*args,read=False):
        result = sp.run(['docker','compose','--project-directory',str(self.slot),*args],
                        capture_output=True,timeout=420,check=True)
        return result.stdout if read else None

    def stop(self):
        if self.browser is not None:
            self.browser.terminate()
            self.browser.wait(timeout=15)
            self.browser = None
        self.current = None

    def build(self,work,run,sources):
        self.stop()
        owner = self.slot/'.task'
        if owner.exists() and owner.read_text()!=work:
            raise ValueError('Use a fresh isolated slot for each task')
        owner.write_text(work)
        updates = {}
        for service,paths in [('back',BACK),('front',FRONT)]:
            repo = 'aof-'+service
            tree = sources[repo]['tree']
            expected = files(self.worker,work,repo,tree,paths)
            root = self.slot/service
            # Reuse only the approved dependency cache for the same lockfiles.
            for lock in ('package.json','package-lock.json','pom.xml'):
                if lock in paths and not same(root/lock,expected[Path(lock)]):
                    raise ValueError('Dependency cache refresh needed')
            local = set()
            for name in paths:
                part = root/name
                if part.is_symlink():
                    raise ValueError('Unexpected link')
                for f in (part.rglob('*') if part.is_dir() else [part]):
                    if f.is_symlink():
                        raise ValueError('Unexpected link')
                    if f.is_file():
                        local.add(f.relative_to(root))
            if local==expected.keys() and all(same(root/p,oid) for p,oid in expected.items()):
                continue
            stage = Path(tempfile.mkdtemp(dir=self.slot))
            export(self.worker,work,repo,tree,paths,stage,expected.copy())
            updates[service] = (stage,paths)
        for service,(stage,paths) in updates.items():
            self.compose('stop',service)
            root = self.slot/service
            old = Path(tempfile.mkdtemp(dir=self.slot))
            for name in paths+(['target'] if service=='back' else []):
                if (root/name).exists():
                    (root/name).rename(old/name)
                if (stage/name).exists():
                    (stage/name).rename(root/name)
        # Recompile the backend even on a matching checkout. Failed builds cannot reuse stale classes.
        available = int(re.search(r'MemAvailable:\s+(\d+)',Path('/proc/meminfo').read_text())[1])
        if available < 1750*1024:
            raise RuntimeError('Insufficient memory for the offline build')
        self.compose('stop','back')
        self.compose('run','--rm','--no-deps','compile','-B','-o','-Pdev','-Dmaven.repo.local=/m2','compile')
        since = datetime.datetime.now(datetime.timezone.utc).isoformat()
        self.compose('up','-d','--no-deps','--no-recreate','db')
        self.compose('up','-d','--no-deps','back','front','ingress')
        if 'front' in updates:
            self.compose('restart','ingress')
        def ready():
            with HTTP.open('http://localhost:8080/',timeout=4) as r:
                return r.status==200 and b'Started AgeOfFantasyApplication' in self.compose(
                    'logs','--since',since,'back',read=True)
        wait_ready(ready,210)
        self.browser = sp.Popen(['node',str(HERE/'browser.cjs')],env={**os.environ,'AOF_PREVIEW_RUN':run})
        def listening():
            from socket import create_connection
            if self.browser.poll() is not None:
                raise RuntimeError('Browser did not start')
            with create_connection(('127.0.0.1',9180),timeout=2):
                return True
        wait_ready(listening,12)
        self.current = work,run,sources

    def handle(self,payload):
        work,run,sources = validate(payload)
        step = payload['step']
        if step=={'action':'build'}:
            self.build(work,run,sources)
            return b'ready'
        if self.current!=(work,run,sources) or self.browser.poll() is not None:
            raise ValueError('Rebuild before use')
        req = Request('http://127.0.0.1:9180/'+run, data=json.dumps(step).encode(),
                      headers={'Content-Type':'application/json'})
        with HTTP.open(req,timeout=55) as resp:
            data = resp.read(20*1024*1024+1)
        if step=={'action':'finish'} and data.startswith(b'\x1aE\xdf\xa3'):
            path = self.slot/'proof'/'recording.webm'
            path.write_bytes(data)
            path.chmod(0o644)
        return data


class Runner:
    """Serial queue. Existing operator-managed previews never enter automatic rotation."""
    def __init__(self, worker, root, template=None, cache=None):
        self.worker, self.root = worker,root
        self.template, self.cache = template,cache
        self.active = None if template else Slot(worker,root)

    def handle(self,payload):
        work,_,_ = validate(payload)
        if self.template and payload['step']=={'action':'build'}:
            directory = self.root/work
            if not self.active or self.active.slot!=directory:
                if not directory.exists():
                    initialize(directory,self.template,self.cache)
                if self.active:
                    self.active.stop()
                    self.active.compose('stop','ingress','front','back')
                self.active = Slot(self.worker,directory)
        if not self.active:
            raise ValueError('Build this attempt first')
        return self.active.handle(payload)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('worker')
    parser.add_argument('slot',type=Path)
    parser.add_argument('--template',type=Path)
    parser.add_argument('--cache',type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if args.template or args.cache:
        if not (args.template and args.cache):
            parser.error('Provide both template and approved offline cache')
        args.slot.mkdir(mode=0o700,parents=True,exist_ok=True)
        if args.slot.resolve().is_relative_to(args.cache.resolve()):
            parser.error('Keep the task directory outside the cache')
    runner = Runner(args.worker,args.slot.resolve(),args.template,args.cache)
    try:
        with sp.Popen(['docker','exec','-i',args.worker,'python3','-u','-c',(HERE/'bridge.py').read_text()],
                      stdin=sp.PIPE,stdout=sp.PIPE) as relay:
            for line in relay.stdout:
                try:
                    response = b'ok\n'+runner.handle(json.loads(line))
                except Exception as exc:
                    # Do not echo paths, build logs, subprocess args or secrets into MCP.
                    response = ('Build or browser step failed ('+type(exc).__name__+').\n').encode()
                    print('Preview failure',type(exc).__name__,flush=True)
                relay.stdin.write(base64.b64encode(response)+b'\n')
                relay.stdin.flush()
    finally:
        if runner.active:
            runner.active.stop()


if __name__=='__main__':
    main()
