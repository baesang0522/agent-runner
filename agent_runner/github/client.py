"""GitHub CLI JSON 조회와 전체 페이지 읽기."""
import json

from agent_runner.runtime import system


def api(path):
    return json.loads(system.run('gh', 'api', path))


def pages(path):
    # gh --slurp preserves page boundaries; do not silently truncate work or events.
    return [item for page in json.loads(system.run('gh', 'api', '--paginate', '--slurp', path))
            for item in page]
