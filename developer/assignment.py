"""Capabilities for a Jira assignment without a Telegram identity."""
from coding.config import APPLICATION_REPOS
from developer import artifacts, preview
from developer.git_tools import Repositories
from developer.kubernetes import clean
from gateway import agent_memory, jira_intake, work
from telegram.storage import put, setting


ACTIONS = {'git': ('checkout', 'status', 'diff', 'log', 'fetch'),
           'memory': ('read',), 'work': ('progress',), 'capabilities': (), 'inspect_media': ()}


def tools(catalog, maintenance=False):
    result = []
    for tool in catalog:
        name = tool['name']
        if name not in ACTIONS or (maintenance and name not in {'memory','work'}):
            continue
        schema = tool['inputSchema']
        if name == 'inspect_media':
            schema = dict(schema, properties={'attachment_id':{'type':'string'}}, required=['attachment_id'])
        if ACTIONS[name]:
            fields = dict(schema['properties'], action={'type':'string', 'enum':list(ACTIONS[name])})
            if name == 'git':
                fields = {'action':fields['action'], 'repository':{'type':'string','enum':sorted(APPLICATION_REPOS)}}
            elif name == 'work':
                fields = {'action':fields['action'], 'description':fields['description'], 'notify':{'type':'boolean'},
                          'public_update':{'type':'string','maxLength':320},
                          'assigner_question':{'type':'string','maxLength':320}}
            else:
                fields.pop('text', None)
            schema = dict(schema, properties=fields)
        result.append(dict(tool, inputSchema=schema, description={
            'git':'Check out an application on this Jira branch or inspect its working tree.',
            'memory':'Read shared guidance by repository and path.',
            'work':'Record a milestone in description and public_update (short Russian team update). Optional assigner_question must be safe to repeat in the group.',
            'inspect_media':'Open a screenshot or video attached to this issue by attachment_id.',
            'capabilities':'Show the tools available for this assignment.'}[name]))
    if not maintenance and preview.enabled():
        result.append(preview.TOOL)
    return result


def call(session, name, args):
    db = session.db
    item = work.get(db, session.work_id)
    if (session.actor or session.chat or not item or not jira_intake.automatic(item)
            or not item['assigned'] or item['state'] != 'running' or item['cancel_requested']
            or item['revision'] != item['approved_revision']
            or not db.execute('SELECT 1 FROM coding_runs WHERE id=? AND work_id=? AND attempt=? AND revision=?',
                              (session.jira_run, item['id'], item['attempt'], item['revision'])).fetchone()):
        raise ValueError('This assignment is no longer active.')
    if setting(db,'maintenance:'+session.jira_run) and name not in {'memory','work'}:
        raise ValueError('Agent changes only have read-only knowledge and progress tools.')
    if name == 'capabilities':
        actions = {**ACTIONS, 'preview':preview.TOOL['inputSchema']['properties']['action']['enum']} if preview.enabled() else ACTIONS
        return {'issue':item['issue_key'], 'tools':actions, 'workspace':str(session.root)}
    if name == 'preview':
        if preview.local() or preview.cluster():
            return preview.control(session,item,args)
        result = preview.capture(session, args)
        if args['action'] == 'finish':
            with db:
                put(db, 'preview:' + session.jira_run, result['preview'])
        return result
    if name == 'inspect_media' and set(args) == {'attachment_id'}:
        from developer.media import inspect_media
        return inspect_media(session, {'issue':item['issue_key'], **args})
    action = args.get('action')
    if action not in ACTIONS.get(name, ()):
        raise ValueError('This operation requires a separate authorized request.')
    if name == 'memory':
        if not args.get('repository') and not args.get('path'):
            return agent_memory.context()
        return agent_memory.read(args.get('repository'), args.get('path'))
    if name == 'work':
        with db:
            db.execute("UPDATE work_items SET checkpoint=? WHERE id=? AND state='running' AND attempt=?",
                       (clean(args['description'])[:500], item['id'], item['attempt']))
            from gateway import reports
            reports.milestone(db,item,args.get('public_update'),args.get('assigner_question'),args['description'])
            if args.get('notify') is True:
                reports.progress(db,item,args['description'])
        return {'status':'progress saved'}
    repository = args.get('repository')
    if repository not in APPLICATION_REPOS or set(args) - {'action','repository'}:
        raise ValueError('Select an application repository for this assignment.')
    if session.repositories is None:
        session.repositories = Repositories(session.root)
    base = setting(db,'base:'+session.jira_run)
    options = {'game_base':base} if base and base!='develop' else {}
    result = session.repositories.execute(action, repository=repository, branch=item['issue_key'], **options)
    if action == 'checkout':
        artifacts.checkout(db, item['id'], repository, session.root/repository)
    return clean(result)
