# CLAUDE.md — SpecOracle

Python 프로젝트를 입력받아 세 에이전트가 협업해 테스트를 만들고 검증하는 시스템.
- 🔍 **SpecAgent**: 구현을 보지 않고 문서만으로 기대 동작(스펙)을 정한다.
- 🧪 **TestAgent**: 구현과 커버리지를 보고 테스트(예시·속성·메타모픽)를 쓰되, 기대값은 스펙에서 가져온다.
- ⚖️ **Judge**: 스펙 기반 테스트가 실패하면 테스트 실수 / 스펙 오해 / 실제 버그를 판정한다.

마지막으로 뮤테이션 테스트로 테스트 품질을 검증하고, 전 과정을 웹 UI에 실시간으로 시각화한다.

**관점**: AI로 만든 프로젝트에 남아 있는 요구사항 문서(requirements.md, CLAUDE.md 등)를 1순위 정답 기준으로 삼아 "코드가 요구사항대로 짜였는가"를 요구사항 단위로 보여준다.
**범위 원칙**: 이 프로젝트의 중심은 에이전트다. 요구사항 관점은 SpecAgent의 입력과 스펙 형식을 넓힐 뿐, 에이전트 구성·루프·판정 흐름을 바꾸지 않는다. 요구사항 관련 기능 때문에 에이전트 코어가 복잡해지면 멈추고 사용자에게 묻는다.

## 먼저 읽을 것
이 프로젝트는 스펙 주도 개발(SDD)로 진행한다. 작업 전에 반드시 읽는다.

1. `docs/requirements.md` — 무엇을 만드는가 (R#, N#)
2. `docs/design.md` — 어떻게 만드는가 (§ 번호로 참조)
3. `docs/tasks.md` — 지금 무엇을 할 차례인가

## 작업 방식
- `docs/tasks.md`에서 **체크되지 않은 첫 번째 태스크 하나만** 진행한다. `tasks.md` 맨 위에 임시 순서가 적혀 있으면 그 순서를 따른다.
- 태스크마다 GitHub 이슈가 하나 있다. 기준 문서는 `tasks.md`이고, 이슈는 태스크 번호를 가리키기만 한다.
- 시작할 때 최신 `main`에서 브랜치 `task/<태스크 번호>-<짧은 이름>`을 만든다 (예: `task/4.1-docs-index`).
- 시작 전에 관련 R#과 § 섹션을 확인하고, 구현 계획을 짧게 말한 뒤 진행한다.
- 끝나면 테스트를 실행하고(코드 수정 시 훅이 자동 실행한다), 통과하면 `spec-reviewer` 서브에이전트로 관련 R#을 대조한 뒤 같은 브랜치에서 `tasks.md`를 `[x]`로 체크한다.
- PR을 연다. 본문에 관련 R#, 바꾼 내용, spec-reviewer 결과 표, `Closes #<이슈 번호>`를 적는다. CI가 통과하고 사용자가 확인한 뒤 squash로 머지한다.
- GitHub 작업은 `yigun03` 계정으로 한다. 커밋 메시지와 PR에 AI 도구 표시(`Co-Authored-By` 등)를 넣지 않는다.
- 설계와 다르게 구현해야 하면 **코드보다 먼저 `design.md`를 수정**하고 이유를 적는다.
- 요구사항 자체를 바꿔야 하면 임의로 바꾸지 말고 사용자에게 먼저 묻는다.

## SDD 절차와 개발 하네스
| 단계 | 산출물 | 이 저장소에서의 장치 |
|---|---|---|
| 요구사항 | `docs/requirements.md` (R#, N#) | 바꾸려면 사용자 확인 |
| 설계 | `docs/design.md` (§#) | 구현과 다르면 설계부터 수정 |
| 구현 | 코드 + 테스트 | `.claude/hooks/run_pytest.py`: `.py` 파일을 고치면 pytest 자동 실행, 실패 시 exit 2로 결과를 돌려준다 |
| 검증 | 검토 결과 | `.claude/agents/spec-reviewer.md`: 코드를 수정하지 않고 구현·테스트를 requirements.md와 대조해 R#별 충족/부분/미충족 표를 낸다 |
| 통합 | 이슈 → PR | `.github/workflows/ci.yml`: PR과 `main` 푸시마다 `ruff check`, `ruff format --check`, `pytest`(live 제외)를 Python 3.11·3.14에서 실행한다 |

- 훅이 실패를 알리면 다음 작업으로 넘어가지 말고 먼저 고친다. 테스트를 약화하거나 지워서 통과시키지 않는다.
- spec-reviewer가 `미충족`을 낸 R#이 있으면 그 태스크를 완료로 체크하지 않는다.

## 기술 스택
- Python 3.11+, Gemini API(`google-genai`, function calling), Pydantic v2, FastAPI, coverage.py, pytest, Hypothesis
- 프론트엔드: `web/` 아래 React + Vite + TypeScript, D3, Framer Motion. 화면 디자인 작업에는 frontend-design 스킬을 쓴다.
- 에이전트 루프는 프레임워크 없이 직접 구현한다. 세 에이전트는 같은 `AgentLoop`를 쓰고 `AgentRole`(프롬프트, 도구 세트)만 다르다.
- LLM 호출은 `agent/llm.py`의 `LLMClient` 인터페이스 뒤에 둔다. 루프·도구·이벤트 코드는 Gemini 고유 타입을 직접 쓰지 않는다 (design §7.1).
- **비용 0 원칙**: Gemini API 무료 등급만 쓴다. 결제 계정을 연결하지 않는다 (design §16.1).

## 명령어
```bash
pip install -e ".[dev]"                                    # 설치
pytest tests/                                              # 자체 테스트
ruff check . && ruff format .                              # 린트
python -m agent.cli demo_targets/shopcalc --mode split     # 분리 모드 실행
python -m agent.cli demo_targets/shopcalc --mode single    # 단일 모드 (비교 기준)
python experiments/compare_modes.py demo_targets/shopcalc  # 비교 실험
uvicorn server.main:app --reload                           # 서버
cd web && npm install && npm run dev                       # 프론트엔드
```

## 설계 원칙 (어기지 말 것)
1. **판단은 LLM, 규칙은 코드.** 어떤 함수를 다룰지, 어떤 도구·테스트 종류를 쓸지, 판정을 요청할지는 에이전트가 정한다. `for func in functions: ...` 같은 고정 순회로 에이전트의 판단을 대체하지 않는다. 코드는 단계 순서, 정보 장벽, 경로 제한, 종료 조건, 예산만 강제한다. (design §3)
2. **경계는 도구로 강제한다.** 프롬프트로 "구현을 보지 마라"고 말하는 것으로 끝내지 않는다. SpecAgent에는 구현을 읽는 도구 자체를 주지 않고, 모든 출력은 `assert_no_implementation()`을 통과해야 한다.
3. **기대값의 출처를 지킨다.** 스펙 연결 테스트의 기대값은 스펙에서만 온다. 실패 중인 스펙 연결 테스트는 `TEST_ERROR` 판정 없이 수정할 수 없다 (수정 잠금).
4. **근거 없는 주장은 거부한다.** 스펙 항목과 `SUSPECTED_BUG` 판정은 문서 인용이 실제 문서에 있는지 문자열 대조로 검증한다. 근거 순위는 요구사항 문서 > 설계·지시 문서 > README·docs > 독스트링 > 시그니처다 (design §2.1).
5. **모든 상태 변화는 이벤트로.** `EventBus.emit()`을 거치지 않는 상태 변화를 만들지 않는다. 리플레이가 이것에 의존한다.

## 코드 규칙
- 모든 함수에 타입 힌트, 공개 함수에는 짧은 독스트링.
- 스펙, 도구 입출력, 이벤트는 Pydantic 모델로 정의한다 (design §8, §11, §13).
- 도구는 예외를 던지지 않고 `ToolResult(ok=False, ...)`를 반환한다.
- subprocess 호출은 반드시 `sandbox.run()`을 거치고 타임아웃을 건다.

## 절대 하지 말 것
- 에이전트가 대상 프로젝트의 **소스 코드를 수정하게 만들지 않는다**. 쓰기는 `tests/generated/`만 허용한다.
- `demo_targets/*/BUGS.md`와 `.git`을 샌드박스로 복사하거나 어떤 프롬프트에도 넣지 않는다. 심은 버그 위치에 주석을 남기지 않는다.
- `demo_targets/*`의 코드를 이 저장소 세션에서 생성하지 않는다. 데모 대상은 저장소 밖 별도 세션에서 만든 뒤 복사해 온다 (design §18).
- 실제 LLM 호출 대상은 데모 대상과 공개해도 되는 프로젝트로 한정한다. 무료 등급 입력은 서비스 개선에 쓰일 수 있다.
- SpecAgent에게 함수 본문이 노출되는 경로를 만들지 않는다.
- 단일 모드를 split 모드보다 불리하게 만드는 차이(다른 모델, 다른 예산, 다른 테스트 가이드)를 넣지 않는다. 공정한 비교여야 한다.
- `.env`, `runs/`를 커밋하지 않는다.
- 원본 대상 디렉토리에서 직접 실행하지 않는다. 항상 `runs/{run_id}/workspace/`에서 실행한다.

## 테스트 원칙
- 도구(analyzer, public_view, 누수 점검, SpecStore 근거 검증, 파서들, 수정 잠금, 뮤테이션 엔진, safe_path)는 LLM 없이 단위 테스트한다.
- `AgentLoop`와 Orchestrator(판정 중계 포함)는 스크립트된 가짜 LLM으로 테스트한다. 실제 API 호출은 수동으로만 한다.
- 뮤테이션 엔진은 원본이 바이트 단위로 복원되는지 반드시 테스트한다.
- 자체 테스트에는 검증하는 요구사항을 `@pytest.mark.req("R7.5")`처럼 표시한다. spec-reviewer와 확장 과제(자기 검증, tasks 10.6)가 이 표시를 쓴다.
- 기본 `pytest` 실행은 LLM을 부르지 않는다. 실제 호출 테스트는 `@pytest.mark.live`로 표시하고 기본 실행에서 제외한다.
