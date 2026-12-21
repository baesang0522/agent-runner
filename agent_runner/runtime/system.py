"""외부 명령, 전원과 프로세스 생존 확인."""
import ctypes
import errno
import json
from datetime import datetime
from functools import lru_cache
import os
import re
import struct
import subprocess
import time

from agent_runner.runtime.errors import Blocked, GitHubConnectionError


def run(*args, cwd=None, env=None):
    gh_query = args[:3] in (('gh', 'pr', 'view'), ('gh', 'pr', 'checks'))
    if args[:2] == ('gh', 'api'):
        # The runner's GraphQL calls explicitly carry read-only queries.
        gh_query = (any(arg.startswith('query=query') for arg in args[3:])
                    if args[2:3] == ('graphql',)
                    else all(arg in ('--paginate', '--slurp') for arg in args[2:-1]))
    git_remote = args[:2] in (('git', 'fetch'), ('git', 'ls-remote'), ('git', 'push'))
    remote = args[:1] == ('gh',) or git_remote
    if args[:1] == ('git',):
        # Project hooks run inside Codex, never in the host runner.
        args = ('git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false', *args[1:])
    delays = (0, 1, 2) if gh_query else (0,)
    for delay in delays:
        if delay:
            time.sleep(delay)
        try:
            return _run_once(args, cwd, env, remote)
        except GitHubConnectionError:
            if delay == delays[-1]:
                raise
        except RuntimeError as exc:
            if remote and re.search(r'(?i)\b(?:HTTP|requested URL returned error:) [1-5]\d{2}\b', str(exc)):
                exc.github_response = True
            raise


def _run_once(args, cwd, env, remote):
    try:
        result = subprocess.run(args, cwd=cwd, env=env, text=True, capture_output=True, timeout=120)
    except subprocess.TimeoutExpired as exc:
        if remote:
            raise GitHubConnectionError(f'{args[0]} GitHub 요청 시간이 초과됐습니다.') from exc
        raise
    if result.returncode:
        detail = result.stderr.strip()
        message = f'{args[0]} 실패 ({result.returncode}): {detail}'
        if remote:
            if re.search(r'(?i)HTTP (?:401|403)\b|not logged into|run gh auth login|resource not accessible|'
                         r'authentication failed|could not read username|permission .*denied|'
                         r'requested URL returned error: (?:401|403)\b', detail):
                raise Blocked('permission', message)
            transport = re.search(r'(?:Get|Head|Post|Put|Patch|Delete) "https?://[^"]+": (.+)', detail)
            gh_connection = args[0] == 'gh' and transport and (transport[1] == 'EOF' or any(
                marker in transport[1].lower() for marker in (
                    'no route to host', 'network is unreachable', 'no such host',
                    'temporary failure in name resolution', 'server misbehaving', 'connection refused',
                    'connection reset by peer', 'timeout', 'deadline exceeded', 'unexpected eof')))
            git_connection = args[0] == 'git' and any(marker in detail.lower() for marker in (
                'could not resolve host:', 'failed to connect to github.com', 'connection timed out',
                'recv failure: connection reset by peer', 'operation timed out', 'unexpected disconnect',
                'remote end hung up unexpectedly', 'rpc failed; curl 92'))
            if (re.search(r'(?m)^error connecting to \S+\s*$', detail)
                    or gh_connection or git_connection):
                raise GitHubConnectionError(message)
        if args[:3] == ('gh', 'pr', 'checks') and '--json' in args and result.returncode in (1, 8):
            # gh returns 8 for pending and can return 1 for failed checks or an empty rollup.
            if re.fullmatch(r'no (required )?checks (reported|found).*', detail or result.stdout.strip(), re.I):
                return '[]'
            if result.returncode == 8 and not detail and result.stdout.strip() == '[]':
                return '[]'
            if not detail and result.stdout.strip():
                rows = json.loads(result.stdout)
                expected = ('pending', 'running', 'queued', 'waiting', 'in_progress') if result.returncode == 8 else ('fail', 'cancel')
                if isinstance(rows, list) and any(row.get('bucket') in expected for row in rows):
                    return result.stdout.strip()
        raise RuntimeError(message)
    return result.stdout.strip()


def on_ac_power():
    return "Now drawing from 'AC Power'" in run('/usr/bin/pmset', '-g', 'batt')


def battery_above_reserve():
    level = re.search(r'InternalBattery[^\n]*?\b(\d{1,3})%', run('/usr/bin/pmset', '-g', 'batt'))
    return bool(level and 20 < int(level[1]) <= 100)


# macOS proc_bsdinfo from <sys/proc_info.h> ends in two uint64_t start time fields.
_PROC_BSD_INFO = struct.Struct('@12I16s32s6IQQ')
_PROC_PIDTBSDINFO = 3


@lru_cache(maxsize=1)
def _proc_pidinfo():
    query = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True).proc_pidinfo
    query.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int)
    query.restype = ctypes.c_int
    return query


def process_started_at(pid):
    buffer = ctypes.create_string_buffer(_PROC_BSD_INFO.size)
    ctypes.set_errno(0)
    size = _proc_pidinfo()(pid, _PROC_PIDTBSDINFO, 0, buffer, len(buffer))
    if size == len(buffer):
        seconds, microseconds = _PROC_BSD_INFO.unpack(buffer)[-2:]
        return seconds * 1_000_000 + microseconds
    code = ctypes.get_errno()
    if not size and code == errno.ESRCH:
        return None
    raise OSError(code or errno.EIO, '프로세스 시작 시각을 조회할 수 없다.')


def process_record(pid, field):
    return {field: pid, f'{field}_started_at': process_started_at(pid)}


def pid_alive(pid, started_at=None, *, group=True, latest_start=None):
    if not pid:
        return False
    if started_at is not None or latest_start is not None:
        try:
            current = process_started_at(pid)
            if current is None and group:
                # A Codex group can outlive its leader. A reused PID that appears
                # during the group check still has to match its start time.
                os.killpg(pid, 0)
                current = process_started_at(pid)
                if current is None:
                    return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        if started_at is not None:
            return current == started_at
        return current is not None and current <= latest_start

    # Legacy live records lack a start time. Keep the existing conservative probe.
    for probe in ((os.killpg, os.kill) if group else (os.kill,)):
        try:
            probe(pid, 0)
        except ProcessLookupError:
            continue
        except PermissionError:
            return True
        else:
            return True
    return False


def recorded_pid_alive(record, field):
    pid = record.get(field)
    if not pid:
        return False
    start_field = f'{field}_started_at'
    if start_field not in record:
        finished = record.get('finished_at')
        if finished and record.get('status') in ('blocked', 'done'):
            # A legacy process could still be active, but cannot have started after its record ended.
            finished = round(datetime.fromisoformat(finished).timestamp() * 1_000_000)
            return pid_alive(pid, group=field == 'codex_pid', latest_start=finished)
        return pid_alive(pid, group=field == 'codex_pid')
    started_at = record[start_field]
    if started_at is None:
        # The leader can exit before capture. Only its leaderless group is still relevant.
        return field == 'codex_pid' and pid_alive(pid, latest_start=0)
    return pid_alive(pid, started_at, group=field == 'codex_pid')
