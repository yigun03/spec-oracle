# SpecOracle

> 🚧 **개발 중** — 정보 장벽, 근거 검증, 테스트 실행 기반(샌드박스·테스트 작성·실행·커버리지), 단일 에이전트 루프는 동작하는 코드와 테스트로 구현되어 있습니다. 실제 LLM으로 돌린 결과, 세 에이전트로 나눈 분리 모드, 뮤테이션 테스트, 웹 UI는 아직 개발 중입니다.

AI가 구현 코드를 보고 테스트의 기대값을 정하면, 코드의 버그까지 정답으로 받아 적습니다. SpecOracle은 이 문제를 줄이려고 역할을 나눈 멀티 에이전트 시스템입니다. 요구사항 문서를 기대 동작의 1순위 근거로 삼습니다.

| 에이전트 | 하는 일 | 볼 수 있는 것 |
|---|---|---|
| 🔍 **SpecAgent** | 문서만 보고 기대 동작(스펙)을 정한다 | 문서, 공개 인터페이스(시그니처·독스트링). **구현은 볼 수 없다** |
| 🧪 **TestAgent** | 테스트를 쓰고 실행한다. 기대값은 스펙에서 가져온다 | 구현, 커버리지, 스펙 |
| ⚖️ **Judge** | 스펙 기반 테스트가 실패하면 원인을 가린다: 테스트 실수 / 스펙 오해 / 실제 버그 / 판단 불가 | 구현, 문서, 스펙, 테스트 결과 |

- [요구사항](docs/requirements.md) · [설계](docs/design.md) · [작업 목록](docs/tasks.md)

## 현재 상태

### ✅ 구현됨

**1. 정보 장벽: 구현 차단은 프롬프트가 아니라 도구 권한에서 강제한다**
- SpecAgent에는 구현을 읽는 도구가 **아예 없다**. 쓸 수 있는 도구는 `list_interfaces`, `read_interface`, `read_docs`, `list_requirements`, `submit_spec` 다섯 개뿐이다. 다른 역할의 도구를 부르면 "없는 도구"와 같은 메시지로 거부된다 (`agent/tools/registry.py`, `agent/tools/spec_tools.py`).
- 모듈은 함수 본문과 상수 값을 지운 **공개 인터페이스 뷰**로만 보인다 (`agent/tools/analyzer.py`의 `public_view`).
- SpecAgent에게 가는 **모든 출력**은 반환 직전에 함수 본문 누수 검사를 받는다. 20자 이상 본문 줄 하나, 또는 짧은 줄이라도 3줄 연속이 원본과 같으면 차단한다. 검사는 도구마다가 아니라 레지스트리에서 걸리므로, 나중에 추가되는 도구와 오류 메시지도 빠짐없이 검사된다.
- 문서는 탐지된 `.md`만 읽힌다. `.py` 경로, 루트 밖 경로, `.md` 이름의 심볼릭 링크, `BUGS.md`는 읽히지 않는다.
- 위 내용은 `tests/test_barrier.py`가 우회 경로를 하나씩 시도하며 확인한다.

**2. 근거 검증: 인용이 실제 문서에 있는지 문자열 대조로 확인한다**
- 문서 탐지와 근거 순위: 요구사항 문서 > 설계·지시 문서 > README·docs > 독스트링 > 시그니처. 요구사항 ID(`R2.1`, `REQ-012` 등)와 EARS 문장을 뽑는다 (`agent/docs_index.py`).
- **스펙 항목**: 항목마다 근거 인용이 실제 문서나 공개 독스트링에 있는지 대조한다. 지어낸 인용, 너무 짧은 인용(기본 8자 미만), 없는 요구사항 ID는 항목 단위로 거부되고 이유가 SpecAgent에게 돌아간다 (`agent/spec_store.py`).
- **Judge 판정**: 모든 판정에는 근거 인용이 필요하다. 특히 **"실제 버그"(`SUSPECTED_BUG`)는 문서(요구사항·설계·README·docs) 또는 공개 독스트링에 실제로 있는 문장을 인용해야만** 받아들여진다. 구현 코드나 테스트 출력만 인용하면 거부되고 Judge가 다시 제출해야 한다 (`agent/tools/verdict.py`).
- 대조는 마크다운 강조와 공백을 정규화한 뒤 부분 문자열로 비교한다. 최소 길이도 정규화한 뒤에 잰다.

**3. 테스트 실행 기반**
- **샌드박스**: 대상 프로젝트를 복사해 그 안에서만 실행한다. API 키 같은 환경변수는 넘기지 않고, 모든 실행에 타임아웃이 있으며, 원본이 바뀌지 않았는지 해시로 확인한다. 파일시스템 전체를 격리하지는 않는다 (`agent/sandbox.py`).
- **테스트 저장**: 에이전트는 `tests/generated/` 아래에만 쓸 수 있다. 문법과 메타데이터를 검사해 통과한 파일만 저장한다 (`agent/tools/fs.py`).
- **실행과 반례**: pytest 결과를 테스트별로 나누고 Hypothesis의 최소 반례를 뽑는다. 실행되지 않은 테스트도 알린다 (`agent/tools/runner.py`).
- **커버리지**: 실행할 때마다 라인·브랜치를 파일·함수 단위로 재고, 라인마다 어느 테스트가 실행했는지 기록한다 (`agent/tools/coverage.py`).

**4. 단일 에이전트 루프** (가짜 LLM으로 검증. 실제 Gemini 실행은 아직)
- **에이전트 루프**: 무엇을 할지는 LLM이 정하고, 코드는 예산과 종료 조건만 지킨다. 세 에이전트가 같은 루프를 쓰게 된다 (`agent/loop.py`).
- **LLM 클라이언트**: 공급자 중립 인터페이스 뒤의 Gemini 무료 등급. 분당·일일 한도, 재시도, 응답 캐시, 요청 기록을 처리한다 (`agent/llm.py`).
- **Orchestrator와 CLI**: 복사 → 분석 → 테스트 루프 → 리포트. 어떻게 끝나든 종료 사유와 리포트를 남긴다 (`agent/orchestrator.py`, `agent/cli.py`). 실행: `python -m agent.cli <대상> --mode single`

**5. 공통 기반**
- 이벤트 버스: 상태 변화를 이벤트로 남겨 JSONL로 기록하도록 설계된 버스. 리플레이의 바탕이다 (`agent/events.py`).
- 런 상태: 이벤트로만 갱신되는 단계, 커버리지, 테스트 목록, 판정, 예산·종료 조건. 실패 중인 스펙 테스트를 지금 고쳐도 되는지 **판단**까지 한다(실제로 막는 쓰기 도구는 개발 중) (`agent/state.py`).
- 도구 레지스트리: 공급자 중립 도구 스키마(Pydantic → JSON Schema). 도구는 예외를 던지지 않고 `ok=False`를 돌려준다 (`agent/tools/registry.py`).
- 대상 프로젝트 AST 분석 (`agent/tools/analyzer.py`), 설정 (`agent/config.py`).

### 🚧 개발 중
- 실제 Gemini로 데모 대상 실행
- 분리 모드: SpecAgent·TestAgent·Judge 프롬프트, SPEC 단계, 판정 중계(`request_verdict`)
- TestAgent 도구: `read_spec`, `write_test_file`의 스펙 항목 검증과 수정 잠금 강제
- 속성·메타모픽 테스트 작성 가이드, 뮤테이션 테스트
- 전체 리포트, FastAPI 서버와 실시간 웹 UI
- 데모 대상 프로젝트와 분리 모드·단일 모드 비교 실험

## 구조

설계 기준 구조입니다. 위 "개발 중" 항목이 포함되어 있습니다.

```
               대상 프로젝트 (runs/{run_id}/workspace/ 사본에서만 실행)
                               │
             ┌─────────────────┼──────────────────┐
             ▼                 ▼                  ▼
        문서 탐지·순위     공개 인터페이스 뷰      구현 소스
        (docs_index)      (public_view)            │
             │                 │                  │
             └────────┬────────┘                  │
                      ▼                           │
   ┌── 🔍 SpecAgent ── 도구 레지스트리 + 누수 검사 ─┐    │
   │   submit_spec → 근거 인용 대조 → 스펙 저장소     │    │
   └──────────────────────┬────────────────────┘    │
                          ▼                         ▼
                     🧪 TestAgent ◄──────────── 구현·커버리지
                          │ 스펙 테스트 실패
                          ▼
                       ⚖️ Judge ── submit_verdict → 근거 인용 대조
                          │
                          ▼
              EventBus (JSONL) → RunState / 리포트 / 웹 UI
```

## 개발

Python 3.11 이상이 필요합니다.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest tests/                    # 자체 테스트 (LLM을 부르지 않음)
ruff check . && ruff format --check .
```

- 기본 `pytest`는 실제 LLM을 부르지 않습니다. 실제 호출 테스트는 `@pytest.mark.live`로 표시하고 기본 실행에서 뺍니다.
- 자체 테스트에는 검증하는 요구사항을 `@pytest.mark.req("R3.1")`처럼 표시합니다.
- CI는 PR과 `main` 푸시마다 Python 3.11·3.14에서 `ruff check`, `ruff format --check`, `pytest`를 실행합니다.
- 개발은 스펙 주도 방식으로 진행합니다: `requirements.md`(R#) → `design.md`(§#) → `tasks.md`. 태스크마다 이슈 하나, PR 하나를 둡니다.
