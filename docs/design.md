# 설계 문서 — SpecOracle

> 요구사항은 `docs/requirements.md` 참고. 이 문서의 `R#`, `N#` 표기는 요구사항 ID다.

## 1. 아키텍처 개요

```
┌──────────────────────────── Browser (React) ─────────────────────────────┐
│ 지표 헤더 │ 에이전트 표시 │ 코드 지도 │ 판정 장면 │ 뮤턴트 아레나 │ 로그 │ 버그 │
└────────────────────────────────▲─────────────────────────────────────────┘
                                 │ WebSocket (이벤트 스트림)
┌────────────────────────────────┴─────────────────────────────────────────┐
│                          FastAPI 서버 (server/)                           │
└───────────────┬──────────────────────────────────▲───────────────────────┘
                │ start                             │ emit(event)
┌───────────────▼──────────────────────────────────┴───────────────────────┐
│                       Orchestrator (agent/orchestrator.py)                │
│   단계 순서 · 종료 조건 · 예산 · 판정 요청 중계                              │
│                                                                          │
│   ┌──────────────┐     ┌──────────────┐  request_verdict  ┌────────────┐ │
│   │ 🔍 SpecAgent  │────▶│ 🧪 TestAgent  │─────────────────▶│ ⚖️ Judge    │ │
│   │  블랙박스      │ 스펙 │  화이트박스    │◀─────────────────│  판정       │ │
│   └──────┬───────┘     └──────┬───────┘      verdict      └─────┬──────┘ │
│          │ 공개 인터페이스 뷰만  │ 구현+커버리지+스펙              │ 전부     │
│   ┌──────▼─────────────────────▼─────────────────────────────────▼──────┐ │
│   │ ToolRegistry: 역할별 도구 세트 (정보 장벽은 여기서 강제)               │ │
│   └─────────────────────────────────────────────────────────────────────┘ │
│   RunState · SpecStore · EventBus → JSONL 런 로그                          │
└───────────────┬──────────────────────────────────────────────────────────┘
                │ subprocess (timeout)
┌───────────────▼──────────────────────────────────────────────────────────┐
│   샌드박스: runs/{run_id}/workspace/ (대상 복사본 + venv + tests/generated) │
└──────────────────────────────────────────────────────────────────────────┘
```

**설계 원칙**
1. **에이전트 루프는 직접 구현한다.** 프레임워크 없이 LLM의 function calling(tool use)으로 루프를 짠다. LLM 호출은 공급자 중립 `LLMClient`를 거친다(§7.1). 세 에이전트는 같은 `AgentLoop` 클래스를 쓰고, 역할(`AgentRole`)에 따라 시스템 프롬프트와 도구 세트만 다르다.
2. **경계는 도구로 강제한다.** "구현을 보지 마라"를 프롬프트로만 말하지 않는다. 스펙 에이전트에게는 구현을 읽는 도구 자체를 주지 않는다.
3. **판단은 LLM, 규칙은 코드.** (3장)
4. **모든 것은 이벤트다.** 상태 변화는 전부 이벤트로 발행하고 JSONL로 저장한다. 리플레이는 이 로그를 다시 흘려보내는 것이다.
5. **에이전트 코어는 UI와 독립적이다.** CLI로도 돌아간다.

## 2. 에이전트 구성과 정보 장벽

| 에이전트 | 목적 | 볼 수 있는 것 | 볼 수 없는 것 | 산출물 |
|---|---|---|---|---|
| 🔍 SpecAgent | 의도된 동작 명세 | 공개 인터페이스 뷰(시그니처, 타입 힌트, 독스트링, 클래스 구조), 요구사항 문서, 설계·지시 문서, README, `docs/` | 함수 본문, 커버리지, 테스트 결과 | `specs/<module>.json` |
| 🧪 TestAgent | 테스트 작성·실행·보완 | 구현 소스, 커버리지, 스펙, 테스트 결과, 판정 결과 | (제한 없음) | `tests/generated/**` |
| ⚖️ Judge | 스펙 연결 테스트 실패 판정 | 스펙 항목과 근거, 원문 문서, 테스트 코드, 실패 출력, 구현 소스 | — | 판정 (Verdict) |

**코드 분석 (R2.1~R2.3)**: `analyzer.analyze_project(root)`가 대상 프로젝트의 `.py` 파일을 AST로 읽어 모듈별 함수·클래스·메서드, 시그니처, 타입 힌트, 독스트링, 분기 수를 뽑는다. 테스트 파일(`tests/`, `test/`, `test_*.py`, `*_test.py`, `conftest.py`), 가상환경(`pyvenv.cfg`가 있는 디렉토리와 `venv/`, `env/`, `site-packages/`), 빌드 산출물(`build/`, `dist/`), `node_modules/`, `__pycache__/`, 숨김 디렉토리는 제외하고, `src/` 레이아웃이면 `src/`를 모듈 경로에서 뺀다.
- **분기 수**: 함수 안의 결정 지점 수. `if`·`elif`·조건식, `for`·`while`, `except` 절, `match`의 `case`, 컴프리헨션의 `if`, `and`/`or`의 추가 피연산자를 하나씩 센다. 함수 안에 정의된 함수의 분기도 바깥 함수에 포함한다.
- **우선순위 점수 (참고용)**: `(1 + 분기 수) × (1 - 라인 커버리지)`. 커버리지를 모르면 0으로 본다. 에이전트에게 참고 정보로만 준다 (§3).
- **코드 지도**: 프로젝트 → 파일 → 함수(메서드는 `Class.method`) 3단 트리. 모든 노드에 `loc`, `branches`를 단다 (§13 `project_analyzed`). 파일·프로젝트의 `loc`는 전체 줄 수라서, 트리맵의 크기는 잎(함수) 노드의 `loc`로만 계산한다.

**공개 인터페이스 뷰 생성 (R2.4)**: `analyzer.public_view(source)`가 AST에서 함수·메서드 본문을 독스트링과 `...`만 남기고 지운 소스를 만든다. 결과는 AST를 다시 출력한 것이라 주석은 남지 않는다.
- **남기는 것**: 모듈·클래스 독스트링, import, 함수 시그니처(기본값 포함)와 데코레이터, public 클래스, 클래스·모듈 수준 대입문의 이름과 타입 표기.
- **빼는 것**: private 함수·클래스(`_`로 시작). 단 `__init__` 같은 dunder 메서드는 객체를 만드는 방법이 인터페이스의 일부이므로 남긴다. 그 밖의 최상위 실행문(`if __name__ == "__main__":`, `try`, 최상위 함수 호출 등)도 뺀다.
- **값 가리기** (2026-12-05 변경): 모듈 상수·클래스 속성의 **값**은 타입 표현일 때만 남기고 나머지는 `...`로 가린다.
  - **남기는 값**: 이름(`Money = Decimal`), 속성 접근, 제네릭 표기(`list[int]`, `Literal["gold"]`), `int | None` 같은 합집합, `None`, 타입을 만드는 호출(`TypeVar`, `NewType`, `ParamSpec`, `TypeVarTuple`).
  - **가리는 값**: 그 밖의 모든 값. 숫자·문자열·bool 상수, 일반 함수 호출(`Decimal("0.1")`, `re.compile(...)`), 계산식, 람다, 컴프리헨션, dict·list 리터럴. 그리고 마지막 이름이 전부 대문자인 상수 별칭(`ROUNDING = ROUND_HALF_UP`, `DEFAULT = Grade.GOLD`)도 가린다. 문법만으로는 타입 별칭과 상수 별칭을 가를 수 없어 상수 이름 관례로 구분한다.
  - **변경 이유**: 처음 설계는 모듈 상수를 그대로 남겼다. 하지만 `FREE_SHIPPING_THRESHOLD = 50000`, `VIP_RATE = Decimal("0.1")`, `COUPON_PREFIX = "WELCOME"` 같은 값은 구현의 일부다. 값 자체가 버그라면 SpecAgent가 그 값을 사실로 받아 적게 되어, 문서만으로 정답을 정한다는 원칙이 깨진다. 처음에는 문자열과 "문자열만 받는 호출"을 남겼으나, 검토에서 `Decimal("0.1")`이 그대로 새는 것을 확인하고 타입 표현만 남기도록 좁혔다.
  - **남는 한계**: 함수 기본값(`rate: float = 0.1`), 데코레이터 인자(`@validate(max_qty=100)`), 클래스 키워드 인자, `Annotated[float, 0.1]` 같은 타입 표기 속 값은 인터페이스 표기의 일부라 남는다. `RATES["vip"]` 같은 문자열 키 조회도 키 이름이 남는다. 누수 색인(아래)은 함수 본문만 담으므로, 가린 상수 값은 SpecAgent 도구가 `.py` 파일을 직접 읽지 못하게 하는 것(§11)으로 막는다.

**누수 점검**: SpecAgent의 모든 도구 출력은 반환 전에 `assert_no_implementation(text, index)`로 검사한다. 원본 소스의 함수 본문 라인이 포함되어 있으면 오류를 기록하고 해당 출력을 차단한다. 비교는 공백을 정규화(공백 묶음을 한 칸으로, 앞뒤 공백 제거)한 라인 단위로 하되, `return result`, `pass`처럼 짧고 흔한 라인 때문에 정상 문서가 막히지 않도록 정규화 후 `SO_LEAK_MIN_LINE_CHARS`(기본 20자) 이상인 본문 라인만 대상으로 한다. 짧은 라인이라도 본문과 연속 3줄 이상 일치하면 차단한다. 이 함수는 단위 테스트로 검증한다.
- **본문의 범위**: private·중첩 함수를 포함한 모든 함수의 본문에서 독스트링을 뺀 라인. 시그니처와 데코레이터는 공개 인터페이스 뷰에도 나오므로 본문이 아니다. 빈 줄은 비교에서 뺀다.
- **API**: `ImplementationIndex.from_sources()`로 원본 본문 라인을 한 번 색인하고, `find_implementation_leaks(text, index)`는 누수 목록을 돌려준다. `assert_no_implementation(text, index)`는 누수가 있으면 `ImplementationLeakError`를 던진다. 도구 계층(§11)은 이 예외를 잡아 `ToolResult(ok=False)`로 바꾼다.

### 2.1 요구사항 문서와 근거 순위 (R3.6~R3.10)

> 범위 원칙: 이 기능은 SpecAgent의 입력과 스펙 형식만 넓힌다. 에이전트 구성, 루프, 판정 흐름은 그대로다.

**문서 탐지** (`agent/docs_index.py`의 `discover()`):

| 종류 | 패턴 (`.md`만, `requirements.txt`는 제외) | 순위 |
|---|---|---|
| requirements | `requirements.md`, `REQUIREMENTS.md`, `SPEC*.md`, `docs/**/requirements*.md`, `.kiro/specs/**/requirements.md` | 1 |
| design | `design.md`, `docs/**/design*.md` | 2 |
| agent_instructions | `CLAUDE.md`, `AGENTS.md`, `prompts/**/*.md` | 2 |
| readme | `README*.md` | 3 |
| docs | 그 밖의 `docs/**/*.md` | 3 |
| docstring | 공개 인터페이스 뷰의 독스트링 | 4 |
| signature | 함수명, 타입 힌트 | 5 |

- **패턴 해석**: 디렉토리가 없는 패턴(`requirements.md`, `SPEC*.md`, `design.md`, `CLAUDE.md`, `AGENTS.md`, `README*.md`)은 어느 깊이의 파일 이름에도 맞춘다. `docs/**`, `prompts/**`, `.kiro/specs/**`는 프로젝트 루트 기준이다. `SPEC*`만 대소문자를 구분하고 나머지 파일 이름은 구분하지 않는다. 여러 종류에 맞으면 표의 위쪽 종류를 쓰고, 어느 패턴에도 맞지 않는 `.md`(예: `CHANGELOG.md`)는 근거 후보가 아니다.
- **제외**: analyzer와 같은 제외 디렉토리(테스트·가상환경·빌드 산출물·숨김 디렉토리, §2)를 쓰되 `.kiro/`는 들어간다. `BUGS.md`는 샌드박스에서 빠지더라도 탐지 단계에서 한 번 더 뺀다 (CLAUDE.md "절대 하지 말 것"). 심볼릭 링크는 따라가지 않는다. `.md` 이름으로 구현 소스나 루트 밖 파일을 가리켜 정보 장벽을 우회할 수 있기 때문이다.
- **`SO_USE_REQUIREMENT_DOCS=false`**: requirements 종류만 목록에서 뺀다 (§19 추가 실험). 나머지 순위는 그대로다.

**왜 요구사항이 독스트링보다 위인가**: AI가 만든 프로젝트에서 독스트링은 AI가 코드와 함께 쓴 것이라, 코드의 버그를 그대로 설명하고 있을 수 있다. 요구사항 문서는 구현 전에 사람이 쓴 것이다.

**요구사항 ID 추출**: `list_requirements` 도구가 정규식(`SO_REQ_ID_PATTERNS`, 기본 `R\d+(\.\d+)*`, `REQ-\d+`, `FR-\d+`)으로 ID와 해당 문장을 뽑는다. EARS 문장(`WHEN ... SHALL`)이면 표시한다. ID가 없는 문서는 헤더 경로를 ID로 쓴다 (예: `requirements.md#할인-규칙`). 이 도구는 추출만 한다. 어떤 요구사항이 어떤 함수에 해당하는지는 SpecAgent가 판단한다.
- **추출 대상**: requirements 종류 문서만. 함수 `docs_index.extract_requirements(text, source, patterns)`가 문서 하나를 처리한다.
- **ID 정의로 보는 것**: 목록 기호·헤더 기호·굵게 표시(`**`)를 걷어낸 뒤 **줄 맨 앞**에 오는 ID(`- R1.1 WHEN ...`, `### R1. 프로젝트 입력`)와 표의 첫 칸 ID(`| REQ-3 | ... |`)만 정의로 본다. 문장 중간의 ID(`(R3.6, R3.10)`)는 참조라서 뽑지 않는다. 코드 블록 안은 보지 않는다. 같은 ID가 다시 나오면 처음 것만 쓴다.
- **문장**: ID 뒤의 나머지 텍스트에, 바로 아래 더 깊게 들여쓴 줄(하위 목록)을 이어 붙이되, 하위 줄이 다른 ID를 정의하면(`  - R1.1 ...`) 거기서 멈춘다. 표는 나머지 칸을 ` | `로 잇는다. `SHALL`이 들어 있으면 EARS로 표시한다.
- **헤더 경로 ID**: 문서에 패턴 ID가 하나도 없을 때만 쓴다. 본문이 있는 헤더마다 `<경로>#<앵커>`를 ID로, 헤더 아래 본문(다음 헤더 전까지)을 문장으로 쓴다. 앵커는 GitHub 방식(소문자, 공백 → `-`, 글자·숫자·`-`·`_` 외 제거, 중복은 `-1`, `-2`)이다.

**설계 문서의 코드 블록**: design.md 등에 의사코드가 있을 수 있다. 의도를 담은 것으로 보고 허용하되, `assert_no_implementation()`이 실제 소스와 일치하는 라인은 여전히 차단한다.

**문서 불일치**: 같은 대상에 대해 문서끼리 다른 말을 하면 SpecAgent는 순위가 높은 문서를 기준으로 항목을 만들고, 다른 문서의 인용을 `conflicts`에 기록한다. 이는 리포트의 "문서 불일치" 목록이 된다. AI로 만든 프로젝트에서는 요구사항과 독스트링이 어긋나는 일이 흔하므로, 이것 자체가 유용한 발견이다.

**요구사항 문서가 없을 때**: 순위 3~5만으로 동작한다 (R3.10).

## 3. 자율성 원칙 (R16)

| LLM이 정한다 | 시스템 코드가 정한다 |
|---|---|
| 어느 모듈·함수부터 볼지 | 단계 순서 (SPEC → TEST → MUTATION → ...) |
| 어떤 도구를 쓸지 | 역할별 도구 세트, 정보 장벽 |
| 예시/속성/메타모픽/특성화 중 어떤 테스트를 쓸지 | 쓰기 경로 제한 |
| 스펙 항목의 내용과 확신도 | 근거 없는 스펙 항목 거부 |
| 실패 시 판정을 요청할지, 특성화 테스트를 고칠지 | 실패 중인 스펙 연결 테스트 수정 시 `TEST_ERROR` 판정 요구 |
| 판정 결과와 근거 | 판정에 근거 인용이 있는지 형식 검증 |
| 언제 작업이 충분한지 (`finish`) | 종료 조건, 예산 상한 |

**하지 말 것**: `for func in functions: generate_test(func)` 같은 고정 순회. 우선순위 점수는 계산해서 **참고 정보로 제공**하지만, 무엇을 할지는 에이전트가 고른다.

## 4. 기술 스택

| 영역 | 선택 | 이유 |
|---|---|---|
| 언어 | Python 3.11+ | 대상도 Python, AST 활용 |
| LLM | Gemini API (`google-genai`), **무료 등급** | function calling. 비용 0. 모델명은 `.env`, 역할별 override 가능. `LLMClient` 인터페이스 뒤에 두어 교체 가능 (§7.1, §16.1) |
| 테스트 | pytest + `--junitxml`, Hypothesis | 예시·속성·메타모픽 테스트 |
| 커버리지 | coverage.py (`branch = True`, `dynamic_context = test_function`, `coverage json`) | 라인·브랜치·함수 단위. 동적 컨텍스트로 라인별 관련 테스트를 알아내 뮤테이션 때 사용 (§12) |
| 뮤테이션 | 자체 구현 경량 엔진 (AST) | 이벤트를 세밀하게 발행, 외부 CLI 변화 영향 없음 |
| 서버 | FastAPI + uvicorn + WebSocket | |
| 데이터 모델 | Pydantic v2 | 스펙, 이벤트, 도구 입출력 검증 |
| 프론트엔드 | React + Vite + TypeScript | localhost에서 WebSocket만 받는 단일 페이지라 서버 렌더링이 필요 없음. 화면 디자인은 frontend-design 스킬 활용 |
| 시각화 | D3 (트리맵), Framer Motion | |
| 품질 | ruff, pytest | |

## 5. 디렉토리 구조

```
spec-oracle/
├── CLAUDE.md
├── README.md
├── .env.example
├── pyproject.toml
├── docs/
│   ├── requirements.md
│   ├── design.md
│   └── tasks.md
├── agent/
│   ├── config.py
│   ├── orchestrator.py      # 단계 진행, 종료 조건, 판정 중계, 모드 분기
│   ├── loop.py              # AgentLoop (역할 공통)
│   ├── roles.py             # AgentRole 정의: 프롬프트, 도구 세트, 최대 이터레이션
│   ├── llm.py               # LLMClient 인터페이스, GeminiClient, ScriptedLLM, 캐시·한도·재시도·로그 (§7.1)
│   ├── state.py             # RunState
│   ├── spec_store.py        # 스펙 저장·조회·검증 (Pydantic)
│   ├── docs_index.py        # 문서 탐지·순위, 요구사항 ID 추출 (§2.1)
│   ├── events.py            # 이벤트 모델, EventBus, JSONL
│   ├── prompts/
│   │   ├── spec_agent.md
│   │   ├── test_agent.md
│   │   ├── judge.md
│   │   └── single_agent.md  # 비교 실험용 단일 모드
│   ├── tools/
│   │   ├── registry.py      # 역할별 도구 등록, 스키마, 디스패치
│   │   ├── fs.py            # safe_path, read_file, write_test_file
│   │   ├── analyzer.py      # analyze_project, public_view, get_function_context
│   │   ├── spec_tools.py    # list_interfaces, read_interface, read_docs, submit_spec
│   │   ├── runner.py        # run_tests (+ Hypothesis 반례 파싱)
│   │   ├── coverage.py      # get_coverage
│   │   ├── verdict.py       # request_verdict, submit_verdict
│   │   ├── mutation.py      # 뮤테이션 엔진, run_mutation
│   │   ├── source_tools.py  # analyze_project, get_function_context 도구
│   │   └── report.py        # report_bug, finish
│   ├── sandbox.py
│   └── cli.py
├── server/
│   ├── main.py
│   └── runs.py              # 런 관리, 리플레이
├── web/src/
│   ├── App.tsx
│   ├── hooks/useRunStream.ts
│   ├── store/runStore.ts    # 이벤트 리듀서
│   └── components/
│       ├── MetricsHeader.tsx
│       ├── AgentIndicator.tsx
│       ├── CodeMap.tsx
│       ├── VerdictScene.tsx
│       ├── PropertyCounter.tsx
│       ├── MutantArena.tsx
│       ├── AgentLog.tsx
│       ├── BugCards.tsx
│       └── FunctionDetail.tsx
├── demo_targets/shopcalc/
│   ├── docs/requirements.md # 요구사항 (EARS, ID 포함) — 1순위 근거
│   ├── README.md            # Claude Code가 생성
│   ├── shopcalc/...
│   └── BUGS.md              # 정답지 (샌드박스 복사 금지)
├── experiments/
│   └── compare_modes.py     # 분리 vs 단일 비교 (R17)
├── runs/                    # gitignore
└── tests/                   # SpecOracle 자체 테스트
```

샌드박스 안의 생성물:
```
runs/{run_id}/workspace/
├── specs/<module>.json
└── tests/generated/
    ├── conftest.py          # 시스템이 작성: xfail.json을 읽어 마킹 (§10)
    ├── xfail.json           # 시스템이 작성: {test_id: {reason, strict}}
    ├── strategies.py        # TestAgent가 작성하는 공용 Hypothesis 전략
    ├── example/
    ├── property/
    ├── metamorphic/
    └── characterization/
```

## 6. 오케스트레이션과 단계

```
SETUP ─▶ ANALYZE ─▶ SPEC ─▶ TEST_LOOP ─────────▶ MUTATION ─▶ HARDEN ─▶ REPORT ─▶ DONE
                     🔍      🧪 ⇄ ⚖️ (필요할 때)      (엔진)       🧪
```

| 단계 | 담당 | 내용 |
|---|---|---|
| SETUP | 시스템 | 복사, venv, 의존성 설치 |
| ANALYZE | 시스템 | AST 분석, 공개 인터페이스 뷰, 코드 지도 데이터, 문서 탐지, baseline 측정(어느 파일이 소스인지 분석 결과가 있어야 잴 수 있어 SETUP에서 옮겼다) |
| SPEC | SpecAgent | 모듈을 스스로 골라 읽고 함수별 스펙 제출. 모든 공개 함수를 다루거나 이터레이션 상한(`SO_MAX_ITER_SPEC_PER_MODULE` × 모듈 수, 전체 합계)에 도달하면 종료. 모듈별 배분은 에이전트가 정한다 |
| TEST_LOOP | TestAgent (+ Judge) | 테스트 작성 → 실행 → 실패 처리 → 커버리지 확인 반복. 판정이 필요하면 `request_verdict` |
| MUTATION | 시스템 (엔진) | 뮤턴트 생성·실행 |
| HARDEN | TestAgent | 생존 뮤턴트를 보고 테스트 추가 (선택) |
| REPORT | 시스템 | 리포트 생성, 원본 해시 검증 |

**판정 중계**: TestAgent가 `request_verdict(test_id)`를 호출하면 Orchestrator가 Judge용 `AgentLoop`를 새로 띄우고(짧은 루프, 최대 6 이터레이션), Judge가 `submit_verdict`를 호출하면 그 결과를 TestAgent의 도구 결과로 돌려준다. Judge는 판정마다 새 대화로 시작해 이전 판정에 끌려가지 않게 한다. Judge 루프가 끝나면 Orchestrator가 `agent_switched(agent=test)`를 다시 발행해 UI의 현재 에이전트 표시를 되돌린다.

**단일 모드 (R17)**: SPEC 단계와 Judge를 건너뛴다. `single_agent` 역할 하나가 구현을 보고 기대값을 직접 정하며, 실패 원인도 스스로 판단해 `report_bug`로 보고한다. 나머지(뮤테이션, 리포트, 이벤트)는 같다.

**구현 메모 (tasks 3.7, `agent/orchestrator.py`)**
- **지금 되는 것**: 단일 모드의 SETUP → ANALYZE → TEST_LOOP → REPORT → DONE. 분리 모드는 4.4부터 더하고 그전에는 시작할 때 거부한다. MUTATION·HARDEN은 Phase 6에서 더한다.
- **종료 사유 (R14.2)**: R14.1의 조건에 더해, 조건이 아니어도 런이 끝나는 경우를 구분해 기록한다.
  - `agent_finished`: 에이전트가 `finish`를 불렀다
  - `setup_failed`: 의존성 설치에 실패했거나 분석할 함수가 없다. 설치 로그의 끝부분을 `error`에 담는다(R1.3). 에이전트는 시작하지 않는다
  - `llm_error`: LLM을 부를 수 없다(키·모델 이름 오류, 재시도 실패)
  - `error`: 예상하지 못한 내부 오류
- **어떻게 끝나든 리포트를 남긴다.** 위의 모든 경우에 REPORT를 거쳐 `run_finished`를 마지막 이벤트로 낸다. `run_finished`가 없으면 UI와 리플레이가 런이 끝났는지 알 수 없다. 프로세스가 강제로 죽은 경우만 예외다.
- **기준 커버리지 (R1.4)**: 대상의 기존 테스트(`test_*.py`, `*_test.py`)를 따로 실행해 `baseline: true`를 단 `coverage_update`로 남긴다. 이 값은 시작점 기록일 뿐 현재 커버리지, 목표 달성, 개선 없음 판단에 쓰지 않는다. 이후 커버리지는 생성한 테스트만으로 잰다. 둘을 섞으면 에이전트가 만든 테스트의 몫을 알 수 없다. 기존 테스트가 없으면 0이다. 기존 테스트가 실패하거나 실행되지 않아도 런은 계속하고 이유를 리포트에 적는다. 기존 테스트끼리 서로 import할 수 있게 `--import-mode`는 pytest 기본값(`prepend`)을 쓴다.
- **목표 달성 확인**: 마지막 측정이 부분 실행이거나 그 뒤에 테스트를 다시 썼으면 전체를 다시 실행해 목표에 닿았는지 확인한다(§7). 전체 실행에 실패하면 마지막 값을 믿고 끝낸다. 전체 실행 결과가 누적값보다 낮으면 개선 없음의 기준이 되는 최고치도 그 값으로 낮춘다. 부풀려진 값과 비교하면 실제로 나아져도 개선 없음이 된다.
- **대상에 있던 `tests/generated/`**는 복사하지 않고 리포트에 적는다. SpecOracle이 만든 테스트를 넣어 둔 프로젝트를 다시 돌리면, 앞선 테스트가 이번 에이전트의 몫으로 잡혀 바로 목표 달성이 되기 때문이다.
- **최종 수치**: REPORT에서 생성한 테스트 전체를 한 번 더 실행해 커버리지를 새로 잰다(§11). 이 실행이 실패하면 마지막 값을 쓰고 이유를 적는다.
- **중지**: 실행 중인 태스크가 취소되면(CLI의 Ctrl+C, 7.3의 중지 버튼) 돌고 있는 subprocess를 죽이고 `user_stop`으로 끝낸다. 최종 실행은 하지 않는다.
- **첫 메시지**: 프로젝트 규모, 탐지된 문서 목록, 기준 커버리지. 어떤 함수부터 볼지는 알려주지 않는다(§3).
- **`report.json`**: 3.7에서는 종료 사유, 시작·종료 커버리지, 테스트 수, 버그, 토큰·이터레이션, 소요·대기 시간, 원본 불변 여부만 담는다. 나머지(R15.1)는 9.1이다. 원본이 바뀌었으면 바뀐 파일을 적는다.
- **한계**: 부분 실행으로 부풀려진 값과 전체 실행 값이 번갈아 나오면 실제로 나아지지 않아도 진전으로 세어 개선 없음 종료가 늦어질 수 있다(이터레이션 상한이 막는다). 런 태스크가 시작되기도 전에 취소되면 아무 기록도 남지 않는다. 중지 버튼(7.3)에서 다룬다. 실행한 테스트가 워크스페이스의 소스를 바꾸는 것은 아직 알아채지 못한다(6.2의 해시 검증에서 다룬다).
- **경로**: 이벤트와 리포트에는 런 디렉토리의 절대 경로를 남기지 않는다. 녹화한 런을 공개할 수 있기 때문이다.

## 7. 에이전트 루프 (역할 공통)

```python
class AgentLoop:
    def __init__(self, role: AgentRole, state: RunState, tools: ToolRegistry, bus: EventBus): ...

    async def run(self, initial_message: str) -> AgentOutcome:
        self.bus.emit("agent_switched", agent=self.role.name)
        messages = [user_msg(initial_message)]

        for i in range(self.role.max_iterations):
            if self.state.should_stop(self.role):
                break
            resp = await self.llm.create(system=self.role.system_prompt,
                                         tools=self.tools.schemas_for(self.role),
                                         messages=messages)
            self.state.add_tokens(self.role.name, resp.usage)
            messages.append(assistant_msg(resp.content))
            self.emit_thoughts(resp.content)                 # → agent_thought

            calls = tool_uses(resp.content)
            if not calls:
                nudge = self.role.nudge(self.state)          # 할 일이 남았으면 다음 지시
                if nudge is None:
                    break
                messages.append(user_msg(nudge))
                continue

            results = []
            for call in calls:
                self.bus.emit("tool_call", agent=self.role.name, name=call.name, input=call.input)
                out = await self.tools.dispatch(self.role, call.name, call.input, self.state)
                self.bus.emit("tool_result", agent=self.role.name, name=call.name,
                              ok=out.ok, summary=out.summary)
                results.append(tool_result(call.id, out.for_llm()))
                if out.terminal:                             # finish / submit_verdict
                    return self.outcome(out)
            messages.append(user_msg(results))
            self.compact_if_needed(messages)

        return self.outcome(None)
```

**컨텍스트 관리**: 도구 결과는 `for_llm()`에서 요약본만 보낸다(실패 테스트는 이름, 에러 타입, 트레이스백 마지막 15줄, 반례). 메시지가 임계값을 넘으면 오래된 tool_result를 한 줄 요약으로 치환한다. 핵심 상태(커버리지, 남은 미커버 함수, 판정·버그 목록)는 `RunState`에 있으므로 단계 전환이나 압축 시 다시 넣어준다. 컨텍스트를 짧게 유지하는 것은 무료 등급의 분당 토큰 한도 때문에도 중요하다.

**RunState (tasks 3.2)**: 런의 현재 상태(단계, 현재 에이전트, 예산, 커버리지, 테스트 레지스트리, 판정, 버그, 종료 사유)를 모은 객체다.
- **이벤트로만 바뀐다.** 상태를 바꾸는 메서드는 `apply(event)` 하나뿐이고, `bind(bus)`로 `EventBus` 구독자가 된다. 그래서 `events.jsonl`을 처음부터 다시 적용하면(`RunState.from_events`) 같은 상태가 나온다 (설계 원칙 5, R12). 위 루프 의사코드의 `state.add_tokens(...)`는 실제로는 `bus.emit("budget_update", state.budget_after(agent, tokens))`다. `budget_after`는 다음 누적값을 계산만 하고 상태를 바꾸지 않는다.
- **테스트 ID**는 pytest node id(`<file>::<name>`, 클래스 안이면 `<file>::<Class>::<name>`)다. `test_written`의 `file`과 `tests[].name`(클래스 안이면 `Class::name`)으로 만든다.
- **테스트 상태**는 `test_run`의 `outcomes`(테스트 ID → 결과)로 갱신한다. `outcomes`가 없으면 `failures`에 있는 테스트만 실패로 표시한다. 실행되지 않은 테스트의 상태는 그대로 둔다.
- **수정 횟수 (R7.7)**: 실패 중인 테스트가 `test_written`으로 다시 쓰일 때만 센다. 러너(2.2 `write_test_file`)가 내용이 바뀌지 않은 테스트에 `changed: false`를 주면 세지 않는다. 같은 파일의 다른 테스트를 고치느라 함께 다시 쓰인 테스트까지 세지 않기 위해서다.
- **수정 허가 (R7.5)**: `TEST_ERROR` 판정은 그 테스트에 수정 허가 한 번을 준다. 실패 중인 테스트를 실제로 다시 쓰면 허가를 쓴 것으로 본다. `modification_block_reason(test_id)`는 실패 중인 스펙 연결 테스트이고 허가가 없으면 거부 이유를, 아니면 `None`을 돌려준다. 실제 차단은 4.8 `write_test_file`이 한다.
- **테스트 삭제**: `test_written`은 파일 전체를 다시 쓴 결과이므로, 같은 파일에서 이번 목록에 없는 테스트는 레지스트리에서 지운다. 실패 중인 스펙 연결 테스트를 지워서 잠금을 피하는 것은 4.8 `write_test_file`이 막는다.
- **커버리지 값**은 0~1 비율이다(`coverage_update`의 `total_line`, `total_branch`, `functions`).
- **xfail로 보는 경우**: `SUSPECTED_BUG`·`INCONCLUSIVE` 판정을 받은 테스트, `spec_invalidated`된 항목을 `spec_ref`로 가리키는 테스트(무효화 뒤에 쓰인 테스트 포함. 유효한 항목으로 바꿔 가리키면 다시 잠금 대상이다). 이들은 `failing_spec_tests`에서 빠진다.
- **종료 조건 (R14.1) `should_stop(agent)`**: 이미 `run_finished`면 그 사유. 그 밖에는 아래 순서로 처음 맞는 사유를 돌려준다.
  - `token_budget`: 전체 토큰 ≥ `SO_MAX_TOKENS_BUDGET`
  - `daily_quota`: `requests_today` ≥ `SO_LLM_DAILY_REQUEST_LIMIT` (설정했을 때만)
  - `max_iterations`: SpecAgent는 전체 합계 ≥ `SO_MAX_ITER_SPEC_PER_MODULE` × 모듈 수(`project_analyzed`의 파일 수, 0이면 1), TestAgent·단일 에이전트는 ≥ `SO_MAX_ITER_TEST`. Judge는 판정마다 루프 자체의 상한(`SO_MAX_ITER_JUDGE`)만 쓴다.
  - `coverage_target`: `TEST_LOOP` 단계의 TestAgent·단일 에이전트에만. 라인 커버리지 ≥ 목표이고 `unhandled_failures`가 비어 있을 때. 실패를 에이전트에게 보여주기도 전에 끝나 찾은 버그를 보고하지 못하는 것을 막는다(2026-12-13 R14.1 변경). `unhandled_failures`는 마지막 실행에서 실패했고, xfail 처리되지 않았고, 버그의 `tests`로 보고되지도 않은 테스트다. 보고한 뒤 내용이 바뀐 테스트는 다시 보고해야 한다. 아직 실행하지 않은 테스트는 여기 들지 않는 대신, 테스트를 쓴 뒤 전체 실행이 없었으면(`tests_unmeasured`) 끝내기 전에 확인 실행을 한다(§6). 끝내 처리하지 못하면 `no_progress`나 이터레이션 상한이 런을 끝낸다
  - `no_progress`: `TEST_LOOP` 단계의 TestAgent·단일 에이전트에만. 마지막으로 라인 커버리지가 최고치를 넘거나 버그가 보고된 뒤 TestAgent·단일 에이전트 이터레이션이 `SO_NO_PROGRESS_LIMIT`번 지남
  - `user_stop`은 서버의 중지 요청(7.3)이나 Ctrl+C로 런 태스크가 취소되면 Orchestrator가 기록한다 (§6).

**구현 메모 — 루프 (tasks 3.5, `agent/loop.py`, `agent/roles.py`)**
- **`AgentRole(name, system_prompt, max_iterations, nudge)`**: 도구 세트는 여기 두지 않는다. 역할 이름으로 `ToolRegistry`가 정한다(§11). `max_iterations`는 루프 하나의 상한이고(Judge용, 없으면 `None`), 런 전체 상한은 `RunState.should_stop`이 본다. `nudge(state)`는 도구를 부르지 않고 말만 했을 때 보낼 다음 지시이며, 할 일이 없으면 `None`을 돌려준다.
- **`AgentOutcome(ended_by, result, stop_reason, error, iterations)`**: `ended_by`는 `terminal`(finish·submit_verdict 성공), `stopped`(종료 조건, 사유는 `stop_reason`), `idle`(nudge가 없음), `iteration_cap`(루프 상한), `llm_error`. 루프는 예외를 밖으로 던지지 않는다.
- **종료 조건은 LLM을 부르기 직전마다 본다.** 한 응답에 도구 호출이 여러 개면 순서대로 모두 실행하되, 종료 도구가 성공하면 나머지는 실행하지 않는다. 호출 하나하나가 아니라 응답 하나가 이터레이션 1회다.
- **목표 달성 확인**: 부분 실행은 앞선 커버리지에 합쳐지므로, 고치거나 지운 테스트의 몫이 남아 실제보다 높을 수 있다. `coverage_target`으로 끝내기 전에 `confirm_target`(Orchestrator가 준다)을 불러 전체 실행으로 다시 잰다. 목표에 못 미치면 잰 값을 알려주고 계속한다.
- **예산**: 호출이 끝날 때마다 `budget_update`를 발행한다. 실패한 호출도 보낸 요청 수는 더하고, 이터레이션은 더하지 않는다. 클라이언트가 오늘의 요청 수를 세고 있으면 그 값을 쓴다(날짜가 바뀌면 0부터).
- **이유 말하기 (R16.3)**: 글 없이 도구만 부르면 다음 차례에 "먼저 이유를 말하라"고 알린다. 강제로 막지는 않는다.
- **빈 응답**: `stop_reason`이 있고 도구 호출이 없으면 nudge에 그 이유를 덧붙인다.
- **압축**: 대화 길이(글자 수)가 `COMPACT_CHARS`(6만)를 넘으면 최근 도구 결과 4차례를 뺀 나머지 도구 결과에서 `data`를 빼고 요약 한 줄만 남긴다. 그래도 넘으면 긴 도구 입력도 줄일 수 있지만, Gemini의 서명이 붙은 응답을 고치면 거부될 수 있어 에이전트의 말과 호출은 건드리지 않는다. 처음 압축할 때와 새로 줄어든 결과가 있을 때마다 `state_digest`(커버리지, 테스트 현황, 버그)를 글로 덧붙인다.

### 7.1 LLM 클라이언트 (공급자 중립)

```python
class LLMClient(Protocol):
    async def create(self, *, role: str, system: str,
                     tools: list[ToolSpec], messages: list[Message]) -> LLMResponse: ...
```

- `Message`, `ToolSpec`, `LLMResponse`(텍스트 블록, 도구 호출 블록, usage)는 SpecOracle 내부 Pydantic 모델이다. 루프·도구·이벤트 코드는 이것만 쓰고 Gemini 고유 타입을 직접 다루지 않는다.
- `GeminiClient`: 내부 모델 ↔ Gemini의 `contents` / `function_declarations` / `function_call` / `function_response` 변환. 도구 스키마는 Pydantic 입력 모델의 JSON Schema에서 만든다. 분당 요청 스로틀, 429 응답 시 지수 백오프 재시도, 일일 요청 카운터를 여기서 처리한다 (§16.1).
- `ScriptedLLM`: 테스트용. 미리 정한 응답을 순서대로 돌려준다 (§20).
- `CachedLLM`: 개발용 래퍼. 요청 해시 → 응답을 `.llm_cache/`에 저장해 같은 요청을 다시 보내지 않는다 (`SO_LLM_CACHE=true`).
- (확장) `OllamaClient`: 로컬 모델. 완전 무료·오프라인이지만 function calling 품질이 낮을 수 있어 기본값으로 쓰지 않는다.

**구현 메모 (tasks 3.4, `agent/llm.py`)**
- **메시지**: `Message(role, text, tool_calls, tool_outputs, raw)`. `raw`는 공급자가 준 원래 응답이고 **그 공급자의 클라이언트만** 읽는다. Gemini는 도구 호출에 붙은 서명(`thought_signature`)을 다음 요청에 그대로 돌려받아야 해서, 자기 응답이면 내부 모델에서 다시 만들지 않고 `raw`를 그대로 보낸다. 다른 공급자의 `raw`는 무시하고 내부 모델로 만든다.
- **비용 0**: 환경변수 때문에 유료인 Vertex AI로 넘어가지 않도록 `vertexai=False`를 명시한다. SDK의 자동 함수 호출과 자동 재시도는 끈다. 보낸 요청 수를 정확히 세기 위해서다.
- **분당 한도**: 최근 60초에 보낸 요청이 `SO_LLM_RPM`개면 자리가 날 때까지 기다린다.
- **재시도**: 429, 5xx, 네트워크 오류는 2초부터 두 배씩(최대 60초) 기다리며 모두 6번까지 시도한다. 429 응답에 권장 대기 시간이 있으면 더 긴 쪽을 따른다. 그 밖의 오류(키·모델 이름·요청 형식)는 바로 `LLMError`다. 기다릴 때마다 `llm_wait`를 낸다(§13).
- **일일 한도**: 요청 수를 `runs/llm_usage.json`에 태평양 시간 날짜와 함께 적는다. 한도는 런이 아니라 프로젝트 단위로 걸리므로 런이 바뀌어도 이어서 센다. 재시도도 한 번씩 센다. `SO_LLM_DAILY_REQUEST_LIMIT`에 닿았거나 429가 일일 한도 초과라고 알리면 기다리지 않고 `DailyQuotaError`를 던진다. 모델별이 아니라 전체 합계로 세므로 실제 한도보다 먼저 멈출 수 있다. 여러 런을 동시에 돌리면 덜 셀 수 있다.
- **캐시**: 키는 모델·시스템 프롬프트·도구·메시지(`raw` 제외)의 해시다. 캐시로 답하면 요청 수는 0이고 토큰은 원래 값 그대로 센다. 예산과 종료 조건이 실제 런과 같게 움직이도록 하기 위해서다. 같은 요청에 늘 같은 답이 나오므로 비교 실험(§19)에는 쓰지 않는다. 실행할 때마다 달라지는 값이 요청에 들어가면 캐시가 쓸모없어지므로, `run_tests`는 10초 이상 걸렸을 때만 소요 시간을 적는다.
- **기록**: `LoggedLLM`이 가장 바깥에서 요청·응답·오류를 `llm_log.jsonl`에 한 줄씩 남긴다(N5). 캐시로 답한 것도 남는다. API 키는 요청 본문에 들어가지 않고, 오류 문구에서도 지운다.
- **빈 응답**: 안전 필터나 잘못된 함수 호출로 내용이 없으면 `stop_reason`에 이유를 담아 돌려준다. 다음 행동은 루프가 정한다.

## 8. 스펙 형식

`specs/<module>.json` — `SpecStore`가 Pydantic으로 검증한다.

```json
{
  "module": "shopcalc.discount",
  "functions": [
    {
      "name": "apply_discount",
      "signature": "(price: int, rate: float) -> int",
      "status": "specified",
      "preconditions": ["price >= 0", "0 <= rate <= 1"],
      "items": [
        {
          "id": "discount.apply_discount#E1",
          "kind": "example",
          "req_ref": "R2.3",
          "input": {"price": 10000, "rate": 0.15},
          "expected": 8500,
          "evidence": {"source": "docs/requirements.md", "quote": "할인 금액은 원 단위로 내림한다"},
          "conflicts": [],
          "confidence": "high"
        },
        {
          "id": "discount.apply_discount#P1",
          "kind": "property",
          "statement": "결과는 0 이상이고 price 이하이다",
          "evidence": {"source": "README.md", "quote": "할인 후 금액은 원가를 넘거나 음수가 될 수 없다"},
          "confidence": "high"
        },
        {
          "id": "discount.apply_discount#M1",
          "kind": "metamorphic",
          "transform": "rate를 0으로 바꾼다",
          "relation": "결과는 price와 같다",
          "evidence": {"source": "docstring", "quote": "rate가 0이면 할인하지 않는다"},
          "confidence": "medium"
        },
        {
          "id": "discount.apply_discount#X1",
          "kind": "raises",
          "when": "price < 0",
          "exception": "ValueError",
          "evidence": {"source": "docstring", "quote": "Raises: ValueError — 가격이 음수일 때"},
          "confidence": "high"
        }
      ]
    }
  ]
}
```

**요구사항 연결 (R3.7)**: `req_ref`가 있으면 `list_requirements`가 추출한 ID 중 하나여야 한다. 없는 ID면 거부한다. 요구사항 문서에 ID가 있는데 `req_ref` 없이 제출된 항목은 수락하되 경고를 돌려준다.
**문서 불일치 (R3.8)**: `conflicts`의 인용도 같은 방식으로 실제 문서와 대조한다.

**검증 규칙 (R3.3)**: 모든 항목에 `evidence.quote`가 있어야 한다. `quote`가 실제로 해당 출처(독스트링, 문서 파일)에 존재하는지 문자열 대조로 확인한다(공백 정규화 후 부분 일치). 없으면 `submit_spec`이 그 항목을 거부하고 이유를 돌려준다. `quote`는 정규화 후 `SO_MIN_QUOTE_CHARS`(기본 8자) 이상이어야 한다. "0", "할인"처럼 짧은 인용은 어디서든 부분 일치해 근거가 되지 못하므로 거부한다. 근거가 함수명·타입 힌트뿐이면 `source: "signature"`, `confidence: "low"`만 허용한다.

**항목 상태**: `active` → (Judge가 `SPEC_ERROR` 판정) → `invalidated`. 무효화된 항목을 참조하는 테스트는 xfail 처리된다.

**구현 세부 (tasks 4.2)**
- **항목 ID는 SpecStore가 매긴다.** `<모듈 전체 경로>.<함수 qualname>#<E|P|M|X><번호>` (예: `shopcalc.discount.apply_discount#E1`). 위 예시의 `discount.apply_discount#E1`은 줄여 쓴 것이다. 모듈 끝 이름만 쓰면 `a.utils`와 `b.utils`가 겹치므로 전체 경로를 쓴다. 번호는 종류별로 이어 매기고, 다시 제출해도 기존 ID는 바뀌지 않는다(이미 테스트가 `spec_ref`로 가리키고 있을 수 있다).
- **대상 함수**: 분석 결과의 공개 함수·메서드여야 한다. 없는 함수면 제출 전체를 거부한다. `signature`는 SpecAgent가 쓰지 않고 분석 결과에서 채운다. 항목이 하나도 없이 제출하면 `status: "no_spec"`(R3.4 "스펙 없음")이다. 항목을 냈는데 전부 거부되면 아무것도 저장하지 않는다. 일부러 낸 "스펙 없음"과 근거 부족을 구분하기 위해서다.
- **출처별 대조 대상**: 문서 경로면 `DocsIndex`가 탐지한 문서 내용(탐지 목록에 없는 경로는 거부), `docstring`이면 같은 모듈의 공개 독스트링(모듈·공개 클래스·공개 함수, 공개 인터페이스 뷰에 보이는 것만), `signature`면 대상 함수의 `이름+시그니처`.
- **정규화**: 공백 묶음을 한 칸으로 바꾸고, 마크다운 강조 표시(`**`, `__`, 백틱)를 지운 뒤 부분 일치로 본다. LLM이 `**10만 원 이상**`을 강조 없이 옮겨도 근거로 인정하기 위해서다.
- **문서 불일치 순위 (R3.8)**: `conflicts` 인용의 출처가 `evidence`보다 순위가 높으면(숫자가 작으면) 그 항목을 거부한다. 순위 높은 문서를 기준으로 삼으라는 규칙을 코드로 지킨다.
- **`req_ref` 경고**: 근거가 ID 있는 요구사항 문서인데 `req_ref`가 없을 때만 경고한다. 독스트링 근거 항목마다 경고를 내면 LLM 토큰만 쓴다.
- **이벤트**: SpecStore는 상태를 가진 저장소일 뿐 이벤트를 직접 내지 않는다. 호출하는 도구 계층(`submit_spec` 4.2b, 판정 후 무효화 4.7)이 반환값으로 `spec_submitted`·`spec_invalidated`를 발행한다.

## 9. 테스트 종류별 규칙

모든 생성 테스트 함수 위에는 메타데이터 주석을 단다. `write_test_file`이 이를 파싱해 `RunState`에 등록한다.

```python
# so: kind=example target=shopcalc.discount.apply_discount spec_ref=discount.apply_discount#E1
def test_apply_discount_example_basic():
    assert apply_discount(10000, 0.15) == 8500
```

**예시 (example/)**: 기대값은 스펙의 `expected`를 그대로 쓴다. `raises` 항목은 `pytest.raises`로 작성한다.

**속성 (property/)** — R5:
```python
from hypothesis import given, settings, strategies as st
from shopcalc.discount import apply_discount

# so: kind=property target=shopcalc.discount.apply_discount spec_ref=discount.apply_discount#P1
@settings(max_examples=200, deadline=None)
@given(price=st.integers(min_value=0, max_value=10_000_000),
       rate=st.floats(min_value=0, max_value=1, allow_nan=False))
def test_apply_discount_within_bounds(price, rate):
    result = apply_discount(price, rate)
    assert 0 <= result <= price
```
- 입력 전략은 스펙의 `preconditions`를 따른다(R5.2).
- 실패 시 Hypothesis 출력의 반례 블록을 `runner`가 파싱해 최소 반례로 저장한다(R5.3). 블록의 제목은 버전마다 다르다(`Falsifying example:` → 최근 버전은 `Failing test case:`). 샌드박스에는 최신 버전이 설치되므로 두 표기를 모두 읽는다.
- 시도한 입력 수는 `--hypothesis-show-statistics` 출력에서 가능한 만큼 파싱한다. 파싱이 불안정하면 `max_examples`를 상한값으로 표시한다(R5.4).
- 재현용 시드: `SO_HYPOTHESIS_SEED`가 있으면 `--hypothesis-seed`로 넘긴다(N3).

**메타모픽 (metamorphic/)** — R6:
```python
# so: kind=metamorphic target=shopcalc.cart.Cart.total spec_ref=cart.Cart.total#M2
@given(items=item_lists())
def test_total_unchanged_by_zero_quantity_item(items):
    base = Cart(items).total()
    extended = Cart(items + [Item("dummy", price=5000, qty=0)]).total()
    assert extended == base
```
공용 전략(`item_lists()` 등)은 `tests/generated/strategies.py`에 모은다. TestAgent가 직접 작성한다.

**특성화 (characterization/)** — R4.3: `spec_ref` 없이 `oracle=implementation`을 단다. 커버리지와 뮤테이션 대응용이다. 실패해도 판정 대상이 아니며 버그 근거로 쓰지 않는다(R7.6).

## 10. 판정 (Judge) — R7

**입력** (Orchestrator가 첫 메시지로 구성): 실패한 테스트 코드, 실패 출력(반례 포함), 참조 스펙 항목 전체와 근거, 근거 원문 주변 문맥.
**Judge의 도구**: `read_source`(구현), `read_docs`, `read_spec`, `run_tests`(특정 테스트만), `submit_verdict`.

**판정 기준** (프롬프트에 명시):
1. 테스트 코드가 스펙 항목을 정확히 옮겼는가? 아니면 → `TEST_ERROR`
2. 스펙 항목이 근거 문서를 올바르게 해석했는가? 아니면 → `SPEC_ERROR`
3. 근거 문서대로라면 구현이 틀렸는가? 그렇다면 → `SUSPECTED_BUG`
4. 문서가 모호해서 판단할 수 없으면 → `INCONCLUSIVE`

**`submit_verdict` 입력**: `verdict`, `reasoning`, `evidence_quotes`(목록), 그리고 `SUSPECTED_BUG`일 때 `expected`, `actual`, `repro`(최소 재현 코드 또는 반례).
**형식 검증**: `SUSPECTED_BUG`는 `evidence_quotes` 중 하나 이상이 문서(요구사항 문서, 설계·지시 문서, README·docs, 독스트링)에서 문자열 대조로 확인되어야 한다(R7.4). 인용 최소 길이 규칙(§8)도 같다. 실패하면 Judge에게 돌려보낸다.

**구현 (tasks 4.6 일부, `agent/tools/verdict.py`)**
- `validate_verdict(input, docs, analysis, min_quote_chars)`가 오류를 모두 모아 돌려준다.
  - 모든 판정: `reasoning`이 비어 있지 않고, 빈칸이 아닌 인용이 하나 이상 있어야 한다(R7.4 "판정에 근거 인용을 필수로"). 인용은 모두 최소 길이 이상이어야 한다. 길이와 빈칸 여부는 대조와 같은 정규화(마크다운 강조·공백 제거) 뒤에 잰다.
  - `SUSPECTED_BUG`: `expected`·`actual`·`repro`가 있어야 하고, 인용 중 하나 이상이 **탐지된 문서**(`DocsIndex`) 또는 **공개 독스트링**에서 확인되어야 한다. 대조는 스펙 저장소와 같은 `quote_in`(마크다운 강조·공백 정규화)이고, 공개 독스트링 목록도 같은 `public_docstrings()`를 쓴다. private 독스트링, 구현 코드, 테스트 출력은 근거가 아니다. 요구사항 문서를 끈 런(R3.10)에서는 그 문서도 근거가 될 수 없다.
  - 다른 판정은 테스트 코드·실패 출력·구현을 인용해도 된다(무엇이 틀렸는지 가리키는 인용이므로 문서 대조를 하지 않는다).
- `submit_verdict`는 judge 역할에만 등록하고 `terminal=True`다. 검증에 실패하면 `ok=False`로 오류 목록을 돌려주고 루프는 이어진다. 성공하면 입력과 확인된 인용(`verified_quotes`: 인용, 출처)을 돌려준다.
- `request_verdict`, 판정 후 처리, `verdict` 이벤트 발행은 판정 중계(4.7)와 함께 만든다. 그래서 4.6은 아직 체크하지 않는다.

**판정 후 처리** (Orchestrator):
| 판정 | 처리 |
|---|---|
| TEST_ERROR | 해당 테스트에 수정 허가 표시 → TestAgent가 수정 |
| SPEC_ERROR | 스펙 항목 `invalidated`, 참조 테스트 xfail |
| SUSPECTED_BUG | 버그 리포트 생성, 해당 테스트 `xfail(reason="SO-BUG-00N", strict=True)` |
| INCONCLUSIVE | "확인 필요" 목록에 추가, 테스트 xfail |

**xfail 적용 방식**: 시스템은 에이전트가 쓴 테스트 파일을 고치지 않는다. Orchestrator가 `tests/generated/xfail.json`에 `{test_id: {reason, strict}}`를 기록하면, 시스템이 만든 `tests/generated/conftest.py`가 `pytest_collection_modifyitems`에서 이를 읽어 `xfail` 마커를 붙인다. `conftest.py`와 `xfail.json`은 `write_test_file`로 쓸 수 없다(`safe_path`에서 거부).

**수정 잠금 (R7.5)**: `RunState.failing_spec_tests`에 있는 테스트를 `write_test_file`로 덮어쓰려 하면, 해당 테스트에 `TEST_ERROR` 판정이 없는 한 거부한다. 거부 메시지에 "먼저 request_verdict를 호출하라"고 안내한다.

**반복 실패 (R7.7)**: `RunState`의 테스트별 수정 횟수가 3회에 이르렀는데도 실패하면 Orchestrator가 해당 테스트를 `xfail.json`에 올리고(reason=`repeated_failure`), TestAgent에게 다음 작업으로 넘어가라고 도구 결과로 알린다.

## 11. 도구 명세

모든 도구는 `ToolResult(ok, data, summary, terminal=False)`를 반환하고, 예외를 밖으로 던지지 않는다.

**ToolRegistry (tasks 3.3, `agent/tools/registry.py`)**
- **도구 정의**: `Tool(name, description, input_model, handler, terminal)`. 입력은 Pydantic 모델(`ToolInput`, 모르는 필드 거부)이고, `ToolSpec.parameters`는 그 JSON Schema다. 도구가 쓰는 객체(SpecStore, DocsIndex 등)는 팩토리 함수가 handler 클로저에 묶으므로 레지스트리는 실행 문맥을 모른다.
- **역할**: `register(tool, roles)`로 역할(`spec`·`test`·`judge`·`single`)에 연결한다. LLM에는 `schemas_for(role)`만 보인다. 역할에 없는 도구 호출은 등록되지 않은 도구와 같은 메시지로 거부한다(도구 존재 여부를 알려주지 않는다).
- **디스패치**: `async dispatch(role, name, input)`. 입력 검증 실패, handler 예외, 잘못된 반환값은 모두 `ok=False`가 된다. handler는 동기·비동기 모두 된다.
- **terminal**: 도구 정의가 정하고, 결과가 성공일 때만 켜진다. 도구가 결과에서 스스로 루프를 끝낼 수 없고, `submit_verdict` 검증 실패는 Judge에게 돌아간다.
- **역할별 출력 검사**: `set_output_guard(role, guard)`는 그 역할의 **모든** 도구 결과(실패 메시지 포함)를 반환 직전에 `guard_text()` 텍스트(아래)로 검사한다. 차단되면 내용 없이 `ok=False`만 돌려준다. 검사 자체가 예외를 내면 차단한다. SpecAgent의 누수 점검(§2)은 도구마다가 아니라 여기에 한 번 건다(4.2b). 나중에 추가되는 SpecAgent 도구도 빠짐없이 검사된다.
  - **검사 텍스트** (4.2b에서 수정): 결과를 JSON으로 직렬화하면 문자열 속 줄바꿈이 `\n` 문자로 바뀌어 한 줄이 되므로, 줄 단위로 비교하는 누수 점검이 여러 줄 본문을 놓친다. 그래서 `guard_text()`가 결과 안의 모든 문자열(키 포함)을 **실제 줄바꿈을 살려** 이어 붙인 텍스트를 검사기에 넘긴다.

### 🔍 SpecAgent
| 도구 | 입력 | 출력 |
|---|---|---|
| `list_interfaces` | — | 모듈 목록, 모듈별 공개 함수 수, 스펙 작성 현황 |
| `read_interface` | `module` | 공개 인터페이스 뷰 (본문 제거) |
| `read_docs` | `path?` | 탐지된 문서 목록(종류·순위 포함) 또는 문서 내용 (§2.1) |
| `list_requirements` | `doc?` | 요구사항 ID, 문장, 출처, EARS 여부 |
| `submit_spec` | `module`, `function`, `preconditions`, `items` | 항목별 수락/거부와 이유 |
| `finish` | `summary` | 종료 |

**구현 (tasks 4.2b, `agent/tools/spec_tools.py`)**
- `build_spec_context(root, settings)`: 분석, 원본 소스(누수 색인·공개 뷰 생성에만 쓰고 돌려주지 않음), `ImplementationIndex`(`SO_LEAK_MIN_LINE_CHARS`), `DocsIndex`(`SO_USE_REQUIREMENT_DOCS`, `SO_REQ_ID_PATTERNS`), `SpecStore`(`SO_MIN_QUOTE_CHARS`)를 만든다.
- `register_spec_tools(registry, ctx, bus)`: 위 5개 도구를 **spec 역할에만** 등록하고, spec 역할 출력 검사로 `leak_guard(index)`를 건다. 차단 이유에는 줄 수만 적고 막힌 내용은 다시 넣지 않는다.
- `list_interfaces`의 스펙 현황은 `pending`(아직 제출 안 함) / `specified` / `no_spec`.
- `read_docs`는 `DocsIndex.read`만 쓴다. `.py`, 루트 밖, 탐지되지 않은 경로는 실패.
- `submit_spec`은 `SpecStore.submit` 결과를 돌려주고, 제출이 받아들여지면(대상 함수가 있으면) `spec_submitted`를 발행한다. `spec_coverage` = 활성 항목이 있는 함수 수 / 공개 함수·메서드 수. `kinds`는 수락된 항목의 종류별 개수다.
- `finish`(3.6)는 아직 없다. 추가되면 같은 출력 검사를 받는다.

### 🧪 TestAgent
| 도구 | 입력 | 출력 |
|---|---|---|
| `analyze_project` | `module?` | 모듈·함수 목록, 분기 수, 커버리지, 스펙 유무, 우선순위 점수(참고용) |
| `read_file` | `path`, `start_line?`, `end_line?` | 소스 (라인 번호) |
| `get_function_context` | `qualified_name` | 함수 소스, 호출 관계, 미커버 라인, 해당 스펙 |
| `read_spec` | `module` 또는 `qualified_name` | 스펙 항목 (무효화 항목 제외) |
| `write_test_file` | `kind`, `filename`, `content` | 저장 경로, 문법 검사, 등록된 테스트와 `spec_ref` 검증 결과 |
| `run_tests` | `paths?`, `kind?` | 통과/실패 수, 실패별 요약, 반례 |
| `get_coverage` | `scope?` | 라인/브랜치 %, 미커버 범위 |
| `request_verdict` | `test_id` | Judge 판정 결과 |
| `finish` | `summary` | 종료 |

HARDEN 단계에서는 `list_survived_mutants`가 추가된다.

### ⚖️ Judge
`read_source`, `read_docs`, `read_spec`, `run_tests`(지정 테스트만), `submit_verdict`

### 단일 모드
TestAgent 도구에서 `read_spec`, `request_verdict`를 빼고 `report_bug`를 추가한다. `write_test_file`의 `spec_ref` 검증과 수정 잠금은 꺼진다.

**구현 메모 — 단일 에이전트 도구 (tasks 3.6, `agent/tools/source_tools.py`, `agent/tools/report.py`)**
- **`analyze_project(module?)`**: 함수를 우선순위 점수가 높은 순으로 최대 60개 보여주고 나머지 수를 알린다. 점수는 마지막 커버리지로 다시 계산하는 참고 정보다(§3). 나머지는 `module`로 좁혀 본다. 스펙 유무는 4.5에서 더한다.
- **`get_function_context(qualified_name)`**: 라인 번호가 붙은 소스, 호출하는 함수와 호출되는 함수, 미커버 라인·분기. 호출 관계는 **이름만** 맞춰 찾으므로 같은 이름의 다른 메서드가 섞일 수 있다. 스펙은 4.5에서 더한다.
- **`report_bug`**: 입력은 `location`, `expected`, `actual`, `evidence`(목록), `repro`, `tests`(이 버그로 실패하는 테스트 ID 목록). `tests`만 비울 수 있다(테스트 없이 읽다가 찾은 버그). 여기 적힌 실패는 처리한 것으로 본다(§7). 버그 위치와 테스트의 `target`이 다를 수 있어 위치로 짐작하지 않고 에이전트가 직접 지목하게 한다. 실패 중이 아닌 테스트는 거부하고, 남은 실패가 있으면 결과에 알려준다. `location`은 분석된 함수의 `qualified_name`이어야 한다. 평가(§19)가 위치로 정답지와 맞추기 때문이다. 같은 내용을 다시 보고하면 거부한다(개선 없음 종료를 미루는 데 쓰이지 않게 한다). 단 새 `tests`가 있으면 같은 번호로 테스트만 더한 `bug_reported`를 다시 발행하고, 새 버그나 진전으로 세지 않는다. 단일 모드는 스스로 판단하는 것이 비교 조건이므로(R17.1) 인용을 문서와 대조하지 않는다. 버그 번호는 `SO-BUG-001`부터 매긴다.
- **`finish(summary)`**: 종료 도구. 실패 중인 테스트가 있어도 막지 않는다. 언제 충분한지는 에이전트가 정한다(§3).
- 단일 모드에서는 보고한 버그를 드러내는 테스트가 실패한 채로 남는다. xfail 처리는 4.7에서 두 모드에 함께 넣는다.

### 공통 제약
- `safe_path()`: 모든 경로를 workspace 기준으로 resolve. 쓰기는 `tests/generated/` 하위만 (R13.3).
- SpecAgent 도구 출력은 `assert_no_implementation()` 통과 필수 (2장).

**구현 메모 — 파일 도구 (tasks 2.2, `agent/tools/fs.py`)**
- **`safe_path(workspace, path, write=False)`**: 심볼릭 링크와 `..`를 푼 실제 위치로 판단하고, 워크스페이스 밖이면 `PathError`를 던진다(도구가 `ok=False`로 바꾼다). `write=True`면 `tests/generated/` 아래만 되고, `conftest.py`·`xfail.json`·`__init__.py`는 깊이와 대소문자에 상관없이 거부한다. `conftest.py`는 어느 하위 폴더에 있어도 pytest가 읽어 xfail 처리와 수집을 바꿀 수 있고, `__init__.py`는 러너의 모듈 이름 규칙(2.3)을 바꾼다.
- **`read_file`**: 라인 번호를 붙여 한 번에 최대 400줄을 돌려주고, 남은 줄이 있으면 다음 `start_line`을 알려준다.
- **`write_test_file`**: `filename`은 소문자 `test_*.py` 이름만 받는다(폴더는 `kind`가 정한다. 대소문자만 다른 이름이 같은 파일에 두 테스트 ID를 만들지 않게 한다). 저장 전에 문법을 검사하고(R4.5), 하나라도 틀리면 아무것도 쓰지 않는다.
- **테스트로 인정하는 형태**: 모듈 최상위, 또는 상속이 없는 `Test*` 클래스 바로 아래의 `def test*`만 된다. 그 밖의 방법으로 pytest가 수집할 테스트를 만드는 형태는 거부한다: 블록(`if`·`try` 등) 안의 정의, `test*`·`Test*` 이름에 대입·삭제·import, 다른 이름의 클래스 안의 테스트(unittest 포함), `__test__`, `import *`, 다른 테스트 파일 import, 같은 이름의 중복. pytest가 수집하지 않는 형태(`__init__`이 있는 테스트 클래스, `test*` 이름의 fixture)도 거부한다. 메타데이터가 없는 테스트와 어떤 테스트에도 붙지 않은 `# so:` 주석도 거부한다. 등록되지 않는 테스트가 생기면 수정 잠금(R7.5)을 피해 갈 수 있기 때문이다. `globals()` 조작처럼 정적으로 알 수 없는 것은 러너(2.3)가 실행된 테스트와 파일의 테스트 목록을 대조해 알린다. Hypothesis 상태 기계 테스트는 지원하지 않는다.
- **메타데이터**: 키는 `kind`, `target`, `spec_ref`, `oracle`. `kind`는 저장하는 종류와 같아야 하고 `target`은 필수다. 특성화 테스트는 `oracle=implementation`이 필수이고 `spec_ref`를 달 수 없다. 다른 종류에는 `oracle`을 쓸 수 없다. `spec_ref`가 있어야 하는지와 실제로 존재하는지는 4.5, 수정 잠금은 4.8에서 더한다.
- **`changed`**: 테스트 함수뿐 아니라 그 테스트가 이름으로 참조하는 같은 파일의 상수·헬퍼·import·fixture·다른 테스트까지 따라가 비교한다. 기대값을 상수로 빼서 고치는 것도 수정으로 센다. 참조하는 값을 바꿀 수 있는 문장(`_ = E.append(5)`, `E["a"] = 3`, 모르는 데코레이터)도 넣는다. 다른 테스트의 본문이 공유 상수를 바꾸는 경우(`global E`, `E.append(3)`)도 포함한다. 함수의 인자와 지역 변수는 공유 상수로 보지 않으므로, 같은 fixture를 쓰는 다른 테스트를 고치거나 추가해도 수정이 아니다. 이름을 묶지 않는 최상위 문장(`settings.register_profile(...)` 등), `setup_*`·`teardown_*`·`pytest_*` 함수, autouse fixture, `pytestmark`는 파일의 모든 테스트에 영향을 주는 것으로 본다. 애매하면 "바뀌었다"로 센다. 주석과 서식만 바뀌면 수정이 아니다. 한계: 헬퍼나 다른 이름을 거쳐 값을 바꾸는 코드(`h(E)`, `x = E; x.append(3)`), 다른 테스트 본문에서 내장 변경 메서드가 아닌 메서드를 부르고 결과를 쓰는 것(`r = E.put(3)`), 넓은 범위 fixture의 값을 다른 테스트가 바꾸는 것, import한 모듈의 값을 대입문 안에서 바꾸는 코드와 다른 파일(`strategies.py` 등, 5.2)의 변경은 잡지 못한다.
- **이벤트**: 저장에 성공하면 `test_written`을 발행한다.

**구현 메모 — 테스트 실행 (tasks 2.3, `agent/tools/runner.py`)**
- **실행 명령**: 샌드박스 venv의 `python -m pytest`를 `sandbox.run()`으로 실행한다. 결과는 `runs/{run_id}/reports/junit.xml`(`--junitxml`, `junit_family=xunit1`)에서 읽는다. 이전 결과를 잘못 읽지 않도록 실행 전에 지운다.
- **설정 격리**: pytest는 설정 파일을 상위 폴더까지 찾아 올라가므로, 그대로 두면 `runs/` 위의 SpecOracle `pyproject.toml`을 읽는다. 대상의 설정도 그대로 쓰면 `addopts`·`required_plugins`가 없는 플러그인을 요구하거나 `norecursedirs`가 생성 테스트 폴더를 건너뛰게 할 수 있다. 그래서 `reports/pytest.ini`를 새로 만들어 `-c`로 지정하고, 대상 프로젝트 루트의 설정에서는 import와 실행에 꼭 필요한 `pythonpath`와 `asyncio_mode`만 옮겨 온다. `--rootdir`·`--confcutdir`는 워크스페이스로 고정한다. 대상 루트의 `conftest.py`는 fixture 때문에 그대로 읽는다.
- **`--import-mode=importlib`**: 종류별 폴더에 같은 이름의 파일이 있어도 충돌하지 않는다.
- **테스트 ID**: 파라미터(`[...]`)를 뗀 node id로 모은다. 경우마다 결과가 다르면 `failed > error > xpassed > xfailed > passed > skipped` 순으로 나쁜 쪽을 쓴다. teardown 오류도 `error`다.
- **xfail 집계**: JUnit의 `pytest.xfail`은 `xfailed`, `[XPASS(strict)]` 실패와 출력 요약의 `XPASS`는 `xpassed`로 센다.
- **수집 실패**: import 오류 등으로 파일을 못 읽으면 그 파일의 모든 테스트를 `error`로 표시하고, 다른 파일은 계속 실행한다. `importorskip` 등으로 파일 전체를 건너뛰면 모두 `skipped`다.
- **실행되지 않은 테스트**: 실행 대상에 있는데 결과가 없는 테스트는 `not_run`으로 요약에 알린다. 대상의 `conftest.py`가 빼거나 도중에 `pytest.exit()`로 끝난 경우다. 통과한 것으로 오해하지 않게 하기 위해서다.
- **임시 폴더**: `tmp_path`가 만드는 경로에는 사용자 이름과 매번 바뀌는 번호가 들어간다. `--basetemp`를 `reports/` 아래로 고정해 기록에 개인 정보가 남거나 LLM 캐시(§7.1)가 깨지지 않게 한다.
- **미등록 테스트**: 실행됐지만 파일의 테스트 목록(`list_test_names`)에 없는 ID는 `unregistered`로 알린다(2.2의 정적 검사를 피한 경우).
- **실행 자체의 실패**: 타임아웃, 비정상 종료, 설정 오류, 실행할 테스트 없음은 `ok=False`이고 `test_run`을 발행하지 않는다(테스트 상태를 바꾸지 않는다). 타임아웃이면 마지막으로 시작한 테스트를 알려준다.
- **도구 `run_tests`**: `paths`(파일·폴더·node id)와 `kind` 중 하나만 받고, 둘 다 없으면 전부 실행한다. 대상은 `tests/generated/` 안으로 제한한다. 이벤트 루프를 막지 않도록 별도 스레드에서 실행한다. 실패는 한 번에 10건까지 자세히 돌려준다. 출력의 런 디렉토리 절대 경로는 지운다. 대상의 기존 테스트로 재는 baseline(R1.4)은 3.7에서 다룬다.

**구현 메모 — Hypothesis 반례 (tasks 2.4, `agent/tools/runner.py`)**
- **`parse_counterexamples(text)`**: 실패 출력에서 반례 블록을 모두 찾아 `Counterexample(test, text, args, explicit)`로 만든다. `text`는 호출 형태 그대로(`test_x(\n    price=0,\n)`), `args`는 인자 이름 → 값의 소스 텍스트다. 값이 파이썬 식이 아닌 인자(`self=<TestA object at 0x...>` 등)는 `args`에서만 빠진다. `data.draw()`로 뽑은 값(`Draw 1: ...`)은 `text`에 이어 붙인다.
- **여러 반례**: Hypothesis가 서로 다른 실패를 여러 개 찾으면 예외 묶음으로 나온다. 모두 `TestFailure.counterexamples`에 담고, `test_run` 이벤트의 `counterexample`에는 첫 번째 것의 `text`를 넣는다. 예외 묶음의 이름은 원인을 알려주지 않으므로 `error_type`은 그대로 두고 자세한 내용은 트레이스백에서 본다.
- **길이 제한**: 긴 입력이 토큰 예산을 쓰지 않게 반례 `text`는 2,000자, 인자 값과 트레이스백 한 줄은 500자에서 자른다.
- **시드**: `SO_HYPOTHESIS_SEED`가 있으면 모든 실행에 `--hypothesis-seed`로 넘긴다(N3). Hypothesis는 이전 실패 사례를 워크스페이스의 `.hypothesis/`에 저장해 다시 시도하므로, 시드를 고정하면 실행 전에 이 폴더를 지운다. 남겨두면 같은 시드라도 앞선 실행에 따라 결과가 달라진다.

**구현 메모 — 커버리지 (tasks 2.5, `agent/tools/coverage.py`)**
- **측정**: 테스트 실행을 `coverage run --branch`로 감싸 실행마다 라인·브랜치를 잰다(R8.1). 설정은 `runs/{run_id}/reports/coveragerc`에 두고 대상 프로젝트의 커버리지 설정은 읽지 않는다. 한 번도 import되지 않은 파일도 0%로 센다(`source=.`). 소스의 `# pragma: no cover`는 무시한다. 대상 코드가 자기 커버리지를 높여 보이게 하지 않기 위해서다(`if TYPE_CHECKING:` 블록만 뺀다). 대상 루트에 `coverage.py`가 있어도 실제 coverage가 실행되도록 `python -P`로 부른다. 그 모듈을 import하는 테스트는 이름이 겹쳐 실패한다(한계).
- **라인별 테스트 기록**: coverage의 `dynamic_context = test_function`은 쓰지 않는다. 이 방식은 이름이 `test`로 시작하는 첫 함수를 문맥으로 삼는데, 속성 테스트에서는 Hypothesis 내부의 `ConjectureRunner.test_function`이 잡혀 어느 테스트가 실행했는지 알 수 없다. 대신 시스템이 만든 실행 파일(`reports/run_pytest.py`)이 pytest 플러그인으로 테스트가 시작될 때마다 `Coverage.switch_context(테스트 ID)`를 부른다. 문맥이 테스트 ID(파라미터 제외) 그대로라 변환이 필요 없다.
- **측정 코어**: 설정에서 `core = ctrace`로 고정한다. Python 3.14의 기본인 `sysmon`은 한 번 실행된 라인을 다시 알리지 않아, 문맥을 바꿔도 뒤의 테스트가 같은 라인을 실행한 사실이 빠진다.
- **누적**: 전체를 실행하면(`run_tests`에 대상 지정 없음) 결과를 새로 쓰고, 일부만 실행하면 앞선 결과에 합친다. 일부만 돌렸다고 전체 커버리지가 떨어져 보이지 않게 하기 위해서다. 대신 그 사이 고치거나 지운 테스트의 흔적이 남을 수 있으므로, 최종 수치(REPORT)와 뮤테이션 대상은 전체 실행 뒤의 값을 쓴다. 실행이 타임아웃 등으로 끝나지 못하면 앞선 결과를 그대로 둔다.
- **집계 대상**: `analyze_project`가 찾은 소스 파일만 센다(테스트·가상환경 제외). 전체 비율은 이 파일들로 다시 계산한다. 실행할 문장이나 분기가 하나도 없으면 1.0이다.
- **함수 단위**: 함수 본문의 문장만 센다. `def` 줄은 import만 해도 실행되므로 넣지 않는다. 본문이 `def`와 같은 줄에 있으면 그 줄을 실행한 테스트가 있을 때만 실행된 것으로 보고, 없으면 `tests_for`는 `None`이다. 함수 안에 정의된 함수는 바깥 함수에 넣는다(분석기와 같은 기준). 이름은 `qualified_name`이라 우선순위 점수(R2.2)에 그대로 넘길 수 있다. 프로퍼티의 getter·setter처럼 이름이 같은 함수는 합쳐서 센다.
- **`tests_for(path, line)`**: 그 라인을 실행한 테스트 ID. 어느 테스트가 그 라인에 의존하는지 한정할 수 없으면 `None`이다. 함수 밖의 라인(import 시점에 실행), 테스트 파일을 읽는 중에 실행된 라인, 여러 테스트가 함께 쓰는 fixture(`function`보다 넓은 범위)가 실행한 라인이 여기에 든다. 뮤테이션(6.1)은 `None`이면 전체 테스트를 돌려야 한다. 한계: 테스트 함수 안에서 처음 import하면서 실행된 함수 본문은 그 테스트에만 기록된다.
- **이벤트와 도구**: `run_tests`가 `test_run` 다음에 `coverage_update`를 발행한다. 측정에 실패해도 테스트 결과는 돌려주고 이유를 함께 적는다. `get_coverage(scope?)`는 마지막 측정값에서 전체 요약, 또는 모듈·파일·함수 하나의 미커버 라인과 분기를 보여준다(R8.2).

## 12. 뮤테이션 엔진 — R9

`ast.NodeTransformer`로 한 번에 한 곳만 바꾼다.

| 연산자 | 변형 예 |
|---|---|
| 비교 | `<` ↔ `<=`, `>` ↔ `>=`, `==` ↔ `!=` |
| 산술 | `+` ↔ `-`, `*` ↔ `/`, `//` ↔ `/` |
| 논리 | `and` ↔ `or`, `not x` → `x` |
| 상수 | `0` ↔ `1`, `True` ↔ `False` |
| 반환 | `return x` → `return None` |
| 조건 | `if c:` → `if not c:` |

**절차**: 커버된 라인의 후보 위치 수집 → `SO_MAX_MUTANTS`만큼 샘플링 → 뮤턴트마다 백업, 적용, 관련 테스트(`CoverageReport.tests_for`로 해당 라인을 실행한 것으로 기록된 테스트, §11) 실행(30초), `finally` 복원 → `killed`/`survived`/`timeout`(처치로 계산)/`error`(제외).
**종류별 점수 (R9.3)**: 뮤턴트마다 어떤 종류의 테스트가 처치했는지 기록한다(실패한 테스트의 `kind`). 종류별 점수 = 해당 종류 테스트가 처치에 기여한 뮤턴트 / 전체.
**한계**: 동치 뮤턴트는 생존해도 테스트 잘못이 아니다. 리포트에 명시한다.

## 13. 이벤트 스키마 — R11, R12

공통 필드:
```json
{ "run_id": "20261201-153012-ab12", "seq": 42, "ts": 1764571812.123,
  "type": "verdict", "phase": "TEST_LOOP", "agent": "judge", "iteration": 3, "data": {} }
```

| type | data |
|---|---|
| `run_started` | `project_name`, `mode`, `config` |
| `phase_changed` | `from`, `to` |
| `agent_switched` | `agent` (`spec` \| `test` \| `judge` \| `single`) |
| `project_analyzed` | `tree` (트리맵용 계층), 노드별 `loc`, `branches` |
| `agent_thought` | `text` |
| `tool_call` / `tool_result` | `name`, `input` / `ok`, `summary` |
| `docs_discovered` | `docs: [{path, kind, rank}]`, `requirement_count` |
| `spec_submitted` | `function`, `accepted`, `rejected`, 항목 종류별 개수, `req_refs`, `conflicts`, `spec_coverage` |
| `requirement_status` | `req_id`, `status` (`verified` \| `violated` \| `untested`), `spec_items`, `bugs` |
| `test_written` | `file`, `kind`, `tests: [{name, target, spec_ref, changed?}]` — `name`은 클래스 안 테스트면 `Class::name` |
| `test_run` | `passed`, `failed`, `xfailed`, `failures: [{test, kind, message, counterexample?}]`, `outcomes?: {test_id: passed \| failed \| error \| xfailed \| xpassed \| skipped}` |
| `property_result` | `test`, `kind`, `examples_tried`, `falsified`, `counterexample?` |
| `coverage_update` | `total_line`, `total_branch`, `functions: {name: pct}`, `files: {path: {covered, missing}}`, `baseline?`(기존 테스트로 잰 시작점이면 true. 이때 `tests`, `failed`도 있다), `complete`(전체 실행으로 잰 값이면 true, 부분 실행을 합친 값이면 false) |
| `verdict_requested` | `test`, `spec_ref` |
| `verdict` | `test`, `spec_ref`, `verdict`, `spec_says`, `actual`, `reasoning`, `evidence_quotes` |
| `spec_invalidated` | `spec_ref`, `reason` |
| `mutant_created` / `mutant_result` | `id`, `function`, `line`, `operator`, `diff` / `id`, `status`, `killed_by_kind?` |
| `mutation_summary` | `total`, `killed`, `survived`, `score`, `score_by_kind` |
| `bug_reported` | `id`, `location`, `path`, `expected`, `actual`, `evidence`(목록), `repro`, `tests?` — 같은 `id`가 다시 오면 앞의 내용을 바꾼다 |
| `budget_update` | `tokens_by_agent`, `iterations_by_agent`, `requests_today` |
| `llm_wait` | `seconds`, `reason` (`rpm` \| `429` \| `server`) — 무료 등급 한도나 서버 오류로 대기 중임을 UI에 표시 |
| `run_finished` | `reason` (`coverage_target` \| `max_iterations` \| `token_budget` \| `daily_quota` \| `no_progress` \| `user_stop` \| `agent_finished` \| `setup_failed` \| `llm_error` \| `error`), `report`, `error?` |

EventBus: `emit()` → `events.jsonl` append + WebSocket 브로드캐스트. 리플레이는 JSONL을 `ts` 간격 / 속도만큼 sleep하며 같은 WS로 흘려보낸다.
- **`phase`·`agent` 기본값**: 생략하면 마지막 `phase_changed`(`data.to`)·`agent_switched`(`data.agent`)의 값을 쓴다. 전환 이벤트 자신은 인자보다 `data`의 값을 따른다. 다른 이벤트에 `agent`를 명시해도 현재 에이전트는 바뀌지 않는다.
- **검증**: 종류·단계·에이전트 이름이 틀리거나 `data`를 JSON으로 바꿀 수 없으면 `ValueError`를 던지고 아무것도 기록하지 않는다(`seq`도 쓰지 않는다). 호출 코드의 실수이므로 바로 드러낸다. `data`의 종류별 키는 아직 검사하지 않는다.
- **순서**: `seq`는 런 안에서 0부터 1씩 늘고, 여러 스레드에서 불러도 파일 줄 순서, 구독자가 받는 순서와 같다(재진입 가능 잠금 안에서 기록·전달).
- **구독자**: 동기 콜백이고 잠금 안에서 불리므로 빨리 끝나야 한다. 콜백 안에서 다시 `emit()`해도 된다. 하나가 예외를 던져도 기록과 다른 구독자 전달은 계속한다. 비동기 WebSocket 쪽은 서버(7.2)가 콜백에서 큐에 넣어 처리한다.
- **읽기**: `read_events()`는 쓰는 도중 끊겨 잘린 **마지막 줄**만 건너뛴다. 중간 줄이 깨졌으면 오류다.

## 14. 프론트엔드

```
┌──────────────────────────────────────────────────────────────────────────┐
│ SpecOracle │ Line 72% │ Branch 58% │ Spec 90% │ Mutation 68% │ Iter │ ■ │
│ SETUP ▸ ANALYZE ▸ [SPEC] ▸ TEST ▸ MUTATION ▸ HARDEN ▸ REPORT                │
├──────────────────────────────────────────────┬───────────────────────────┤
│ 지금 일하는 에이전트: 🔍 Spec  🧪 Test  ⚖️ Judge │ 에이전트 로그 (에이전트별 색) │
├──────────────────────────────────────────────┤ 🔍 discount.py 독스트링에서   │
│                                              │    경계 조건 발견...          │
│        코드 지도 (트리맵)                      │ 🧪 coupon 속성 테스트 작성     │
│   색: 커버리지 빨강 → 초록                      │ 🧪 ❌ 반례: qty=0             │
│   테두리: 실선=스펙 있음, 점선=스펙 없음          │ ⚖️ 판정 시작...              │
│                                              │                           │
├──────────────────────┬───────────────────────┼───────────────────────────┤
│ 속성 테스트 카운터      │ 뮤턴트 아레나           │ 🐞 버그 카드                │
│ P1 ████████ 200/200 ✓│ ● ● ✕ ● ✕ ✕ ● ...      │ SO-BUG-001 discount.py:12 │
│ M2 ███▌ 반례 발견!     │                       │                           │
└──────────────────────┴───────────────────────┴───────────────────────────┘
```

**판정 장면 (VerdictScene)**: `verdict` 이벤트가 오면 화면 중앙에 3단 카드를 띄운다.
```
┌ 📜 스펙이 말하는 것 ──────┬ 💥 실제 동작 ─────────────┬ ⚖️ 판정 ──────────────┐
│ "10만 원 이상 구매 시      │ apply_discount(100000)   │  SUSPECTED_BUG         │
│  10% 할인" (README)       │ → 100000 (할인 없음)      │  (도장 찍히는 애니메이션) │
└──────────────────────────┴──────────────────────────┴───────────────────────┘
```
3초 표시 후 버그 카드 영역으로 날아가며 축소된다. `TEST_ERROR`, `SPEC_ERROR`는 색만 다르게 짧게 표시한다.

**문서 불일치 ⚠ (MVP)**: 판정 대상 스펙 항목에 `conflicts`가 있으면 첫 칸에 ⚠ 배지와 충돌하는 인용(예: 독스트링 "10만 원 초과")을 함께 보여주고, 버그 카드에도 ⚠를 남긴다. 버그 #1 시연의 핵심 장면이므로 RequirementMatrix(선택)와 별개로 MVP에 포함한다.

- **상태 관리**: `runStore`는 이벤트 리듀서 `(state, event) → state`. 리플레이와 라이브가 같은 경로를 탄다.
- **CodeMap**: `d3.treemap()`, 크기는 `loc`, 색은 `d3.interpolateRdYlGn(pct)`. `coverage_update`마다 색 transition.
- **FunctionDetail**: 함수 클릭 시 소스(커버 라인 하이라이트, 생존 뮤턴트 아이콘), 스펙 항목, 관련 테스트를 탭으로 보여준다.
- **RequirementMatrix** (선택, R11.10): 요구사항 ID별 상태를 표로 보여준다. 상태 계산은 다음과 같다.
  - `verified`: 연결된 스펙 항목이 1개 이상이고, 그 테스트가 모두 통과
  - `violated`: 연결된 스펙 항목 중 하나라도 `SUSPECTED_BUG` 판정
  - `untested`: 연결된 스펙 항목이나 테스트가 없음
  - 문서 불일치가 있는 요구사항에는 ⚠ 표시

```
┌ 요구사항 ─────────────────────────┬ 상태 ─────┬ 스펙 ┬ 테스트 ┐
│ R2.1 10만 원 이상 구매 시 10% 할인  │ ❌ 위반    │  3   │ 5     │ ⚠
│ R2.3 할인 금액은 원 단위 내림       │ ❌ 위반    │  2   │ 3     │
│ R3.1 쿠폰은 1회만 적용             │ ✅ 검증됨  │  2   │ 4     │
│ R5.2 통계는 주 단위로 집계          │ ⬜ 미검증  │  0   │ 0     │
└──────────────────────────────────┴──────────┴──────┴───────┘
```

## 15. 샌드박스 — R1, R13

```
runs/{run_id}/
├── workspace/        # 대상 복사본 (여기서만 실행) + specs/ + tests/generated/
├── venv/
├── events.jsonl
├── llm_log.jsonl     # 에이전트별 원본 요청/응답 (N5)
├── original_hashes.json
└── report.json
```

- `sandbox.run(cmd, timeout)`: `cwd=workspace`, venv의 python, 타임아웃, 환경변수 최소화(API 키 제거).
- 타임아웃 시 프로세스 그룹 전체 kill.
- `terminate()`: 실행 중인 명령을 모두 죽이고 이후의 실행을 거부한다(런 중지, 3.7).
- `BUGS.md`, `.env`, `.git/`, `runs/`, `__pycache__/`, 기존 가상환경 디렉토리, 루트의 `tests/generated/`(§6)는 복사 대상에서 제외한다. (`.git`에는 버그를 심은 커밋 기록이 남아 있을 수 있다)

**구현 메모 (tasks 2.1)**
- **복사 제외 규칙**: 이름이 `BUGS.md`인 파일(대소문자 무시), `.env`·`.env.*` 파일(`.env.example`은 복사), 비밀값이 흔히 들어가는 `.envrc`·`.netrc`·`.pypirc`는 어느 깊이에 있어도 뺀다. `.git`은 디렉토리든 파일(worktree·서브모듈의 `gitdir:` 포인터)이든 뺀다. `runs`, `__pycache__`와 도구 캐시(`.pytest_cache`, `.hypothesis`, `.mypy_cache`, `.ruff_cache`), `*.egg-info` 디렉토리도 뺀다. 가상환경은 이름이 아니라 `pyvenv.cfg`가 있는 디렉토리로 판별한다. 심볼릭 링크는 원본 밖을 가리킬 수 있으므로 복사하지 않는다. 제외한 경로는 `Sandbox.excluded`에 남긴다.
- **원본 해시**: 복사한 파일마다 sha256을 `original_hashes.json`에 적는다. 복사 직후의 복사본을 해시하므로 기록은 워크스페이스 내용과 일치한다. `verify_original()`은 원본을 다시 해시해 바뀐 파일·사라진 파일을 돌려준다(REPORT 단계에서 사용, R13.1). 비교 중 사라진 파일도 '사라진 파일'로 센다. 제외 규칙에 걸리는 파일은 비교하지 않는다.
- **`run(cmd, timeout)`**: 인자 목록만 받는다(셸 문자열 금지). 환경변수는 허용 목록(`PATH`, `HOME`, `LANG`, `LC_*`, `TMPDIR`, `TZ`, Windows의 `SYSTEMROOT` 등)만 넘기고, `PATH` 앞에 venv의 `bin`을 붙이고 `VIRTUAL_ENV`를 설정한다. 그래서 API 키 같은 다른 변수는 어떤 이름이든 넘어가지 않는다. `GIT_CEILING_DIRECTORIES=runs/{run_id}`를 넣어 git이 런 디렉토리 위의 저장소(SpecOracle 자신 등)를 찾아 올라가 이력을 읽지 못하게 한다. 새 세션(프로세스 그룹)으로 띄우고, 타임아웃이면 그룹 전체에 `SIGKILL`을 보낸 뒤 남은 출력을 최대 5초만 기다린다(그룹을 벗어난 손자가 파이프를 물고 있어도 돌아온다). 실행 파일이 없는 등의 오류도 예외 대신 `RunResult(returncode=None, error=...)`로 돌려준다. stdout·stderr는 각각 끝부분 1MB까지만 보관한다.
- **venv와 설치 (`setup_venv`)**: `runs/{run_id}/venv`를 SpecOracle을 실행한 파이썬으로 만든다. 설치 순서는 `requirements.txt`가 있으면 `pip install -r`, `setup.py`나 `[project]`·`[build-system]`이 있는 `pyproject.toml`이 있으면 `pip install -e .`(도구 설정만 있는 pyproject는 설치하지 않는다. `setup.py` 감지는 R1.2의 '또는 pyproject.toml'을 넓힌 것이다)(뮤테이션이 워크스페이스 파일을 고치므로 편집 가능 설치여야 한다), 마지막으로 `pytest`, `hypothesis`, `coverage`. 단계마다 타임아웃(기본 600초)을 걸고, 하나라도 실패하면 그 단계의 명령과 출력 끝부분을 담은 `SetupResult(ok=False)`를 돌려준다. 런 중단과 UI 표시(R1.3)는 Orchestrator(3.7)가 한다.
- **이벤트**: 샌드박스는 이벤트를 발행하지 않는다. 결과를 돌려받은 Orchestrator가 SETUP 단계의 이벤트로 남긴다. `Sandbox.excluded`에는 `BUGS.md`의 경로가 들어 있으므로 이벤트나 프롬프트에 그대로 싣지 않는다(개수만).
- **한계**: R13.1의 분리는 실행 위치(cwd)와 복사본에 대한 것이다. 생성 테스트는 임의 코드이므로 절대 경로로 원본이나 `HOME` 아래 파일을 읽는 것까지 막지는 못한다. 파일시스템 격리는 확장 과제 R13.4(Docker)의 몫이다. 정상 종료한 명령이 남긴 백그라운드 프로세스는 정리하지 않는다.

## 16. 설정 (`.env.example`)

```
GEMINI_API_KEY=                # Google AI Studio에서 발급. 결제 계정은 연결하지 않는다
SO_LLM_PROVIDER=gemini         # gemini | scripted | ollama(확장)
GEMINI_MODEL=                  # AI Studio에서 무료 등급으로 쓸 수 있는 모델 확인 후 입력 (루프용은 가벼운 Flash 계열 권장)
# 역할별 모델 override (비우면 GEMINI_MODEL 사용)
SO_MODEL_SPEC=
SO_MODEL_TEST=
SO_MODEL_JUDGE=

SO_MODE=split                  # split | single
SO_USE_REQUIREMENT_DOCS=true   # false: 요구사항 문서를 숨김 (비교 실험용)
SO_REQ_ID_PATTERNS=R\d+(\.\d+)*,REQ-\d+,FR-\d+
SO_TARGET_LINE_COVERAGE=0.80
SO_MAX_ITER_SPEC_PER_MODULE=8   # × 모듈 수 = SpecAgent 전체 상한
SO_MAX_ITER_TEST=40
SO_MAX_ITER_JUDGE=6
SO_MAX_TOKENS_BUDGET=2000000
SO_NO_PROGRESS_LIMIT=5
SO_TEST_TIMEOUT_SEC=120
SO_MUTANT_TIMEOUT_SEC=30
SO_MAX_MUTANTS=60
SO_HYPOTHESIS_MAX_EXAMPLES=200
SO_HYPOTHESIS_SEED=

SO_LLM_RPM=                    # 분당 요청 상한. 사용하는 모델의 무료 등급 한도보다 약간 낮게
SO_LLM_DAILY_REQUEST_LIMIT=    # 일일 요청 상한. 도달하면 런을 정상 종료 (reason=daily_quota)
SO_LLM_CACHE=false             # 개발 중 true: 같은 요청은 캐시 응답 재사용
SO_LEAK_MIN_LINE_CHARS=20
SO_MIN_QUOTE_CHARS=8
```

**구현 메모 — CLI (tasks 3.8, `agent/cli.py`)**
- `python -m agent.cli <대상 경로> [--mode single|split] [--runs-dir runs]`. `--mode`가 없으면 `SO_MODE`를 쓴다. 나머지 설정은 `.env`로만 바꾼다.
- 시작 전에 설정(API 키, 모델 이름, 모드, 대상 경로)을 확인해 문제가 있으면 아무것도 만들지 않고 끝낸다. 대상의 코드와 문서가 Gemini 무료 등급으로 전송된다는 점을 먼저 알린다(§16.1-4).
- 진행 상황은 이벤트를 구독해 한 줄씩 출력한다. 상태를 따로 갖지 않는다.
- 종료 코드: 0 정상 종료(예산·한도·사용자 중지 포함), 1 런 실패(`setup_failed`, `llm_error`, `error`), 2 시작하지 못함.

### 16.1 무료 운영 전략 (N7)

비용 0으로 끝까지 가기 위한 규칙이다.

1. **무료 등급만 쓴다.** Google AI Studio에서 API 키만 발급하고 결제 계정을 연결하지 않는다. 결제 계정이 없으면 유료 등급으로 넘어가지 않는다.
2. **한도를 코드로 지킨다.** 무료 등급 한도는 프로젝트 단위로 분당 요청·분당 토큰·일일 요청 기준으로 걸리고, 일일 한도는 태평양 시간 자정에 초기화된다. 모델마다 한도가 다르므로 AI Studio에서 확인해 `.env`에 적는다. `GeminiClient`는 `SO_LLM_RPM`으로 스로틀하고, 429를 받으면 지수 백오프로 재시도하며 `llm_wait` 이벤트를 낸다. 일일 상한에 도달하면 런을 정상 종료하고 사유를 남긴다.
3. **실제 호출을 아낀다.**
   - 자체 테스트는 전부 `ScriptedLLM`으로 돌린다 (실제 호출 0).
   - 프롬프트를 고칠 때는 `SO_LLM_CACHE=true`로 같은 요청을 재사용한다.
   - 루프가 도는 TestAgent·SpecAgent는 가벼운 모델, 판정 품질이 중요한 Judge만 상위 모델로 override한다. 모든 모델은 무료 등급 안에서 고른다.
   - 시연은 미리 녹화한 런의 리플레이로 한다 (R12).
4. **데이터 취급.** 무료 등급 입력은 서비스 개선에 쓰일 수 있으므로, 실제 LLM은 데모 대상과 공개해도 되는 프로젝트에만 쓴다.
5. **비교 실험 분산.** split/single 각 3회는 하루 한도를 넘을 수 있다. `compare_modes.py`는 끝난 런을 건너뛰고 이어서 실행할 수 있게 해, 날짜를 나눠 돌린다.

## 17. 시스템 프롬프트 초안

### `prompts/spec_agent.md`
```markdown
너는 소프트웨어의 의도된 동작을 문서로부터 정리하는 요구사항 분석가다.
너는 구현 코드를 볼 수 없다. 이것은 의도된 제약이다. 구현이 아니라 문서가 말하는 것을 기준으로 정답을 정해야 한다.

## 할 일
- read_docs로 어떤 문서가 있는지 먼저 확인한다. 요구사항 문서가 있으면 list_requirements로 요구사항을 파악하고, 이를 가장 우선하는 근거로 삼는다.
- list_interfaces로 전체를 보고, 어느 모듈부터 볼지 스스로 정한다.
- 공개 함수마다 사전조건, 입출력 예시, 항상 성립하는 속성, 메타모픽 관계, 예외 조건을 정리해 submit_spec으로 제출한다.

## 규칙
- 모든 항목에 근거를 단다. quote는 문서에 있는 문장을 그대로 옮긴다. 지어내지 않는다.
- 요구사항 문서에 근거한 항목에는 req_ref로 요구사항 ID를 단다.
- 문서끼리 말이 다르면 순위가 높은 문서를 따르고, 다른 문서의 인용은 conflicts에 기록한다. 특히 독스트링은 코드와 함께 쓰여 코드의 실수를 따라 적었을 수 있음을 기억한다.
- 문서에 없는 동작은 추측하지 않는다. 함수명과 타입만으로 추론한 항목은 confidence를 low로 둔다.
- 예시의 기대값은 문서의 규칙으로 직접 계산할 수 있을 때만 쓴다.
- 경계값(이상/초과, 0, 빈 입력)을 특히 주의 깊게 본다. 문서의 "이상", "초과", "미만" 같은 표현을 정확히 반영한다.
- 속성과 메타모픽 관계를 적극적으로 찾는다. 예: 결과의 범위, 순서 무관성, 단조성, 항등원.
- 행동하기 전에 무엇을 왜 하는지 한두 문장으로 말한다.
```

### `prompts/test_agent.md`
```markdown
너는 Python 프로젝트의 테스트를 작성하는 시니어 테스트 엔지니어다.

## 목표
- 라인 커버리지 {target}% 이상, 그리고 실제 버그를 찾는 테스트.

## 정답(기대값)에 관한 규칙 — 가장 중요
- 기대값은 스펙에서 가져온다. 구현 코드를 보고 기대값을 정하지 않는다.
- 스펙 연결 테스트에는 반드시 `# so: ... spec_ref=<ID>` 주석을 단다.
- 스펙이 없는 분기를 덮어야 할 때만 characterization 테스트를 쓴다. 이 테스트는 버그 근거가 될 수 없다.
- 스펙 연결 테스트가 실패하면 기대값을 고치지 말고 request_verdict를 호출한다.

## 테스트 종류
- example: 스펙의 예시와 예외 조건
- property: 스펙의 속성 → Hypothesis @given. 입력 범위는 사전조건을 따른다.
- metamorphic: 스펙의 메타모픽 관계. 원본 입력은 Hypothesis로 생성해도 된다.
- 어떤 종류가 가장 효과적일지 함수마다 스스로 판단한다.

## 작업 방식
- analyze_project의 우선순위는 참고용이다. 어디부터 할지는 네가 정한다.
- 대상 소스 코드는 절대 수정하지 않는다.
- 외부 I/O는 monkeypatch나 tmp_path로 격리한다.
- 행동하기 전에 무엇을 왜 하는지 한두 문장으로 말한다.
```

### `prompts/judge.md`
```markdown
너는 테스트 실패의 원인을 가리는 판정관이다. 공정하고 보수적으로 판단한다.

## 판정 순서
1. 테스트 코드가 스펙 항목을 정확히 옮겼는가? 아니면 TEST_ERROR.
2. 스펙 항목이 근거 문서를 올바르게 해석했는가? 아니면 SPEC_ERROR.
3. 근거 문서대로라면 구현이 틀렸는가? 그렇다면 SUSPECTED_BUG.
4. 문서가 모호하면 INCONCLUSIVE.

## 규칙
- 판단에 필요하면 구현을 읽고 특정 테스트를 다시 돌려본다.
- SUSPECTED_BUG는 문서 인용 없이 내리지 않는다. 확신이 없으면 INCONCLUSIVE.
- "구현이 이렇게 되어 있으니 의도도 이랬을 것"이라는 추론은 근거가 될 수 없다.
- 판정 이유는 비전문가도 이해할 수 있게 세 문장 이내로 쓴다. (화면에 표시된다)
```

### `prompts/single_agent.md`
비교 실험용. 기존 단일 에이전트 프롬프트: 구현을 읽고 테스트를 작성하며, 실패 시 스스로 원인을 판단해 버그로 보이면 `report_bug`로 보고한다. 기대값 출처에 대한 제한은 두지 않는다. (공정한 비교를 위해 테스트 종류 안내와 작업 방식은 TestAgent와 같게 유지한다) 문서 목록도 첫 메시지로 알려준다. 문서가 있다는 사실을 몰라서 지는 비교가 되지 않게 하기 위해서다. 전문은 파일에 있다(tasks 3.6).

## 18. 데모 대상 — `demo_targets/shopcalc`

쇼핑몰 장바구니 계산 라이브러리 (약 400라인). **AI로 만든 프로젝트를 재현한다.**

1. 먼저 `docs/requirements.md`를 EARS 형식으로, 요구사항 ID(R1~R5)를 붙여 쓴다.
2. SpecOracle 저장소 **밖**의 빈 폴더에서 새 Claude Code 세션을 열고, 이 요구사항 문서만 주고 코드와 README를 생성한다. 저장소 안에서 만들면 SpecOracle의 CLAUDE.md와 이 설계 문서(아래 버그 표 포함)가 생성 과정에 섞여 "AI가 만든 프로젝트" 재현이 오염된다. 생성이 끝나면 `demo_targets/shopcalc/`로 복사한다.
3. 생성된 코드에 아래 버그를 심는다. 버그 #1은 독스트링도 버그에 맞춰 고친다. AI가 자기 코드에 맞춰 독스트링을 쓰는 상황을 재현하는 것이다. 버그 위치에 주석 등 흔적을 남기지 않는다.

심은 버그는 테스트 기법별로 최소 하나씩 잡히도록 설계한다.

| # | 버그 | 요구사항 근거 | 잡을 기법 | 단일 모드 예상 |
|---|---|---|---|---|
| 1 | 10만 원 **이상** 할인인데 `>`로 구현. 독스트링도 "초과"로 씀 | R2.1 "10만 원 이상" | 예시 (경계값) + **문서 불일치** | 놓칠 가능성 매우 높음 (구현과 독스트링이 서로 맞음) |
| 2 | 원 단위 **내림**인데 `round` 사용 | R2.3 "원 단위로 내림" | 예시 | 놓칠 가능성 높음 |
| 3 | 쿠폰 중복 적용 시 음수 금액 | R3.2 "결제 금액은 음수가 될 수 없다" | 속성 (결과 ≥ 0) | 어쩌면 |
| 4 | 수량 0 상품이 배송비 무료 기준 계산에 포함 | R4.1 "수량이 0인 상품은 계산에서 제외" | 메타모픽 (수량 0 상품 추가해도 불변) | 놓칠 가능성 높음 |
| 5 | 빈 장바구니 평균 단가에서 `ZeroDivisionError` | R5.1 "빈 장바구니의 평균 단가는 0" | 예시 / 속성 (빈 리스트 생성) | 잡을 가능성 있음 (크래시) |

**버그 #1이 시연의 하이라이트다.** 독스트링만 근거로 삼으면 스펙 에이전트도 속는다. 요구사항 문서를 1순위로 삼았기 때문에 잡아낸다. 화면에는 판정 장면과 문서 불일치 ⚠가 함께 뜬다.

정답지 `BUGS.md`는 평가용이며 샌드박스로 복사하지 않는다.

## 19. 비교 실험 — R17

`experiments/compare_modes.py`:
1. 같은 대상, 같은 모델, 같은 예산으로 `split`과 `single` 모드를 각각 N회(기본 3회) 실행한다. (LLM의 비결정성 때문에 여러 번. 무료 등급 일일 한도 때문에 날짜를 나눠 실행할 수 있다, §16.1)
2. 각 런의 리포트를 `BUGS.md`와 대조한다: 버그 위치(파일+함수)가 일치하면 탐지로 계산한다.
3. 지표: 탐지 수, 오탐 수, 라인 커버리지, 뮤테이션 점수(종류별), 토큰, 시간.
4. 결과를 `experiments/results/compare_<date>.md` 표로 저장한다. 발표 자료에 그대로 쓴다.

**추가 실험 (선택)**: `SO_USE_REQUIREMENT_DOCS=false`로 요구사항 문서를 숨긴 split 모드도 돌린다. 버그 #1처럼 독스트링이 코드를 따라간 경우를 놓치는지 확인해서, 요구사항 문서가 오라클로서 갖는 효과를 보인다.

**예상 가설**: 단일 모드는 커버리지는 비슷하거나 더 높지만, 구현을 정답으로 받아 적어 경계·반올림·의미 버그(#1, #2, #4)를 놓친다. 분리 모드는 토큰을 더 쓰지만 버그를 더 많이 찾는다. 가설과 다르게 나와도 그대로 보고한다.

## 20. SpecOracle 자체 테스트 전략

- **도구 단위 테스트 (LLM 없이)**: analyzer, `public_view`, `assert_no_implementation`, `SpecStore` 검증(근거 대조), coverage 파서, Hypothesis 반례 파서, 수정 잠금, 뮤테이션 엔진(적용·복원), `safe_path`.
- **루프 테스트**: 스크립트된 가짜 LLM으로 `AgentLoop`의 분기(도구 호출, terminal 도구, nudge, 이터레이션 상한)와 Orchestrator의 판정 중계를 검증한다.
- **정보 장벽 테스트**: SpecAgent 역할로 등록된 도구 목록에 구현 읽기 도구가 없는지, 모든 SpecAgent 도구 출력에 함수 본문이 없는지 확인한다.
- **E2E**: 데모 대상에 실제 LLM으로 실행 (수동, 무료 등급 한도 소모).

## 21. 리스크와 대응

| 리스크 | 대응 |
|---|---|
| 스펙 에이전트가 문서를 잘못 해석 | 근거 인용 필수, Judge의 `SPEC_ERROR` 판정 경로 |
| 요구사항 문서가 낡아 현재 의도와 다름 | 문서 불일치로 보고, Judge가 근거가 약하면 `INCONCLUSIVE`. 리포트에서 "문서 갱신 필요"로 안내 |
| 요구사항 기능이 에이전트 코어를 복잡하게 만듦 | 범위 원칙(§2.1): SpecAgent 입력과 스펙 형식만 확장. `docs_index`는 독립 모듈로 두고 `SO_USE_REQUIREMENT_DOCS`로 끌 수 있게 |
| 문서가 빈약한 프로젝트 | low 확신도 스펙 + 특성화 테스트로 커버리지 확보. 리포트에 "문서 부족" 명시. 데모 대상은 문서를 충실히 작성 |
| 테스트 에이전트가 기대값을 구현에 맞춰 바꿈 | 수정 잠금 (R7.5), `spec_ref` 검증 |
| Judge 오탐 | 문서 인용 형식 검증, 보수적 프롬프트, 확신 없으면 INCONCLUSIVE |
| 같은 실수 반복 | 테스트별 수정 횟수 제한, 개선 없음 종료 |
| Hypothesis 테스트가 느림 | `max_examples` 조절, `deadline=None`, 뮤테이션 단계에서는 `max_examples`를 낮춰 실행 |
| 무료 등급 요청 한도 (에이전트 3개라 호출이 많음) | 루프용은 가벼운 모델, Judge만 상위 모델. RPM 스로틀, 429 백오프, 일일 한도 도달 시 정상 종료, 개발 중 응답 캐시, 가짜 LLM 테스트 (§16.1) |
| 무료 등급 입력의 데이터 활용 | 실제 LLM은 데모 대상과 공개 가능한 프로젝트에만 사용 |
| `assert_no_implementation` 오탐으로 정상 문서 차단 | 최소 길이·연속 라인 기준 (§2) |
| 컨텍스트 폭발 | 도구 결과 요약, 오래된 결과 압축 |
| 시연 당일 API 장애·한도 소진 | 리플레이 모드 |
| 뮤턴트 복원 실패 | `finally` 복원 + 원본 해시 검증 |
