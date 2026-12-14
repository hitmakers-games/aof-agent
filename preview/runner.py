"""One disposable game build. No credentials, remote dependencies or shared storage."""
import hashlib
import json
import os
from pathlib import Path
import re
import socketserver
import subprocess as sp
import tarfile
import time
from urllib.request import build_opener, ProxyHandler

ROOT = Path('/app')
CACHE = Path('/cache')
HTTP = build_opener(ProxyHandler({}))


def unpack(stream, dest, files):
    remaining = dict(files)
    budget = 3 * 1024**3
    with tarfile.open(fileobj=stream, mode='r|', bufsize=256*1024) as archive:
        for entry in archive:
            if entry.isdir():
                continue
            name = Path(entry.name)
            budget -= entry.size
            if (not entry.isfile() or name.is_absolute() or '..' in name.parts or
                    entry.name not in remaining or budget < 0):
                raise ValueError('Unexpected source archive entry')
            output = dest / name
            output.parent.mkdir(parents=True, exist_ok=True)
            blob = hashlib.sha1(('blob '+str(entry.size)+'\0').encode())
            with archive.extractfile(entry) as src, output.open('xb') as dst:
                for chunk in iter(lambda: src.read(256*1024), b''):
                    blob.update(chunk)
                    dst.write(chunk)
            if blob.hexdigest() != remaining.pop(entry.name):
                raise ValueError('Source file differs from Git tree')
    if remaining:
        raise ValueError('Incomplete source archive')


def compile_game(tests):
    for name in ('back/pom.xml', 'front/package.json', 'front/package-lock.json'):
        if (CACHE/name).read_bytes() != (ROOT/name).read_bytes():
            raise ValueError('Dependency cache requires a refresh')
    if len(tests)>40 or any(not re.fullmatch(r'[A-Za-z0-9_]+Test[s]?', test) for test in tests):
        raise ValueError('Unexpected test selector')
    (ROOT/'front/node_modules').symlink_to(CACHE/'front/node_modules')
    (ROOT/'classes').symlink_to(ROOT/'back/target/classes')
    (ROOT/'src').symlink_to(ROOT/'back/src')
    args = ['mvn','-B','-o','-Pdev','-Dmaven.repo.local=/m2']
    args += ['-Dtest='+','.join(tests), 'test'] if tests else ['compile']
    with open('/tmp/maven.log','wb') as log:
        proc = sp.run(args, cwd=ROOT/'back', stdout=log, stderr=sp.STDOUT, timeout=360)
    text = Path('/tmp/maven.log').read_text(errors='replace')
    if proc.returncode:
        # Keep raw output inside this single-use pod.
        errors = [line[:220] for line in text.splitlines() if line.startswith('[ERROR]')]
        raise ValueError('Offline Maven failed. '+' '.join(errors[:4]))
    if tests:
        reports = list((ROOT/'back/target/surefire-reports').glob('TEST-*.xml'))
        import xml.etree.ElementTree as ET
        passed = set()
        for report in reports:
            suite = ET.parse(report).getroot()
            if int(suite.get('tests',0)) and not any(int(suite.get(k,0)) for k in ('skipped','failures','errors')):
                passed.add(suite.get('name','').split('.')[-1])
        if set(tests)-passed:
            raise ValueError('Missing passing Surefire report for a changed test class')


def launch():
    args = ['java','-XX:ActiveProcessorCount=2','-Xss64m','-Xms256m','-Xmx1900m',
            '-Duser.home=/tmp','-DIGNITE_HOME=/tmp','--add-opens=java.base/java.nio=ALL-UNNAMED',
            '@/cache/classpath','com.hitmakers.aof.AgeOfFantasyApplication']
    with open('/tmp/back.log','wb') as back, open('/tmp/front.log','wb') as front:
        server = sp.Popen(args,cwd=ROOT,stdout=back,stderr=sp.STDOUT)
        client = sp.Popen(['npm','run','serve'],cwd=ROOT/'front',stdout=front,stderr=sp.STDOUT)
    for _ in range(125):
        if server.poll() is not None or client.poll() is not None:
            raise ValueError('Backend or frontend exited during startup')
        if b'Started AgeOfFantasyApplication' in Path('/tmp/back.log').read_bytes():
            try:
                with HTTP.open('http://127.0.0.1:8080/',timeout=2) as response:
                    if response.status==200 and b'<html' in response.read(1024*1024).lower():
                        return
            except OSError:
                pass
        time.sleep(2)
    raise ValueError('Game did not become ready')


class Build(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(180)
        if self.rfile.readline(64).strip()!=os.environ['POD_UID'].encode():
            return
        try:
            # One archive per connection. Never overwrite another build.
            request = json.loads(self.rfile.readline(16*1024*1024))
            name = request['name']
            if name in ('front','back'):
                dest = ROOT/name
                dest.mkdir()
                unpack(self.rfile, dest, request['files'])
                self.rfile.read(10240)
                reply = {'received':name}
            elif name=='build':
                (ROOT/'.building').touch(exist_ok=False)
                compile_game(request['tests'])
                launch()
                reply = {'status':'running','passed':request['tests']}
            else:
                return
        except Exception as error:
            reason = str(error)[:960] if isinstance(error,ValueError) else type(error).__name__
            reply = {'error':reason}
        self.wfile.write(json.dumps(reply).encode()+b'\n')


if __name__=='__main__':
    socketserver.TCPServer.allow_reuse_address=True
    with socketserver.TCPServer(('',9190), Build) as server:
        server.serve_forever()
