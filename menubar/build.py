"""추가 패키지 없이 Swift 메뉴바 앱을 빌드한다. 실행기·설정은 지정한 원본 경로를 사용한다."""
import argparse
from pathlib import Path
import os
import plistlib
import shutil
import subprocess
import tempfile


def main():
    source = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runner-root', type=Path, default=source.parent)
    parser.add_argument('--output', type=Path, default=source.parent / '.local/apps/Agent Runner.app')
    args = parser.parse_args()
    root, output = args.runner_root.resolve(), args.output.resolve()
    if not (root / 'runner.py').is_file():
        parser.error('--runner-root에 runner.py가 있어야 한다.')
    if output.suffix != '.app':
        parser.error('--output은 .app 경로여야 한다.')
    swift_sources = sorted([source / 'App.swift'] + [
        path for directory in ('Application', 'Backend', 'State', 'Features')
        for path in (source / directory).rglob('*.swift')
        if not any(part.startswith('.') or part.lower() == 'tests'
                   for part in path.relative_to(source).parts)
    ])
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temporary:
        bundle = Path(temporary) / output.name
        contents = bundle / 'Contents'
        binary, resources = contents / 'MacOS', contents / 'Resources'
        binary.mkdir(parents=True)
        resources.mkdir()
        geometry_check = Path(temporary) / 'check-panel-geometry'
        subprocess.run(['xcrun', 'swiftc', '-module-cache-path', str(Path(temporary) / 'ModuleCache'),
                        str(source / 'Features/Panel/PanelGeometry.swift'),
                        str(source.parent / 'tests/check_panel_geometry.swift'),
                        '-o', str(geometry_check)], check=True)
        subprocess.run([str(geometry_check)], check=True)
        icon_check = Path(temporary) / 'check-runner-icon'
        subprocess.run(['xcrun', 'swiftc', '-swift-version', '5',
                        '-module-cache-path', str(Path(temporary) / 'ModuleCache'),
                        str(source / 'Features/StatusIcon/RunnerIcon.swift'),
                        str(source.parent / 'tests/check_runner_icon.swift'),
                        '-o', str(icon_check)], check=True)
        subprocess.run([str(icon_check)], check=True)
        status_check = Path(temporary) / 'check-job-status'
        subprocess.run(['xcrun', 'swiftc', '-swift-version', '5',
                        '-module-cache-path', str(Path(temporary) / 'ModuleCache'),
                        str(source / 'Backend/Models.swift'), str(source / 'Features/Jobs/Formatting.swift'),
                        str(source.parent / 'tests/check_job_status.swift'),
                        '-o', str(status_check)], check=True)
        subprocess.run([str(status_check)], check=True)
        subprocess.run(['xcrun', 'swiftc', '-swift-version', '5', '-parse-as-library', '-O',
                        '-target', f'{os.uname().machine}-apple-macosx13.0',
                        '-module-cache-path', str(Path(temporary) / 'ModuleCache'),
                        *map(str, swift_sources),
                        '-o', str(binary / 'AgentRunner')], check=True)
        shutil.copyfile(source / 'bridge.py', resources / 'bridge.py')
        for path in sorted((source / 'Resources').glob('*')):
            if (path.is_file() and not path.is_symlink() and not path.name.startswith('.')
                    and path.suffix.lower() in {'.png', '.pdf'}):
                shutil.copyfile(path, resources / path.name)
        with (contents / 'Info.plist').open('wb') as handle:
            plistlib.dump({'CFBundleIdentifier': 'com.local-agent-runner.menubar',
                          'CFBundleName': 'Agent Runner', 'CFBundleExecutable': 'AgentRunner',
                          'CFBundlePackageType': 'APPL', 'CFBundleVersion': '1',
                          'CFBundleShortVersionString': '0.1', 'LSMinimumSystemVersion': '13.0',
                          'LSUIElement': True, 'LSMultipleInstancesProhibited': True,
                          'RunnerRoot': str(root), 'PythonExecutable': shutil.which('python3'),
                          'ExecutableSearchPath': os.environ['PATH']}, handle)
        subprocess.run(['codesign', '--force', '--sign', '-', str(bundle)], check=True)
        # Keep existing apps intact; callers choose a fresh build path while an app is running.
        if output.exists():
            raise FileExistsError(f'기존 앱은 보존했다. 새 --output 경로를 지정해 줘: {output}')
        bundle.rename(output)
    print(output)


if __name__ == '__main__':
    main()
