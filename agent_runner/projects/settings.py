"""프로젝트 사이에 공유하는 settings.json과 역할별 모델 선택."""
from contextlib import contextmanager
import json
import re
import subprocess

from agent_runner.runtime import state as storage, system


EFFORTS = ('minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra')
MODEL_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}')


def read(root):
    path = root / 'settings.json'
    return json.loads(path.read_text()) if path.exists() else {}


def allow_battery(root):
    return read(root).get('allow_battery') is True


def can_start_work(root):
    try:
        if system.on_ac_power():
            return True
        return allow_battery(root) and system.battery_above_reserve()
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        # An unavailable reading must not unwind the scheduler and terminate active workers.
        return False


@contextmanager
def edit(root):
    with storage.locked(root / 'settings'):
        config = read(root)
        yield config
        storage.save(root / 'settings.json', config)


def role_model(models, role):
    if role not in ('coder', 'reviewer') or not isinstance(models, dict):
        raise ValueError('Coder·Reviewer 역할별 모델 설정이 필요해.')
    model = models.get(role, '')
    if not isinstance(model, str) or (model and not MODEL_ID.fullmatch(model)):
        raise ValueError(f'{role} 모델 ID는 영문·숫자로 시작하는 128자 이내 영문·숫자·마침표·밑줄·하이픈이어야 해.')
    return model


def coder_effort(config):
    value = config.get('coder_effort', '')
    if value not in ('', *EFFORTS):
        raise ValueError('지원하는 Coder 추론 강도를 선택해 줘.')
    return value


def save_models(root, coder, reviewer, effort=None):
    models = {'coder': coder, 'reviewer': reviewer}
    for role in models:
        role_model(models, role)
    with edit(root) as config:
        config['role_models'] = models
        if effort is not None:
            config['coder_effort'] = coder_effort({'coder_effort': effort})
    return models
