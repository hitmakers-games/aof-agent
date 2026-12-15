"""A ticket cannot choose the browser endpoint or the returned file path."""
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from developer import assignment, preview
from developer.server import TOOLS


class PreviewTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.session = SimpleNamespace(root=Path(tmp.name), jira_run='b'*32)
        self.opener = self.enterContext(patch('developer.preview.build_opener'))
        self.enterContext(patch.dict(os.environ, {'AOF_PREVIEW_DOMAIN':'review.example.invalid'}))

    def test_only_active_assignment_has_a_browser_tool(self):
        self.assertNotIn(preview.TOOL, TOOLS)
        self.assertIn(preview.TOOL, assignment.tools(TOOLS))
        for domain in ('', 'domain.invalid/path', 'https://other.invalid'):
            with patch.dict(os.environ, {'AOF_PREVIEW_DOMAIN':domain}):
                self.assertNotIn(preview.TOOL, assignment.tools(TOOLS))
                with self.assertRaises(ValueError):
                    preview.capture(self.session, {'action':'snapshot'})
        self.opener.assert_not_called()

    def test_arbitrary_targets_and_unbounded_actions_are_rejected(self):
        for args in ({'action':'open','viewport':'mobile','url':'http://other.invalid'},
                     {'action':'wait','ms':10001}, {'action':'click','x':True,'y':0},
                     {'action':'finish','path':'../clip.webm'}):
            with self.assertRaises(ValueError):
                preview.capture(self.session, args)
        self.session.jira_run = '../another'
        with self.assertRaises(ValueError):
            preview.capture(self.session, {'action':'snapshot'})
        self.opener.assert_not_called()

    def test_screenshot_and_recording_are_confined_to_this_session(self):
        request = self.opener.return_value.open
        response = request.return_value.__enter__.return_value
        response.read.side_effect = [b'\x89PNG\r\n\x1a\nimage', b'\x1a\x45\xdf\xa3clip', b'private diagnostic']
        result = preview.capture(self.session, {'action':'open','viewport':'desktop'})
        self.addCleanup(self.session.media_dir.cleanup)
        run = self.session.jira_run
        self.assertEqual(request.call_args.args[0].full_url, f'http://preview-{run}.aof-previews.svc.cluster.local:9180/{run}')
        self.assertEqual(result['preview'], f'https://preview-{run}.review.example.invalid/')
        self.assertFalse(result['video'])
        clip = preview.capture(self.session, {'action':'finish'})
        self.assertTrue(clip['video'])
        self.assertIn(self.session.root, Path(clip['path']).parents)
        with self.assertRaisesRegex(ValueError,'Invalid preview response'):
            preview.capture(self.session, {'action':'snapshot'})


class ClusterCleanupTest(unittest.TestCase):
    def test_failed_build_is_reclaimed_without_deleting_its_replacement(self):
        from developer import game_runner as runner
        from telegram.storage import connect, setting
        import subprocess
        import json
        db = connect(':memory:')
        self.addCleanup(db.close)
        with patch.object(runner,'fresh',return_value=('old','localhost')), \
             patch.object(runner,'files',side_effect=ValueError('bad source')):
            with self.assertRaisesRegex(ValueError,'bad source'):
                runner.build(Path('.'), {'aof-back':{'tree':'broken'}}, db, 'run')
        owner = setting(db,runner.CLEANUP)
        self.assertEqual(json.loads(owner),{'run':'run','uid':'old'})
        with patch.object(runner,'pod') as pod, patch.object(runner,'discard') as discard:
            pod.return_value={'metadata':{'uid':'old'}}
            discard.side_effect=subprocess.TimeoutExpired('kubectl',25)
            with self.assertRaises(subprocess.TimeoutExpired):
                runner.cleanup(db,owner)
            self.assertEqual(setting(db,runner.CLEANUP),owner)
            pod.return_value={'metadata':{'uid':'new'}}
            runner.cleanup(db,owner)
            discard.assert_called_once_with('old')
            self.assertIsNone(setting(db,runner.CLEANUP))
