"""One-shot deployment of a named, already integrated agent revision."""
import json
from pathlib import Path
import tempfile

from coding import git, queue
from developer.jira import Jira
from developer.maintenance import check_tree
from gateway import access, delegation, jira_intake, work
from operations import archive, client
from repositories.github_app import GitHubApp
from telegram.storage import put, setting


def sources(commit):
    """Use clean remote masters. Never push a worker's checkout or reuse local edits."""
    app = GitHubApp()
    packages = {}
    with tempfile.TemporaryDirectory() as tmp:
        for name, paths in [('aof-agent',None), ('aof-infra',archive.INFRA_PATHS)]:
            remote = 'https://github.com/hitmakers-games/'+name+'.git'
            path = Path(tmp)/name
            git.run(['clone','--single-branch','--branch','master','--depth=1','--',remote,str(path)],
                    token=app.token(name))
            head = git.run(['rev-parse','HEAD'],path)
            if name=='aof-agent':
                if head != commit:
                    raise ValueError('Requested commit is not the current aof-agent master.')
                check_tree(path,head)
            packages[name] = (head,archive.package(path,paths))
        if git.run(['ls-remote','--heads','https://github.com/hitmakers-games/aof-agent.git',
                    'refs/heads/master'],token=app.token('aof-agent')).split() != [commit,'refs/heads/master']:
            raise ValueError('Master changed during verification. Request the new revision explicitly.')
    return packages


def launch(db, item, route):
    owner = setting(db,'owner')
    if not owner or not jira_intake.automatic(item):
        raise ValueError('A configured owner and an active assignment are required.')
    commit = route['commit']
    key = 'agent-deploy:'+item['external_id']+':'+commit
    if setting(db,key):
        raise ValueError('Already submitted. Inspect operation '+setting(db,key)+' before retrying.')
    queue.checkpoint(db,item,'Verifying the requested agent commit')
    packages = sources(commit)

    def reserve(request):
        jira = Jira()
        current = jira_intake.current_issue(db,jira,item)
        if not current or delegation.request(jira,current['fields'])!=route:
            raise ValueError('Deployment request changed during verification.')
        with db:
            work.get(db,item['id'],lock=True)
            if queue.cancelled(db,item) or setting(db,'owner')!=owner or setting(db,key):
                raise ValueError('Deployment is no longer authorized.')
            request.update(request_id=item['id'], delegated_run=item['run_id'])
            put(db,key,request['id'])
            put(db,'request-operation:'+item['id'],request['id'])
            put(db,'delegated:'+request['id'],json.dumps(request,sort_keys=True))
            access.audit(db,None,'agent.deploy.request',item['id'],{'commit':commit,'operation':request['id']})
        # The controller may finish or reject preflight immediately after launch.
        queue.finish(db,item,'deploying','Agent commit '+commit+' submitted as '+request['id'])

    with client.operation_lock():
        result = client.start(None,int(owner),'deploy',None,'worker/Dockerfile','master',
                              packages=packages,reserve=reserve)
    if result['state']!='queued':
        raise ValueError('Another operation is running. No deployment started.')


def authorize(db,request):
    """The detached controller accepts only the exact reserved deployment."""
    if 'delegated_run' not in request:
        access.require(db,request['actor'],'admin')
        return
    if (request['action']!='deploy' or request['actor'] is not None
            or setting(db,'delegated:'+request['id']) != json.dumps(request,sort_keys=True)
            or setting(db,'owner')!=str(request['chat_id'])
            or setting(db,'request-operation:'+request['request_id'])!=request['id']):
        raise ValueError('Invalid or revoked deployment request.')
    item = work.get(db,request['request_id'])
    if (not item or not jira_intake.automatic(item) or item['state']!='deploying'
            or not item['assigned'] or item['cancel_requested'] or item['held']
            or item['revision']!=item['approved_revision']
            or not db.execute('SELECT 1 FROM coding_runs WHERE id=? AND work_id=? AND attempt=? AND revision=?',
                              (request['delegated_run'],item['id'],item['attempt'],item['revision'])).fetchone()):
        raise ValueError('The assignment is no longer active.')
