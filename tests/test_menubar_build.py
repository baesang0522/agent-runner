"""빌드 입력과 번들 경계를 임시 소스·모의 컴파일러로 검증한다."""
from contextlib import redirect_stdout
import io
from pathlib import Path
import plistlib
import tempfile
import unittest
from unittest.mock import patch

from menubar import build


class MenuBarBuildTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source = self.root / 'menubar'
        self.source.mkdir()
        (self.root / 'runner.py').write_text('# fixture')
        (self.source / 'bridge.py').write_text('# bridge fixture')
        self.output = self.root / 'AgentRunner.app'
        self.write('App.swift')
        self.write('Features/Panel/PanelGeometry.swift')
        self.write('Features/StatusIcon/RunnerIcon.swift')

    def write(self, name, content='// fixture'):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def run_build(self):
        signed_resources = []

        def command(arguments, **kwargs):
            if arguments[0] == 'codesign':
                resources = Path(arguments[-1]) / 'Contents/Resources'
                signed_resources.extend(p.relative_to(resources).as_posix()
                                        for p in resources.rglob('*') if p.is_file())

        with patch.object(build, '__file__', str(self.source / 'build.py')), \
                patch('sys.argv', ['build.py', '--runner-root', str(self.root),
                                   '--output', str(self.output)]), \
                patch.object(build.subprocess, 'run', side_effect=command) as run, \
                redirect_stdout(io.StringIO()):
            build.main()
        return run, signed_resources

    def test_no_visual_resources_and_existing_bundle_settings(self):
        _, signed = self.run_build()
        self.assertEqual(signed, ['bridge.py'])
        with (self.output / 'Contents/Info.plist').open('rb') as handle:
            info = plistlib.load(handle)
        self.assertEqual(info['RunnerRoot'], str(self.root))
        self.assertEqual(info['CFBundleIdentifier'], 'com.local-agent-runner.menubar')
        self.assertEqual(info['LSMinimumSystemVersion'], '13.0')

    def test_only_top_level_visual_files_are_copied_before_signing(self):
        for name in ('Status.png', 'Status@2x.png', 'Symbol.pdf', 'README.md',
                     'bridge.py', 'projects.json', '.secret.png', 'tests/fixture.png'):
            self.write('Resources/' + name)
        (self.source / 'Resources/linked.png').symlink_to(self.source / 'Resources/Status.png')
        _, signed = self.run_build()
        self.assertEqual(set(signed), {'bridge.py', 'Status.png', 'Status@2x.png', 'Symbol.pdf'})
        self.assertEqual((self.output / 'Contents/Resources/bridge.py').read_text(), '# bridge fixture')

    def test_app_sources_are_sorted_unique_and_separate_from_tests(self):
        for name in ('Application/AppDelegate.swift', 'Backend/Models.swift', 'State/Store.swift',
                     'Features/Jobs/JobsView.swift', 'Features/New/Screen.swift',
                     'tests/Check.swift', 'Features/Tests/Check.swift',
                     'Resources/Example.swift', 'Features/.cache/Generated.swift'):
            self.write(name)
        run, _ = self.run_build()
        commands = [call.args[0] for call in run.call_args_list]
        geometry_sources = [p for p in commands[0] if p.endswith('.swift')]
        self.assertEqual(geometry_sources, [str(self.source / 'Features/Panel/PanelGeometry.swift'),
                                           str(self.root / 'tests/check_panel_geometry.swift')])
        icon_sources = [p for p in commands[2] if p.endswith('.swift')]
        self.assertEqual(icon_sources, [str(self.source / 'Features/StatusIcon/RunnerIcon.swift'),
                                       str(self.root / 'tests/check_runner_icon.swift')])
        app_command = next(command for command in commands if '-parse-as-library' in command)
        app_sources = [p for p in app_command if p.endswith('.swift')]
        expected = ['App.swift', 'Application/AppDelegate.swift', 'Backend/Models.swift',
                    'Features/Jobs/JobsView.swift', 'Features/New/Screen.swift',
                    'Features/Panel/PanelGeometry.swift', 'Features/StatusIcon/RunnerIcon.swift', 'State/Store.swift']
        self.assertEqual(app_sources, [str(self.source / name) for name in expected])

    def test_existing_app_is_preserved(self):
        self.output.mkdir()
        marker = self.output / 'keep'
        marker.write_text('existing app')
        with self.assertRaises(FileExistsError):
            self.run_build()
        self.assertEqual(marker.read_text(), 'existing app')
        self.assertEqual(list(self.output.iterdir()), [marker])


if __name__ == '__main__':
    unittest.main()
