"""Durable assignments. Approval and execution are separate transitions."""
import hashlib
import json
import re
import time
import uuid

from gateway import access
from telegram.storage import setting, put


TERMINAL = {'cancelled','failed','interrupted','ready_for_review','completed','blocked','declined'}
DECISION_STATES = {'awaiting_decision','declined'}


def require_manual_scope(db, item):
    if item['source']=='jira' and setting(db,'decision:'+item['id']):
        raise ValueError('This decision belongs to the Jira workflow. Update the scope in Jira to reassess.')


def new_issue_key(db, title):
    slug=re.sub(r'[^\w]+','-',title.casefold()).strip('-_')[:72].rstrip('-') or 'task'
    base='TG-'+slug
    candidate=base
    number=2
    while db.execute('SELECT 1 FROM work_items WHERE issue_key=?',(candidate,)).fetchone():
        candidate=base+'-'+str(number)
        number+=1
    return candidate


def revision(title, description, mode='ask', repositories=None):
    payload = json.dumps([title.strip(), description.strip(), repositories or []], ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def get(db, reference, lock=False):
    suffix = getattr(db, 'row_lock', '') if lock else ''
    cursor = db.execute('SELECT * FROM work_items WHERE id=? OR issue_key=?' + suffix, (reference, reference))
    row = cursor.fetchone()
    if not row:
        return None
    item = dict(zip([c[0] for c in cursor.description], row))
    deleted = setting(db, 'work-deleted:'+item['id'])
    item['deleted_at'] = float(deleted) if deleted else None
    return item


def visible(db, actor, item):
    return bool(item and item.get('deleted_at') is None and access.allowed(db, actor) and
                (item['visibility'] == 'shared' or item['requester_id'] == actor or access.allowed(db,actor,'admin')))


def require_item(db, actor, reference, minimum='viewer', lock=False):
    access.require(db, actor, minimum)
    item = get(db, reference, lock)
    if not visible(db, actor, item):
        raise ValueError('Task not found or access denied.')
    return item


def create(db, actor, title, description='', source='telegram', mode='ask', external_id=None,
           issue_key=None, origin_action=None, notify=False, shared=False, repositories=None):
    if actor is not None:
        access.require(db, actor, 'operator')
    if not title.strip() or len(title) > 500 or len(description) > 32000:
        raise ValueError('Task title or description exceeds its limit.')
    task_id = uuid.uuid4().hex
    generated_key = issue_key is None
    issue_key = issue_key or new_issue_key(db,title)
    names = []
    if repositories:
        from coding.config import APPLICATION_REPOS, repositories as validate
        names = validate(repositories)
        if actor is not None and set(names) - APPLICATION_REPOS:
            access.require(db, actor, 'admin')
    rev = revision(title, description, mode, names)
    automatic = actor is not None and mode == 'auto' and setting(db, 'autostart', 'off') == 'on' and not origin_action
    state = 'queued' if automatic else 'awaiting_approval'
    now = time.time()
    values = (task_id, source, external_id, issue_key, title.strip(), description.strip(), rev, state, mode,
              'shared' if shared or source == 'jira' else 'private', actor, rev if automatic else None,
              origin_action, now, now, actor if automatic else None, 'automatic' if automatic else None)
    insert = '''INSERT INTO work_items(id,source,external_id,issue_key,title,description,revision,state,mode,
                  visibility,requester_id,approved_revision,origin_action,created_at,updated_at,approved_by,approval_origin)
                  VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)'''
    if generated_key:
        # ON CONFLICT keeps PostgreSQL's transaction usable during concurrent creation.
        while not db.execute(insert+' ON CONFLICT(issue_key) DO NOTHING',values).rowcount:
            issue_key=new_issue_key(db,title)
            values=values[:3]+(issue_key,)+values[4:]
    else:
        db.execute(insert,values)
    db.execute('UPDATE work_items SET repositories=? WHERE id=?', (json.dumps(names), task_id))
    access.audit(db, actor, 'work.received', task_id, {'source': source, 'automatic': automatic})
    if notify:
        from gateway.notices import add
        add(db, task_id, 'intake')
    return get(db, task_id)


def approve(db, actor, reference, expected_revision=None):
    item = require_item(db, actor, reference, 'operator', lock=True)
    if expected_revision and item['revision'] != expected_revision:
        return 'changed'
    from coding.config import APPLICATION_REPOS
    if not access.allowed(db,actor,'admin') and set(json.loads(item['repositories'])) - APPLICATION_REPOS:
        raise ValueError('Only administrators can change the agent or its infrastructure.')
    if item['state'] in TERMINAL or item['state'] in {'running','checking_jira','awaiting_decision'}:
        return item['state']
    if item['state'] == 'cancelling':
        return 'Waiting for the previous worker to stop.'
    if item['state'] == 'queued' and item['approved_revision'] == item['revision']:
        return 'already queued'
    require_manual_scope(db, item)
    db.execute('''UPDATE work_items SET state='queued',approved_by=?,approved_revision=revision,
                  held=0,cancel_requested=0,needs_approval=0,approval_origin='telegram',updated_at=? WHERE id=?''', (actor, time.time(), item['id']))
    access.audit(db, actor, 'work.approved', item['id'], {'revision': item['revision']})
    return 'queued; waiting for the coding worker'


def hold(db, actor, reference, expected_revision=None):
    item = require_item(db, actor, reference, 'operator', lock=True)
    if expected_revision and item['revision'] != expected_revision:
        return 'changed'
    if item['state'] in TERMINAL or item['state']=='awaiting_decision':
        return item['state']
    state = 'cancelling' if item['state'] == 'running' else 'held'
    db.execute('''UPDATE work_items SET state=?,held=1,cancel_requested=1,approved_by=NULL,
                  approved_revision=NULL,updated_at=? WHERE id=?''', (state, time.time(), item['id']))
    access.audit(db, actor, 'work.held', item['id'])
    return state


def preview_links(db, item):
    """Only show a recording from the current verified assignment attempt."""
    if item['source'] != 'jira' or item['state'] != 'ready_for_review' or not item['assigned']:
        return {}
    row = db.execute("""SELECT id FROM coding_runs WHERE work_id=? AND attempt=? AND revision=?
                        AND phase='ready_for_review'""", (item['id'], item['attempt'], item['revision'])).fetchone()
    link = setting(db, 'preview:' + row[0]) if row else None
    if link == 'http://localhost:8080/' and setting(db,'current-local-preview')!=row[0]:
        return {}
    return {'preview':link, 'recording':link + 'recording.webm'} if link else {}


def describe(db, actor, reference):
    item = require_item(db, actor, reference)
    key=item['issue_key'] if access.allowed(db,actor,'operator') or item['source']=='jira' else item['id']
    text = f"{key or item['id']}: {item['state']}"
    if access.allowed(db, actor, 'operator'):
        text += '\n' + item['title']
        names = json.loads(item['repositories'])
        text += '\nRepositories: ' + (', '.join(names) or 'not selected; use /repo')
        if item['checkpoint']:
            text += '\nProgress: ' + item['checkpoint']
        text += ''.join('\n' + link for link in json.loads(item['pull_requests']))
        text += ''.join('\n' + link for link in preview_links(db, item).values())
    if item['state'] == 'queued':
        text += '\nApproved; waiting for an available coding worker.'
    return text


def listing(db, actor, shared_only=False):
    rows = db.execute('''SELECT id,issue_key,state,visibility,requester_id,title,checkpoint,source FROM work_items
                         WHERE NOT EXISTS (SELECT 1 FROM settings WHERE key='work-deleted:' || work_items.id)
                         ORDER BY created_at DESC LIMIT 100''').fetchall()
    privileged=access.allowed(db,actor,'operator')
    admin=access.allowed(db,actor,'admin')
    return '\n'.join(f'{(key if privileged or source=="jira" else uid) or uid}: {state}'+(' — '+title[:90] if privileged else '')
                     +(f' ({checkpoint})' if state=='running' and checkpoint and privileged else '')
                     for uid, key, state, visibility, owner,title,checkpoint,source in rows
                     if visibility == 'shared' or (not shared_only and (owner == actor or admin)))[:3500] or 'No assignments yet.'


def delete(db, actor, reference):
    item = require_item(db, actor, reference, 'operator', lock=True)
    if item['state'] not in TERMINAL:
        raise ValueError('Only closed tasks can be deleted. Cancel or finish the task first.')
    put(db, 'work-deleted:'+item['id'], time.time())
    access.audit(db, actor, 'work.deleted', item['id'], {'source': item['source']})
    return {'task': item['issue_key'], 'state': 'deleted'}


def amend(db, actor, reference, description):
    item = require_item(db,actor,reference,'operator',lock=True)
    require_manual_scope(db, item)
    if not description.strip() or len(description)>32000:
        raise ValueError('Please include the updated scope (at most 32000 characters).')
    new_revision=revision(item['title'],description,repositories=json.loads(item['repositories']))
    if new_revision==item['revision']:
        return 'Scope unchanged.'
    state='cancelling' if item['state']=='running' else 'held' if item['held'] else 'awaiting_approval'
    db.execute('''UPDATE work_items SET description=?,revision=?,state=?,approved_by=NULL,approved_revision=NULL,
                  approval_origin=NULL,needs_approval=1,cancel_requested=?,updated_at=? WHERE id=?''',
               (description.strip(),new_revision,state,int(item['state']=='running'),time.time(),item['id']))
    access.audit(db,actor,'work.scope_changed',item['id'])
    from gateway.notices import add
    add(db,item['id'])
    return 'Scope updated; fresh approval is required.'


def withdraw(db, reference):
    item = get(db, reference, lock=True)
    if item and item['state'] in TERMINAL | {'deploying'}:
        db.execute('UPDATE work_items SET assigned=0 WHERE id=?', (item['id'],))
        return
    if item and item['state'] not in TERMINAL:
        state = 'cancelling' if item['state'] in {'running', 'cancelling'} else 'cancelled'
        db.execute("UPDATE work_items SET state=?,assigned=0,cancel_requested=1,approved_revision=NULL,updated_at=? WHERE id=?",
                   (state, time.time(), item['id']))
        access.audit(db, None, 'work.unassigned', item['id'])
        from gateway.notices import add
        add(db, item['id'], 'completion')
