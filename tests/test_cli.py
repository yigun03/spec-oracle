"""agent.cli 테스트 (tasks 3.8, N4, N7). LLM은 가짜로 바꾼다."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any, get_args

import pytest

from agent import cli
from agent.events import Event
from agent.llm import LLMError, ScriptedLLM, reply
from agent.orchestrator import Orchestrator, RunReport
from agent.state import StopReason

ROOT = Path(__file__).resolve().parent.parent
FINISH = reply("끝낸다", ("finish", {"summary": "완료"}))
BUG = {
    "location": "shop.fee",
    "expected": "5만 원이면 무료",
    "actual": "3000",
    "evidence": ["README"],
    "repro": "fee(50000)",
}


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in list(os.environ):
        if key.startswith(("SO_", "GEMINI_")):
            monkeypatch.delenv(key)
    monkeypatch.chdir(tmp_path)  # 저장소의 .env를 읽지 않게 한다
    (tmp_path / ".env").write_text("GEMINI_API_KEY=secret-key\nGEMINI_MODEL=m\n")
    target = tmp_path / "target"
    target.mkdir()
    (target / "shop.py").write_text("def fee(total):\n    return 3000\n")
    return target


def script(monkeypatch: pytest.MonkeyPatch, *steps: Any) -> None:
    monkeypatch.setattr(cli, "build_llm", lambda *args: ScriptedLLM(steps))
    init = Orchestrator.__init__
    monkeypatch.setattr(
        Orchestrator, "__init__", lambda self, *a, **k: init(self, *a, python=sys.executable, **k)
    )


def test_run_prints_progress_and_summary(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    script(monkeypatch, reply("버그로 보인다", ("report_bug", BUG)), FINISH)
    assert cli.main([str(project), "--mode", "single"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert out.index("무료 등급") < out.index("== SETUP ==") < out.index("== DONE ==")
    for text in ("🤖 단일 [1] 버그로 보인다", "🐞 SO-BUG-001 shop.fee", "에이전트가 작업을 마침"):
        assert text in out
    assert "secret-key" not in out
    (run_dir,) = [p for p in (project.parent / "runs").iterdir() if p.is_dir()]
    assert (run_dir / "report.json").is_file()


@pytest.mark.req("N7")
def test_daily_count_is_shared_across_run_folders(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths: list[Path] = []
    script(monkeypatch, FINISH)
    monkeypatch.setattr(
        cli,
        "build_llm",
        lambda s, r, counter, b: paths.append(counter.path) or ScriptedLLM([FINISH]),
    )
    cli.main([str(project), "--mode", "single", "--runs-dir", "other"])
    assert paths == [Path("runs/llm_usage.json")]


def test_failed_run_has_exit_code(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    script(monkeypatch, LLMError("모델을 찾을 수 없다"))
    assert cli.main([str(project), "--mode", "single"]) == cli.EXIT_RUN_FAILED
    assert "모델을 찾을 수 없다" in capsys.readouterr().out


@pytest.mark.req("N4")
@pytest.mark.parametrize(
    ("env", "args", "message"),
    [
        ("GEMINI_MODEL=m\n", ["target", "--mode", "single"], "GEMINI_API_KEY"),
        ("GEMINI_API_KEY=k\n", ["target", "--mode", "single"], "GEMINI_MODEL"),
        (None, ["target"], "분리 모드"),
        (None, ["nope", "--mode", "single"], "nope"),
        ("SO_MAX_ITER_TEST=secret-value\n", ["target"], "SO_MAX_ITER_TEST"),
    ],
)
def test_problems_are_found_before_anything_is_created(
    project: Path,
    capsys: pytest.CaptureFixture[str],
    env: str | None,
    args: list[str],
    message: str,
) -> None:
    if env is not None:
        (project.parent / ".env").write_text(env)
    assert cli.main(args) == cli.EXIT_NOT_STARTED
    err = capsys.readouterr().err
    assert message in err and "secret-value" not in err
    assert not (project.parent / "runs").exists()


def test_every_reason_has_a_label() -> None:
    assert set(cli.REASON_LABELS) == set(get_args(StopReason))


def test_summary_warns_about_changed_original() -> None:
    report = RunReport(
        run_id="r",
        project_name="p",
        mode="single",
        reason="user_stop",
        original_unchanged=False,
        original_changes=["a.py"],
        notes=["기존 테스트 실패"],
    )
    text = cli.summarize(report, Path("runs/r"))
    assert "원본이 바뀌었다: a.py" in text and "참고: 기존 테스트 실패" in text


def test_wait_is_shown() -> None:
    event = Event(run_id="r", seq=0, ts=0, type="llm_wait", data={"seconds": 12.3, "reason": "rpm"})
    assert cli.describe(event) == "   … 12초 대기 (rpm)"


@pytest.mark.req("R14.1")
@pytest.mark.skipif(os.name != "posix", reason="SIGINT")
def test_ctrl_c_ends_run_cleanly(project: Path) -> None:
    """실제 프로세스에 Ctrl+C를 보내도 기록이 남는다."""
    code = textwrap.dedent("""
        import asyncio, sys
        from agent import cli
        from agent.orchestrator import Orchestrator

        class Hang:
            async def create(self, **kwargs):
                await asyncio.sleep(60)

        cli.build_llm = lambda *args: Hang()
        init = Orchestrator.__init__
        Orchestrator.__init__ = lambda self, *a, **k: init(self, *a, python=sys.executable, **k)
        sys.exit(cli.main(["target", "--mode", "single"]))
    """)
    process = subprocess.Popen(
        [sys.executable, "-u", "-c", code],
        cwd=project.parent,
        env={**os.environ, "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8"},
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    assert process.stdout is not None
    for line in process.stdout:
        if "TEST_LOOP" in line:
            break
    time.sleep(0.3)
    process.send_signal(signal.SIGINT)
    out, _ = process.communicate(timeout=20)
    assert "사용자 중지" in out and process.returncode == cli.EXIT_OK
