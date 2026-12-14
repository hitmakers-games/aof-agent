"""Private, one-request-at-a-time relay. Run inside the worker via docker exec -i."""
import base64
import os
from pathlib import Path
import socket
import fcntl
import sys

os.umask(0o077)
address = Path('/transport/preview.sock')
# A disconnected docker exec can leave a stale socket behind.
lock = open('/transport/preview.lock','a')
fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
if address.is_socket():
    address.unlink()
with socket.socket(socket.AF_UNIX) as server:
    server.bind(str(address))
    try:
        server.listen(1)
        while True:
            client, _ = server.accept()
            with client:
                client.settimeout(10)
                request = client.makefile('rb').readline(4096)
                if not request.endswith(b'\n'):
                    continue
                sys.stdout.buffer.write(request)
                sys.stdout.buffer.flush()
                line = sys.stdin.buffer.readline(30*1024*1024)
                if not line:
                    break
                try:
                    client.sendall(base64.b64decode(line,validate=False))
                except OSError:
                    pass
    finally:
        address.unlink(missing_ok=True)
