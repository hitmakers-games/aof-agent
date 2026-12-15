"""The public Telegram command surface is shared by every bot personality."""
from gateway import access
from telegram.storage import put, setting


def menu(role):
    commands = [('whoami', 'Show your Telegram ID')]
    if role:
        commands += [('start', 'Show your role and commands'), ('help', 'Show commands'),
                     ('status', 'Check bot availability or add an issue key for task status (e.g. /status AOF-123)')]
    if role == 'admin':
        commands += [('users', 'List access'), ('grant', 'Grant access by Telegram ID'),
                     ('revoke', 'Revoke access by Telegram ID')]
    return [{'command': name, 'description': description} for name, description in commands]


def help_text(db, actor):
    role = access.role(db, actor)
    lines = ['/' + item['command'] + ' — ' + item['description'] for item in menu(role)]
    if role == 'admin':
        lines = [line.replace('/grant —', '/grant ID viewer|developer|admin —').replace('/revoke —', '/revoke ID —') for line in lines]
    return '\n'.join(lines)


def dispatch(db, actor, head, argument):
    if head not in {'/' + item['command'] for item in menu(access.role(db, actor))}:
        return 'Unknown command. Use /help.'
    if head == '/start':
        put(db, f'menu-pending:{actor}', 1)
        return access.command(db, actor, '/whoami', '') + '\n' + help_text(db, actor)
    if head == '/help':
        return help_text(db, actor)
    if head == '/status':
        if argument.strip():
            from gateway import decisions, work
            item = work.require_item(db, actor, argument.strip(), lock=True)
            if item['state']=='awaiting_decision' and str(actor)==setting(db,'owner'):
                decision = decisions.latest(db, item)
                if decisions.pending(db, item, decision.get('run')):
                    decisions.send(db, item, decision)
                    return ''
            return work.describe(db, actor, item['id'])
        return 'Telegram bot online.'
    return access.command(db, actor, head, argument, private_chat=True)
