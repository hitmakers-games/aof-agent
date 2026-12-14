import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from coding import git
from developer import game_runner
from preview.runner import unpack


class RunnerTest(unittest.TestCase):
    def test_git_transport_rejects_modified_archive_and_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            git.run(['init','-q'],root)
            (root/'src').mkdir()
            (root/'src/test').write_text('known')
            git.run(['add','src'],root)
            tree=git.run(['write-tree'],root)
            files=game_runner.files(root,tree,['src'])
            data=git.run(['archive',tree],root,binary=True)
            unpack(io.BytesIO(data),root/'exact',files)
            self.assertEqual((root/'exact/src/test').read_text(),'known')
            with self.assertRaises(ValueError):
                unpack(io.BytesIO(data.replace(b'known',b'other')),root/'bad',files)
            (root/'src/link').symlink_to('/tmp')
            git.run(['add','src'],root)
            with self.assertRaises(ValueError):
                game_runner.files(root,git.run(['write-tree'],root),['src'])

    def test_replaced_preview_cannot_issue_recording(self):
        with patch.object(game_runner,'pod',return_value={'metadata':{'uid':'replacement'}}):
            with self.assertRaisesRegex(ValueError,'replaced'):
                game_runner.browser('original',{'action':'finish'})
