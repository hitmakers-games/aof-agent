"""Trusted stdio tools for the developer conversation; no credentials in replies."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import json
import os
import time

from developer.git_tools import Repositories
from coding.config import APPLICATION_REPOS
from developer.jira import Jira
from developer.kubernetes import Kubernetes,clean
from developer.session import workspace
from gateway import access
from gateway.redaction import redact
from telegram.history import read as read_history, chats
from telegram.storage import connect,put,setting


def schema(properties,required=()):
    return {'type':'object','properties':properties,'required':list(required),'additionalProperties':False}


STRING={'type':'string'}
TOOLS=[
    {'name':'inspect_media','description':'Open an image or clip in this workspace for the duration of this session. Supply a Telegram message_id and optional index, or a Jira issue and attachment_id. Use view_image on images and ffmpeg on videos.','inputSchema':schema({'issue':STRING,'attachment_id':STRING,'message_id':{'type':'integer'},'index':{'type':'integer','minimum':0}})},
    {'name':'source','description':'Browse application source directories or read a source file on develop. Omit path to list the source root.','inputSchema':schema({'repository':{'enum':['aof-front','aof-back'],'type':'string'},'path':STRING,'line':{'type':'integer','minimum':1}},['repository'])},
    {'name':'settings','description':'Admin only: change the shared model or reasoning level, or pause/resume work.','inputSchema':schema({'action':{'type':'string','enum':['model','reasoning','pause','resume']},'value':STRING},['action'])},
    {'name':'work','description':'The shared work queue. Use start only when the user explicitly requests queued or background work. Ordinary conversation and direct development do not require a task. Reuse reference for an existing Jira/Telegram task. Delete hides a closed local queue item while retaining its record and audit history; it never deletes an external Jira issue. Only set notify when asked for reports. Watch/unwatch subscribes this chat to a task, mine, all (admin), or jira; only results and required decisions are sent. Minutes controls polling, never repeated reminders. Status includes the saved result. Background tasks use progress with a short description at meaningful stages.','inputSchema':schema({'action':{'type':'string','enum':['start','list','status','cancel','delete','watch','unwatch','progress']},'reference':STRING,'title':STRING,'description':STRING,'repositories':{'type':'array','items':STRING},'notify':{'type':'boolean'},'topic':{'type':'string','enum':['mine','all','jira']},'minutes':{'type':'integer','minimum':0,'maximum':1440},'events':{'type':'string','enum':['changes','finished']},'delivery':{'type':'string','enum':['answer','changes','published','deployed']}},['action'])},
    {'name':'memory','description':'Read cached startup indexes, or read a current Markdown document with repository/path in md-common or md-aof. Admins may remember a concise confirmed nonsecret fact in an existing chosen document. Owner-maintained files are read-only. Never save private conversations or personal data. Use Git for structured edits and new indexed documents.','inputSchema':schema({'action':{'type':'string','enum':['read','remember']},'text':STRING,'repository':{'type':'string','enum':['md-common','md-aof']},'path':STRING},['action'])},
    {'name':'health','description':'Safe service availability, without logs or sensitive configuration. Available to viewers.','inputSchema':schema({})},
    {'name':'capabilities','description':'Read actual developer identity and connected capabilities. Use before claiming missing access.','inputSchema':schema({})},
    {'name':'self_deploy','description':'Build and deploy committed aof-agent code in a detached job, with rollback and Telegram reporting. Defaults to master; branch selects another committed app branch. It pulls and publishes clean checkouts first. Start returns immediately; acknowledge the queued job and finish the chat turn so it can restart this pod. Use status or /ops for progress.','inputSchema':schema({'action':{'type':'string','enum':['start','status']},'operation_id':STRING,'branch':STRING,'task':STRING,'dockerfile':{'type':'string','enum':['worker/app.Dockerfile','worker/Dockerfile']}},['action'])},
    {'name':'terraform','description':'Plan/apply the agent module from aof-infra/k8s/selectel using the EXISTING company S3 state aof-k8s.tfstate and remote locking. Plan snapshots committed source; apply takes that saved operation_id. Destructive or unrelated changes are stopped. Runs outside this conversation and reports to Telegram.','inputSchema':schema({'action':{'type':'string','enum':['plan','apply','status']},'operation_id':STRING},['action'])},
    {'name':'git','description':'List/checkout corporate repositories, inspect diff/log/status, fetch, commit and push the working branch. Checkout accepts branch, for example a Jira task key. Existing edits are preserved. task selects an existing task checkout for recovery or follow-up, without creating a new task. When explicitly requested, use create_pr after push with a short task-specific title. It targets the configured base and returns the open PR link. Shell edits and tests use returned checkout paths. Set deployment_reviewed only after inspecting workflow triggers and verifying that the push or PR is authorized.','inputSchema':schema({'action':{'type':'string','enum':['list','checkout','status','diff','log','fetch','commit','push','create_pr']},'repository':STRING,'message':STRING,'title':STRING,'branch':STRING,'task':STRING,'deployment_reviewed':{'type':'boolean'}},['action'])},
    {'name':'jira','description':'Read/search/create/update/comment/assign/transition AOF Jira tasks; users searches assignable teammates. account_id=self assigns to this developer. Only create tasks when requested.','inputSchema':schema({'action':{'type':'string','enum':['myself','users','search','get','create','update','comment','assign','transitions','transition']},'issue':STRING,'query':STRING,'summary':STRING,'description':STRING,'account_id':STRING,'transition_id':STRING,'issue_type':STRING},['action'])},
    {'name':'jira_upload','description':'Attach a received Telegram screenshot/document to a Jira issue. Use message_id from Telegram attachment context or history, with optional zero-based index. Only when the user requests attaching it.','inputSchema':schema({'issue':STRING,'message_id':{'type':'integer'},'index':{'type':'integer','minimum':0}},['issue','message_id'])},
    {'name':'jira_attachment','description':'Send a Jira attachment to the current Telegram chat when the user requests it. Omit attachment_id only for a single attachment.','inputSchema':schema({'issue':STRING,'attachment_id':STRING},['issue'])},
    {'name':'kubernetes','description':'Inspect cluster workloads/logs and administer aof-agent: apply, patch, delete, scale, restart, or exec commands in its pods. Secrets are redacted. Production writes are protected.','inputSchema':schema({'action':{'type':'string','enum':['get','logs','apply','delete','patch','scale','restart','exec']},'namespace':STRING,'resource':STRING,'name':STRING,'manifest':{'type':'object','additionalProperties':True},'patch':{'type':'object','additionalProperties':True},'replicas':{'type':'integer','minimum':0,'maximum':5},'container':STRING,'tail':{'type':'integer','minimum':1,'maximum':300},'command':{'type':'array','items':STRING,'maxItems':40}},['action'])},
    {'name':'telegram_chats','description':'List conversations whose messages this bot has received and saved. Administrators can discover all retained chats.','inputSchema':schema({})},
    {'name':'telegram_history','description':'Read/search all retained Telegram messages, including unmentioned group messages. Administrators may select any connected chat. Use next_before_message_id to page through older messages without a fixed total limit.','inputSchema':schema({'chat_id':{'type':'integer'},'query':STRING,'limit':{'type':'integer','minimum':1,'maximum':150},'before_message_id':{'type':'integer'}})}]


GROUP_TOOLS = {'health','source','git','memory','work','jira','telegram_history','inspect_media','capabilities'}


class Developer:
    def __init__(self):
        self.actor=int(os.environ['AOF_MCP_ACTOR']);self.chat=int(os.environ['AOF_MCP_CHAT'])
        self.db=connect('/unused')
        self.work_id=os.environ.get('AOF_MCP_WORK') or None
        self.jira_run=os.environ.get('AOF_MCP_JIRA_RUN')
        self.root=workspace(self.actor,self.chat,self.work_id)
        self.repositories=None;self.jira=None;self.kubernetes=None

    def active_request(self):
        token = os.environ.get('AOF_MCP_SESSION')
        if not token:
            return os.environ.get('AOF_MCP_REQUEST','0')
        request = setting(self.db, 'codex-active:'+token)
        if (not request or access.role(self.db, self.actor) != os.environ['AOF_MCP_ROLE']
                or not self.db.execute("""SELECT 1 FROM inbox WHERE update_id=? AND requested_by=?
                    AND chat_id=? AND status='running' AND cancel_requested=0""",
                    (int(request), self.actor, self.chat)).fetchone()):
            raise ValueError('This conversation request is no longer active.')
        return request

    def call(self,name,args):
        if self.jira_run:
            from developer import assignment
            return assignment.call(self, name, args)
        request = self.active_request()
        access.require(self.db,self.actor,'viewer')
        if self.chat < 0:
            access.require(self.db,self.actor,'developer')
            if name not in GROUP_TOOLS:
                raise ValueError('This tool is only available in private conversations.')
            if name=='capabilities':
                return {'tools':sorted(GROUP_TOOLS),'workspace':str(self.root),
                        'work':'shared task status','jira':'read','git':'application repositories'}
            if name=='work':
                from gateway import work
                if args.get('action')=='list':
                    return {'queue':work.listing(self.db,self.actor,shared_only=True)}
                if args.get('action')!='status' or work.require_item(
                        self.db,self.actor,args.get('reference'))['visibility']!='shared':
                    raise ValueError('Only shared task status is available here.')
            if ((name=='memory' and args.get('action')!='read')
                    or (name=='jira' and args.get('action') not in {'get','search','transitions'})
                    or (name=='git' and (args.get('task') or args.get('repository') not in APPLICATION_REPOS))
                    or (name=='telegram_history' and args.get('chat_id',self.chat)!=self.chat)):
                raise ValueError('This operation is outside the current group workspace.')
        if name=='source':
            from developer.source import read
            return read(**args)
        if name=='settings':
            access.require(self.db,self.actor,'admin')
            action=args['action']
            with self.db:
                if action in {'pause','resume'}:
                    from gateway.commands import dispatch
                    return dispatch(self.db,0,'/'+action,self.actor,chat_id=self.chat)
                if action in {'model','reasoning'}:
                    from gateway.models import configure
                    return configure(self.db,self.actor,self.chat,action,args.get('value',''))
                raise ValueError('Use a Telegram command for access management.')
        if name=='work':
            access.require(self.db,self.actor,'operator')
            if args['action']=='progress':
                if not self.work_id:raise ValueError('Progress belongs to a running background task.')
                with self.db:
                    self.db.execute("UPDATE work_items SET checkpoint=?,updated_at=? WHERE id=? AND state='running' AND approved_by=?",
                        (args.get('description','')[:500],time.time(),self.work_id,self.actor))
                return {'status':'progress saved'}
            from developer.work_tools import execute
            with self.db:
                if args['action']=='start':
                    from gateway.models import for_request
                    selected=for_request(self.db,request,self.chat)
                    return execute(self.db,self.actor,self.chat,model_options=selected,
                        request_id=request,**args)
                return execute(self.db,self.actor,self.chat,**args)
        if name=='memory':
            access.require(self.db,self.actor,'operator')
            from gateway.agent_memory import context,remember,read
            if args['action']=='read':
                if args.get('repository') or args.get('path'):
                    return read(args.get('repository'),args.get('path'))
                return context()
            access.require(self.db,self.actor,'admin')
            return remember(args.get('text',''),args.get('repository'),args.get('path'))
        if name=='health':
            result={'chat':('degraded' if setting(self.db,'engine_state')=='degraded' else 'online') if time.time()-float(setting(self.db,'engine_heartbeat','0'))<180 else 'offline',
                    'background':'online' if time.time()-float(setting(self.db,'coding_heartbeat','0'))<180 else 'offline',
                    'active_tasks':self.db.execute("SELECT count(*) FROM work_items WHERE state IN ('queued','running','cancelling')").fetchone()[0]}
            return result
        if name=='capabilities':
            runtime={'model':os.environ.get('AOF_MCP_MODEL'),'effort':os.environ.get('AOF_MCP_REASONING')}
            if not access.allowed(self.db,self.actor,'operator'):
                return {'role':'viewer','runtime':runtime,'tools':['source','health','capabilities']}
            return {'role':access.role(self.db,self.actor),'workspace':str(self.root),
                    'runtime':runtime,
                    'work':'shared queue; background tasks; opt-in reports',
                    'shell':'workspace edits and commands enabled','git':'corporate repositories' if access.allowed(self.db,self.actor,'admin') else 'application repositories only',
                    'jira':'AOF read and write','kubernetes':'aof-agent read/write; cluster workload reads' if access.allowed(self.db,self.actor,'admin') else 'read-only workloads and log summaries',
                    'self_deployment':'admin only',
                    'terraform':'admin only',
                    'telegram':'connected conversation history available to permitted roles','pull_requests':'git.create_pr for a pushed task branch, subject to repository publishing permissions',
                    'permissions':'admin: full control; developer: application development; viewer: read application source'}
        access.require(self.db,self.actor,'operator')
        if name=='inspect_media':
            from developer.media import inspect_media
            return inspect_media(self,args)
        if name in {'self_deploy','terraform'}:
            access.require(self.db,self.actor,'admin')
            from operations.client import execute
            values=dict(args)
            if name=='self_deploy' and values['action']=='start':values['action']='deploy'
            reference=values.pop('task',None)
            selected_work=self.work_id
            if reference:
                from gateway.work import get
                access.require(self.db,self.actor,'admin')
                item=get(self.db,reference)
                if not item:raise ValueError('Task checkout not found')
                selected_work=item['id']
            result=execute(self.actor,self.chat,work_id=selected_work,**values)
            if name=='self_deploy' and result.get('state')=='queued':
                with self.db:put(self.db,'request-operation:'+request,result['id'])
        elif name=='git':
            if args.get('action') != 'list' and args.get('repository') not in APPLICATION_REPOS:
                access.require(self.db,self.actor,'admin')
            reference=args.pop('task',None)
            root=self.root
            if reference:
                from gateway.work import get,require_item
                item=get(self.db,reference) if access.allowed(self.db,self.actor,'admin') else require_item(self.db,self.actor,reference,'operator')
                if not item:raise ValueError('Task checkout not found')
                root=workspace(self.actor,self.chat,item['id'])
            if self.repositories is None or self.repositories.root!=root:self.repositories=Repositories(root)
            result=self.repositories.execute(**args)
            from developer import artifacts
            if args['action']=='checkout':artifacts.checkout(self.db,request,args['repository'],self.repositories.root/args['repository'])
            if args['action']=='push':artifacts.published(self.db,request,args['repository'],self.repositories.root/args['repository'])
        elif name=='jira':
            if self.jira is None:self.jira=Jira()
            if args.get('action') in {'create','comment'}:
                from developer.effects import once
                result=once(self.db,request,'jira.'+args['action'],args,lambda:self.jira.execute(**args))
            else:result=self.jira.execute(**args)
        elif name in {'jira_attachment','jira_upload'}:
            from developer import media
            if self.jira is None:self.jira=Jira()
            if name=='jira_attachment':
                result=media.send(self.db,self.jira,self.chat,request,args)
            else:result=media.upload(self.db,self.jira,self.chat,args)
        elif name=='kubernetes':
            if args.get('action') in {'apply','delete','patch','scale','restart','exec'}:
                access.require(self.db,self.actor,'admin')
            if self.kubernetes is None:self.kubernetes=Kubernetes()
            result=self.kubernetes.execute(**args)
        elif name=='telegram_history':result=read_history(self.db,self.actor,self.chat,**args)
        elif name=='telegram_chats':result=chats(self.db,self.actor,self.chat)
        else:raise ValueError('Unknown developer tool')
        with self.db:
            if name in {'self_deploy','terraform'} and result.get('state')=='queued':
                self.db.execute('INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO NOTHING',
                    ('operation:'+result['id'],json.dumps({**result,'updated':time.time()})))
                put(self.db,'latest_operation',result['id'])
            access.audit(self.db,self.actor,'tool.'+name,args.get('action','read'))
        return clean(result)


def main():
    os.umask(0o077)
    developer=Developer()
    for line in sys.stdin:
        if len(line)>1024*1024:continue
        try:
            request=json.loads(line)
            if 'id' not in request:continue
            method=request.get('method')
            if method=='initialize':result={'protocolVersion':request.get('params',{}).get('protocolVersion','2024-11-05'),'capabilities':{'tools':{}},'serverInfo':{'name':'aof-developer','version':'1.0'}}
            elif method=='ping':result={}
            elif method=='tools/list':
                role = access.role(developer.db, developer.actor)
                visible = TOOLS if role == 'admin' else [
                    tool for tool in TOOLS if
                    (role == 'developer' and tool['name'] not in {'settings','self_deploy','terraform'}) or
                    (role == 'viewer' and tool['name'] in {'source','health','capabilities'})]
                if developer.jira_run:
                    from developer import assignment
                    visible = assignment.tools(TOOLS, bool(setting(developer.db,'maintenance:'+developer.jira_run)))
                elif developer.chat < 0:
                    visible = [tool for tool in visible if tool['name'] in GROUP_TOOLS]
                result={'tools':visible}
            elif method=='tools/call':
                try:
                    params=request['params'];data=developer.call(params['name'],params.get('arguments',{}))
                    result={'content':[{'type':'text','text':json.dumps(data,ensure_ascii=False)[:64000]}]}
                except Exception as error:
                    message=redact(str(error)) if isinstance(error,ValueError) else 'Developer tool failed; credentials and private details omitted.'
                    result={'content':[{'type':'text','text':message[:2000]}],'isError':True}
            else:
                print(json.dumps({'jsonrpc':'2.0','id':request['id'],'error':{'code':-32601,'message':'Method not found'}}),flush=True);continue
            print(json.dumps({'jsonrpc':'2.0','id':request['id'],'result':result}),flush=True)
        except (ValueError,KeyError,TypeError):continue


if __name__=='__main__':main()
