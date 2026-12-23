"""Opt-in task reports stored in existing settings; one digest per destination."""
import hashlib
import json
import re
import time

from gateway import access, work
from gateway.redaction import redact
from telegram.storage import put, queue_report, setting


def watch(db, actor, chat, topic, enabled=True, minutes=0, events='changes'):
    access.require(db, actor, 'operator')
    if topic not in {'all','mine','jira'}:
        topic = work.require_item(db,actor,topic,'operator')['id']
    if topic=='all':
        access.require(db,actor,'admin')
    if events not in {'changes','finished'}:raise ValueError('Report changes or completion.')
    if type(minutes) is not int or minutes<0 or (minutes and not 5<=minutes<=1440):
        raise ValueError('Reports can repeat every 5 to 1440 minutes, or on changes only.')
    key=f'subscription:{actor}:{chat}:{topic}'
    put(db,key,json.dumps({'actor':actor,'chat':chat,'topic':topic,'enabled':bool(enabled),
        'minutes':minutes,'events':events,'since':time.time(),'next':time.time()+max(30,minutes*60),'previous':None}))
    return {'topic':topic,'enabled':bool(enabled),'minutes':minutes}


def flush(db, now=None):
    now=now or time.time()
    flush_group(db, now)
    rows=db.execute("SELECT key,value FROM settings WHERE key LIKE 'subscription:%'").fetchall()
    destinations={}
    for key,value in rows:
        entry=json.loads(value)
        if not entry['enabled'] or entry['next']>now or not access.allowed(db,entry['actor'],'operator'):
            continue
        topic=entry['topic']
        items=[]
        previous=json.loads(entry['previous'] or '[]')
        changed=[]
        for (uid,) in db.execute('SELECT id FROM work_items ORDER BY updated_at DESC LIMIT 100'):
            item=work.get(db,uid)
            if not work.visible(db,entry['actor'],item):continue
            if topic=='mine' and item['requester_id']!=entry['actor']:continue
            if topic=='jira' and item['source']!='jira':continue
            if topic not in {'all','mine','jira'} and uid!=topic:continue
            if item['state'] not in work.TERMINAL | {'awaiting_decision','awaiting_approval'}:
                continue
            if entry.get('events')=='finished' and item['state'] not in work.TERMINAL:
                continue
            label=item['issue_key'] or uid
            state=item['state']
            snapshot=[label,state,item['attempt']]
            items.append(snapshot)
            if snapshot in previous:
                continue
            # Earlier versions saved checkpoint text instead of the attempt.
            if any(p[:2]==[label,state] and isinstance(p[2],str) for p in previous):
                continue
            if entry['previous'] is None and topic in {'all','mine','jira'} and item['updated_at']<entry.get('since',now):
                continue
            changed.append((label,state))
        rendered=json.dumps(items,ensure_ascii=False)
        if changed:
            lines=destinations.setdefault((entry['actor'],entry['chat']),set())
            lines.update(f'{key}: {state}' for key,state in changed)
        entry.update(previous=rendered,next=now+max(30,entry['minutes']*60))
        put(db,key,json.dumps(entry))
    for (actor,chat),lines in destinations.items():
        queue_report(db,'\n'.join(sorted(lines))[:3500],chat,authorized_by=actor,required_role='operator')


GROUP_STATES = {
    'running': 'нужен ответ', 'ready_for_review': 'готово к ревью',
    'completed': 'выполнено', 'failed': 'ошибка при выполнении', 'blocked': 'работа заблокирована',
    'interrupted': 'работа прервалась', 'awaiting_decision': 'жду решения владельца',
    'awaiting_approval': 'жду подтверждения', 'declined': 'отклонено',
    'cancelled': 'отменено',
}


def group_title(title):
    title = re.sub(r'\{\{.*?\}\}|\[~[^\]]+\]', '', title, flags=re.S)
    title = ' '.join(redact(title).split())
    if re.search(r'(?i)https?://|@|\[redacted|\d{6,}|player\s*\d|\{\{|private key', title):
        return ''
    return title if len(title)<=110 else title[:110].rsplit(' ',1)[0]+'…'


def public_text(value):
    if not isinstance(value,str):
        return ''
    text = ' '.join(value.split())
    if (len(text)>320 or redact(text)!=text or
            re.search(r'(?i)https?://|@|\d{6,}|player\s*\d|\{\{|[\x00-\x1f]|private key|password|token=|[а-яa-z0-9_-]{45,}',text)):
        return ''
    return text


def group_text(item, db=None, now=None):
    if (not item or item['source'] != 'jira' or not item['assigned'] or item.get('deleted_at')
            or item['state'] not in GROUP_STATES or not re.fullmatch(r'AOF-[0-9]+', item['issue_key'])):
        return None
    lines = [item['issue_key'] + ' — ' + GROUP_STATES[item['state']]]
    if db is not None and item.get('external_id') and item['visibility']=='shared':
        title = group_title(item['title'])
        if title:
            lines.insert(0, item['issue_key']+' · '+title)
            lines[1] = {
                'running':'Нужен ответ для продолжения.',
                'ready_for_review':'Готово к ревью. Нужна проверка изменений.',
                'blocked':'Работа остановлена.',
                'failed':'Ошибка при выполнении. Задача осталась незавершённой.',
                'awaiting_decision':'Жду решения по предложенному варианту.',
            }.get(item['state'], GROUP_STATES[item['state']].capitalize()+'.')
    question = ''
    if db is not None and item['state'] in {'running','blocked','failed','ready_for_review','completed'}:
        from gateway import reports
        question = reports.unanswered(db,item,time.time() if now is None else now)
        if item['state'] != 'running':
            progress = json.loads(setting(db,'jira-progress:'+item['id'],'[]'))
            if progress and progress[0]==item['attempt'] and public_text(progress[1]):
                lines.append(progress[1])
    if item['state']=='running' and not question:
        return None
    if db is not None and (question or item['state'] in {'blocked','awaiting_decision'}):
        from gateway import reports
        actor = reports.recipient(db, item)
        username = setting(db, f'telegram:chat:{actor}:title', '') if actor else ''
        chat = json.loads(setting(db, 'jira-report-group') or '{}').get('chat')
        member = actor and chat and db.execute(
            'SELECT 1 FROM telegram_messages WHERE chat_id=? AND sender_id=? AND sender_name=? LIMIT 1',
            (chat, actor, username)).fetchone()
        ping = '@'+username if member and re.fullmatch('[a-zA-Z0-9_]{5,32}',username) else 'Коллеги'
        result = item.get('result') or ''
        if question:
            lines.append(ping+', '+question)
        elif item['state']=='blocked' and reports.pending(db,item):
            pass
        elif item['state']=='awaiting_decision':
            lines.append('Решение подтверждается в личке с владельцем.')
        elif re.search(r'(?i)no space left|нехватк. места|закончилось место', result):
            lines.append('Не хватило места на диске. Нужна проверка хранилища.')
        elif re.search(r'(?i)доступ.{0,50}(?:прод|рабочей базе)|оператор с доступом',result):
            lines.append(ping+', нужен оператор с доступом к продакшену. Кто возьмёт?')
        else:
            lines.append(ping+', нужна помощь. Посмотрите задачу в Jira, пожалуйста.')
    if item['state'] == 'ready_for_review':
        lines.extend(url for url in json.loads(item['pull_requests'])
                     if re.fullmatch(r'https://github\.com/hitmakers-games/[a-z0-9-]+/pull/[0-9]+', url))
    return '\n'.join(lines)


def flush_group(db, now):
    raw = setting(db, 'jira-report-group')
    if not raw:
        return
    config = json.loads(raw)
    actor, chat = config['actor'], config['chat']
    if config['next'] > now or not access.allowed(db, actor, 'admin'):
        return
    previous = config['previous']
    current = {}
    rows = db.execute("SELECT id,state,attempt FROM work_items WHERE source='jira' AND assigned=1").fetchall()
    for uid, state, attempt in rows:
        current[uid] = [state, attempt]
        item = work.get(db, uid)
        text = group_text(item, db, now)
        if state in ('running','blocked') and text:
            current[uid].append(hashlib.sha256(text.encode()).hexdigest())
            if previous.get(uid)==[state,attempt] and not setting(db,'jira-progress:'+uid) and not setting(db,'jira-question:'+uid):
                continue
        if previous.get(uid) == current[uid]:
            continue
        if text:
            event = f'jira-group:{uid}:{attempt}:{state}:{time.time_ns()}'
            queue_report(db, text, chat, required_role='admin', authorized_by=actor, event_key=event)
    config.update(previous=current, next=now+30)
    db.execute("UPDATE settings SET value=? WHERE key='jira-report-group' AND value=?",
               (json.dumps(config), raw))


def group_current(db, chat, actor, event, text):
    from telegram.groups import enabled
    config = json.loads(setting(db, 'jira-report-group') or '{}')
    if (not enabled(chat) or config.get('chat') != chat or config.get('actor') != actor
            or not access.allowed(db, actor, 'admin')):
        return False
    parts = event.split(':')
    if len(parts) != 6:
        return False
    _, uid, attempt, state, _, _ = parts
    item = work.get(db, uid)
    return bool(item and item['state'] == state and str(item['attempt']) == attempt
                and group_text(item, db) == text)
