"""Persistent chat workspaces and the trusted process identity for developer tools."""
import json
import os
from pathlib import Path

def workspace(actor, chat_id, work_id=None):
    import re
    if work_id is not None and not re.fullmatch('[a-f0-9]{32}',work_id):
        raise ValueError('Invalid work identifier')
    scope='task-'+work_id if work_id else 'group-'+str(abs(int(chat_id)))+'-user-'+str(int(actor)) if int(chat_id)<0 else 'user-'+str(int(actor))
    root=Path('/workspace/conversations')/scope
    if root.is_symlink():
        raise ValueError('Invalid developer workspace')
    root.mkdir(parents=True,exist_ok=True,mode=0o700)
    return root


def permissions(root, role, chat_id):
    rules={str(root):'write','/workspace':'deny','/run/secrets':'deny',
           '/transport':'deny','/state/auth/auth.json':'deny'}
    if role=='admin' and int(chat_id)>0:
        rules['/workspace']='write'
        # Other roles already mask the whole parent. A second mask below that
        # read-only mount prevents bubblewrap from starting the task.
        rules['/workspace/.terraform-adoption']='deny'
    elif role=='viewer':
        rules[str(root)]='read'
    table='{'+','.join(json.dumps(k)+'='+json.dumps(v) for k,v in rules.items())+'}'
    parent=':read-only' if role=='viewer' else ':workspace'
    return ['-c','default_permissions="developer"','-c','permissions.developer.extends='+json.dumps(parent),
        '-c','permissions.developer.filesystem='+table,'-c','permissions.developer.network.enabled='+json.dumps(role!='jira')]


def config(actor, chat_id, request_id=None, work_id=None, model_options=None, role='operator', jira_run=None, session_token=None):
    root=workspace(actor,chat_id,work_id)
    if role=='viewer':
        root=root/'viewer'
        if root.is_symlink():raise ValueError('Invalid viewer workspace')
        root.mkdir(parents=True,exist_ok=True,mode=0o700)
    env={'AOF_MCP_ACTOR':str(actor),'AOF_MCP_CHAT':str(chat_id),'AOF_MCP_REQUEST':str(request_id or 0),
         'AOF_DATABASE_DSN_FILE':'/run/secrets/database/uri','AOF_DATABASE_CA_FILE':'/run/secrets/database/ca.crt',
         'AOF_MCP_WORK':work_id or ''}
    if session_token:
        del env['AOF_MCP_REQUEST']
        env.update(AOF_MCP_SESSION=session_token, AOF_MCP_ROLE=role)
    if role == 'jira':
        if not jira_run or not work_id or actor or chat_id:
            raise ValueError('A Jira session requires a dedicated work item and run')
        env['AOF_MCP_JIRA_RUN'] = jira_run
        if os.environ.get('AOF_GAME_RUNNER') == 'true':
            env['AOF_GAME_RUNNER'] = 'true'
        if os.environ.get('AOF_LOCAL_PREVIEW') == 'true':
            env['AOF_LOCAL_PREVIEW'] = 'true'
        if os.environ.get('AOF_PREVIEW_DOMAIN'):
            env['AOF_PREVIEW_DOMAIN'] = os.environ['AOF_PREVIEW_DOMAIN']
    if model_options:
        env['AOF_MCP_MODEL']=model_options['model']
        env['AOF_MCP_REASONING']=model_options['effort']
    env_table='{'+','.join(k+'='+json.dumps(v) for k,v in env.items())+'}'
    return root, permissions(root,role,chat_id) + [
        '-c','mcp_servers.developer.command="/usr/bin/python3"',
        '-c','mcp_servers.developer.args=["-I","/opt/aof-agent/developer/server.py"]',
        '-c','mcp_servers.developer.env='+env_table,'-c','mcp_servers.developer.required=true',
        '-c','mcp_servers.developer.tool_timeout_sec='+('900' if jira_run else '180'),
        '-c','mcp_servers.developer.default_tools_approval_mode="approve"']
