"""Authenticate Telegram updates before command, callback, or conversation routing."""
import os
import time

from gateway import access, buttons
from gateway.commands import dispatch, minimum
from telegram.commands import dispatch as bot_command
from telegram.storage import setting, put, queue_report


def action(db, operation):
    """A denied batch must roll back its earlier items, while retaining the reply."""
    db.execute('SAVEPOINT gateway_action')
    try:
        result=operation()
    except ValueError as error:
        db.execute('ROLLBACK TO SAVEPOINT gateway_action')
        result=str(error)
    finally:
        db.execute('RELEASE SAVEPOINT gateway_action')
    return result


def identity(message):
    if not isinstance(message, dict):
        return None
    sender, chat = message.get('from'), message.get('chat')
    if not isinstance(sender,dict) or not isinstance(chat,dict):
        return None
    user=sender.get('id')
    return user if (type(user) is int and user>0 and chat.get('id')==user and
                    chat.get('type')=='private' and not sender.get('is_bot',False)) else None


def handle_update(db, update, now=None):
    if not isinstance(update,dict) or type(update.get('update_id')) is not int:
        return None
    update_id=update['update_id']
    if update_id<int(setting(db,'offset','0')):
        return None
    now=time.time() if now is None else now
    notice=None
    with db:
        # Claim the update in the same transaction as its reply and any side effects.
        put(db, 'offset', update_id + 1)
        callback=update.get('callback_query')
        source = callback.get('message') if isinstance(callback, dict) else update.get('message') or update.get('edited_message')
        if isinstance(callback, dict):
            sender = callback.get('from')
            actor = identity({'from': sender, 'chat': source.get('chat')}) if isinstance(source, dict) else None
        else:
            actor = identity(source)
            if not actor and isinstance(source, dict):
                from telegram.groups import handle
                action(db, lambda: handle(db, update_id, source, edited='edited_message' in update))
                return None
        if not actor or not access.allowed(db, actor):
            if actor and update.get('message') is source:
                command = str(source.get('text', '')).strip().lower()
                username = setting(db, 'bot_username', '').lower()
                if command == '/whoami' or (username and command == '/whoami@' + username):
                    queue_report(db, f'Telegram ID: {actor}', actor, required_role='public-id')
            return None
        if isinstance(callback,dict):
            result=action(db,lambda:buttons.handle(db,actor,callback.get('data'),source.get('message_id'),now))
            if isinstance(callback.get('id'),str):
                notice={'callback_query_id':callback['id'],'text':result[:180]}
        else:
            message = source
            raw_text = message.get('text') or message.get('caption') or ''
            words = raw_text.split(maxsplit=1) if isinstance(raw_text, str) else []
            if words and words[0].startswith('/') and '@' in words[0]:
                target = words[0].split('@', 1)[1].lower()
                if target != setting(db, 'bot_username', '').lower():
                    return None
            if 'edited_message' not in update and words and words[0].startswith('/'):
                head = words[0].split('@', 1)[0].lower()
                response = action(db, lambda: bot_command(db, actor, head, words[1] if len(words) > 1 else ''))
                required = 'admin' if head in {'/grant', '/revoke', '/users'} and access.allowed(db, actor, 'admin') else 'viewer'
                if response:
                    queue_report(db, response, actor, required_role=required)
                return None
            if os.environ.get('TELEGRAM_CONVERSATION_ENABLED', 'true') == 'false':
                if 'edited_message' not in update:
                    queue_report(db, 'Chat is not configured.', actor, required_role='viewer')
                return None
            from telegram.history import record
            record(db,message)
            if 'edited_message' in update:
                return None
            from gateway import reports
            reports.received(db,actor,message)
            if isinstance(message,dict) and type(message.get('message_id')) is int:
                put(db,'telegram-source:'+str(update_id),message['message_id'])
            text=(message.get('text') or message.get('caption','')) if isinstance(message,dict) else ''
            if actor and isinstance(text,str):
                def command():
                    if not text.strip() and 'voice' in message:
                        return 'Please send the question as text or a screen recording.'
                    from gateway.discussion import context
                    reply=message.get('reply_to_message') or {}
                    discussion=context(db,actor,reply.get('message_id')) if isinstance(reply,dict) else None
                    from telegram.media import context, retain
                    if reply: retain(db,reply)
                    return dispatch(db,update_id,text+context(message),actor,discussion)
                response=action(db,command)
                if response:
                    # Permission denials can be read by any active member;
                    # successful privileged replies retain their required role.
                    required=minimum(text)
                    if not access.allowed(db,actor,required):
                        required='viewer'
                    queue_report(db,response,actor,required_role=required)
    return notice
