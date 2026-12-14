"""Translate a worker result into a state backed by actual artifacts."""
import json

from developer import artifacts
from coding.publish import qa_gap, result as read_result
from telegram.storage import setting


def verify(db, item, response):
    result=read_result(response)
    # The durable result is also what work.status and later attempts can recall.
    lines = [result['summary'], *result['tests']]
    if result['limitations']:
        lines.extend(['Limitations', *result['limitations']])
    summary = '\n'.join(lines)
    if result['outcome']=='blocked':return 'blocked',summary
    expected=setting(db,'work-delivery:'+item['id'],'changes' if json.loads(item['repositories']) else 'answer')
    evidence=artifacts.inspect(db,item['id'])
    if expected=='changes' and not any(row['committed'] or row['changed_files'] for row in evidence):
        return 'blocked','No code changes were found in the actual checkouts.\n'+summary
    operation=setting(db,'request-operation:'+item['id'])
    if operation:
        state=json.loads(setting(db,'operation:'+operation,'{}')).get('state')
        if state=='failed':return 'failed','Deployment failed: '+operation+'\n'+summary
        if state!='completed':return 'deploying','Deployment is running: '+operation+'\n'+summary
        return 'completed',summary
    if expected=='deployed':
        return 'blocked','No deployment operation was started.\n'+summary
    if expected=='published':
        changed = [row for row in evidence if row['committed'] or row['changed_files']]
        if not changed or not all(row['published'] and row['committed'] and not row['changed_files'] for row in changed):
            return 'blocked','The final changes have not all been verified as published.\n'+summary
    if expected in {'changes','published'}:
        gap = qa_gap(result)
        if gap:
            return 'blocked',gap + '\n' + summary
    return 'completed',summary


def deployment_finished(db, request, succeeded, message):
    from gateway import work
    from coding import queue
    work_id=str(request.get('request_id') or '')
    if len(work_id)!=32 or setting(db,'request-operation:'+work_id)!=request['id']:
        return
    item=work.get(db,work_id)
    if not item or item['state']!='deploying':return
    row=db.execute("SELECT id FROM coding_runs WHERE work_id=? AND phase='deploying' ORDER BY created_at DESC LIMIT 1",(work_id,)).fetchone()
    if not row:return
    item['run_id']=row[0]
    queue.finish(db,item,'completed' if succeeded else 'failed',message+'\n'+(item['result'] or ''))
