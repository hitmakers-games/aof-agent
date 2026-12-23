"""Private Jira updates. One optional progress note and one outcome per attempt."""
import re
from gateway import access, jira_intake, work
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
    try:
        account = assigned_by(jira, issue) or ''
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        account = ''
    with db:
        put(db, 'jira-assignment:'+item['id'], f"{item['attempt']}:{account}")


def recipient(db, item):
    """Match only verified IDs. A name or Jira field never grants Telegram access."""
    owner = setting(db, 'owner')
    links = {int(key.split(':')[1]):value for key,value in
             db.execute("SELECT key,value FROM settings WHERE key LIKE 'jira-assigner:%'")
             if key.split(':',1)[1].isdecimal() and value}
    legacy = setting(db, f'jira-owner-account:{owner}')
    if legacy:
        links[int(owner)] = legacy
    if not links:
        return int(owner) if owner else None
    route = setting(db, 'jira-assignment:'+item['id'])
    matches = [uid for uid,account in links.items() if route == f"{item['attempt']}:{account}"]
    if len(matches) != 1:
        return None
    actor = matches[0]
    if not access.allowed(db, actor, 'developer') or not work.visible(db, actor, item):
        return None
    if str(actor)==owner or db.execute(
            'SELECT 1 FROM telegram_messages WHERE chat_id=? AND sender_id=? LIMIT 1',
            (actor,actor)).fetchone():
        return actor


def note(db, item, kind, text):
    if not jira_intake.automatic(item) or not item['assigned'] or item.get('deleted_at'):
        return
    actor = recipient(db, item)
    if not actor:
        return
    key = f"assignment:{item['id']}:{item['attempt']}:{kind}"
    role = 'admin' if str(actor)==setting(db,'owner') else 'developer'
    queue_report(db, item['issue_key']+' · '+text, actor, required_role=role, event_key=key)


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
    return (item and item['assigned'] and not item['deleted_at']
            and recipient(db, item)==actor and item['attempt']==int(attempt) and jira_intake.automatic(item)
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
