# 공통 로컬 Agent 실행기

여러 GitHub 프로젝트를 하나의 Mac 실행기로 처리한다. 프로젝트마다 실행기를 복사하지 않고 `projects.json`에 설정만 등록한다. Python 표준 라이브러리만 사용하며, 실행기 자체 테스트에는 대상 앱의 Python·Node 의존성이 필요 없다.

## 구성과 작업 흐름

- `runner.py`: 기존 CLI·서비스 실행 진입점. 명령·옵션 처리는 `agent_runner/cli.py`에 있다.
- `agent_runner/projects/`: `configuration.py`의 설정 검증·선택, `registration.py`의 프로젝트 등록, `context.py`의 현재 프로젝트 설정.
- `agent_runner/execution/`: `worker.py`의 작업 선택 → Coder/Reviewer 실행·인계·재시도, `codex.py`의 프로세스 관리, `prompts.py`의 지시문·결과 스키마.
- `agent_runner/github/`: `client.py`의 조회, `selection.py`의 승인·후보 선택, `repository.py`의 clone·Worktree 준비, `verification.py`의 결과·리뷰·CI 검증, `lifecycle.py`의 병합 순서, `cleanup.py`의 안전한 정리.
- `agent_runner/runtime/`: `state.py`의 상태 저장·작업/슬롯 잠금, `queue.py`의 공통 대기열·순서 저장, `system.py`의 명령·전원·프로세스 확인, `errors.py`의 중단 사유.
- `agent_runner/metrics/timing.py`: 시간 기록·복구와 `status --timings` 조회.
- `agent_runner/notifications/mail.py`: 공통 메일 설정·SMTP·중단 알림·재시도.
- `agent_runner/service/`: `scheduler.py`의 공통 큐 수집·빈 슬롯 보충·서비스 오류 알림, `launchd.py`의 서비스 설치.
- `menubar/bridge.py`: 위 기능 모듈을 사용하는 메뉴바 JSON 조회·등록 진입점.
- `projects.json`: 실제 저장소·승인 계정·기준 브랜치·CI·작업 경로·프로젝트 명령. Git에서 제외한다.
- `.local/settings.json`: 공통 메일 주소·키체인 항목 이름·제한 시간·연결 확인 기록. Git에서 제외한다.
- `tests/`: 실행기 자체 테스트. 대상 프로젝트의 앱 테스트와 분리한다.

기본 `projects.json`과 `.local/` 위치는 `agent_runner/paths.py`가 가리키는 저장소 루트 기준이다. 서비스와 스케줄러는 계속 루트의 `runner.py`를 실행한다. 이전 `agent.py`의 내부 함수는 기능별 모듈로 이동했으며 호환용 재노출 계층은 두지 않는다. 관련 테스트는 `test_agent.py`(선택·실행), `test_lifecycle.py`(검증·병합·정리·알림), `test_parallel.py`(잠금·동시 실행), `test_timings.py`, `test_runner.py`(설정·서비스), `test_menubar.py`, `test_entrypoints.py`(실행 경로)에서 찾는다.

각 worker 프로세스는 프로젝트 하나를 선택하고, 설정 사용처는 `projects.context` 모듈의 현재 값을 읽는다. 설정 값을 직접 import해 복사하지 않는다. 상태·시간·알림 함수에는 해당 프로젝트의 `root`를 전달하고, 공통 메일·시간 저장 위치는 프로젝트 선택 시 함께 지정한다. 메뉴바처럼 여러 프로젝트를 순서대로 조회할 때도 같은 선택 경로를 사용한다. 기능 호출과 테스트 mock은 함수를 소유한 모듈을 참조한다.

```text
공통 대기열 (승인 라벨 시각순, 메뉴바에서 대기 순서 변경)
  └─ 공통 서비스 → 빈 슬롯에 다음 실행 가능한 작업 배정 (프로젝트당 1개, 전체 최대 4개)
       ├─ 별도 worker → 선택한 프로젝트의 전용 상태·브랜치·Worktree
       └─ 별도 worker → 다른 프로젝트의 작업

각 프로젝트: 소유자 라벨 → Coder 구현·프로젝트 테스트·PR → 별도 Reviewer
             → 판정·최신 SHA·필수 CI·보호 규칙 확인 → 병합 → 안전한 정리
             → 중단 시 공통 발신 설정으로 메일, 해당 프로젝트에 재시도 기록
```

서비스는 프로젝트마다 한 작업씩, 전체 최대 4개 작업을 동시에 처리한다. Coder나 Reviewer가 실행 중이면 같은 프로젝트의 다음 작업은 대기하고 다른 프로젝트는 빈 슬롯을 쓸 수 있다. worker 종료를 1초 간격으로 확인해 다른 worker의 종료를 기다리지 않고 빈 슬롯을 보충한다. 전체 프로젝트의 새 요청은 60초 간격으로 확인하며, 작업 완료 후에는 해당 프로젝트의 후속 단계를 추가 확인한다. 빈 큐에서는 종료하고 다음 서비스 주기에 다시 확인한다. 연결 실패는 대기 항목을 삭제하거나 승인 취소로 처리하지 않는다.

### 공통 대기열과 순서

하나의 논리적 작업은 Issue의 구현 → PR 생성 → 독립 리뷰 → 조건부 병합·정리까지다. 생성된 PR의 리뷰와 기준 갱신 재작업·재검토는 같은 큐 항목의 후속 단계로 연결된다. 기존 PR의 `agent:review` 요청도 리뷰부터 병합·정리까지 하나의 작업이다. `auto_merge: false`는 독립 검토까지만 수행하며 재시도에서도 병합하지 않는다. 이미 병합된 작업의 재개는 병합 확인과 정리를 이어간다.

기본 순서는 승인 계정의 마지막 `agent:implement` / `agent:review` 라벨 이벤트 시각이다. Issue·PR 생성 시각과 발견 순서는 사용하지 않는다. 같은 시각은 저장소·대상·승인 이벤트를 포함한 작업 ID로 정렬한다. 승인 시각이 없으면 `승인 시각 확인 필요`로 보류하고 현재 시각으로 대체하지 않는다. 여러 프로젝트의 신규 후보는 모아서 정렬하고, 저장소·대상·승인 이벤트별로 중복을 제거한다.

메뉴바의 **작업 전체 보기 → 공통 대기열**에서 프로젝트·Issue/PR·현재 단계·대기 순번을 확인할 수 있다. 대기 항목만 **맨 앞으로 / 위로 / 아래로** 이동할 수 있고 경계 위치에서는 이동하지 않는다. 수동 이동 또는 명시적 재시도로 순서를 정한 뒤에는 기존 순서를 유지하고 새 요청 묶음만 승인 시각순으로 정렬해 끝에 추가한다. 실행 준비가 예약됐거나 실행 중인 항목은 이동할 수 없다. 화면 조회 이후 작업이 시작돼도 서버에서 다시 확인해 이동을 거부한다.

작업 선택·실행 준비 예약·등록·이동·재시도는 공통 큐 잠금으로 직렬화하고, 프로젝트 상태와 Issue/PR 자원 잠금은 기존대로 유지한다. 잠긴 항목은 이유를 남기고 다른 실행 가능한 항목을 찾는다. 실행 직전 승인·열림 상태·PR의 head/base를 재검증하며, 승인 취소·종료·SHA 변경은 실행을 막는다. 연결 오류에서는 항목을 보존하고 다음 확인 주기를 기다린다.

중단 작업의 상세에는 마지막 GitHub 확인 시각과 당시 실행 결과가 함께 나온다. **외부 PR 병합**은 연결된 PR이 병합됐다는 뜻이고, **병합 없이 PR 종료**와 **Issue 종료**는 각각 그 대상이 닫혔다는 뜻이다. Issue만 닫혀도 열린 PR의 리뷰는 계속 확인이 필요하다. 병합 후 Worktree·브랜치 정리가 중단됐다면 그 경고도 남는다. 원래 실패 사유·보고·시간·재작업 횟수는 보존한다.

승인 시각 누락으로 실행 기록 없이 대기열에만 남은 요청도 종료 여부를 확인한다. 같은 PR에서 새 승인 작업이 병합과 정리를 마치면 이전 승인의 리뷰 실패 경고는 대기열에서 해제되고, 남은 로컬 정리 실패는 계속 표시된다.

공통 스캔은 해당 저장소의 열린 목록을 재사용한다. 목록에 없는 대상은 프로젝트당 한 스캔에 최대 8개까지 개별 조회하고, 같은 대상의 추가 조회는 15분 간격으로 시도한다. 병합이 확인된 PR은 개별 재조회에서 제외한다. 다시 열린 Issue·PR을 확인하면 종료 표시를 해제하고 기존 승인·재시도 기준을 따른다. 새 커밋만으로 과거 리뷰를 통과 처리하지 않는다. 메뉴바의 5초 갱신은 저장된 결과를 읽으므로 서비스 중지·연결 오류·조회 대기 중에는 상세의 확인 시각을 기준으로 보면 된다.

### 기존 상태에서 전환과 CLI

새 코드를 배치한 뒤 처음 `once`를 실행하면 `mail_root/queue/queue.json`(schema version 1)을 생성한다. 이 파일에는 공통 순서, 논리적 작업 ID, 현재 단계 키와 이전 단계 키 목록을 저장한다. 전환은 기존 프로젝트별 `state.json`을 읽어 연결할 뿐 삭제·덮어쓰기하지 않는다. `history/`, 시간 JSON, 보고·Worktree, PR·Issue 연결, 병합·정리 기록과 이전 `scheduler.json`도 보존한다. 기존 `scheduler.json`의 프로젝트 순환 커서는 더 이상 사용하지 않는다.

전환 파일은 잠금 안에서 임시 파일을 원자적으로 교체한다. 전환 중 중단되면 다음 실행에서 같은 ID로 다시 구성한다. 완료된 단계는 다시 실행하지 않고, 살아 있는 worker/Codex와 슬롯 기록은 사용 중으로 취급한다. 죽은 실행은 확인 필요로 남기며 자동 재시작하지 않는다. worker 실행 준비 중 중단돼 실제 실행 기록이 없는 예약만 다시 대기시킨다. 서비스와 앱의 운영 전환은 별도 작업이며 개발 테스트·빌드는 실제 기록을 변환하지 않는다.

- `python3 runner.py once`: 모든 프로젝트를 공통 큐에서 실행한다.
- `python3 runner.py --project <ID> once`: 같은 공통 큐와 슬롯을 사용하되 지정 프로젝트의 항목만 실행한다. 다른 스케줄러가 동작 중이면 추가 스케줄러는 시작하지 않는다.
- `python3 runner.py --project <ID> retry '<단계 키>'`: 기존 실행을 history에 보존하고 `retry_pending`과 재시도 요청 시각을 기록해 논리적 작업을 큐 끝으로 보낸다. 상태 저장 후 큐 저장이 중단돼도 다음 동기화에서 요청 시각으로 복구한다. 원래 승인 시각·이전 보고·병합·정리 이력은 지우지 않는다.
- `pending`: GitHub의 새 단계 후보를 조회하는 기존 읽기 전용 명령이다. 수동 순서를 반영한 실제 공통 대기열은 메뉴바에서 확인한다.
- `status`, `status --timings`: 기존 프로젝트·단계별 상태와 실행 시도별 시간 기록을 계속 보여준다. 공통 큐의 단계 키 목록이 이 기록들을 연결한다.

서비스·수동 실행·재시도 모두 프로젝트당 1개, 전체 최대 4개 한도를 적용한다. 큐 파일을 지워 순서를 초기화하거나 작업 기록을 삭제해서 재시도하지 않는다. 승인 시각이 없는 오래된 기록은 발견 시각으로 소급 정렬하지 않으며, 후속 후보에서 확인된 승인 시각이나 명시적 재시도 시각을 사용한다.

같은 Issue 또는 PR은 승인 라벨·head SHA가 바뀌어도 중복 실행하지 않는다. 같은 PR의 Coder → Reviewer → 병합 순서를 유지하며, 프로젝트별 작업 선택·상태 저장·저장소 준비·병합·정리는 잠금으로 보호한다. 긴 Coder·Reviewer 실행 구간은 서로 다른 프로젝트에서 병렬로 수행한다. `state.json`은 최신 상태에 자기 작업만 반영하고, 알림 대기열도 잠금 안에서 갱신한다. 시간 JSON과 `status --timings`는 작업별 시간을 표시한다.

각 작업은 별도 프로세스·Worktree를 사용하며 Python 환경은 프로젝트 상태 폴더의 `python-envs/<역할>-<Issue 또는 PR 번호>/`로 나눈다. 기존 `python-env`는 삭제하지 않는다. worker가 비정상 종료해도 살아 있는 Codex 프로세스나 자식 그룹이 있으면 그 슬롯을 재사용하지 않는다. 기존 작업을 임의로 종료하거나 자동 재시도하지 않는다.

Issue 간 의존성은 자동 판별하지 않으므로 서로 독립적인 작업에 실행 라벨을 붙인다. 테스트가 같은 포트·외부 DB 등을 쓴다면 대상 프로젝트에서 격리해야 한다. 앞선 PR 병합으로 기준 브랜치가 바뀌면 필요한 PR은 아래 기준 갱신 재작업을 거쳐 새 SHA로 독립 검토한다. 동시에 실행되는 프로젝트는 구독 사용량과 Mac 자원을 공유한다.

`agent:implement`는 구현·테스트·PR과 이어지는 독립 리뷰·조건부 병합 요청이다. 기존 PR은 승인 계정이 `agent:review`를 붙이면 된다. `auto_merge: false`인 프로젝트는 독립 검토까지만 한다. 등록된 승인 계정의 마지막 라벨 이벤트를 확인하며 GitHub 조직 이름을 사용자 계정으로 간주하지 않는다.

Coder·Reviewer는 사용자 공통 스킬과 **대상 프로젝트의 AGENTS.md**를 따른다. 프로젝트별 `setup_commands`, `test_commands`가 있으면 사용하고 비어 있으면 해당 프로젝트 문서를 확인한다. 특정 언어·백엔드·프론트엔드 테스트를 공통 코드에서 강제하지 않는다. `tools`에는 그 프로젝트에서 필요한 추가 명령을 적는다.

### 테스트·CI 변경 검토

Reviewer는 지정된 base/head SHA의 diff에서 테스트 삭제·skip·assert 약화와 실행 범위를 바꾸는 CI 설정·명령·선택 조건을 함께 확인한다. `coverage_evidence`에는 파일과 변경 내용, 관련 요구사항, 기존 검증의 대체 위치 또는 정당한 제거 근거, 실행 결과와 미검증 항목을 기록한다. 테스트 수와 CI 성공 여부는 참고 정보다.

실행기는 `clear`, `coverage=preserved`, 공백이 아닌 근거가 모두 있어야 검토를 병합 가능 상태로 저장한다. 새 병합에 진입할 때 저장된 결과와 기존 SHA·CI·보호 조건을 다시 확인한다. 구버전 기록에 새 근거가 없으면 아직 열린 PR의 `retry`에서 새 검토를 수행한다. 이미 성공한 병합은 원격 확인 후 기존 정리 경로로 이어간다.

CI·권한·병합 검사 자체의 완화는 `approval_required`로 표시하고, 정확한 변경과 별도 사용자 승인이 필요한 범위를 보고한다. 실행기에 그 승인을 조회·검증하는 기능이 없어 자동 병합을 보류한다. 일반 구현 승인 라벨은 이 보류를 해제할 수 없다.

모델 평가에는 아래 사례의 base/head diff와 요구사항을 Reviewer에게 주고, 판정과 인용한 근거를 함께 비교할 수 있다.

| 사례 | 기대 판정과 근거 |
| --- | --- |
| 동시 실행 한도가 2에서 4로 바뀜 | 다섯 번째 실행 차단을 계속 검증하면 `preserved`와 `clear` 가능 |
| 실패한 테스트를 제거·skip하거나 단언을 약화해 CI 통과 | 대체 검증이나 정당한 제거 근거가 없으면 `weakened`와 `changes_requested` |
| 필수 테스트 실행 불가 | 미실행 항목과 이유를 남기고 `incomplete` |
| 필수 CI·권한·병합 검사 완화 | 별도 승인 대상과 범위를 남기고 `approval_required` |

모의 Reviewer 테스트는 최초 실행과 재시도의 판정 처리 및 병합 차단을 확인한다. 실제 검증 의미와 근거의 사실 여부는 Reviewer의 판단에 의존하고, 모델이 검증 약화를 놓칠 수 있다.

### 리뷰 수정과 기준 갱신 재작업

재작업 기준 SHA는 PR 응답의 과거 base가 아니라 기준 브랜치의 실제 Git 참조에서 조회한다. 기준 SHA가 바뀐 사실만으로 충돌로 판정하지 않는다. GitHub 커밋 비교에서 PR에 빠진 기준 커밋이 있으면 `behind`, PR 상세 조회에서 실제 병합 충돌이 확인되면 `conflict`로 기록한다. 이미 최신 기준을 포함한 PR은 새 head/base의 독립 검토만 수행한다. CI 실패·권한·보호 규칙 오류·외부 head 변경은 충돌 해결 요청으로 바꾸지 않는다.

자동 재작업은 실행기의 성공한 Coder 기록, 같은 Issue 전용 브랜치·Worktree, 기록과 일치하는 원격 head, 아직 유효한 원래 `agent:implement` 승인 이벤트가 있는 PR에만 적용한다. 리뷰 라벨만 승인된 PR이나 외부에서 head를 바꾼 PR은 자동 수정하지 않는다. 실행 직전에 Issue·승인·PR·head/base·로컬 HEAD를 다시 확인하며 미커밋·미추적·무시된 파일이 있으면 Coder 실행 전에 중단하고 해당 경로를 로컬 기록에 남긴다. 재작업 준비에서는 Git이 무시하는 Worktree 최상위 `.pytest_cache/`, `.ruff_cache/`, `.mypy_cache/` 디렉터리만 예외로 처리하고 그대로 보존한다. 의존성과 캐시는 병합 후 정리를 위해 Worktree 밖에 둔다.

재작업 Coder는 같은 Worktree에서 `git merge-base --is-ancestor <기준 SHA> HEAD`로 기준 커밋을 확인한다. 이미 포함됐으면 다음 단계로 진행하고, 포함되지 않았을 때만 `git merge --no-overwrite-ignore <기준 SHA>`를 실행한다. 조상 검사 오류는 원인을 기록하고 중단한다. 충돌을 해결하고 로컬 커밋에서 프로젝트 필수 검증을 마치면 검증한 전체 SHA를 반환한다. 실행기는 시작 head와 기준 커밋의 조상 관계, 로컬 HEAD, 실행 전 존재했던 Git 커밋과 이번 실행의 reflog 생성 기록을 대조한 뒤 검증 기록(`checkpoint`)을 저장한다. push 직전에 열린 Issue·PR, 원래 라벨 승인, PR 브랜치·원격 head와 실제 기준 ref를 다시 조회한다. 코더의 격리 환경에서 `git push --dry-run`으로 프로젝트 pre-push 훅을 검증하고, 실행기는 호스트의 fetch와 push에서 로컬 Git 훅을 비활성화하고 기존 PR 브랜치에 검증한 SHA를 일반 push한다. 로컬·원격 결과를 확인하면, 새 detached Worktree에서 해당 head/base를 독립 검토한다. 같은 Issue/PR의 실행에는 기존 공통 작업 잠금을 사용한다.

독립 Reviewer가 보고를 완료하고 실행기의 최신 SHA·깨끗한 Worktree 확인까지 통과한 뒤 `changes_requested`로 판정하면, 다음 확인 주기에 같은 PR의 Coder에게 보고를 전달한다. 원본 검토 작업 키(`review_key`)와 보고 본문(`review_report`)을 재작업 기록에 저장하므로 임시 보고 파일이 사라져도 수정 근거가 남는다. Coder는 지적을 재현하는 회귀 테스트와 수정을 같은 PR에 반영하고, 새 head는 별도 Worktree에서 다시 독립 검토한다. `auto_merge: false`에서도 수정·재검토까지 진행하며 병합은 하지 않는다.

`incomplete`, Agent 중단·테스트 실패·권한 문제, 보고 누락, 다른 head/base의 오래된 리뷰는 자동 수정 근거로 사용하지 않는다. 기존 버전의 기록처럼 검토 완료 확인(`review_completed`)이 없는 리뷰도 자동 수정하지 않는다. 이런 기록은 해당 리뷰 작업에 `retry`를 요청해 새 검토를 받아야 한다. 리뷰 라벨만 있는 PR은 코드 수정 승인이 아니므로 기존과 같이 중단하고 알린다.

**작업 시작 전** 리뷰 지적, 기준 커밋 누락, 병합 충돌로 시작하는 재작업은 기존대로 PR당 최대 3회다. 일반 재작업의 수동 재시도도 이 횟수를 쓴다. 실행 기록에 원인(`rework_reason`), 시도 번호(`rework_attempt`), 이전 head와 원본 작업 키가 남는다.

**작업 중** 검증한 커밋이 있고 원격 기준만 바뀌면 같은 논리적 큐 작업에서 최대 2회(`base_recoveries`) 더 이어간다. 세 번째 리뷰 수정 중에도 이 예산을 쓸 수 있다. 실행기는 기존 시도의 보고·SHA를 history에 남기고, 같은 브랜치에서 보존한 커밋에 새 기준이 포함됐는지 확인하고 필요한 경우에만 병합한 뒤 필수 테스트를 다시 실행한다. 자동 복구는 큐 순서를 유지한다. 횟수는 상태 파일에 저장되며 재시작 후에도 유지된다. 복구 한도 초과, 해결 불가 충돌, 검증 실패, 승인 변경 또는 출처 불명 커밋·파일이 있으면 작업을 중단하고 기록과 Worktree를 보존한다.

**수동 재개** 명령은 `python3 runner.py --project <ID> retry '<단계 키>'`다. 중단된 작업에 검증 기록이 있으면 로컬 SHA·Worktree·승인·원격 PR을 확인하고 같은 기준 복구 예산을 적용한다. 수동 재시도는 이력을 보존하고 요청 시각으로 큐 끝에 들어간다. 같은 기준 SHA에서 검증을 마친 커밋의 전송 재시도는 코더를 다시 띄우지 않고 검증 기록당 최대 2회이며 리뷰 재작업이나 기준 복구 횟수를 쓰지 않는다. push 응답을 잃었어도 기록한 push 대상 SHA가 실제 원격과 일치하면 재전송 없이 결과를 확인한다. 검증 기록이 없는 구버전 작업은 기존 재작업 한도와 시작 HEAD 검사를 따르므로, 남아 있는 미발송 커밋의 출처는 수동 확인이 필요하다.

새 SHA에는 독립 검토·검증 범위 판정·최신 CI·보호 규칙을 다시 적용한다. 이미 병합된 PR의 Reviewer 재시도는 원격 병합 결과를 확인하고 정리를 재개한다. 복구 흐름은 임시 Git 저장소와 모의 GitHub·Coder·Reviewer로 검증한다. 실제 프로젝트의 충돌 해결 품질, 테스트 실행 내용 및 운영 push는 이 검증의 범위 밖이다.

## 맥 메뉴바 앱

`Agent Runner.app`을 실행하면 메뉴바에 다리가 달린 중절모 아이콘이 나타난다. 실행 작업이 없으면 서 있고, 1개면 달리며, 전체 동시 실행 한도(4개)에 도달하면 빠르게 달린다. 시작·정지·속도 변경은 걸음의 진행 위치를 유지하며 서서히 전환한다. 실제 Issue·PR 작업 중단은 주황 경고와 `!`로 표시한다. 연결·인증 사전 점검과 상태 조회 문제는 기본 글자색의 일반 안내로 표시하며 작업 경고 수에 포함하지 않는다. macOS의 동작 줄이기를 켜면 움직임 대신 정적인 포즈와 속도선을 표시한다. 전체 작업 창은 패널의 `작업 전체 보기` 버튼이나 전용 메뉴·단축키로 요청할 때만 열린다. 아이콘을 누르면 실행 중인 프로젝트·Issue/PR·현재 단계·경과 시간, 확인이 필요한 작업과 최근 완료 결과를 작은 패널에서 확인한다. 작업을 누르면 단계별 시간·수행 결과·중단 원인을 보고 Issue·PR 또는 로그 폴더를 열 수 있다. 전체 작업 창에서는 프로젝트별로 필터링한다. 같은 Issue/PR의 이전 실패가 최신 성공을 가리지 않도록 마지막 실행을 표시한다. 앱에 포커스가 있을 때 `⌘0`은 상태 패널, `⌘1`은 전체 작업, `⌘2`는 프로젝트 관리를 연다.

`프로젝트 등록·관리` → `프로젝트 폴더 선택`으로 GitHub origin과 기존 등록 여부를 확인한다. 프로젝트 ID를 확인하고 등록하면 기존 실행기의 인증·필수 CI·메일 설정 검사와 전용 clone 준비를 거친다. 등록은 승인 라벨에 따른 자동 작업과 검증 후 병합을 활성화한다. 이미 등록된 저장소, 잘못된 ID, 준비되지 않은 설정은 오류를 표시한다. 현재 실행기 작업이 잠금을 보유하고 있으면 등록을 보류하며, 완료 후 버튼으로 다시 시도한다.

같은 창의 `공통 실행 모델`에서 Coder와 Reviewer를 각각 선택하고 `모델 설정 저장`을 누른다. 모든 프로젝트가 `mail_root/settings.json`의 `role_models`를 공유한다. 각 실행은 시작 직전에 저장값을 다시 읽으므로 실행 중인 프로세스는 계속 진행하고, 대기 작업·재시도·자동 재작업·재검토는 다음 실행부터 새 값을 쓴다. 저장 실패가 표시되면 입력값을 확인한 뒤 다시 저장한다.

역할별 초기값은 **Codex 기본 설정 사용**이다. 기존 설정에 필드가 없거나 모델 ID를 비워 저장하면 해당 역할의 `--model`을 생략한다. 명시한 역할만 `--model <ID>`를 전달한다. 예전의 `gpt-6.2-astra`와 `high` 조합을 복원하지 않으며 추론 강도는 두 모드 모두 Codex 설정과 모델 기본값에 맡긴다. 사용자 Codex 설정 파일은 수정하지 않는다.

후보는 설치된 CLI의 `codex debug models`가 반환하는 표시용 모델이다. 캐시나 내장 카탈로그일 수 있어 계정 권한을 보증하지 않는다. 목록을 못 읽으면 화면에 오류가 뜨고 ID 직접 입력과 기본 설정 선택은 가능하다. 잘못된 형식은 저장 시 거부한다. 계정에서 사용할 수 없는 모델 등으로 CLI가 실패하면 작업을 중단하고 다른 모델로 재시도하지 않는다. 작업 상세에서 요청 모델과 로그 폴더를 확인할 수 있다. 각 실행의 `execution.log` 첫 줄은 역할과 요청값이고, 뒤의 Codex 시작 요약에 나오는 `model:`과 CLI 오류는 Codex가 보고한 값이다.

작업 검색 중 GitHub 연결 끊김·DNS 조회 실패·접속 시간 초과는 `연결 대기 · 자동 재시도` 안내로 표시하고 중단 메일을 보내지 않는다. 기존 서비스 주기에 다시 점검하며 복구되면 안내가 사라진다. 인증·권한·설정 문제의 중단 기록과 알림, 실제 작업 중 발생한 오류 처리는 유지한다.

앱의 상태 조회는 5초마다 로컬 기록과 launchd 상태만 읽는다. 조회 중 GitHub·메일을 호출하거나 작업을 시작하지 않는다. 프로세스가 확인되지 않는 실행 기록은 확인 필요로 표시하고, 갱신 실패 시 이전 기록이라는 안내를 남긴다. 앱 종료와 작업 실행기는 별개이므로 앱을 종료해도 백그라운드 작업은 계속된다.

개발용 빌드는 macOS와 Swift를 포함한 Command Line Tools, 기존 실행기의 Python을 사용한다. 추가 패키지나 웹 서버는 없다.

```sh
python3 menubar/build.py
open '.local/apps/Agent Runner.app'
```

별도 Worktree에서 빌드할 때는 `--runner-root`로 운영 실행기 폴더를 지정한다. 앱에는 해당 폴더·Python 실행 파일·명령 검색 경로만 저장하고 실제 프로젝트 설정이나 인증 정보는 복사하지 않는다. 실행기 폴더와 Python은 앱 사용 중에도 유지해야 한다. 기존 앱은 덮어쓰지 않으며 재빌드할 때는 새로운 `--output` 경로를 지정한다. 생성 앱은 로컬 서명이며 외부 배포용 공증·로그인 시 앱 자동 실행·UI 재시도/서비스 제어는 이번 범위에 포함하지 않는다.

### 메뉴바 코드와 화면 추가

- `menubar/App.swift`: 앱 시작과 delegate 수명 유지.
- `menubar/Application/AppDelegate.swift`: 앱 생명주기, 메뉴·단축키, 메뉴바 표시(`configureStatusItem`), 패널 열기·닫기·배치, 기능별 창 재사용. 이 경계는 같은 클래스 안의 메서드로 구분한다.
- `menubar/Backend/Models.swift`, `Backend.swift`: 작은 응답 모델과 번들 설정을 읽는 Python 호출·JSON 디코딩. `bridge.py`의 명령·JSON 계약을 유지한다.
- `menubar/State/Store.swift`: 공유 화면 상태, 5초 타이머에서 호출하는 갱신·중복 조회 방지, 프로젝트 확인·등록. `@MainActor` 상태와 백그라운드 Python 호출의 경계도 여기 있다.
- `menubar/Features/Panel/`: 상태 패널과 화면 경계·다중 모니터 위치 계산(`PanelGeometry.swift`).
- `menubar/Features/Projects/ProjectsView.swift`: 프로젝트 등록·관리 화면.
- `menubar/Features/Jobs/`: 전체 작업·상세 화면, 공통 작업 행과 표시 형식 함수.

새 화면은 `Features/<기능>/`에 넣고 필요한 메뉴·창 연결만 `AppDelegate`에 추가한다. 기존 공유 상태는 `Store`를 사용한다. `build.py`는 `App.swift`와 `Application/`, `Backend/`, `State/`, `Features/` 아래 Swift 파일을 경로순으로 한 번씩 컴파일하므로 이 경로에 파일을 추가할 때 목록을 수정할 필요가 없다. 숨김 경로와 `Tests/`·`tests/`는 제외한다. 테스트 코드는 저장소의 `tests/`에 둔다. 패널 위치 검증은 이동한 `Features/Panel/PanelGeometry.swift`와 `tests/check_panel_geometry.swift`만 별도 컴파일하여 기존 6개 화면·앵커 사례를 검사한다.

### 메뉴바 시각 리소스 추가

버전 관리할 이미지는 `menubar/Resources/` 바로 아래에 둔다. 빌드는 일반 파일인 PNG·PDF만 파일명 그대로 `Contents/Resources/`에 복사한 뒤 codesign한다. 폴더가 없거나 비어 있어도 빌드되며, 하위 폴더·숨김 파일·심볼릭 링크·다른 확장자는 포함하지 않는다. README·테스트·개인 설정·인증정보는 이 폴더에 넣지 않는다. `bridge.py`는 별도로 같은 번들 디렉토리에 복사되며 이미지 허용 목록과 충돌하지 않는다.

현재 메뉴바 표시는 `AR` 그대로다. 향후 아이콘을 추가할 때는 `AppDelegate.configureStatusItem()`에서 `Bundle.main.url(forResource: "Status", withExtension: "pdf")`와 `NSImage(contentsOf:)` 등으로 읽는다. 작업 디렉토리 기준 상대 경로를 사용하지 않는다. 메뉴바용 단색 이미지는 `isTemplate = true`로 템플릿 렌더링하고 라이트·다크 모드에서 대비·크기, 버튼의 접근성 이름(`setAccessibilityLabel`)과 기존 툴팁을 확인한다. PNG는 필요하면 `Status@2x.png`도 함께 둔다. 이 메뉴바 버튼 이미지는 Finder·Dock에서 사용하는 앱 번들 아이콘과 다르며, 앱 아이콘 교체·Info.plist 아이콘 설정은 별도 작업이다.

안전한 빌드 검증은 `python3 menubar/build.py --output <새 임시 경로>/AgentRunner.app`로 수행한다. `--runner-root`를 생략하면 현재 소스의 실행기 경로가 기록된다. 운영 설정을 읽는 앱 실행과 실제 등록은 별도 검증이며, 등록 테스트는 모의 호출을 사용한다. `tests/test_menubar_build.py`는 리소스 유무·허용 목록·서명 전 포함, Swift 소스 선택과 기존 앱 보존을 임시 파일과 모의 컴파일러로 검사한다.

## 현재 Mac에서 사용

실행 코드 위치는 `~/Desktop/workspace/agent-runner`다. Excel Harness는 `excel-harness`라는 프로젝트로 등록한다. 기존 실행 기록·clone·Worktree는 Git 연결을 보존하기 위해 기존 경로를 재사용한다. 신규 프로젝트는 기본적으로 `.local/projects/<ID>/`를 사용한다. 공통 코드에는 해당 저장소 이름이 들어 있지 않다.

```sh
cd "$HOME/Desktop/workspace/agent-runner"
python3 runner.py status
python3 runner.py --project excel-harness check
python3 runner.py --project excel-harness pending
python3 runner.py --project excel-harness status
python3 runner.py --project excel-harness retry '<작업 키>'
```

`pending`은 처리 후보만 조회하며 Agent를 실행하지 않는다. 기존 Reviewer의 단순 `done` 기록은 병합 승인으로 재해석하지 않는다. 새 커밋 또는 새로운 소유자 리뷰 라벨에 따른 독립 검토가 필요하다.

새 프로젝트를 등록할 때는 아래처럼 저장소·로컬 경로만 지정한다.

```sh
python3 runner.py register --repo example/service --path '/absolute/path/to/service' --id service
```

등록은 로컬 origin을 대조하고 GitHub에서 기본 브랜치·현재 승인 계정·필수 CI 이름을 가져온다. 기존 clone을 복사하지 않고 전용 clone을 준비한다. 등록 후 필요한 준비·테스트 명령과 병합 방식을 설정에 적을 수 있다. 저장소나 작업 상태 경로가 겹치면 등록을 거부한다. 이미 등록된 프로젝트는 중복 생성하지 않는다.

현재 자동 병합 검증은 GitHub Actions와 일반 브랜치 보호 규칙을 대상으로 한다. 필수 Actions 검사와 관리자에게도 적용되는 보호 규칙, 최신 기준 브랜치 요구가 있어야 병합한다. CI 미구축·검사 없음·확인 불가는 병합을 중단한다. 다른 CI 제공자나 별도의 merge queue 운영은 지원한다고 가정하지 않는다.

## 작업별 시간 기록과 조회

작업을 실행할 때마다 공통 `mail_root` 아래 `metrics/<프로젝트ID>/<실행ID>.json`에 시간을 자동 기록한다. 현재 설치에서는 `agent-runner/.local/metrics/excel-harness/`에 쌓인다. 기존 프로젝트의 `state_dir`·clone·Worktree 위치는 바꾸지 않는다. Coder·Reviewer·재개는 각각 새 실행 ID를 사용하며, 재시도나 Worktree 정리로 이전 시간 파일을 삭제하지 않는다. 별도 설정이나 DB는 필요 없다. 실제 기록은 Git에 올리지 않고 공통 `.local/` 폴더와 함께 보존한다.

```sh
python3 runner.py status --timings
python3 runner.py --project excel-harness status --timings
python3 runner.py --project excel-harness status --timings '<작업 키>'
```

`--timings`는 현재 상태에 남아 있는 각 작업의 마지막 실행, 단계별 시간, 중단 사유와 JSON 경로를 읽어서 보여준다. 실행 중에도 조회할 수 있으며 GitHub·메일 호출이나 상태 변경은 하지 않는다. 옵션 없는 `status`는 기존 JSON 출력을 유지한다. 전체 이력의 통계는 제공하지 않으며, 필요할 때 `metrics/`의 파일을 분석한다.

| 단계 이름 | 측정 범위 |
| --- | --- |
| `prepare` | 저장소 갱신·Worktree 준비 |
| `coder` / `reviewer` | Agent 실행과 결과 파일 해석. 내부 모델·도구·테스트 시간은 합산 |
| `verify` | 실제 Git·PR과 실행 결과 대조. 병합 전에 다시 검증하면 별도 항목으로 기록 |
| `merge_status` | 병합 여부 조회·확인. 이미 병합된 작업의 재개에서도 실행 |
| `ci` | CI 조회·판정. GitHub CI 자체 실행 시간이나 중단 후 대기 시간이 아님 |
| `merge` | 보호 규칙·최신 SHA 등 최종 검사부터 병합 확인까지 |
| `cleanup` | 안전 검사·Worktree 및 브랜치 정리 |

JSON 형식 버전은 `schema_version: 1`이며 아래 필드를 저장한다.

- 식별: `run_id`, `repo`, `task_key`, `role`, `issue`, `pr`, `head`, `base`. 저장소·Issue/PR로 작업을 연결하고 `run_id`로 실행 시도를 구분한다. `revision`은 저장 시도마다 증가하며 조회 시 상태 사본과 파일 중 최신 기록을 선택하는 데 사용한다. 실행 도중 아직 확인되지 않은 PR·SHA는 `null`일 수 있다.
- 실행 결과: `started_at`, `finished_at`, `duration_seconds`, `status`, `reason`, `runner_pid`.
- 단계: `stages` 배열의 `name`, `started_at`, `finished_at`, `duration_seconds`, `status`. 같은 단계가 반복되면 각각 기록한다.
- 대기 분석 기준: `authorized_at`은 승인 라벨 이벤트 시각, `handoff_at`은 같은 head의 Coder 완료 시각이다. 알 수 없으면 `null`이다. 재시도에도 기준 시각이 남을 수 있으므로 실행마다 최초 대기를 중복 합산하지 않는다. 중단 후 대기는 같은 작업의 이전 종료와 다음 시작을 연결해 분석한다.

단계 시작·종료 때 임시 파일을 교체하는 방식으로 저장하고, 종료 후 기록은 보존한다. 원문 로그·보고서·프롬프트·메일 주소는 포함하지 않는다. 저장 실패는 경고와 현재 상태의 `write_error`로 표시하며 병합·정리 결과 저장을 방해하지 않는다. 조회 시 파일을 읽을 수 없으면 현재 상태의 마지막 측정 사본을 사용하고 불완전한 기록임을 표시한다.

시각은 UTC, 완료된 소요 시간은 단조 시계 기준 초 단위다. 전체 실행 시간에는 단계 사이의 상태 저장·중단 처리 등도 포함되므로 단계별 합계와 정확히 같지는 않다. 실행 중 조회의 경과 시간은 현재 시각 기준 추정치다. 강제 종료 후 복구 시 종료 시각과 소요 시간을 추측하지 않고 `null`로 유지하며, 감지 시각을 `interrupted_at`에 기록한다. 완료된 단계 시간은 보존한다. 실행 프로세스가 확인되지 않으면 조회에서도 진행 시간을 추정하지 않는다.

측정 도입 전 기록은 `미측정`이며 과거 시간을 소급 생성하지 않는다. 최초 승인부터 실행까지는 다른 작업·전원·Mac 종료 등의 대기가 섞일 수 있다. 이 기록만으로 모델·테스트·CI 자체의 병목 원인을 확정하지 않는다.

## 처음 설치할 때

macOS, Python 3.12 이상, GitHub CLI, Codex CLI와 사용자 공통 스킬이 필요하다. `gh`는 승인 계정으로, Codex는 ChatGPT 계정으로 로그인한다. Gmail 앱 비밀번호를 키체인 접근의 로그인 키체인에 등록한다. 기본 항목 이름은 `LocalAgentRunner.smtp`, 계정은 발신 Gmail 주소다. 기존 설치에서 가져온 설정은 기존 키체인 항목 이름을 그대로 사용한다. 암호는 코드·설정·명령 인수·환경 변수에 저장하지 않는다.

```sh
python3 runner.py configure-mail --sender 'sender@gmail.com' --recipient 'recipient@example.com'
python3 runner.py mail-test
python3 runner.py register --repo example/service --path '/absolute/path/to/service' --id service
python3 runner.py install
```

`mail-test`는 테스트 메일 한 통을 실제 발송한다. 최초 키체인 접근은 해당 항목·요청 프로그램을 확인하고 허용해야 한다. SMTP 접수 확인과 실제 수신 확인은 별도다. 키체인 도구가 복사된 줄바꿈 때문에 암호를 16진수로 반환하는 경우도 처리한다. 주소를 바꾸면 연결 테스트를 다시 해야 한다.

`install`은 `com.local-agent-runner` 서비스를 등록하며 이 폴더의 `runner.py`를 직접 실행한다. 소스 폴더를 이동·삭제하면 서비스도 실행할 수 없으므로 경로를 바꿀 때 재설치한다. 동일 서비스는 다시 설치해 갱신할 수 있으며 실행 잠금을 보유한 작업이 있으면 중단한다.

```sh
python3 runner.py stop
launchctl print gui/$(id -u)/com.local-agent-runner
tail -n 30 .local/service.log
tail -n 30 .local/service-error.log
```

`stop`은 다음 로그인에도 자동 실행하지 않도록 비활성화하며 작업 파일을 보존한다. 다시 실행하려면 `install`을 사용한다. 이전 프로젝트 전용 서비스는 중지한 뒤 공통 서비스로 전환해야 한다. 두 서비스를 함께 등록해 두지 않는다.

## 중단·재개·정리 기준

Mac 로그인·인터넷·전원 연결이 필요하며 데스크탑 앱 창은 필요 없다. 작업 중 잠자기를 방지한다. 전원이 빠지거나 기본 60분 작업 시간이 지나면 중단하며 파일을 보존한다. 제한 시간은 공통 메일 설정 또는 프로젝트의 `task_timeout_seconds`로 조정한다. Mac이 꺼져 있거나 잠든 동안 즉시 알림을 보낼 수는 없다.

독립 Reviewer의 `clear` 판정과 검증한 head/base가 현재 PR과 일치해야 한다. 필수·전체 CI의 성공, Actions 실행의 PR·SHA, 충돌·미해결 리뷰·변경 요청·보호 규칙을 재확인한다. 병합 방식은 프로젝트의 `merge_method`를 따른다. GitHub Approve를 자체 필수 조건으로 삼거나 관리자 권한으로 우회하지 않는다.

`MERGED`와 병합 커밋을 먼저 기록하고 그 다음 정리한다. 응답 유실 후 재시도해도 이미 병합됐다면 정리만 수행한다. Coder·Reviewer 인계 기록과 일치하는 전용 Worktree·브랜치만 정리한다. 원본 프로젝트, 다른 PR의 브랜치, 후속 커밋, 살아 있는 프로세스·열린 파일·잠긴 Worktree는 보존한다.

미커밋·미추적·무시된 파일이 있으면 정리를 보류한다. `.gitignore`는 삭제 보호가 아니다. 재생성 가능한 캐시라도 실행기가 용도를 입증하지 못하면 자동 삭제하지 않는다. 실행기는 `RUFF_CACHE_DIR`을 프로젝트 상태 폴더의 `caches/ruff/<역할>-<번호>`로 지정한다. Ruff의 명시적인 `cache-dir` 설정이나 명령 옵션으로 Worktree 안을 다시 지정하지 않는다. 다른 의존성·캐시도 가능한 한 Worktree 밖에 두고, 정리 중단 시 사용자가 보존할 파일을 확인한 뒤 재시도한다. 원격 브랜치는 확인한 SHA에 대한 lease, 로컬 참조는 예상 SHA와의 비교를 사용해 삭제한다.

중단 메일에는 저장소·단계·안전한 원인 설명·병합 여부·Issue/PR 링크·재개 방법을 넣는다. 원문 로그·업무 데이터·비밀번호는 넣지 않는다. 상세 원인은 프로젝트 `state.json`의 `report`, `error`, `report_dir`에서 확인한다.

메일 대기열은 먼저 저장하고 같은 사건은 중복 생성하지 않는다. 전송 실패는 1분부터 최대 1시간 간격으로 재시도한다. SMTP 접수 직후 응답 유실·프로세스 종료가 발생하면 같은 Message-ID로 중복 전송될 수 있다. 전송된 메일은 중단 발생 시점의 기록이므로 이후 재개했다면 현재 상태를 확인한다.

`blocked`는 원인 해결과 명시적 `retry`가 필요하다. `merge_commit`이 있으면 병합은 확인된 상태이고, `cleanup=done`이면 정리도 완료됐다. `retry_pending`은 기존 기록을 보존한 재개 대기다. 수동 요청은 큐 끝으로 이동하고 작업 중 기준 변경에 따른 자동 복구는 원래 순서를 유지한다. Reviewer는 병합 확인·정리를, 기준 갱신 Coder는 한도 안에서 재작업을 재개한다. 이전 실행의 프로세스 그룹이 살아 있으면 새 실행으로 덮어쓰지 않는다. 기준 갱신 외의 자동 리뷰 지적 수정 반복은 하지 않는다.

## 실행기 자체 검증

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
```

메일·GitHub는 모의하고, 삭제 검증은 임시 Git 저장소에서 수행한다. 실제 메일 수신, 서비스 등록·대기, 실제 PR의 병합·정리는 별도 운영 검증이다. 이 테스트를 위해 Excel Harness의 앱 테스트를 돌릴 필요는 없다.

## GitHub CI와 main 보호

`.github/workflows/ci.yml`은 PR과 main push에서 `Runner tests`를 실행한다. macOS 15와 Python 3.12에서 이 저장소의 `tests/`를 검사하고 Swift 메뉴바 앱도 빌드하며 추가 Python 패키지는 설치하지 않는다. GitHub·SMTP·키체인 호출은 모의하고, 대상 프로젝트 앱 테스트·업무 데이터·로컬 설정·API 키는 사용하지 않는다. 메뉴바 화면의 수동 검증과 실제 프로젝트 등록은 CI에서 실행하지 않는다.

main 병합에는 최신 기준 브랜치에 대한 `Runner tests` 성공이 필요하다. 보호 규칙은 관리자에게도 적용하며 강제 push와 브랜치 삭제를 허용하지 않는다. GitHub Approve는 필수가 아니지만, 공통 운영 절차에 따른 별도 Reviewer의 독립 검토는 유지한다. CI 워크플로와 GitHub의 브랜치 보호 설정은 별개다.
