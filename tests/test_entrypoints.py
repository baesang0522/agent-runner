"""파일 분리 후에도 CLI·서비스·메뉴바의 기존 실행 경로를 유지한다."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agent_runner import cli, paths
from agent_runner.notifications import mail
from agent_runner.projects import configuration as project_config
from agent_runner.runtime import system
from agent_runner.service import launchd


class EntrypointTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = Path(__file__).resolve().parents[1]
        self.config = self.root / 'projects.json'
        self.data = {'mail_root': str(self.root / 'common'), 'projects': {}}
        self.config.write_text(json.dumps(self.data))

    def test_default_config_stays_beside_runner(self):
        with patch('sys.argv', ['runner.py', 'status']), \
                patch.object(project_config, 'load_config', return_value=self.data) as load, \
                patch.object(cli.os, 'umask'), patch.object(cli.signal, 'signal'), \
                redirect_stdout(io.StringIO()) as output:
            cli.main()
        load.assert_called_once_with(self.repo / 'projects.json')
        self.assertEqual(json.loads(output.getvalue()), {})

    def test_runner_entrypoint_works_from_another_directory(self):
        result = subprocess.run([sys.executable, str(self.repo / 'runner.py'),
                                 '--config', str(self.config), 'status'],
                                cwd=self.root, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(result.stdout), {})

    def test_launchd_keeps_runner_path_and_working_directory(self):
        with patch.object(Path, 'home', return_value=self.root), \
                patch.object(mail, 'settings', return_value={'smtp_test_accepted_at': 'verified'}), \
                patch.object(launchd.subprocess, 'run'), patch.object(system, 'run'), \
                redirect_stdout(io.StringIO()):
            launchd.install_service(self.config, self.data)
        target = self.root / 'Library/LaunchAgents' / f'{launchd.SERVICE}.plist'
        with target.open('rb') as handle:
            service = plistlib.load(handle)
        self.assertEqual(service['ProgramArguments'], [sys.executable, str(self.repo / 'runner.py'),
                                                       '--config', str(self.config), 'once'])
        self.assertEqual(service['WorkingDirectory'], str(self.repo))
        self.assertEqual(paths.HERE, self.repo)

    def test_copied_menubar_bridge_imports_from_runner_root(self):
        bridge = self.root / 'bridge.py'
        shutil.copyfile(self.repo / 'menubar/bridge.py', bridge)
        # Match the app's PYTHONPATH, with launchctl mocked in the child process.
        code = ('import runpy, sys; from unittest.mock import patch; '
                'sys.argv = [sys.argv[1], "--config", sys.argv[2], "status"]; '
                'mock = patch("subprocess.run", side_effect=OSError("unavailable")); '
                'mock.start(); runpy.run_path(sys.argv[0], run_name="__main__")')
        result = subprocess.run([sys.executable, '-c', code, str(bridge), str(self.config)],
                                cwd=self.root, env=dict(os.environ, PYTHONPATH=str(self.repo)),
                                capture_output=True, text=True, check=True)
        snapshot = json.loads(result.stdout)
        self.assertEqual(snapshot['projects'], [])
        self.assertEqual(snapshot['tasks'], [])
        self.assertEqual(snapshot['service'], 'unknown')


if __name__ == '__main__':
    unittest.main()
