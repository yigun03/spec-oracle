# 작업 목록 — SpecOracle

> 규칙: 위에서부터 순서대로 진행한다. 태스크 하나를 끝내면 관련 테스트가 통과하는지 확인하고 체크한 뒤 다음으로 넘어간다.
> `[MVP]` 표시는 최소 시연에 꼭 필요한 항목이다. 시간이 부족하면 `[MVP]`만 먼저 끝낸다.
> 괄호 안 `R#`은 `docs/requirements.md`, `§#`은 `docs/design.md`의 섹션 번호다.
>
> **시간이 부족할 때 자르는 순서** (뒤에서부터 자른다): 10.3 이후 확장 → 9.5·9.6 → 8.9·8.12 → 6.5 HARDEN → 7.5 zip 업로드 → 8.7 MutantArena(점수 숫자만 표시) → 9.4 반복 횟수(3회 → 1회). 마일스톤 2(분리 모드 동작 + single 비교)와 버그 #1 판정·⚠ 장면은 끝까지 지킨다.
> **비용**: 실제 LLM 호출은 Gemini 무료 등급만 쓴다 (design §16.1). 자체 테스트는 가짜 LLM으로 돌린다.
>
> **전략**: 먼저 단일 에이전트로 루프 전체를 돌게 만든 뒤(Phase 3), 그걸 세 에이전트로 쪼갠다(Phase 4). 단일 에이전트 버전은 버리지 않고 비교 실험의 기준선(single 모드)으로 쓴다.
>
> **임시 순서**: 정보 장벽과 근거 검증은 LLM 없이 만들고 테스트할 수 있으므로 먼저 진행한다. 끝나면 체크되지 않은 첫 태스크부터 원래 순서로 돌아간다.
> 0.1 → 0.2 → 0.3 → 2.6 → 2.7 → 4.1 → 4.2 → 3.1 → 3.2 → 3.3 → 4.2b → 4.3 → 4.6 중 `submit_verdict` 근거 검증 (4.6은 `request_verdict`가 남아 있으므로 체크하지 않는다)
> 이어서 Phase 1(데모 대상)은 준비 방법이 정해질 때까지 미루고, LLM 없이 만들 수 있는 실행 기반부터 진행한다: 2.1 → 2.2 → 2.3 → 2.4 → 2.5 → 2.8 → Phase 3(3.10 제외) → Phase 4(4.11 제외).

## Phase 0. 프로젝트 셋업
- [x] 0.0 [MVP] 개발 하네스: GitHub `yigun03/spec-oracle` 저장소, `.claude/settings.json`의 PostToolUse 훅(`.py` 수정 시 pytest 자동 실행), `.claude/agents/spec-reviewer.md` 검토 서브에이전트, pytest `req`·`live` 마커 등록, 첫 커밋
- [x] 0.1 [MVP] `pyproject.toml` (google-genai, pydantic, fastapi, uvicorn, coverage, pytest, hypothesis, ruff), `.env.example`(§16), `.gitignore`(`runs/`, `.env`, `venv`, `.llm_cache/`)
- [x] 0.2 [MVP] §5 디렉토리 구조대로 빈 모듈 생성 (`web/`은 8.1에서 Vite로, `demo_targets/`는 1.1에서 만든다)
- [x] 0.3 [MVP] `agent/config.py`: `.env` 로드, 설정 Pydantic 모델, 역할별 모델 override, 무료 등급 한도 설정(`SO_LLM_RPM`, `SO_LLM_DAILY_REQUEST_LIMIT`) (N4, N7)

## Phase 1. 데모 대상 ("AI로 만든 프로젝트" 재현)
- [ ] 1.1 [MVP] `demo_targets/shopcalc/docs/requirements.md` 작성: EARS 형식, 요구사항 ID(R1~R5), 장바구니·할인·쿠폰·배송비·통계 규칙 (§18)
- [ ] 1.2 [MVP] **이 저장소 밖** 빈 폴더의 새 Claude Code 세션에서 위 requirements.md만 주고 코드 생성 (약 400라인) + README → `demo_targets/shopcalc/`로 복사. 실제로 AI가 만든 프로젝트를 재현하는 단계다 (design §18)
- [ ] 1.3 [MVP] §18 표의 버그 5개 심기. 버그 #1은 독스트링도 버그에 맞춰 바꿔 "문서 불일치"를 만든다. `BUGS.md` 정답지 작성. 버그 위치에 주석을 남기지 않는다
- [ ] 1.4 각 버그가 요구사항 근거와 함께 실제로 재현되는지 손으로 확인

## Phase 2. 샌드박스와 기본 도구 (LLM 없이)
- [x] 2.1 [MVP] `sandbox.py`: 워크스페이스 복사(`BUGS.md`, `.env`, `.git/`, `runs/` 등 제외, §15), venv, 의존성 + pytest/hypothesis/coverage 설치, `run(cmd, timeout)`, 원본 해시 기록 (R1, R13.1, R13.2)
- [x] 2.2 [MVP] `tools/fs.py`: `safe_path`(`tests/generated/conftest.py`, `xfail.json` 쓰기 거부 포함), `read_file`, `write_test_file`(종류별 디렉토리, 문법 검사, `# so:` 메타데이터 파싱) (R4.4, R4.5, R13.3)
- [ ] 2.3 [MVP] `tools/runner.py`: pytest `--junitxml` 실행·파싱, xfail 집계 (R7.1)
- [ ] 2.4 [MVP] `tools/runner.py`: Hypothesis `Falsifying example` 반례 파싱, 시드 옵션 (R5.3, N3)
- [ ] 2.5 [MVP] `tools/coverage.py`: `coverage json` 파싱, 함수 단위 커버리지, `dynamic_context = test_function`으로 라인별 관련 테스트 기록 (R8.1, R8.2, §12)
- [x] 2.6 [MVP] `tools/analyzer.py`: AST 분석, 우선순위 점수, 트리맵 데이터 (R2.1~R2.3)
- [x] 2.7 [MVP] `tools/analyzer.py`: `public_view()` 본문 제거 뷰, `assert_no_implementation()` (최소 길이·연속 라인 기준) (R2.4, §2)
- [ ] 2.8 [MVP] 위 도구들의 단위 테스트

## Phase 3. 단일 에이전트 루프 (기준선)
- [x] 3.1 [MVP] `events.py`: 이벤트 모델(§13, `agent` 필드 포함), `EventBus`(JSONL + 구독자) (R12.1)
- [x] 3.2 [MVP] `state.py`: `RunState` (phase, 커버리지, 테스트 레지스트리, 버그, 역할별 토큰·이터레이션, 테스트별 수정 횟수)
- [x] 3.3 [MVP] `tools/registry.py`: 역할별 도구 등록, 공급자 중립 `ToolSpec`(Pydantic → JSON Schema), 디스패치, 예외 → `ToolResult(ok=False)`
- [ ] 3.4 [MVP] `llm.py`: `LLMClient` 인터페이스, `GeminiClient`(function calling 변환, RPM 스로틀, 429 백오프, 일일 요청 카운터, `llm_wait` 이벤트), `ScriptedLLM`, `CachedLLM`, 역할별 토큰 집계, `llm_log.jsonl` (N5, N7, N8, §7.1)
- [ ] 3.5 [MVP] `roles.py` + `loop.py`: `AgentRole`, 역할 공통 `AgentLoop` (§7)
- [ ] 3.6 [MVP] `prompts/single_agent.md`, `report_bug`, `finish`
- [ ] 3.7 [MVP] `orchestrator.py` 최소 버전: SETUP → ANALYZE → TEST_LOOP(single) → REPORT, 종료 조건 (R14)
- [ ] 3.8 [MVP] `cli.py`: `python -m agent.cli demo_targets/shopcalc --mode single`
- [ ] 3.9 가짜 LLM으로 루프 테스트
- [ ] 3.10 [MVP] 실제 LLM으로 데모 대상 실행, 커버리지 상승과 버그 탐지 결과 기록 ✅ **마일스톤 1: 에이전트가 돈다**

## Phase 4. 멀티 에이전트로 분리
- [x] 4.1 [MVP] `docs_index.py`: 문서 탐지와 순위, 요구사항 ID 추출 (§2.1) (R3.6, R3.10)
- [x] 4.2 [MVP] `spec_store.py`: 스펙 Pydantic 모델(§8), 근거 인용 문자열 대조(최소 길이 포함), `req_ref` 검증, `conflicts`, 항목 상태(active/invalidated) (R3.3, R3.7, R3.8)
- [x] 4.2b [MVP] `tools/spec_tools.py`: `list_interfaces`, `read_interface`, `read_docs`, `list_requirements`, `submit_spec` + 모든 출력에 누수 점검 (R3.1)
- [x] 4.3 [MVP] 정보 장벽 테스트: SpecAgent 도구 목록과 출력에 구현이 없는지 (§20)
- [ ] 4.4 [MVP] `prompts/spec_agent.md`, SPEC 단계를 Orchestrator에 추가, 스펙 커버리지 측정 (R3.2, R3.4, R3.5)
- [ ] 4.5 [MVP] TestAgent: `read_spec`, `write_test_file`의 `spec_ref` 검증, 특성화 분류, `prompts/test_agent.md` (R4)
- [ ] 4.6 [MVP] `tools/verdict.py`: `request_verdict`, `submit_verdict` + 근거 형식 검증 (R7.2~R7.4)
- [ ] 4.7 [MVP] Orchestrator 판정 중계: Judge 루프 생성, 판정 후 처리(§10 표), 스펙 무효화 → xfail(`xfail.json` + 시스템 `conftest.py`), Judge 종료 후 `agent_switched(test)` 재발행
- [ ] 4.8 [MVP] 수정 잠금: 실패 중인 스펙 연결 테스트는 `TEST_ERROR` 판정 없이 덮어쓰기 거부 (R7.5). 3회 수정 후에도 실패하면 xfail 처리 (R7.7)
- [ ] 4.9 [MVP] `prompts/judge.md`
- [ ] 4.10 가짜 LLM으로 판정 중계와 수정 잠금 테스트
- [ ] 4.11 [MVP] 실제 LLM으로 split 모드 실행, single 결과와 비교 ✅ **마일스톤 2: 역할 분리 효과 확인**

## Phase 5. 속성·메타모픽 테스트 강화
- [ ] 5.1 [MVP] TestAgent 프롬프트에 속성·메타모픽 작성 가이드와 예시 추가 (§9) (R5.1, R6.1)
- [ ] 5.2 [MVP] `tests/generated/strategies.py` 공용 전략 파일 지원 (에이전트가 작성, `write_test_file` 허용 경로에 포함)
- [ ] 5.3 [MVP] `property_result` 이벤트: 시도 입력 수, 반례 (R5.4, R6.3)
- [ ] 5.4 데모 대상에서 버그 #3(속성), #4(메타모픽)가 잡히는지 확인, 프롬프트 튜닝

## Phase 6. 뮤테이션 테스트
- [ ] 6.1 [MVP] `tools/mutation.py` 엔진: 연산자, 커버된 라인만, 샘플링 (R9.1)
- [ ] 6.2 [MVP] 실행: 백업 → 적용 → 테스트 → `finally` 복원, 판정, 처치한 테스트 종류 기록 (R9.2, R9.3, R9.5)
- [ ] 6.3 [MVP] 뮤턴트 이벤트, 종류별 점수
- [ ] 6.4 엔진 단위 테스트 (연산자별, 바이트 단위 복원, 해시 검증)
- [ ] 6.5 HARDEN 단계: `list_survived_mutants` 도구, TestAgent 재투입 (R9.4)

## Phase 7. 서버
- [ ] 7.1 [MVP] FastAPI: `POST /runs`(경로, 모드), `POST /runs/{id}/stop`, `GET /runs`, `GET /runs/{id}/report`
- [ ] 7.2 [MVP] `WS /ws/runs/{id}`: EventBus 구독 → 전송 (R11.1)
- [ ] 7.3 [MVP] 런을 백그라운드 태스크로 실행, 중지 처리
- [ ] 7.4 [MVP] 리플레이: JSONL 재생, 속도 조절 (R12.2, R12.3)
- [ ] 7.5 zip 업로드 입력 (R1.1)

## Phase 8. 프론트엔드
- [ ] 8.1 [MVP] Vite + React + TS 셋업, `useRunStream`, `runStore` 리듀서. 디자인 방향은 frontend-design 스킬로 먼저 정한다
- [ ] 8.2 [MVP] `MetricsHeader` + 단계 스텝퍼 (R11.8)
- [ ] 8.3 [MVP] `AgentIndicator` + 에이전트별 색 `AgentLog` (R11.2, R11.7)
- [ ] 8.4 [MVP] `CodeMap`: 트리맵, 커버리지 색, 스펙 유무 테두리 (R11.3)
- [ ] 8.5 [MVP] `VerdictScene`: 3단 카드, 판정 도장 애니메이션, 버그 카드로 이동, 문서 불일치 ⚠ 배지와 충돌 인용 (R11.4, §14)
- [ ] 8.6 [MVP] `PropertyCounter` (R11.5)
- [ ] 8.7 [MVP] `MutantArena` (R11.6)
- [ ] 8.8 [MVP] `BugCards` (R10.2)
- [ ] 8.9 `FunctionDetail`: 소스·스펙·테스트 탭 (R11.9)
- [ ] 8.10 [MVP] 시작 화면 (경로, 모드 선택) + 런 목록 / 리플레이
- [ ] 8.11 다듬기: 다크 테마, 레이아웃, 애니메이션 타이밍 ✅ **마일스톤 3: 전체 시연 가능**
- [ ] 8.12 (선택) `RequirementMatrix` 패널 + 문서 불일치 ⚠ 표시 (R11.10, §14)

## Phase 9. 리포트와 평가
- [ ] 9.1 [MVP] `report.json` + UI 요약 화면, 요구사항 충족 매트릭스, 문서 불일치 목록 (R15.1)
- [ ] 9.2 생성 테스트·스펙 zip 다운로드 (R15.2)
- [ ] 9.3 [MVP] 평가: 리포트 버그 위치와 `BUGS.md` 대조 → 탐지·오탐 수
- [ ] 9.4 [MVP] `experiments/compare_modes.py`: split vs single 각 3회, 끝난 런은 건너뛰고 이어서 실행(무료 등급 일일 한도 대비), 결과 표 저장 (R17, §19)
- [ ] 9.5 데모 대상 외 실제 프로젝트 1~2개로 실행해 결과 기록. 내가 Claude Code로 만든 프로젝트(요구사항 문서 있음) 1개, 문서가 빈약한 프로젝트 1개
- [ ] 9.6 (선택) 요구사항 문서를 숨긴 split 모드 실험 → 요구사항 문서가 오라클로서 갖는 효과 (§19)

## Phase 10. 마무리
- [ ] 10.1 [MVP] 시연용 런 녹화 → 리플레이 파일 확보 (split 1개, single 1개)
- [ ] 10.2 [MVP] README: 소개, 스크린샷/GIF, 실행 방법, 아키텍처 그림, 비교 실험 결과
- [ ] 10.3 발표 자료: 문제 제기("AI가 만든 코드는 요구사항대로인가?", 오라클 문제) → 관련 연구(Qodo Cover, Meta ACH, Agentic PBT, 문서 기반 오라클 연구)와 차이 → 역할 분리 구조 → 시연(판정 장면, 문서 불일치) → 비교 실험 → 요구사항 매트릭스 → 한계
- [ ] 10.4 (확장) Docker 샌드박스 (R13.4)
- [ ] 10.5 (확장) 크래시 퍼징 강화, 반례 축소 애니메이션
- [ ] 10.6 (확장) 자기 검증: SpecOracle의 `docs/requirements.md`를 근거로 SpecOracle 자신을 검증하는 런 시연
