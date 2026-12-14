"""Reconcile assigned Jira issues with the durable queue, independently of Telegram."""
import json
import re
import time

from developer.jira import Jira
from gateway import access, models, work
from telegram.storage import connect, put, setting


def text(value):
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        return ''
    if value.get('type') == 'hardBreak':
        return '\n'
    separator = '\n' if value.get('type') in {'doc', 'bulletList', 'orderedList', 'listItem'} else ''
    return value.get('text', '') + separator.join(text(child) for child in value.get('content', []))


def scope(issue):
    fields = issue['fields']
    title = fields['summary'].strip()
    description = text(fields['description']).strip()
    if not title:
        raise ValueError('Missing Jira summary')
    return title[:500], description[:32000], work.revision(title, description)


def automatic(item):
    return item['source'] == 'jira' and item['approval_origin'] == 'jira' and item['approved_by'] is None


def retry_startup(db, item):
    """Only retry a first session creation failure, before any model turn ran."""
    if not (automatic(item) and item['state'] == 'failed' and item['attempt'] == 1
            and item['revision'] == item['approved_revision'] and not json.loads(item['pull_requests'])
            and (item['result'] or '').startswith('error creating thread: failed to load AGENTS.md instructions')
            and 'fs sandbox helper failed' in item['result']):
        return False
    return not any(setting(db, prefix + item['id']) for prefix in ('decision:', 'request-operation:'))


def assigned_issues(jira):
    project = jira.config['projectKey']
    query = {'jql': 'project = ' + project + ' AND assignee = currentUser() AND statusCategory != Done ORDER BY key',
             'fields': ['summary', 'description'], 'maxResults': 100}
    issues = {}
    seen = set()
    while True:
        page = jira.request('/search/jql', query)
        if not isinstance(page.get('issues'), list):
            raise ValueError('Incomplete Jira assignment search')
        for issue in page['issues']:
            key = issue['key']
            if not re.fullmatch(re.escape(project) + r'-[1-9][0-9]*', key) or key in issues:
                raise ValueError('Inconsistent Jira assignment search')
            issues[key] = (str(issue['id']), *scope(issue))
        token = page.get('nextPageToken')
        if not token and page.get('isLast') is True:
            return issues
        if not token or token in seen:
            raise ValueError('Incomplete Jira assignment search')
        seen.add(token)
        query['nextPageToken'] = token


def reconcile(db, key, external_id, title, description, revision, auto):
    item = work.get(db, key, lock=True)
    if item is None:
        item = work.create(db, None, title, description, source='jira', external_id=external_id,
                           issue_key=key, shared=True, notify=True)
    if item['source'] != 'jira' or item['external_id'] != external_id or item['deleted_at']:
        return
    previous = setting(db, 'jira-source:' + key)
    changed = previous is not None and previous != revision
    if changed and item['state'] in work.TERMINAL and not automatic(item) and item['assigned']:
        # A new ADF renderer must not replay old, manually completed assignments.
        return
    returned = not item['assigned']
    if item['state'] == 'deploying' or (item['state']=='cancelled' and item['assigned']):
        return
    if changed or returned:
        # A previous choice must not become valid if the same text or assignee returns.
        for prefix in ('decision:', 'request-operation:'):
            db.execute('DELETE FROM settings WHERE key=?', (prefix+item['id'],))
        active = item['state'] in {'running', 'cancelling'}
        state = 'cancelling' if active else 'held' if item['held'] else 'awaiting_approval'
        rev = work.revision(title, description, repositories=json.loads(item['repositories']))
        db.execute("""UPDATE work_items SET title=?,description=?,revision=?,approved_revision=NULL,
            approved_by=NULL,approval_origin=NULL,cancel_requested=?,state=?,assigned=1,updated_at=? WHERE id=?""",
            (title, description, rev, int(active), state, time.time(), item['id']))
        item = work.get(db, key)
    put(db, 'jira-source:' + key, revision)
    if (not auto or item['held'] or item['cancel_requested']
            or item['needs_approval'] or item['approved_by'] is not None
            or item['title'] != title or item['description'] != description):
        return
    # Startup probes have passed before this listener can run. Never replay a
    # model turn or a potentially published change on a generic technical error.
    if item['state'] != 'awaiting_approval' and not retry_startup(db, item):
        return
    from coding.config import APPLICATION_REPOS
    if set(json.loads(item['repositories'])) - APPLICATION_REPOS:
        return
    db.execute("""UPDATE work_items SET state='queued',approval_origin='jira',approved_revision=revision,
                  updated_at=? WHERE id=?""", (time.time(), item['id']))
    put(db, 'work-delivery:' + item['id'], 'changes')
    models.snapshot(db, item['id'], None)
    access.audit(db, None, 'jira.queued', item['id'], {'revision': item['revision']})


def poll(db, jira, auto=False):
    # Complete every page before treating a missing issue as withdrawn.
    issues = assigned_issues(jira)
    with db:
        db.execute('BEGIN IMMEDIATE')
        if getattr(db, 'row_lock', ''):
            db.execute('SELECT pg_advisory_xact_lock(3350005)')
        for uid, key in db.execute("SELECT id,issue_key FROM work_items WHERE source='jira' AND assigned=1").fetchall():
            if key not in issues:
                work.withdraw(db, uid)
        for key, fields in issues.items():
            reconcile(db, key, *fields, auto)
        from developer.delivery import enabled
        mode = 'verified pull requests' if enabled() else 'automatic local development'
        put(db, 'jira_state', 'online; '+mode if auto else 'online; intake only')
        put(db, 'jira_automatic', int(auto))
    if auto:
        for uid, in db.execute("SELECT id FROM work_items WHERE state='checking_jira' AND assigned=1").fetchall():
            confirm_result(db, jira, uid)


def confirm_result(db, jira, uid):
    """Recheck a finished attempt without holding the queue lock over HTTP."""
    from gateway.notices import add
    item = work.get(db, uid)
    if not item or item['state'] != 'checking_jira' or not automatic(item):
        return
    if not current_issue(db, jira, item):
        return
    with db:
        current = work.get(db, uid, lock=True)
        if (not current or current['state'] != 'checking_jira' or not automatic(current)
                or not current['assigned'] or current['cancel_requested'] or current['held']
                or current['attempt'] != item['attempt'] or current['revision'] != item['revision']
                or current['approved_revision'] != item['revision']):
            return
        now = time.time()
        db.execute("""UPDATE coding_runs SET phase='ready_for_review',updated_at=?
                      WHERE work_id=? AND attempt=?""", (now, uid, item['attempt']))
        db.execute("""UPDATE work_items SET state='ready_for_review',checkpoint='ready_for_review',
                      updated_at=? WHERE id=?""", (now, uid))
        from gateway import reports
        reports.outcome(db, dict(current, state='ready_for_review'))
        add(db, uid, 'update')


def current_issue(db, jira, item):
    """Check the live issue rather than trusting the eventually consistent search index."""
    issue = jira.execute('get', issue=item['issue_key'])
    fields = issue['fields']
    account = jira.config['accountId']
    if (not account or (fields.get('assignee') or {}).get('accountId') != account
            or fields['status']['statusCategory']['key'] == 'done'
            or str(issue['id']) != item['external_id'] or issue['key'] != item['issue_key']
            or scope(issue)[2] != setting(db, 'jira-source:' + item['issue_key'])):
        return None
    return issue


def follow(auto):
    db = None
    while True:
        try:
            if db is None:
                db = connect('/unused')
            poll(db, Jira(), auto)
        except Exception:
            if db is not None:
                try:
                    with db:
                        put(db, 'jira_state', 'assignment check failed; will retry')
                except Exception:
                    db.close()
                    db = None
        time.sleep(60)


def transition(db, item, destination):
    """Advance ordinary assignments only. Leave release fixes and manual moves alone."""
    allowed = {'3': {'10000','10001','10011'}, '10005': {'3'}}
    if destination not in allowed or not automatic(item):
        return False
    jira = Jira()
    key = item['issue_key']
    options = jira.execute('transitions', issue=key)['transitions']
    matching = [option['id'] for option in options if option['to']['id']==destination]
    current = current_issue(db, jira, item)
    if not current:
        return False
    status = current['fields']['status']['id']
    if status==destination or status not in allowed[destination]:
        return True
    if len(matching)!=1:
        return False
    from coding.queue import cancelled
    if cancelled(db,item):
        return False
    jira.execute('transition',issue=key,transition_id=matching[0])
    after = current_issue(db,jira,item)
    return bool(after and after['fields']['status']['id']==destination)
