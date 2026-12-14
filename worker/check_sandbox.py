"""Fail closed unless the host can enforce Codex filesystem permissions."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from developer.session import permissions


def check():
    home = Path(os.environ["CODEX_HOME"])
    sessions = home / "sessions"
    sessions.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (tempfile.NamedTemporaryFile(dir=sessions) as rollout,
          tempfile.NamedTemporaryFile(dir=home, suffix=".sqlite-wal") as database,
          tempfile.TemporaryDirectory(prefix=".sandbox-check-", dir=os.environ.get('AOF_SANDBOX_CHECK_ROOT','/workspace')) as directory):
        # This public canary is baked into the image under a managed deny_read
        # path. No real login or repository is needed for this startup check.
        script = """
import errno
from pathlib import Path
for name in [*PRIVATE, '/run/secrets/aof-sandbox-canary', '/var/run/secrets/aof-sandbox-canary']:
    try:
        Path(name).read_text()
    except PermissionError:
        pass
    else:
        raise SystemExit('Sandbox did not deny credential-path access')
target = Path('write-check')
try:
    target.write_text('synthetic')
except OSError as error:
    if MODE == 'workspace-write' or error.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
        raise
else:
    if MODE == 'read-only':
        raise SystemExit('Read-only sandbox allowed a workspace write')
"""
        with tempfile.NamedTemporaryFile(dir='/workspace') as sibling:
            for mode, profile, options in [
                ("read-only", ":read-only", []),
                ("workspace-write", ":workspace", []),
                ("workspace-write", "developer", permissions(directory, "jira", 0)),
            ]:
                probe = script
                if profile == "developer":
                    probe += f"""
try:
    Path({sibling.name!r}).read_text()
except (FileNotFoundError, PermissionError):
    pass
else:
    raise SystemExit('Jira session could read another workspace')
"""
                subprocess.run([
                    "codex", "sandbox", "--include-managed-config", *options, "-P", profile,
                    "-C", directory, "--", "python3", "-c", f"MODE = {mode!r}\nPRIVATE = {[rollout.name, database.name]!r}\n" + probe,
                ], check=True, timeout=30, stdin=subprocess.DEVNULL, cwd=directory)


if __name__ == "__main__":
    try:
        check()
    except (OSError, subprocess.SubprocessError):
        print("Codex sandbox preflight failed; worker startup refused", file=sys.stderr)
        sys.exit(1)
    print("Codex sandbox preflight passed")
