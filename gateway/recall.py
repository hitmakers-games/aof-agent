"""Small, redacted excerpts from existing records. No model calls or shared chat index."""
import json
import re

from gateway import work
from gateway.redaction import redact
from telegram.storage import put, setting


ISSUE = re.compile(r'\bAOF-[1-9][0-9]*\b', re.I)
WORD = re.compile(r'[^\W_]{4,40}')
STOP = set('what when where have with about this that could would please remember continue '
           'было когда какой какая давай пожалуйста помнишь продолжай тогда почему сейчас'.split())
HOLD = re.compile(r"\b(?:hold|wait|pause|don.t (?:deploy|push|merge)|do not (?:deploy|push|merge)|"
                  r"подожд\w*|погод\w*|приостанов\w*|не (?:залив|влива|выклад|трог|публику|депло)\w*)\b", re.I)
PROMISE = re.compile(r"\b(?:i.ll (?:notify|report|update|let you know)|отпиш\w*|сообщу|напишу|предупрежу)\b", re.I)
CORRECTION = re.compile(r"\b(?:actually|correction|instead|поправка|ошибся|ошиблась|уточняю|вместо)\b", re.I)


def excerpt(text, size):
    value = redact(text or '').strip()
    if len(value) <= size:
        return value
    return value[:size//2] + ' … ' + value[-size//2:]


def remember(db, item, response, status):
    """Keep important exchanges through compaction. These are quotes, never approvals."""
    if item['kind'] != 'message' or not item['requested_by'] or not item['chat_id']:
        return
    if setting(db, 'chat-parent:'+str(item['update_id'])):
        return
    user = item['text']
    key = f"recall:{item['chat_id']}"
    notes = json.loads(setting(db, key, '[]'))
    if HOLD.search(user):
        kind = 'hold'
    elif status in ('failed','interrupted'):
        kind = 'uncertain'
    elif status != 'completed':
        return
    elif re.search(r'\b(?:resume|go ahead|заливай|вливай|продолжай|можно заливать)\b', user, re.I):
        # Preserve subsequent context without interpreting it as authorization.
        for note in reversed(notes):
            if note['kind']=='hold' and note['actor']==item['requested_by'] and 'later' not in note:
                note['later'] = excerpt(user, 200)
                put(db, key, json.dumps(notes, ensure_ascii=False))
                break
        return
    elif PROMISE.search(response):
        kind = 'promise'
    elif CORRECTION.search(user):
        kind = 'correction'
    else:
        return
    notes.append({'kind':kind, 'actor':item['requested_by'], 'date':item['created_at'],
                  'user':excerpt(user, 280), 'reply':excerpt(response, 320)})
    # Reserve space for holds even when there are frequent updates.
    put(db, key, json.dumps([n for n in notes if n['kind']=='hold'][-4:] +
                            [n for n in notes if n['kind']!='hold'][-4:], ensure_ascii=False))


def terms(text):
    issues = list(dict.fromkeys(ISSUE.findall(text.upper())))[:4]
    words = [w for w in WORD.findall(text.casefold()) if w not in STOP and not w.isdigit()]
    return issues, list(dict.fromkeys(w[:6] if re.search('[а-яё]', w) else w for w in words))[:5]


def matches(db, column, tokens):
    # Bound parameters contain only letters, digits and hyphens. SQLite lower()
    # doesn't fold Cyrillic, so include capitalized prefixes for offline use.
    if getattr(db, 'row_lock', ''):
        return f'lower({column}) LIKE ANY(?)', [['%'+t.lower()+'%' for t in tokens]]
    patterns = list(dict.fromkeys('%'+v+'%' for t in tokens for v in (t.lower(), t.capitalize())))
    return '('+' OR '.join(f'lower({column}) LIKE ?' for _ in patterns)+')', patterns


def exchange_matches(db, chat, tokens, recent):
    if not tokens:
        return []
    clause, params = matches(db, "text || ' ' || response", tokens)
    rows = db.execute("""SELECT update_id,created_at,requested_by,text,response,status FROM inbox
        WHERE chat_id=? AND kind='message' AND status IN ('completed','failed','interrupted')
        AND response IS NOT NULL AND response<>'[[SILENT]]'
        AND NOT EXISTS (SELECT 1 FROM settings WHERE key='chat-parent:' || CAST(inbox.update_id AS TEXT))
        AND """ + clause + ' ORDER BY created_at DESC,update_id DESC LIMIT 24', (chat,*params))
    found = []
    for uid, date, sender, user, reply, status in rows:
        if uid in recent:
            continue
        value = (user+' '+reply).casefold()
        score = sum(t.casefold() in value for t in tokens)
        if tokens[0].startswith('AOF-') and not set(ISSUE.findall(value.upper())).intersection(tokens):
            continue
        found.append((score, {'date':date, 'actor':sender, 'user':excerpt(user,320),
                              'reply':excerpt(reply,650), 'status':status}))
    return [entry for _, entry in sorted(found, key=lambda pair: -pair[0])[:3]]


def task_matches(db, actor, chat, issues, words):
    if issues:
        clause, params = 'issue_key IN ('+','.join('?' for _ in issues)+')', issues
    elif words:
        clause, params = matches(db, 'title', words)
    else:
        return []
    rows = db.execute("""SELECT id FROM work_items WHERE (visibility='shared' OR (?=1 AND requester_id=?))
        AND NOT EXISTS (SELECT 1 FROM settings WHERE key='work-deleted:' || work_items.id)
        AND """ + clause + ' ORDER BY updated_at DESC LIMIT 3', (int(chat>0),actor,*params)).fetchall()
    result = []
    for uid, in rows:
        item = work.get(db, uid)
        if not work.visible(db,actor,item) or (chat<0 and item['visibility']!='shared'):
            continue
        result.append({'issue':item['issue_key'], 'title':excerpt(item['title'],180),
                       'state':item['state'], 'held':bool(item['held']), 'attempt':item['attempt'],
                       'checkpoint':excerpt(item['checkpoint'],240), 'result':excerpt(item['result'],700),
                       'prs':[excerpt(link,200) for link in json.loads(item['pull_requests'])[:3]],
                       **work.preview_links(db,item)})
    return result


def conversation(db, actor, chat, text, recent):
    issues, words = terms(redact(text)[:2000])
    # A short follow-up may omit the issue key. Refresh its queue state even
    # when the existing thread still contains an earlier status or preview URL.
    if not issues and len(text)<160:
        previous = next((row for row in recent if row[2:4]==(chat,actor)), None)
        if previous:
            issues, _ = terms(previous[0]+' '+previous[1])
    return {'reminders':json.loads(setting(db, f'recall:{chat}', '[]')),
            'related':exchange_matches(db, chat, issues or words, {r[5] for r in recent}),
            'work':task_matches(db, actor, chat, issues, words)}


def attempts(db, item):
    rows = db.execute("""SELECT attempt,revision,phase,result FROM coding_runs
        WHERE work_id=? AND attempt<? ORDER BY attempt DESC LIMIT 4""", (item['id'],item['attempt']))
    return [{'attempt':number, 'same_scope':revision == item['revision'], 'phase':excerpt(phase,120),
             'result':excerpt(result,1200)} for number,revision,phase,result in rows]
