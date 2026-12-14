"""Private, one-proposal decisions for the automatic Jira worker."""
import hashlib
import json
import time

from gateway import access, buttons, work
from gateway.jira_intake import automatic
from telegram.storage import put, queue_report, setting


def scope(fields, target):
    # current_issue separately checks title, description, issue ID and assignee.
    comments = fields.get('comment', {})
    data = [target, comments.get('total'),
            [(c.get('id'), c.get('body')) for c in comments.get('comments', [])],
            [a.get('id') for a in fields.get('attachment', [])]]
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def latest(db, item):
    return json.loads(setting(db, 'decision:'+item['id'], '{}'))


def request(db, item, proposal, fingerprint):
    decision = dict(run=item['run_id'], revision=item['revision'], attempt=item['attempt'],
                    scope=fingerprint, proposal=proposal, status='pending')
    put(db, 'decision:'+item['id'], json.dumps(decision, ensure_ascii=False))
    send(db, item, decision)


def question(key, proposal):
    return (f"{key} · Нужен выбор перед PR\n{proposal['evidence']} {proposal['impact']}\n\n"
            f"{proposal['proposal']} {proposal['tradeoff']}\nПодготовить PR с этим вариантом?")


def send(db, item, decision):
    owner = setting(db, 'owner')
    if not owner:
        return  # Remains pending. The configured owner can request it via /status.
    key = 'decision:'+item['id']+':'+decision['run']
    markup = buttons.keyboard(db, int(owner), [('Одобрить вариант','risk_yes'), ('Остановить','risk_no')],
                              {'id':item['id'], 'run':decision['run']}, key)
    queue_report(db, question(item['issue_key'], decision['proposal']), int(owner),
                 required_role='admin', reply_markup=markup, message_key=key)


def pending(db, item, run):
    if not item:
        return None
    decision = latest(db, item)
    if (item['state']=='awaiting_decision' and automatic(item) and item['assigned']
            and not item['cancel_requested'] and not item['held'] and not item['deleted_at']
            and decision.get('status')=='pending' and decision['run']==run
            and decision['revision']==item['revision']==item['approved_revision']
            and decision['attempt']==item['attempt']):
        return decision


def respond(db, actor, payload, approve):
    access.require(db, actor, 'admin')
    item = work.require_item(db, actor, payload['id'], 'admin', lock=True)
    decision = pending(db, item, payload['run'])
    if str(actor)!=setting(db,'owner') or not decision:
        raise ValueError('This decision is no longer current.')
    decision.update(status='approved' if approve else 'declined', actor=actor,
                    resume_attempt=item['attempt']+1)
    put(db, 'decision:'+item['id'], json.dumps(decision, ensure_ascii=False))
    # Keep the original restricted Jira authority. Never switch to the admin's tools.
    state = 'queued' if approve else 'declined'
    answer = 'Вариант одобрен. Задача в очереди на проверку и подготовку PR.' if approve else 'Вариант отклонён. Работа остановлена.'
    db.execute('UPDATE work_items SET state=?,checkpoint=?,updated_at=? WHERE id=?',
               (state, answer, time.time(), item['id']))
    return question(item['issue_key'], decision['proposal'])+'\n\n'+answer


def approved(db, item, fingerprint):
    decision = latest(db, item)
    if (decision.get('status')=='approved' and decision['revision']==item['revision']
            and decision['resume_attempt']==item['attempt'] and decision['scope']==fingerprint
            and str(decision['actor'])==setting(db,'owner')):
        return decision['proposal']


def retry(db, item, actor):
    """Retry a technical failure under the original Jira identity and scope."""
    if not (automatic(item) and item['state'] in {'blocked','interrupted','failed'}
            and item['assigned'] and not item['cancel_requested'] and not item['held']
            and item['revision']==item['approved_revision']):
        return False
    decision = latest(db, item)
    if (decision.get('status')!='approved' or decision['revision']!=item['revision']
            or decision['resume_attempt']!=item['attempt']):
        return False
    decision['resume_attempt'] += 1
    put(db, 'decision:'+item['id'], json.dumps(decision, ensure_ascii=False))
    db.execute("UPDATE work_items SET state='queued',updated_at=? WHERE id=?", (time.time(),item['id']))
    access.audit(db,actor,'jira.retry',item['id'])
    return True


def notify_pr(db, item, urls):
    owner = setting(db,'owner')
    if owner:
        check = 'Проверки агента пройдены' if item.get('maintenance') else 'Проверка в игре завершена'
        text = f"{item['issue_key']} · {check}. PR готов к ревью.\n"+'\n'.join(urls)
        queue_report(db, text, int(owner), required_role='admin', event_key='jira-pr:'+item['run_id'])
