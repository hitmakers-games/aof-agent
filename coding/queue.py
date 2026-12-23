"""Transactional execution claims, cancellation, and durable results."""
import json
import time
import uuid

from gateway import access, decisions, reports, work
from gateway.jira_intake import automatic
from gateway.notices import add
from telegram.storage import put, queue_report, setting


def claim(db, *, jira=False):
    with db:
        db.execute('BEGIN IMMEDIATE')
        if getattr(db,'row_lock',''):
            db.execute('SELECT pg_advisory_xact_lock(3350005)')
        enabled = setting(db, 'coding_enabled')
        if enabled not in (None, '1') or setting(db, 'paused', '0') == '1' or setting(db,'self_deploy',''):
            return None
        # The transaction lock makes this a global limit, across worker processes.
        if db.execute("SELECT 1 FROM work_items WHERE state IN ('running','cancelling','deploying') LIMIT 1").fetchone():
            return None
        row = db.execute("""SELECT id FROM work_items WHERE state='queued'
            AND approved_revision=revision AND held=0 AND cancel_requested=0
            AND (source<>'jira' OR assigned=1)
            AND ((approval_origin='jira' AND source='jira' AND approved_by IS NULL AND ?=1)
                 OR (COALESCE(approval_origin,'')<>'jira' AND ?=1))
            ORDER BY created_at,id LIMIT 1""" + getattr(db, 'claim_lock', ''),
            (int(jira), int(enabled == '1'))).fetchone()
        if not row:
            return None
        item = work.get(db, row[0])
        from coding.config import APPLICATION_REPOS
        required = 'admin' if set(json.loads(item['repositories'])) - APPLICATION_REPOS else 'operator'
        allowed = required == 'operator' if automatic(item) else access.allowed(db, item['approved_by'], required)
        if not allowed:
            db.execute("UPDATE work_items SET state='awaiting_approval',approved_revision=NULL WHERE id=?", row)
            return None
        attempt, now, run_id = item['attempt'] + 1, time.time(), uuid.uuid4().hex
        db.execute("""UPDATE work_items SET state='running',attempt=?,checkpoint='Preparing isolated checkout',
                      result=NULL,updated_at=? WHERE id=?""", (attempt, now, item['id']))
        db.execute('INSERT INTO coding_runs VALUES (?,?,?,?,?,?,?,?)',
                   (run_id, item['id'], attempt, item['revision'], 'preparing', None, now, now))
        item.update(attempt=attempt, run_id=run_id)
        from gateway.models import for_request
        item['model_options']=for_request(db,item['id'],item['requester_id'])
        return item


def cancelled(db, item):
    current = work.get(db, item['id'])
    return bool(not current or current['attempt'] != item['attempt']
                or current['state'] not in {'running','deploying'} or current['cancel_requested']
                or current['revision'] != item['revision'] or current['approved_revision'] != item['revision']
                or (item['source']=='jira' and not current['assigned'])
                or (automatic(item) and not automatic(current))
                or (not automatic(item) and not access.allowed(db, item['approved_by'], 'operator')))


def checkpoint(db, item, text):
    with db:
        db.execute('UPDATE coding_runs SET phase=?,updated_at=? WHERE id=?', (text, time.time(), item['run_id']))
        db.execute('UPDATE work_items SET checkpoint=?,updated_at=? WHERE id=?', (text, time.time(), item['id']))


def finish(db, item, state, result, links=(), *, proposal=None):
    with db:
        current = work.get(db, item['id'], lock=True)
        if current['attempt'] != item['attempt'] or current['state'] not in {'running','cancelling','deploying','cancelled'}:
            return
        # A changed scope always needs a fresh authorization, even after a late result.
        if current['source']=='jira' and not current['assigned']:
            state = 'cancelled'
        elif current['revision'] != item['revision'] or (automatic(item) and not automatic(current) and not current['held']):
            state = 'held' if current['held'] else 'awaiting_approval'
            db.execute('UPDATE work_items SET cancel_requested=0 WHERE id=?', (item['id'],))
        elif cancelled(db, item) and state != 'interrupted':
            state = 'cancelled' if current['state'] in {'cancelled', 'cancelling'} and not current['held'] else 'held'
        if state == 'awaiting_decision':
            decisions.request(db, item, proposal, item['decision_scope'])
        if automatic(current):
            reports.outcome(db, dict(current, state=state, result=result), links)
        old_links = json.loads(current['pull_requests'])
        links = list(dict.fromkeys([*old_links, *links]))
        db.execute('UPDATE coding_runs SET phase=?,result=?,updated_at=? WHERE id=?',
                   (state, result, time.time(), item['run_id']))
        db.execute('UPDATE work_items SET state=?,result=?,pull_requests=?,checkpoint=?,updated_at=? WHERE id=?',
                   (state, result, json.dumps(links), state, time.time(), item['id']))
        add(db,item['id'],'update')


LOCAL_GAME = 'Local Jira game checks'


def resume_local(db, work_id, run_id, revision, attempt):
    # Only the isolated game worker sets this phase. Never infer safety from
    # an empty PR list: a push may have succeeded before we received a reply.
    with db:
        item = work.get(db, work_id, lock=True)
        if (not automatic(item) or item['state'] != 'running' or item['attempt'] != attempt
                or item['revision'] != revision or item['approved_revision'] != revision
                or not item['assigned'] or item['held'] or item['cancel_requested']
                or item['deleted_at'] or json.loads(item['pull_requests'])
                or any(setting(db, key+work_id) for key in ('decision:', 'request-operation:'))
                or reports.pending(db, item)):
            return False
        if db.execute("SELECT 1 FROM coding_runs WHERE work_id=? AND attempt=? AND phase='interrupted'",
                      (work_id, attempt-1)).fetchone():
            return False
        now = time.time()
        db.execute("UPDATE coding_runs SET phase='interrupted',result=?,updated_at=? WHERE id=?",
                   ('Worker restarted during local QA. Workspace preserved.', now, run_id))
        db.execute("UPDATE work_items SET state='queued',checkpoint=?,updated_at=? WHERE id=?",
                   ('Retrying local QA after restart', now, work_id))
        return True


def recover(db):
    rows = db.execute("SELECT work_id,id,revision,attempt,phase FROM coding_runs WHERE phase NOT IN ('ready_for_review','completed','blocked','deploying','failed','cancelled','held','interrupted','awaiting_approval','awaiting_decision','checking_jira')").fetchall()
    for work_id, run_id, revision, attempt, phase in rows:
        if phase == LOCAL_GAME and resume_local(db, work_id, run_id, revision, attempt):
            continue
        item = work.get(db, work_id)
        item.update(run_id=run_id, revision=revision, attempt=attempt)
        finish(db, item, 'interrupted', 'Worker restarted. Checkout and any published branch were preserved. Use /retry to explicitly continue; no work was replayed automatically.')


def heartbeat(db):
    with db:
        put(db, 'coding_heartbeat', time.time())
