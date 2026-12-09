"""외부 명령, 전원과 프로세스 생존 확인."""
import ctypes
import errno
from datetime import datetime
from functools import lru_cache
import os
import re
import struct
import subprocess

from agent_runner.runtime.errors import GitHubConnectionError


def run(*args, cwd=None, env=None):
    if args[:1] == ('git',):
        # Project hooks run inside Codex, never in the host runner.
        args = ('git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false', *args[1:])
    try:
        result = subprocess.run(args, cwd=cwd, env=env, text=True, capture_output=True, timeout=120)
    except subprocess.TimeoutExpired as exc:
        if args[:2] == ('gh', 'api'):
            raise GitHubConnectionError('GitHub API 연결 요청 시간이 초과됐습니다.') from exc
        raise
    if result.returncode:
        detail = result.stderr.strip()
        transport = re.fullmatch(r'(?:Get|Head|Post) "https?://[^"]+": (.+)', detail)
        message = f'{args[0]} 실패 ({result.returncode}): {detail}'
        if args[:2] == ('gh', 'api') and transport and any(
                marker in transport[1].lower() for marker in (
                    'no route to host', 'network is unreachable', 'no such host',
                    'temporary failure in name resolution', 'connection refused',
                    'connection reset by peer', 'timeout', 'deadline exceeded')):
            raise GitHubConnectionError(message)
        raise RuntimeError(message)
    return result.stdout.strip()


def on_ac_power():
    return "Now drawing from 'AC Power'" in run('/usr/bin/pmset', '-g', 'batt')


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
