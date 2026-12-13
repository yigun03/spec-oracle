"""터미널에서 런을 실행한다 (tasks 3.8, N4, N7). design §16.

python -m agent.cli demo_targets/shopcalc --mode single
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

from pydantic import ValidationError

from agent.config import load_settings
from agent.events import Event
from agent.llm import (
    USAGE_FILE,
    DailyRequestCounter,
    LLMConfigError,
    build_llm,
    check_llm_settings,
)
from agent.orchestrator import Orchestrator, RunReport
from agent.sandbox import SandboxError
from agent.state import StopReason

EXIT_OK, EXIT_RUN_FAILED, EXIT_NOT_STARTED = 0, 1, 2
FAILED_REASONS: frozenset[StopReason] = frozenset({"setup_failed", "llm_error", "error"})
PRIVACY_NOTICE = (
    "대상 프로젝트의 코드와 문서가 Gemini 무료 등급으로 전송되며 서비스 개선에 쓰일 수 있다. "
    "공개해도 되는 프로젝트에만 쓴다."
)
AGENT_LABELS = {"spec": "🔍 스펙", "test": "🧪 테스트", "judge": "⚖️ 판정", "single": "🤖 단일"}
REASON_LABELS: dict[str, str] = {
    "coverage_target": "커버리지 목표 달성",
    "max_iterations": "최대 이터레이션 도달",
    "token_budget": "토큰 예산 소진",
    "daily_quota": "일일 요청 한도 도달",
    "no_progress": "개선 없음",
    "user_stop": "사용자 중지",
    "agent_finished": "에이전트가 작업을 마침",
    "setup_failed": "준비 실패",
    "llm_error": "LLM 호출 실패",
    "error": "내부 오류",
}


def describe(event: Event) -> str | None:
    """이벤트를 화면에 보일 한 줄로 바꾼다. 보여줄 것이 없으면 None."""
    data = event.data
    agent = AGENT_LABELS.get(event.agent or "", "")
    match event.type:
        case "phase_changed":
            return f"\n== {data['to']} =="
        case "agent_thought":
            return f"{agent} [{event.iteration}] {data['text']}"
        case "tool_result":
            return f"   {'✓' if data['ok'] else '✗'} {data['name']}: {_first_line(data['summary'])}"
        case "coverage_update":
            label = "시작 커버리지" if data.get("baseline") else "커버리지"
            return f"   {label}: 라인 {data['total_line']:.0%}, 브랜치 {data['total_branch']:.0%}"
        case "bug_reported":
            return f"   🐞 {data['id']} {data['location']}: {_first_line(data['actual'])}"
        case "llm_wait":
            return f"   … {data['seconds']:.0f}초 대기 ({data['reason']})"
    return None


def summarize(report: RunReport, run_dir: Path) -> str:
    """끝난 런의 요약."""
    lines = [f"\n종료: {REASON_LABELS[report.reason]}"]
    if report.error:
        lines.append(f"오류: {report.error}")
    if report.line_coverage is not None:
        lines.append(f"라인 커버리지 (생성한 테스트만): {report.line_coverage:.0%}")
    if report.baseline_line:
        lines.append(f"라인 커버리지 (기존 테스트만): {report.baseline_line:.0%}")
    lines.append(f"테스트: {sum(report.tests_by_kind.values())}개, 버그: {len(report.bugs)}개")
    lines += [f"  {bug['id']} {bug['location']}: {bug['expected']}" for bug in report.bugs]
    tokens = sum(report.tokens_by_agent.values())
    lines.append(
        f"토큰: {tokens:,}, 시간: {report.duration_sec:.0f}초 (대기 {report.llm_wait_sec:.0f}초)"
    )
    if report.original_unchanged is False:
        lines.append(f"⚠ 런 동안 원본이 바뀌었다: {', '.join(report.original_changes)}")
    lines += [f"참고: {note}" for note in report.notes]
    lines.append(f"기록: {run_dir}")
    return "\n".join(lines)


def _first_line(text: str) -> str:
    return text.strip().split("\n", 1)[0]


def _show(event: Event) -> None:
    line = describe(event)
    if line is not None:
        print(line, flush=True)


def build_parser() -> argparse.ArgumentParser:
    """명령줄 인자."""
    parser = argparse.ArgumentParser(prog="python -m agent.cli", description="SpecOracle 런 실행")
    parser.add_argument("target", type=Path, help="대상 프로젝트 디렉토리")
    parser.add_argument("--mode", choices=["split", "single"], help="기본값은 .env의 SO_MODE")
    parser.add_argument("--runs-dir", type=Path, default=Path("runs"), help="런 기록 폴더")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """런 하나를 실행하고 종료 코드를 돌려준다."""
    args = build_parser().parse_args(argv)
    try:
        settings = load_settings()
        if args.mode is not None:
            settings = settings.model_copy(update={"mode": args.mode})
        counter = DailyRequestCounter(Path("runs") / USAGE_FILE)  # 기록 폴더가 달라도 한도는 하나다
        check_llm_settings(settings, ["single"])
        orchestrator = Orchestrator(
            settings,
            args.target,
            args.runs_dir,
            lambda bus: build_llm(settings, ["single"], counter, bus),
            counter=counter,
            on_event=_show,
        )
    except ValidationError as exc:
        # 값은 비밀일 수 있으므로 항목과 이유만 보여준다
        problems = "; ".join(f"{e['loc'][0] if e['loc'] else ''}: {e['msg']}" for e in exc.errors())
        print(f"설정 오류: {problems}", file=sys.stderr)
        return EXIT_NOT_STARTED
    except (LLMConfigError, SandboxError, ValueError) as exc:
        print(f"시작할 수 없다: {exc}", file=sys.stderr)
        return EXIT_NOT_STARTED
    print(PRIVACY_NOTICE)
    report = asyncio.run(orchestrator.run())
    print(summarize(report, orchestrator.sandbox.run_dir))
    return EXIT_RUN_FAILED if report.reason in FAILED_REASONS else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
