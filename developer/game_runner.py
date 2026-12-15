"""Private transport to the one disposable, network-isolated Kubernetes preview."""
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import time
from urllib.request import build_opener, ProxyHandler, Request

from coding import git
from developer.kubernetes import Kubernetes
from gateway.redaction import redact
from repositories.github_app import NoRedirects
from telegram.media import LIMIT
from telegram.storage import put, setting

CLEANUP = "cluster-preview-owner"

PATHS = {
    'aof-back': ['src','pom.xml'],
    'aof-front': ['src','public','.env','.env.dev','.browserslistrc','package.json','package-lock.json',
                  'babel.config.js','vue.config.js','postcss.config.js','tsconfig.json','tslint.json'],
}


def pod(*, missing_ok=False):
    # Keep the UID inside the trusted process. The chat Kubernetes tool masks it.
    raw = subprocess.check_output(['kubectl','--kubeconfig',str(Kubernetes().kubeconfig),
            '-n','aof-previews','get','pod','game-0','-o','json','--request-timeout=12s',
            '--ignore-not-found='+str(missing_ok).lower()],
            env={'PATH':os.environ['PATH']},timeout=16,stderr=subprocess.DEVNULL)
    return None if missing_ok and not raw.strip() else json.loads(raw)


def discard(uid):
    # Replacements reuse the name. The API must compare the UID atomically.
    if not uid:
        raise ValueError('Missing preview UID')
    options = {'apiVersion':'v1', 'kind':'DeleteOptions', 'preconditions':{'uid':uid}}
    subprocess.run(['kubectl','--kubeconfig',str(Kubernetes().kubeconfig),
                    'delete','--raw=/api/v1/namespaces/aof-previews/pods/game-0',
                    '-f','-','--request-timeout=20s'],
                   input=json.dumps(options).encode(), check=True, timeout=25,
                   capture_output=True, env={'PATH':os.environ['PATH']})


def cleanup(db, owner):
    # Called only by the serial worker between tasks, including after recovery.
    if setting(db, CLEANUP) != owner:
        return
    uid = json.loads(owner)['uid']
    current = pod()['metadata']
    if current['uid'] == uid and not current.get('deletionTimestamp'):
        discard(uid)
    with db:
        db.execute('DELETE FROM settings WHERE key=? AND value=?', (CLEANUP, owner))


def fresh():
    # A previous cleanup may still be replacing the pod.
    current = (pod(missing_ok=True) or {}).get('metadata')
    old = current['uid'] if current else None
    if current and not current.get('deletionTimestamp'):
        discard(old)
    for _ in range(60):
        time.sleep(2)
        try:
            p = pod()
        except (ValueError,RuntimeError,subprocess.SubprocessError):
            continue
        if p['metadata']['uid']!=old and not p['metadata'].get('deletionTimestamp') and any(c['type']=='Ready' and c['status']=='True'
                                              for c in p['status'].get('conditions',[])):
            return p['metadata']['uid'], p['status']['podIP']
    raise ValueError('The replacement game pod did not become ready.')


def exchange(uid, ip, request, archive=None):
    with socket.create_connection((ip,9190),timeout=10) as conn:
        conn.settimeout(670)
        conn.sendall(uid.encode()+b'\n'+json.dumps(request,separators=(',',':'),ensure_ascii=False).encode()+b'\n')
        if archive:
            root,tree,paths=archive
            with subprocess.Popen(['git','--no-replace-objects','-c','core.hooksPath=/dev/null',
                    'archive','--format=tar',tree,'--',*paths],cwd=root,stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,env={'PATH':os.environ['PATH'],'GIT_CONFIG_NOSYSTEM':'1',
                    'GIT_CONFIG_GLOBAL':'/dev/null'}) as proc:
                try:
                    for part in iter(lambda:proc.stdout.read(256*1024),b''):
                        conn.sendall(part)
                except BaseException:
                    proc.kill()
                    raise
                if proc.wait():
                    raise ValueError('Could not export Git snapshot.')
        conn.shutdown(socket.SHUT_WR)
        with conn.makefile('rb') as stream:
            reply = json.loads(stream.readline(8192))
        if 'error' in reply:
            raise ValueError('Game build failed. '+redact(str(reply['error']))[:960])
        return reply


def files(path, tree, paths):
    entries = git.run(['ls-tree','-rz',tree,'--',*paths],path,binary=True)
    result = {}
    for entry in entries.split(b'\0'):
        if not entry:
            continue
        meta, name = entry.decode().split('\t',1)
        mode,kind,oid = meta.split()
        p = Path(name)
        if (kind!='blob' or mode not in {'100644','100755'} or '..' in p.parts
                or p.parts[0] not in paths or not re.fullmatch('[a-f0-9]{40}',oid)):
            raise ValueError('Unsupported Git entry in game build')
        result[name]=oid
    if {Path(p).parts[0] for p in result} != set(paths):
        raise ValueError('Missing game source paths.')
    return result


def build(root, sources, db, run):
    uid,ip = fresh()
    # Persist before streaming any source, so a failed build is cleaned up too.
    with db:
        put(db, CLEANUP, json.dumps({'run':run, 'uid':uid}))
    tests=[]
    for repo,paths in PATHS.items():
        path = root/repo
        tree = sources[repo]['tree']
        manifest = files(path,tree,paths)
        if repo=='aof-back':
            changes = git.run(['diff','--name-only','-z',sources[repo]['head'],tree,'--','src/test/java'],path,binary=True)
            tests = [Path(f).stem for f in changes.decode().split('\0') if f in manifest and
                     re.fullmatch(r'[A-Za-z0-9_]+Tests?\.java',Path(f).name)]
        name = repo.split('-')[1]
        receipt = exchange(uid,ip,{'name':name,'files':manifest},(path,tree,paths))
        if receipt.get('received')!=name:
            raise ValueError('Missing game source receipt.')
    result = exchange(uid,ip,{'name':'build','tests':tests})
    if result!={'status':'running','passed':tests}:
        raise ValueError('Game build did not confirm the requested tests.')
    return uid, result


def browser(uid, step):
    current = pod()
    if current['metadata']['uid']!=uid:
        raise ValueError('Preview was replaced. Build the game again.')
    ip = current['status']['podIP']
    req=Request(f'http://{ip}:9180/'+uid.replace('-',''),data=json.dumps(step).encode(),
                headers={'Content-Type':'application/json'})
    try:
        with build_opener(ProxyHandler({}), NoRedirects()).open(req,timeout=55) as resp:
            return resp.read(LIMIT+1)
    except OSError:
        raise ValueError('Game browser failed. Check the scenario or reopen the preview.') from None
