"""외부 명령, 전원과 프로세스 생존 확인."""
import ctypes
import errno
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


def pid_alive(pid, started_at=None, *, group=True):
    if not pid:
        return False
    if started_at is not None:
        try:
            current = process_started_at(pid)
        except PermissionError:
            return True
        if current is not None:
            return current == started_at
        if not group:
            return False
        # A Codex session can have children after its leader exits. Recheck the leader
        # after probing the group so a PID reused during the probe cannot match.
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        try:
            current = process_started_at(pid)
        except PermissionError:
            return True
        return current is None or current == started_at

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
        # Finished legacy records cannot identify a process. Their old PIDs are history.
        if record.get('finished_at') and record.get('status') in ('blocked', 'done'):
            return False
        return pid_alive(pid, group=field == 'codex_pid')
    started_at = record[start_field]
    return started_at is not None and pid_alive(pid, started_at, group=field == 'codex_pid')
