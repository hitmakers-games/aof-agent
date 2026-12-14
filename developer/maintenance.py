"""Review-only agent changes. Run candidate tests without Git, Jira or cluster credentials."""
from pathlib import Path
import subprocess
import tempfile

from coding import git
from developer import artifacts
from developer.git_tools import Repositories
from operations.archive import unpack
from telegram.storage import put, setting

REPO = 'aof-agent'
# Decisions about controls still go through the independent owner callback.
CONTROLS = ('operations/', 'gateway/access.py', 'gateway/buttons.py', 'gateway/decisions.py',
            'gateway/delegation.py', 'developer/server.py', 'developer/session.py',
            'developer/game_runner.py', 'developer/preview.py', 'preview/', 'developer/assignment.py', 'developer/maintenance.py', 'worker/requirements.toml',
            'worker/risk.py', 'worker/check_sandbox.py', 'worker/Dockerfile')
COMPONENTS = ('coding','developer','gateway','operations','repositories','telegram','worker')


def check_scope(item, files):
    if any(name.startswith(CONTROLS) for name in files) and not item.get('approved_proposal'):
        raise ValueError('This change touches permissions, approval or deployment controls. '
                         'Report critical risk with a decision before publication.')


def prepare(db, item, root):
    key = 'maintenance:'+item['run_id']
    with db:
        put(db, key, 'develop')
    path = root / REPO
    if path.exists() and not setting(db,'maintenance-work:'+item['id']):
        raise ValueError('Existing task files need inspection before agent maintenance.')
    Repositories(root).execute('checkout', repository=REPO, branch=item['issue_key'])
    artifacts.checkout(db, item['id'], REPO, path)
    with db:
        put(db, 'maintenance-work:'+item['id'], '1')


def check_tree(path, tree):
    # Extract the immutable tree, including regression tests, without a .git directory.
    # No other workspaces, mounts, inherited secrets or external network are visible.
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp)/'src'
        unpack(git.run(['archive','--format=tar.gz',tree],path,binary=True),source)
        runner = ("import subprocess,sys; "
                  "[subprocess.run([sys.executable,'-B','-m','unittest','discover','-s',name],"
                  "check=True) for name in sys.argv[1:]]")
        command = ['bwrap','--unshare-all','--die-with-parent','--new-session',
                   '--ro-bind','/usr','/usr','--symlink','usr/bin','/bin',
                   '--symlink','usr/lib','/lib','--symlink','usr/lib64','/lib64',
                   '--dev','/dev','--proc','/proc','--tmpfs','/tmp',
                   '--ro-bind',str(source),'/src','--chdir','/src',
                   '/usr/bin/python3','-I','-B','-c',runner,*COMPONENTS]
        try:
            completed = subprocess.run(command, env={'PATH':'/usr/bin:/bin','HOME':'/tmp',
                'LANG':'C.UTF-8','PYTHONDONTWRITEBYTECODE':'1'}, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180)
        except (OSError, subprocess.SubprocessError):
            raise ValueError('Isolated agent checks could not finish. Check sandbox availability.') from None
        if completed.returncode:
            raise ValueError('Isolated agent checks failed. Run tools/check.py '+' '.join(COMPONENTS)+' and repair failures.')


def verify(db, item, root, source):
    tree = source['tree']
    key = 'tested-agent-tree:'+item['run_id']
    if setting(db, key) != tree:
        check_tree(root / REPO, tree)
        with db:
            put(db, key, tree)
