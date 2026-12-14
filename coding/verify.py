"""Require observed verification commands; independently check the gateway suite."""
import os
from pathlib import Path
import re
import subprocess

from worker.run import TaskError, child_environment
from coding.sandbox import options


CHECK_COMMAND = re.compile(
    r'\b(pytest|unittest|mvnw?|gradlew?|vitest|jest|tsc)\b|'
    r'\b(?:npm|pnpm|yarn|bun|node|cargo|go|make)\b[^;&|\n]{0,256}?\b(?:test|build|check|lint)\b|'
    r'\btools/check\.py\b')


def check(root, names, commands, timeout=120, previous=()):
    # A repair must run checks itself and resolve each observed failure.
    def outcomes(entries):
        return {entry['command']: entry.get('exit_code') for entry in entries
                if CHECK_COMMAND.search(entry.get('command', ''))}

    current = outcomes(commands)
    if not current:
        raise TaskError('No verification command was observed.')
    latest = outcomes(previous)
    latest.update(current)
    if any(code != 0 for code in latest.values()):
        raise TaskError('A verification command did not pass. Inspect the results and rerun each failed command exactly.')
    if 'aof-agent' not in names:
        return
    directory = root / 'aof-agent'
    modules = ['telegram.test_bot','worker.test_chat','worker.test_run','gateway.test_gateway',
               'gateway.test_access','gateway.test_workflow','gateway.test_creation','repositories.test_repositories']
    if (directory/'coding/test_coding.py').exists():
        modules.append('coding.test_coding')
    env = child_environment(os.environ)
    env['PYTHONPATH'] = '.:repositories'
    args = ['codex','sandbox','--include-managed-config','-P','coding','-C',str(directory),*options(root,names),
            '--','python3','-m','unittest',*modules]
    # The independently repeated check remains inside Codex's enforced sandbox.
    try:
        result = subprocess.run(args,env=env,capture_output=True,timeout=timeout)
    except (OSError,subprocess.TimeoutExpired):
        raise TaskError('Independent gateway verification did not finish; publication held.') from None
    if result.returncode:
        raise TaskError('Independent regression suite failed. Reproduce in aof-agent with '
                        'PYTHONPATH=.:repositories python3 -m unittest ' + ' '.join(modules))
