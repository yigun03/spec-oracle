"""역할 정의: 프롬프트, 루프 상한, 다음 지시 (tasks 3.5). design §7.

역할이 쓸 수 있는 도구는 `ToolRegistry`가 역할 이름으로 정한다. 여기에는 적지 않는다.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from agent.events import AgentName
from agent.state import RunLimits, RunState

PROMPTS_DIR = Path(__file__).parent / "prompts"

Nudge = Callable[[RunState], "str | None"]


def no_nudge(state: RunState) -> str | None:
    """도구를 부르지 않으면 그대로 끝낸다."""
    return None


@dataclass(frozen=True)
class AgentRole:
    """에이전트 하나의 성격. 같은 `AgentLoop`가 이 값에 따라 다르게 움직인다."""

    name: AgentName
    system_prompt: str
    max_iterations: int | None = None  # 루프 하나의 상한. 런 전체 상한은 RunState가 본다
    nudge: Nudge = no_nudge  # 도구를 부르지 않았을 때 보낼 지시. None이면 루프를 끝낸다


def load_prompt(name: str, **values: object) -> str:
    """`prompts/<name>.md`를 읽고 `{key}`를 채운다. 채울 자리가 없으면 ValueError."""
    text = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
    for key, value in values.items():
        slot = "{" + key + "}"
        if slot not in text:
            raise ValueError(f"{name}.md에 {slot} 자리가 없다")
        text = text.replace(slot, str(value))
    return text


def single_role(limits: RunLimits) -> AgentRole:
    """비교 실험용 단일 에이전트 (R17.1)."""
    return AgentRole(
        name="single",
        system_prompt=load_prompt(
            "single_agent",
            target=f"{limits.target_line_coverage:.0%}".removesuffix("%"),
            no_progress=limits.no_progress_limit,
        ),
        nudge=coverage_nudge,
    )


def coverage_nudge(state: RunState) -> str:
    """테스트 루프에서 말만 하고 도구를 부르지 않았을 때. 무엇을 할지는 정해 주지 않는다."""
    return "아직 작업이 끝나지 않았다. 다음에 할 일을 도구로 실행하고, 마쳤으면 finish를 불러라."
