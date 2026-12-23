"""Publish only the Git trees actually exercised by this Jira attempt."""
import json
import os
from pathlib import Path
import re
import tempfile

from coding import git, queue
from coding.publish import SECRET
from developer import artifacts, maintenance
from developer.git_tools import Repositories
from gateway import decisions, delegation, jira_intake
from telegram.storage import put, setting
from worker.run import TaskCancelled

# Audited PR-only workflows. Changes here require another trigger review.
CHECKS = {'aof-back':('b2a8e28bc0004878ca8188d89189dad0edafb3a7',),
          'aof-front':('d5c41e5e642e9c6539c1808aba6d93b61c44410c',
                       'e89b721f3e68b0635cdb7fa94bc1e0191adbe371')}


def enabled():
    return os.environ.get('AOF_JIRA_PULL_REQUESTS') == 'true'


def target(fields):
    if str(fields['status'].get('id')) != '10006' and fields['status'].get('name', '').strip().upper() != 'RELEASE FIXING':
        return 'develop'
    labels = {s.lower() for s in fields.get('labels', [])}
    if 'test_en' in labels and 'test' in labels:
        raise ValueError('Conflicting release targets.')
    if 'test' in labels or 'test_en' in labels:
        return 'test_en' if 'test_en' in labels else 'test'
    note = jira_intake.text(fields.get('description'))
    return 'test_en' if re.search(r'(?im)^\s*(?:target|ветка|стенд)\s*[:=]\s*(?:test_en|en)\s*$', note) else 'test'


def snapshot(db, item):
    """Use a private index. Neither the worktree nor a model-staged file is a receipt."""
    result = {}
    expected = {maintenance.REPO} if item.get("maintenance") else set(CHECKS)
    if not re.fullmatch(r'AOF-[1-9][0-9]*', item['issue_key']):
        raise ValueError('Unexpected Jira key.')
    for row in artifacts.inspect(db, item['id']):
        repo, path, head = row['repository'], Path(row['path']), row['commit']
        if repo not in expected:
            if row['committed'] or row['changed_files']:
                raise ValueError('This assignment cannot include changes in '+repo)
            continue
        if row['committed'] or git.run(['branch','--show-current'],path) != item['issue_key']:
            raise ValueError('Task branch or history changed. Preserve the existing work.')
        files = row['changed_files']
        if repo == maintenance.REPO:
            maintenance.check_scope(item,files)
        with tempfile.TemporaryDirectory() as tmp:
            index = Path(tmp)/'index'
            git.run(['read-tree',head],path,index=index)
            if files:
                git.run(['--literal-pathspecs','add','-A','--',*files],path,index=index)
                git.run(['diff','--cached','--check',head],path,index=index)
            tree = git.run(['write-tree'],path,index=index)
        for name in files:
            if re.search(r'(^|/)(\.git[^/]*|\.env[^/]*|node_modules|target)(/|$)',name):
                raise ValueError('Protected build or repository path in diff.')
            if (path/name).is_file() and SECRET.search(git.run(['show',tree+':'+name],path,binary=True)):
                raise ValueError('Potential credential in proposed changes.')
        result[repo] = {'head':head,'tree':tree,'changed':tree!=git.run(['rev-parse',head+'^{tree}'],path)}
    if set(result)!=expected:
        if item.get("maintenance"):
            raise ValueError("Missing agent checkout.")
        raise ValueError('Check out both aof-front and aof-back for the game build.')
    return result


def proof(db, item, root=None):
    if item.get('maintenance'):
        sources = snapshot(db,item)
        source = sources[maintenance.REPO]
        if not source['changed']:
            raise ValueError('No agent changes to deliver.')
        maintenance.verify(db, item, root, source)
        return sources
    receipt = json.loads(setting(db,'qa:'+item['run_id'],'{}'))
    if not receipt.get('interaction') or not receipt.get('recording'):
        raise ValueError('Exercise the changed behavior in the game and finish its recording.')
    sources = snapshot(db,item)
    if receipt.get('sources') != sources:
        raise ValueError('The code changed after the game build. Rebuild and repeat the scenario.')
    if not any(s['changed'] for s in sources.values()):
        raise ValueError('No game changes to deliver.')
    return sources


def publish(db, item, root, jira, recorded):
    sources = proof(db,item,root)
    base = setting(db,'base:'+item['run_id'])
    branch = item['issue_key']
    title = ' '.join(item['title'].split()).removeprefix(branch).strip(' -:')
    title = branch+' '+title[:110]
    if SECRET.search(title.encode()):
        raise ValueError('Unsafe title.')
    repos = Repositories(root)

    def guard():
        if queue.cancelled(db,item):
            raise TaskCancelled('Assignment stopped before publication.')
        current = jira_intake.current_issue(db,jira,item)
        if not current:
            raise ValueError('Jira assignment or scope changed.')
        route = delegation.request(jira,current['fields'])
        if route != item.get('maintenance') or base != ('master' if route else target(current['fields'])):
            raise ValueError('Jira assignment, scope or target changed.')
        if item.get('decision_scope') and decisions.scope(current['fields'],base)!=item['decision_scope']:
            raise ValueError('Jira evidence changed. Reassess the risk before publishing.')
        if (item.get('approved_proposal') and
                decisions.approved(db,item,item['decision_scope']) != item['approved_proposal']):
            raise ValueError('The decision changed. Recheck the proposal before publishing.')

    prepared = []
    for name, source in sources.items():
        path = root/name
        remote = 'https://github.com/hitmakers-games/'+name+'.git'
        head = source['head']
        token = repos.app.token(name)
        refs = git.run(['ls-remote','--heads',remote,'refs/heads/'+base,'refs/heads/'+branch],token=token)
        tips = {ref:sha for sha,ref in (line.split() for line in refs.splitlines())}
        if tips.get('refs/heads/'+base)!=head:
            raise ValueError(name+' must be built from the current target revision.')
        if not source['changed']:
            continue
        # Both trees must use the same reviewed workflow, even across release branches.
        expected = git.run(['ls-tree','-r',head,'--','.github/workflows'],path)
        allowed = {''} if name==maintenance.REPO else {
            '100644 blob '+sha+'\t.github/workflows/pr-checks.yml' for sha in CHECKS.get(name, ())}
        if expected not in allowed or git.run(['ls-tree','-r',source['tree'],'--','.github/workflows'],path)!=expected:
            raise ValueError('Workflow triggers changed in '+name+'. Publication held.')
        key = 'candidate:'+item['run_id']+':'+name
        commit = setting(db,key)
        if not commit:
            commit = git.run(['commit-tree',source['tree'],'-p',head,'-m',title],path)
            with db:
                put(db,key,commit)
        if git.run(['show','-s','--format=%T %P',commit],path) != source['tree']+' '+head:
            raise ValueError('Candidate differs from the verified tree.')
        previous = tips.get('refs/heads/'+branch)
        if previous and previous != commit:
            raise ValueError('Existing task branch preserved in '+name+'.')
        repos.app.token(name,permissions={'pull_requests':'write','contents':'read'})
        prepared.append((name,path,remote,commit,previous))
    for name,path,remote,commit,previous in prepared:
        if not previous:
            guard()
            token = repos.app.token(name, permissions={'contents':'write'})
            git.run(['push',remote,commit+':refs/heads/'+branch],path,token)
        guard()
        pr = repos.open_pr(name,branch,base,title)
        url = pr['pull_request_url']
        prefix = 'https://github.com/hitmakers-games/'+name+'/pull/'
        if not url.startswith(prefix) or not url[len(prefix):].isdigit():
            raise ValueError('Unexpected PR URL.')
        info = repos.app.request('/repos/hitmakers-games/'+name+'/pulls/'+url[len(prefix):],
                                  repos.app.token(name,permissions={'pull_requests':'read'}))
        if (info['head']['sha']!=commit or info['base']['ref']!=base
                or info['head']['ref']!=branch or info['state']!='open'):
            raise ValueError('The remote PR no longer matches the verified changes.')
        recorded(url)
