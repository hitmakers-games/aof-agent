"""The public Telegram command surface is shared by every bot personality."""
from gateway import access
from telegram.storage import put


def menu(role):
    commands = [('whoami', 'Show your Telegram ID')]
    if role:
        commands += [('start', 'Show your role and commands'), ('help', 'Show commands'), ('status', 'Check availability')]
    if role == 'admin':
        commands += [('users', 'List access'), ('grant', 'Grant access by Telegram ID'),
                     ('revoke', 'Revoke access by Telegram ID')]
    return [{'command': name, 'description': description} for name, description in commands]


def help_text(db, actor):
    role = access.role(db, actor)
    lines = ['/' + item['command'] + ' — ' + item['description'] for item in menu(role)]
    if role == 'admin':
        lines = [line.replace('/grant —', '/grant ID viewer|developer —').replace('/revoke —', '/revoke ID —') for line in lines]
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
        return 'Telegram bot online.'
    return access.command(db, actor, head, argument)
