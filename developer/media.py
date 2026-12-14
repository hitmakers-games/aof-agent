"""Jira/Telegram attachment workflows, called after dispatcher authorization."""
import base64
import json

from developer.effects import once
from telegram.media import LIMIT, transfer
from telegram.storage import setting


def send(db, jira, chat, request_id, args):
    file,content=jira.attachment(**args)
    def deliver():
        return transfer(db,{'action':'send','chat':chat,'filename':file['filename'],
            'caption':args['issue']+' — '+file['filename'],'content':base64.b64encode(content).decode()})
    return once(db,request_id,'telegram.jira_attachment',args,deliver)


def upload(db, jira, chat, args):
    files=json.loads(setting(db,f"telegram-media:{chat}:{args['message_id']}",'[]'))
    index=args.get('index',0)
    if index<0 or index>=len(files):raise ValueError('No attachment at that message/index in this chat.')
    file=files[index]
    if file.get('file_size',0)>LIMIT:raise ValueError('Attachment exceeds 20 MiB.')
    jira.execute('get',issue=args['issue'])
    content=transfer(db,{'action':'download','file_id':file['file_id']})
    return once(db,'telegram:'+str(chat),'jira.upload',args,
        lambda:jira.upload(args['issue'],file['filename'],base64.b64decode(content['content'])))


def inspect_media(session, args):
    """Keep downloads out of Git and decode them only inside the worker sandbox."""
    from developer.jira import Jira

    if 'issue' in args and set(args) == {'issue','attachment_id'}:
        if session.jira is None:
            session.jira = Jira()
        _, data = session.jira.attachment(**args)
    elif 'message_id' in args and set(args) <= {'message_id','index'}:
        message, index = args['message_id'], args.get('index',0)
        if type(message) is not int or type(index) is not int or index < 0:
            raise ValueError('Choose an attachment from this chat.')
        files = json.loads(setting(session.db,f'telegram-media:{session.chat}:{message}','[]'))
        if index >= len(files):
            raise ValueError('This message has no such attachment.')
        file = files[index]
        if file.get('file_size',0) > LIMIT:
            raise ValueError('Attachment exceeds 20 MiB.')
        result = transfer(session.db,{'action':'download','file_id':file['file_id']})
        data = base64.b64decode(result['content'],validate=True)
    else:
        raise ValueError('Select one Jira or Telegram attachment.')
    return save_media(session, data)


def save_media(session, data):
    import os
    from pathlib import Path
    import tempfile

    if not data or len(data)>LIMIT:
        raise ValueError('Expected a nonempty attachment up to 20 MiB.')
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        suffix = '.png'
    elif data.startswith(b'\xff\xd8\xff'):
        suffix = '.jpg'
    elif data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        suffix = '.webp'
    elif data[4:8] == b'ftyp':
        suffix = '.mp4'
    elif data.startswith(b'\x1a\x45\xdf\xa3'):
        suffix = '.webm'
    else:
        raise ValueError('Expected a JPEG, PNG, WebP, MP4, MOV or WebM attachment.')
    if not hasattr(session,'media_dir'):
        session.media_dir = tempfile.TemporaryDirectory(prefix='.media-',dir=session.root)
    fd, path = tempfile.mkstemp(suffix=suffix,dir=session.media_dir.name)
    with os.fdopen(fd,'wb') as target:
        target.write(data)
    return {'path':str(Path(path)), 'size':len(data), 'video':suffix in {'.mp4','.webm'}}
