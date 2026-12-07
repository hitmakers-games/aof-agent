"""Read-only navigation of the application's frontend and backend source."""
import base64
import re
from urllib.parse import quote

from repositories.github_app import GitHubApp

ROOTS = {'aof-front': 'src', 'aof-back': 'src/main/java'}
SOURCE_EXTENSIONS = ('.ts', '.js', '.tsx', '.jsx', '.vue', '.java', '.kt', '.css', '.scss')


def read(repository, path='', line=1):
    if repository not in ROOTS or not isinstance(path, str) or len(path) > 1024:
        raise ValueError('Choose an application source repository and relative path.')
    if path and any(not re.fullmatch(r'[a-zA-Z0-9_$-][a-zA-Z0-9_.$-]*', part) for part in path.split('/')):
        raise ValueError('Invalid source path.')
    if type(line) is not int or line < 1:
        raise ValueError('Choose a positive starting line.')
    location = ROOTS[repository] + ('/' + path if path else '')
    app = GitHubApp()
    data = app.request(f'/repos/hitmakers-games/{repository}/contents/{quote(location)}?ref=develop', app.token(repository))
    if isinstance(data, list):
        return {'path': location, 'entries': [item['name'] + ('/' if item['type'] == 'dir' else '')
                for item in data if item['type'] == 'dir' or
                (item['type'] == 'file' and item['name'].endswith(SOURCE_EXTENSIONS))]}
    if data.get('type') != 'file' or data.get('path') != location or not path.endswith(SOURCE_EXTENSIONS) or data.get('encoding') != 'base64':
        raise ValueError('Choose a source file from the directory listing.')
    lines = base64.b64decode(data['content']).decode().splitlines()
    return {'path': location, 'sha': data['sha'], 'first_line': line, 'total_lines': len(lines),
            'text': '\n'.join(lines[line - 1:line + 119])[:32000]}
