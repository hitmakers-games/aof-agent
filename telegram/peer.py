"""Bounded replies to an administrator-selected group bot, without granting a user role."""
import json
import re

from gateway import access
from telegram.storage import put, setting

LIMIT = 8


def config(db):
    return json.loads(setting(db, 'telegram-peer', '{}'))


def source(db, chat, mid, policy):
    if (policy.get('chat') != chat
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
    if mentions != {username} and (mentions or mid not in policy.get('direct', [])):
        return None
    if re.search(r'(?:^|\s)/\w', value):
        return None
    return value


def queue(db, chat, mid, *, direct=False):
    from telegram.groups import enabled
    policy = config(db)
    if (not enabled(chat) or policy.get('chat') != chat or policy.get('count', 0) >= LIMIT
            or mid <= policy.get('last', 0)):
        return
    if direct:
        policy['direct'] = (policy.get('direct', []) + [mid])[-LIMIT:]
    if not source(db, chat, mid, policy):
        return
    policy.update(count=policy.get('count', 0) + 1, last=mid,
                  turns=(policy.get('turns', []) + [mid])[-LIMIT:])
    put(db, 'telegram-peer', json.dumps(policy))


def reset(db, chat):
    policy = config(db)
    if policy.get('chat') == chat and policy.get('count'):
        policy['count'] = 0
        put(db, 'telegram-peer', json.dumps(policy))


def reply_target(db, chat, admin, event, text):
    from telegram.groups import enabled
    match = re.fullmatch(r'peer:(-\d+):(\d+):(\d+):0', event)
    policy = config(db)
    if (not match or not enabled(chat) or int(match[1]) != chat
            or policy.get('admin') != admin or policy.get('peer') != int(match[2])):
        return None
    mid = int(match[3])
    if mid in policy.get('turns', []) and source(db, chat, mid, policy):
        return mid


def queue_pending(db):
    policy = config(db)
    if policy.get('pending'):
        mid = policy.pop('pending')
        put(db, 'telegram-peer', json.dumps(policy))
        queue(db, policy['chat'], mid)
