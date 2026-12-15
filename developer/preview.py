"""Browser controls and source verification for one isolated Jira game."""
import json
import os
import re
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from developer.media import save_media
from repositories.github_app import NoRedirects
from telegram.media import LIMIT


def local():
    return os.environ.get('AOF_LOCAL_PREVIEW') == 'true'


def cluster():
    return os.environ.get('AOF_GAME_RUNNER') == 'true'


def enabled():
    if local() or cluster():
        return True
    domain = os.environ.get('AOF_PREVIEW_DOMAIN', '')
    return bool(re.fullmatch(r'(?:[a-z0-9][a-z0-9-]{0,62}\.)+[a-z]{2,63}', domain))


TOOL = {'name':'preview', 'description':(
    'Control the isolated game for this run. Call build after editing, then open a mobile or desktop viewport. '
    'For direct shop help on a synthetic account call manual with hero. Open can specify renderer canvas for long WebGL textures. '
    'Inspect each returned PNG using view_image, click by pixel, wait up to 10000 ms or reload. '
    'Use finish within three minutes for a WebM recording. Include the interactive link in the '
    'result only after checking the relevant build and behavior.'),
    'inputSchema':{'type':'object','additionalProperties':False,'required':['action'],'properties':{
        'action':{'type':'string','enum':['build','open','manual','click','wait','reload','snapshot','finish']},
        'hero':{'type':'string','pattern':'^[A-Za-z0-9_-]{1,100}$'},
        'renderer':{'type':'string','enum':['auto','canvas']},
        'viewport':{'type':'string','enum':['mobile','desktop']},
        'x':{'type':'integer','minimum':0,'maximum':1279},
        'y':{'type':'integer','minimum':0,'maximum':843},
        'ms':{'type':'integer','minimum':1,'maximum':10000}}}}


def capture(session, args):
    run = session.jira_run
    if not enabled() or not re.fullmatch('[a-f0-9]{32}', run):
        raise ValueError('No browser configured for this assignment.')
    action = args.get('action')
    fields = {'open': {'viewport'} | ({'renderer'} if 'renderer' in args else set()),
              'manual':{'hero'}, 'click': {'x','y'}, 'wait': {'ms'},
              'snapshot':set(), 'reload':set(), 'finish':set()}
    if (action not in fields or set(args) != fields[action] | {'action'}
            or (action=='manual' and not re.fullmatch('[A-Za-z0-9_-]{1,100}',args['hero']))
            or args.get('renderer','auto') not in ('canvas','auto')
            or args.get('viewport','mobile') not in ('mobile','desktop')
            or any(type(args[key]) is not int or not low <= args[key] <= high
                   for key, low, high in [('x',0,1279),('y',0,843),('ms',1,10000)] if key in args)):
        raise ValueError('Invalid browser controls.')
    host = 'preview-' + run
    request = Request(f'http://{host}.aof-previews.svc.cluster.local:9180/{run}',
                      data=json.dumps(args).encode(), headers={'Content-Type':'application/json'})
    try:
        with build_opener(ProxyHandler({}), NoRedirects()).open(request, timeout=40) as response:
            data = response.read(LIMIT+1)
    except HTTPError as error:
        raise ValueError(f'Preview returned HTTP {error.code}. Check the viewport or reopen the game.') from None
    except OSError:
        raise ValueError('This attempt has no reachable preview. Keep UI verification pending.') from None
    if not data.startswith(b'\x1a\x45\xdf\xa3' if action == 'finish' else b'\x89PNG\r\n\x1a\n'):
        raise ValueError('Invalid preview response.')
    result = save_media(session, data)
    result['preview'] = 'https://' + host + '.' + os.environ['AOF_PREVIEW_DOMAIN'] + '/'
    if action == 'finish':
        result['recording'] = result['preview'] + 'recording.webm'
    return result


def exchange(payload):
    """The host owns Docker. The MCP process has only this narrow local socket."""
    import socket
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(840 if payload['step']['action']=='build' else 60)
        sock.connect('/transport/preview.sock')
        sock.sendall(json.dumps(payload).encode()+b'\n')
        with sock.makefile('rb') as stream:
            status = stream.readline(512)
            if status != b'ok\n':
                raise ValueError('Local preview failed. '+status.decode('utf8','replace')[:240])
            return stream.read(LIMIT+1)


def control(session,item,args):
    from developer.delivery import snapshot
    from telegram.storage import setting, put
    run, db = session.jira_run, session.db
    key = 'qa:'+run
    action = args['action']
    state = json.loads(setting(db,key,'{}'))
    if not re.fullmatch('[a-f0-9]{32}',run):
        raise ValueError('Invalid attempt')
    if action=='build':
        if set(args)!={'action'}:
            raise ValueError('Build only accepts the action.')
        state = {'sources':snapshot(db,item)}
    elif not state.get('sources'):
        raise ValueError('First build the checked-out game.')
    elif action!='open' and not state.get('opened'):
        raise ValueError('Open the game first.')
    if action in ('build','open'):
        with db:
            put(db,key,'{}')
            put(db,'preview:'+run,'')
            if not cluster():
                put(db,'current-local-preview',run)
    if cluster():
        from developer import game_runner
        if action=='build':
            state['pod'], result = game_runner.build(session.root,state['sources'],db,run)
            with db:
                put(db,key,json.dumps(state))
            return result
        data = game_runner.browser(state['pod'],args)
    else:
        data = exchange({'work':item['id'],'run':run,'sources':state['sources'],'step':args})
    link = '' if cluster() else 'http://localhost:8080/'
    if action=='build':
        if data != b'ready':
            raise ValueError('The preview did not start.')
        result = {'status':'running','preview':link}
    else:
        if not data.startswith(b'\x1a\x45\xdf\xa3' if action=='finish' else b'\x89PNG\r\n\x1a\n'):
            raise ValueError('Invalid browser response.')
        result = save_media(session,data)
        if action=='open':
            state.update(opened=True, interaction=False, recording=False)
        elif action in ('manual','click'):
            state['interaction'] = True
        elif action=='finish':
            state.update(opened=False, recording=True)
            if link:
                result.update(preview=link, recording=link+'recording.webm')
            else:
                from pathlib import Path
                saved = Path('/transport/game-recordings')
                saved.mkdir(mode=0o700,exist_ok=True)
                (saved/(run+'.webm')).write_bytes(data)
    with db:
        put(db,key,json.dumps(state))
        if action=='finish':
            put(db,'preview:'+run,link)
    return result
