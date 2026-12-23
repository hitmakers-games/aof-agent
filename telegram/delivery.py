"""Per-recipient durable delivery, with permission checks immediately before send."""
import json

from gateway import access
from telegram.api import TelegramError
from telegram.storage import setting, private_destination


def deliver_one(db, api):
    row = db.execute('''SELECT id,text,chat_id,required_role,reply_markup,message_key,authorized_by,event_key FROM outbox
                        WHERE delivered=0 ORDER BY id LIMIT 1''').fetchone()
    if row is None:
        return False
    report_id, text, actor, minimum, markup, key, authorized_by, event = row
    actor = actor or setting(db, 'owner')
    if actor is None:
        return False
    actor = int(actor)
    public_id = minimum == 'public-id'
    reply_to = None
    if actor < 0 and event and event.startswith('jira-group:'):
        from gateway.subscriptions import group_current
        permitted = not (markup or key) and group_current(db, actor, authorized_by, event, text)
    elif actor < 0 and event and event.startswith('peer:'):
        from telegram.peer import reply_target
        reply_to = reply_target(db, actor, authorized_by, event, text)
        permitted = reply_to and not (markup or key)
    elif actor < 0:
        from telegram.groups import reply_target
        reply_to = reply_target(db, actor, authorized_by, event)
        permitted = reply_to and not key and access.allowed(db,authorized_by,minimum)
    elif public_id:
        permitted = actor > 0 and text == f'Telegram ID: {actor}' and not (markup or key or authorized_by)
    else:
        permitted = private_destination(db, actor) and access.allowed(db, actor, minimum)
        if permitted and event and event.startswith('assignment:'):
            from gateway import reports
            permitted = reports.current(db, event, actor)
        if permitted and key and key.startswith('decision:'):
            from gateway import decisions, work
            _, uid, run = key.split(':')
            permitted = str(actor)==setting(db,'owner') and (
                not markup or decisions.pending(db, work.get(db, uid), run))
    if not permitted:
        with db:
            db.execute('UPDATE outbox SET delivered=1 WHERE id=?', (report_id,))
        return True
    markup = json.loads(markup) if markup else None
    if markup and 'aof_reaction' in markup:
        try:
            api.call('setMessageReaction',chat_id=actor,message_id=markup['message_id'],
                     reaction=[{'type':'emoji','emoji':markup['aof_reaction']}],is_big=False)
        except TelegramError as error:
            # Disabled reactions or unsupported emoji must not block the outbox.
            if error.code not in (400,403):
                raise
        with db:
            db.execute('UPDATE outbox SET delivered=1 WHERE id=?',(report_id,))
        return True
    previous = db.execute('SELECT message_id FROM message_handles WHERE recipient=? AND message_key=?',
                          (actor, key)).fetchone() if key else None
    payload = {'chat_id': actor, 'text': text, 'link_preview_options': {'is_disabled': True}}
    if reply_to:
        payload['reply_parameters'] = {'message_id':reply_to, 'allow_sending_without_reply':False}
    if markup:
        payload['reply_markup'] = markup
    message_id = None
    clip = None
    if event and event.startswith('assignment:'):
        clip = reports.recording(db,event)
    try:
        if clip and len(text.encode('utf-16-le'))<=2048:
            try:
                result = api.call('sendDocument', chat_id=actor, caption=text,
                                  _upload=('document',text.split(' ')[0]+'.webm',clip.read_bytes()))
            except (OSError, TelegramError) as error:
                if isinstance(error,TelegramError) and error.code not in (400,413):
                    raise
                result = api.call('sendMessage', **payload)
        elif previous:
            try:
                result = api.call('editMessageText', message_id=previous[0], **payload)
                message_id = previous[0]
            except TelegramError as error:
                if error.not_modified:
                    result, message_id = {}, previous[0]
                elif error.code == 400:
                    result = api.call('sendMessage', **payload)
                else:
                    raise
        else:
            result = api.call('sendMessage', **payload)
        if isinstance(result, dict) and type(result.get('message_id')) is int:
            message_id = result['message_id']
    except TelegramError as error:
        # A failed direct question must not block its public fallback in the outbox.
        question = event and event.startswith('assignment:') and ':ask-' in event
        if not question and error.code != 403 and not (reply_to and error.code == 400):
            raise
        # One recipient blocking the bot must not stop everyone else's gateway.
        result = None
    with db:
        db.execute('UPDATE outbox SET delivered=1,delivered_message_id=? WHERE id=?', (message_id, report_id))
        if key and message_id:
            db.execute('''INSERT INTO message_handles VALUES (?,?,?) ON CONFLICT(recipient,message_key)
                          DO UPDATE SET message_id=excluded.message_id''', (actor, key, message_id))
        if message_id and not public_id:
            from telegram.history import record
            record(db,{'message_id':message_id,'chat':{'id':actor},'text':text,
                'from':{'id':int(setting(db,'bot_id','0')),'username':setting(db,'bot_username','AofAgentBot')}})
    if clip:
        try:
            clip.unlink(missing_ok=True)
        except OSError:
            pass
    return True
