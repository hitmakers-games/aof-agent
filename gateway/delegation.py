"""Authenticated agent-to-agent requests on the existing Jira assignment queue."""
import re

from gateway import jira_intake

PREFIX = '[aof-agent]'


def confirmation(body):
    if isinstance(body, str):
        return body.strip()
    # Do not interpret forwarded quotations, mentions or nested panels as commands.
    if not isinstance(body, dict) or body.get('type')!='doc':
        return ''
    parts = body.get('content', [])
    if len(parts)!=1 or parts[0].get('type')!='paragraph':
        return ''
    texts = parts[0].get('content', [])
    if any(t.get('type')!='text' or t.get('marks') for t in texts):
        return ''
    return jira_intake.text(body).strip()


def request(jira, fields):
    """Jira account IDs come from the API. Names, ticket text and Telegram give no role."""
    title = fields['summary'].strip()
    if not title.lower().startswith(PREFIX):
        return None
    creator = (fields.get('creator') or {}).get('accountId')
    grants = jira.config.get('agentDelegates', {})
    roles = grants.get(creator) if isinstance(grants, dict) else None
    if not creator or creator == jira.config['accountId'] or not isinstance(roles, list):
        raise ValueError('This Jira creator has no agent maintenance grant.')
    command = title[len(PREFIX):].strip()
    if command.lower().startswith('deploy'):
        match = re.fullmatch(r'deploy ([0-9a-f]{40})', command)
        if 'deploy' not in roles or not match:
            raise ValueError('Deployment requires a deploy grant and an exact master commit.')
        # Titles, descriptions and labels are editable by other Jira users.
        # Require a second, attributed instruction bound to this exact commit.
        comments = fields.get('comment') or {}
        rows = comments.get('comments', [])
        last = rows[-1] if rows else {}
        if (comments.get('start', 0) + len(rows) != comments.get('total', len(rows))
                or (last.get('author') or {}).get('accountId') != creator
                or (last.get('updateAuthor') or {}).get('accountId') != creator
                or confirmation(last.get('body')) != title):
            raise ValueError('The last Jira comment must confirm this exact deployment and come from its creator.')
        return {'action':'deploy', 'commit':match[1]}
    if not command or 'develop' not in roles:
        raise ValueError('An agent change requires a develop grant and a description.')
    return {'action':'develop'}
