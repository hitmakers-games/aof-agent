"""Bounded replies to an administrator-selected group bot, without a model or tools."""
import json
import re

from gateway import access
from telegram.storage import put, queue_report, setting

LIMIT = 2


def config(db):
    return json.loads(setting(db, 'telegram-peer', '{}'))


def response(db, chat, mid, policy):
    from telegram.groups import enabled
    if (not enabled(chat) or policy.get('chat') != chat
            or setting(db, f'group:{chat}:enabled') != '1'
            or not access.allowed(db, policy['admin'], 'admin')):
        return None
    row = db.execute('''SELECT text FROM telegram_messages WHERE chat_id=? AND message_id=?
                        AND sender_id=? AND edited=0''', (chat, mid, policy['peer'])).fetchone()
    username = setting(db, 'bot_username', '').lower()
    if not row or not username:
        return None
    value = row[0].strip()
    mentions = {name.lower() for name in re.findall(r'(?<!\w)@([a-zA-Z0-9_]+)', value)}
    if mentions != {username} or re.search(r'(?:^|\s)/\w', value):
        return None
    if re.search(r'\b(пинг|ping|видишь|слышишь|связь)\b', value, re.I):
        return 'Тринити, вижу тебя! 🐇 Пинг получил.'
    if re.search(r'\b(привет|здравствуй|hello|hi)\b', value, re.I):
        return 'Привет, Тринити! Я на связи 👋'
    return 'Тринити, сообщение получил. Если нужно что-то сделать, пусть разработчик упомянет меня в ответе.'


def queue(db, chat, mid):
    policy = config(db)
    if policy.get('chat') != chat or policy.get('count', 0) >= LIMIT or mid <= policy.get('last', 0):
        return
    text = response(db, chat, mid, policy)
    if text:
        policy.update(count=policy.get('count', 0) + 1, last=mid)
        put(db, 'telegram-peer', json.dumps(policy))
        queue_report(db, text, chat, required_role='admin', authorized_by=policy['admin'],
                     event_key=f'peer:{chat}:{mid}')


def reset(db, chat):
    policy = config(db)
    if policy.get('chat') == chat and policy.get('count'):
        policy['count'] = 0
        put(db, 'telegram-peer', json.dumps(policy))


def reply_target(db, chat, admin, event, text):
    match = re.fullmatch(r'peer:(-\d+):(\d+):0', event)
    policy = config(db)
    if not match or int(match[1]) != chat or policy.get('admin') != admin:
        return None
    mid = int(match[2])
    if response(db, chat, mid, policy) == text:
        return mid


def queue_pending(db):
    policy = config(db)
    if policy.get('pending'):
        mid = policy.pop('pending')
        put(db, 'telegram-peer', json.dumps(policy))
        queue(db, policy['chat'], mid)
