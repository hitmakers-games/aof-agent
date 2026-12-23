"""Private Jira updates. One optional progress note and one outcome per attempt."""
import re
from gateway import jira_intake, work
from gateway.redaction import redact
from telegram.storage import put, queue_report, setting


def assigned_by(jira, issue):
    """Jira returns changes oldest first. Creation may be the only assignment."""
    account = jira.config['accountId']
    if (issue['fields'].get('assignee') or {}).get('accountId') != account:
        return None
    author = (issue['fields'].get('creator') or {}).get('accountId')
    start = 0
    while True:
        page = jira.request(f"/issue/{issue['key']}/changelog?startAt={start}&maxResults=50")
        if page['startAt'] != start:
            return None
        for change in page['values']:
            for field in change['items']:
                if (field.get('fieldId') or field.get('field')) == 'assignee':
                    author = ((change.get('author') or {}).get('accountId')
                              if field.get('to') == account else None)
        if page['isLast']:
            return author
        if not page['values']:
            return None
        start += len(page['values'])


def route(db, jira, issue, item):
    owner = setting(db, 'owner')
    account = setting(db, f'jira-owner-account:{owner}')
    if not account:
        return
    try:
        private = assigned_by(jira, issue) == account
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        # A failed history lookup must not stop work or send a private report.
        private = False
    with db:
        put(db, 'jira-private:'+item['id'], f"{owner}:{item['attempt']}" if private else '')


def private_allowed(db, item, owner):
    return (not setting(db, f'jira-owner-account:{owner}') or
            setting(db, 'jira-private:'+item['id']) == f"{owner}:{item['attempt']}")


def note(db, item, kind, text):
    owner = setting(db, 'owner')
    if not owner or not jira_intake.automatic(item) or not item['assigned'] or item.get('deleted_at'):
        return
    if not private_allowed(db, item, owner):
        return
    key = f"assignment:{item['id']}:{item['attempt']}:{kind}"
    queue_report(db, item['issue_key']+' · '+text, int(owner), required_role='admin', event_key=key)


def excerpt(value, limit):
    text = ' '.join(redact(value).split())
    text = re.sub(r'https?://\S+', '', text)
    return text if len(text)<=limit else text[:limit-1].rsplit(' ',1)[0]+'…'


def progress(db, item, description):
    if item['state']=='running' and not item['cancel_requested']:
        note(db, item, 'progress', excerpt(description, 320))


def outcome(db, item, urls=()):
    state = item['state']
    if state not in {'ready_for_review','completed','failed','blocked','interrupted'}:
        return
    if jira_intake.retry_startup(db,item):
        return
    result = item.get('result') or ''
    if state=='ready_for_review':
        title = 'PR готов к ревью.' if urls else 'Правки остались в рабочей копии. PR не открыт.'
        if any('/aof-agent/pull/' in url for url in urls):
            title = 'Проверки агента пройдены. PR готов к ревью.'
    elif state=='completed':
        title = 'Работа завершена.'
    elif state=='interrupted':
        title = 'Работа прервалась. Изменения сохранены.'
    elif state=='blocked':
        title = 'Пока не готово.'
    else:
        title = 'Не удалось завершить задачу.'
    main,_,limits = result.partition('\nLimitations\n')
    lines = [title, excerpt(main, 480), excerpt(limits, 340)]
    if 'Publication incomplete.' in result:
        lines.append('Не удалось завершить публикацию. '+excerpt(result.split('Publication incomplete.')[-1],210))
    lines.extend(url for url in urls if re.fullmatch(r'https://github\.com/hitmakers-games/[a-z0-9-]+/pull/[0-9]+', url))
    note(db, item, 'result', '\n'.join(line for line in lines if line))


def current(db, event, actor):
    _,uid,attempt,kind,_ = event.split(':')
    item = work.get(db,uid)
    return (str(actor)==setting(db,'owner') and item and item['assigned'] and not item['deleted_at']
            and private_allowed(db, item, actor) and item['attempt']==int(attempt) and jira_intake.automatic(item)
            and item['revision']==item['approved_revision']
            and (item['state']=='running' if kind=='progress' else item['state'] in work.TERMINAL))


def recording(db, event):
    """Only attach a recording that belongs to this verified PR attempt."""
    from pathlib import Path
    import json
    from telegram.media import LIMIT
    if not event or not event.startswith('assignment:') or ':result:' not in event:
        return
    _,uid,attempt,_,_ = event.split(':')
    row = db.execute("""SELECT id FROM coding_runs WHERE work_id=? AND attempt=?
                     AND phase='ready_for_review'""", (uid,int(attempt))).fetchone()
    if not row or not re.fullmatch('[a-f0-9]{32}',row[0]):
        return
    qa = json.loads(setting(db,'qa:'+row[0],'{}'))
    if not (qa.get('pod') and qa.get('recording') and qa.get('interaction')):
        return
    path = Path('/state/game-recordings')/(row[0]+'.webm')
    try:
        if path.is_file() and not path.is_symlink() and path.stat().st_size<=LIMIT:
            return path
    except OSError:
        return
