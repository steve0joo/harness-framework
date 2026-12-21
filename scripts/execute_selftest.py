"""
execute.py 리팩터링 안전망 테스트.
리팩터링 전후 동작이 동일한지 검증한다.

하네스 자체 테스트라 test_ 접두사를 붙이지 않는다. 붙이면 이 하네스로 만든 프로젝트의
`pytest` 전체 실행에 섞여 AC마다 같이 돈다. 실행: python3 -m pytest scripts/execute_selftest.py .claude/hooks -q
"""

import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import execute as ex


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def tmp_project(tmp_path):
    """phases/, CLAUDE.md, docs/ 를 갖춘 임시 프로젝트 구조."""
    phases_dir = tmp_path / "phases"
    phases_dir.mkdir()

    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Rules\n- rule one\n- rule two")

    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    (docs_dir / "arch.md").write_text("# Architecture\nSome content")
    (docs_dir / "guide.md").write_text("# Guide\nAnother doc")

    return tmp_path


@pytest.fixture
def phase_dir(tmp_project):
    """step 3개를 가진 phase 디렉토리."""
    d = tmp_project / "phases" / "0-mvp"
    d.mkdir()

    index = {
        "project": "TestProject",
        "phase": "mvp",
        "steps": [
            {"step": 0, "name": "setup", "status": "completed", "summary": "프로젝트 초기화 완료"},
            {"step": 1, "name": "core", "status": "completed", "summary": "핵심 로직 구현"},
            {"step": 2, "name": "ui", "status": "pending"},
        ],
    }
    (d / "index.json").write_text(json.dumps(index, indent=2, ensure_ascii=False))
    (d / "step2.md").write_text("# Step 2: UI\n\nUI를 구현하세요.")

    return d


@pytest.fixture
def top_index(tmp_project):
    """phases/index.json (top-level)."""
    top = {
        "phases": [
            {"dir": "0-mvp", "status": "pending"},
            {"dir": "1-polish", "status": "pending"},
        ]
    }
    p = tmp_project / "phases" / "index.json"
    p.write_text(json.dumps(top, indent=2))
    return p


@pytest.fixture
def executor(tmp_project, phase_dir):
    """테스트용 StepExecutor 인스턴스. git 호출은 별도 mock 필요."""
    with patch.object(ex, "ROOT", tmp_project):
        inst = ex.StepExecutor("0-mvp")
    # 내부 경로를 tmp_project 기준으로 재설정
    inst._root = str(tmp_project)
    inst._phases_dir = tmp_project / "phases"
    inst._phase_dir = phase_dir
    inst._phase_dir_name = "0-mvp"
    inst._index_file = phase_dir / "index.json"
    inst._top_index_file = tmp_project / "phases" / "index.json"
    return inst


# ---------------------------------------------------------------------------
# _stamp (= 이전 now_iso)
# ---------------------------------------------------------------------------

class TestStamp:
    def test_returns_kst_timestamp(self, executor):
        result = executor._stamp()
        assert "+0900" in result

    def test_format_is_iso(self, executor):
        result = executor._stamp()
        dt = datetime.strptime(result, "%Y-%m-%dT%H:%M:%S%z")
        assert dt.tzinfo is not None

    def test_is_current_time(self, executor):
        before = datetime.now(ex.StepExecutor.TZ).replace(microsecond=0)
        result = executor._stamp()
        after = datetime.now(ex.StepExecutor.TZ).replace(microsecond=0) + timedelta(seconds=1)
        parsed = datetime.strptime(result, "%Y-%m-%dT%H:%M:%S%z")
        assert before <= parsed <= after


# ---------------------------------------------------------------------------
# _read_json / _write_json
# ---------------------------------------------------------------------------

class TestJsonHelpers:
    def test_roundtrip(self, executor, tmp_path):
        data = {"key": "값", "nested": [1, 2, 3]}
        p = tmp_path / "test.json"
        executor._write_json(p, data)
        loaded = ex.StepExecutor._read_json(p)
        assert loaded == data

    def test_save_ensures_ascii_false(self, executor, tmp_path):
        p = tmp_path / "test.json"
        executor._write_json(p, {"한글": "테스트"})
        raw = p.read_text()
        assert "한글" in raw
        assert "\\u" not in raw

    def test_save_indented(self, executor, tmp_path):
        p = tmp_path / "test.json"
        executor._write_json(p, {"a": 1})
        raw = p.read_text()
        assert "\n" in raw

    def test_load_nonexistent_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            ex.StepExecutor._read_json(tmp_path / "nope.json")


# ---------------------------------------------------------------------------
# _load_guardrails
# ---------------------------------------------------------------------------

class TestLoadGuardrails:
    def test_loads_claude_md_and_docs(self, executor, tmp_project):
        with patch.object(ex, "ROOT", tmp_project):
            result = executor._load_guardrails()
        assert "# Rules" in result
        assert "rule one" in result
        assert "# Architecture" in result
        assert "# Guide" in result

    def test_sections_separated_by_divider(self, executor, tmp_project):
        with patch.object(ex, "ROOT", tmp_project):
            result = executor._load_guardrails()
        assert "---" in result

    def test_docs_sorted_alphabetically(self, executor, tmp_project):
        with patch.object(ex, "ROOT", tmp_project):
            result = executor._load_guardrails()
        arch_pos = result.index("arch")
        guide_pos = result.index("guide")
        assert arch_pos < guide_pos

    def test_no_claude_md(self, executor, tmp_project):
        (tmp_project / "CLAUDE.md").unlink()
        with patch.object(ex, "ROOT", tmp_project):
            result = executor._load_guardrails()
        assert "CLAUDE.md" not in result
        assert "Architecture" in result

    def test_no_docs_dir(self, executor, tmp_project):
        import shutil
        shutil.rmtree(tmp_project / "docs")
        with patch.object(ex, "ROOT", tmp_project):
            result = executor._load_guardrails()
        assert "Rules" in result
        assert "Architecture" not in result

    def test_empty_project(self, tmp_path):
        with patch.object(ex, "ROOT", tmp_path):
            # executor가 필요 없는 static-like 동작이므로 임시 인스턴스
            phases_dir = tmp_path / "phases" / "dummy"
            phases_dir.mkdir(parents=True)
            idx = {"project": "T", "phase": "t", "steps": []}
            (phases_dir / "index.json").write_text(json.dumps(idx))
            inst = ex.StepExecutor.__new__(ex.StepExecutor)
            result = inst._load_guardrails()
        assert result == ""


# ---------------------------------------------------------------------------
# _build_step_context
# ---------------------------------------------------------------------------

class TestBuildStepContext:
    def test_includes_completed_with_summary(self, phase_dir):
        index = json.loads((phase_dir / "index.json").read_text())
        result = ex.StepExecutor._build_step_context(index)
        assert "Step 0 (setup): 프로젝트 초기화 완료" in result
        assert "Step 1 (core): 핵심 로직 구현" in result

    def test_excludes_pending(self, phase_dir):
        index = json.loads((phase_dir / "index.json").read_text())
        result = ex.StepExecutor._build_step_context(index)
        assert "ui" not in result

    def test_excludes_completed_without_summary(self, phase_dir):
        index = json.loads((phase_dir / "index.json").read_text())
        del index["steps"][0]["summary"]
        result = ex.StepExecutor._build_step_context(index)
        assert "setup" not in result
        assert "core" in result

    def test_empty_when_no_completed(self):
        index = {"steps": [{"step": 0, "name": "a", "status": "pending"}]}
        result = ex.StepExecutor._build_step_context(index)
        assert result == ""

    def test_has_header(self, phase_dir):
        index = json.loads((phase_dir / "index.json").read_text())
        result = ex.StepExecutor._build_step_context(index)
        assert result.startswith("## 이전 Step 산출물")


# ---------------------------------------------------------------------------
# _build_preamble
# ---------------------------------------------------------------------------

class TestBuildPreamble:
    def test_includes_project_name(self, executor):
        result = executor._build_preamble("", "")
        assert "TestProject" in result

    def test_includes_guardrails(self, executor):
        result = executor._build_preamble("GUARD_CONTENT", "")
        assert "GUARD_CONTENT" in result

    def test_includes_step_context(self, executor):
        ctx = "## 이전 Step 산출물\n\n- Step 0: done"
        result = executor._build_preamble("", ctx)
        assert "이전 Step 산출물" in result

    def test_forbids_commit(self, executor):
        result = executor._build_preamble("", "")
        assert "커밋하지 마라" in result
        assert "feat(mvp):" not in result

    def test_forbids_editing_protected_files_and_other_steps(self, executor):
        result = executor._build_preamble("", "")
        assert "하네스 파일(.claude/, scripts/execute.py), docs/, CLAUDE.md, step 파일을 수정하지 마라" in result
        assert "실행기가 이 시도를 실패로 처리한다" in result
        assert "다른 step의 상태" in result

    def test_test_files_are_exempt_from_no_extra_files(self, executor):
        result = executor._build_preamble("", "")
        assert "추가 기능이나 파일을 만들지 마라. 테스트 파일은 예외다." in result

    def test_forbids_weakening_existing_tests(self, executor):
        result = executor._build_preamble("", "")
        assert "기존 테스트의 기대값을 바꾸거나 테스트를 지우지 마라" in result
        assert "summary에 이유를 적어라" in result

    def test_says_executor_reverifies(self, executor):
        result = executor._build_preamble("", "")
        assert "실행기가 AC로 다시 검증한다" in result

    def test_asks_for_general_logic_not_test_fitting(self, executor):
        result = executor._build_preamble("", "")
        assert "테스트는 동작을 검증하는 수단이다" in result
        assert "일반적인 로직을 구현하라" in result

    def test_includes_rules(self, executor):
        result = executor._build_preamble("", "")
        assert "작업 규칙" in result
        assert "AC" in result

    def test_no_retry_section_by_default(self, executor):
        result = executor._build_preamble("", "")
        assert "이전 시도 실패" not in result
        assert "working tree" not in result

    def test_retry_section_with_prev_error(self, executor):
        result = executor._build_preamble("", "", prev_error="타입 에러 발생")
        assert "이전 시도 실패" in result
        assert "타입 에러 발생" in result
        assert "커밋되지 않은 채 working tree에 남아 있다" in result

    def test_retry_budget_not_delegated_to_agent(self, executor):
        result = executor._build_preamble("", "")
        assert "회 수정 시도" not in result

    def test_includes_index_path(self, executor):
        result = executor._build_preamble("", "")
        assert "/phases/0-mvp/index.json" in result


# ---------------------------------------------------------------------------
# _update_top_index
# ---------------------------------------------------------------------------

class TestUpdateTopIndex:
    def test_completed(self, executor, top_index):
        executor._top_index_file = top_index
        executor._update_top_index("completed")
        data = json.loads(top_index.read_text())
        mvp = next(p for p in data["phases"] if p["dir"] == "0-mvp")
        assert mvp["status"] == "completed"
        assert "completed_at" in mvp

    def test_error(self, executor, top_index):
        executor._top_index_file = top_index
        executor._update_top_index("error")
        data = json.loads(top_index.read_text())
        mvp = next(p for p in data["phases"] if p["dir"] == "0-mvp")
        assert mvp["status"] == "error"
        assert "failed_at" in mvp

    def test_blocked(self, executor, top_index):
        executor._top_index_file = top_index
        executor._update_top_index("blocked")
        data = json.loads(top_index.read_text())
        mvp = next(p for p in data["phases"] if p["dir"] == "0-mvp")
        assert mvp["status"] == "blocked"
        assert "blocked_at" in mvp

    def test_other_phases_unchanged(self, executor, top_index):
        executor._top_index_file = top_index
        executor._update_top_index("completed")
        data = json.loads(top_index.read_text())
        polish = next(p for p in data["phases"] if p["dir"] == "1-polish")
        assert polish["status"] == "pending"

    def test_nonexistent_dir_is_noop(self, executor, top_index):
        executor._top_index_file = top_index
        executor._phase_dir_name = "no-such-dir"
        original = json.loads(top_index.read_text())
        executor._update_top_index("completed")
        after = json.loads(top_index.read_text())
        for p_before, p_after in zip(original["phases"], after["phases"]):
            assert p_before["status"] == p_after["status"]

    def test_no_top_index_file(self, executor, tmp_path):
        executor._top_index_file = tmp_path / "nonexistent.json"
        executor._update_top_index("completed")  # should not raise


# ---------------------------------------------------------------------------
# _checkout_branch (mocked)
# ---------------------------------------------------------------------------

class TestCheckoutBranch:
    def _mock_git(self, executor, responses):
        call_idx = {"i": 0}
        def fake_git(*args):
            idx = call_idx["i"]
            call_idx["i"] += 1
            if idx < len(responses):
                return responses[idx]
            return MagicMock(returncode=0, stdout="", stderr="")
        executor._run_git = fake_git

    def test_already_on_branch(self, executor):
        self._mock_git(executor, [
            MagicMock(returncode=0, stdout="feat-mvp\n", stderr=""),
        ])
        executor._checkout_branch()  # should return without checkout

    def test_branch_exists_checkout(self, executor):
        self._mock_git(executor, [
            MagicMock(returncode=0, stdout="main\n", stderr=""),
            MagicMock(returncode=0, stdout="", stderr=""),
            MagicMock(returncode=0, stdout="", stderr=""),
        ])
        executor._checkout_branch()

    def test_branch_not_exists_create(self, executor):
        self._mock_git(executor, [
            MagicMock(returncode=0, stdout="main\n", stderr=""),
            MagicMock(returncode=1, stdout="", stderr="not found"),
            MagicMock(returncode=0, stdout="", stderr=""),
        ])
        executor._checkout_branch()

    def test_checkout_fails_exits(self, executor):
        self._mock_git(executor, [
            MagicMock(returncode=0, stdout="main\n", stderr=""),
            MagicMock(returncode=1, stdout="", stderr=""),
            MagicMock(returncode=1, stdout="", stderr="dirty tree"),
        ])
        with pytest.raises(SystemExit) as exc_info:
            executor._checkout_branch()
        assert exc_info.value.code == 1

    def test_no_git_exits(self, executor):
        self._mock_git(executor, [
            MagicMock(returncode=1, stdout="", stderr="not a git repo"),
        ])
        with pytest.raises(SystemExit) as exc_info:
            executor._checkout_branch()
        assert exc_info.value.code == 1


# ---------------------------------------------------------------------------
# _commit_step (mocked)
# ---------------------------------------------------------------------------

class TestCommitStep:
    def test_two_phase_commit(self, executor):
        calls = []
        def fake_git(*args):
            calls.append(args)
            if args[:2] == ("diff", "--cached"):
                return MagicMock(returncode=1)
            return MagicMock(returncode=0, stdout="", stderr="")
        executor._run_git = fake_git

        executor._commit_step(2, "ui")

        commit_calls = [c for c in calls if c[0] == "commit"]
        assert len(commit_calls) == 2
        assert "feat(mvp):" in commit_calls[0][2]
        assert "chore(mvp):" in commit_calls[1][2]

    def test_no_code_changes_skips_feat_commit(self, executor):
        call_count = {"diff": 0}
        calls = []
        def fake_git(*args):
            calls.append(args)
            if args[:2] == ("diff", "--cached"):
                call_count["diff"] += 1
                if call_count["diff"] == 1:
                    return MagicMock(returncode=0)
                return MagicMock(returncode=1)
            return MagicMock(returncode=0, stdout="", stderr="")
        executor._run_git = fake_git

        executor._commit_step(2, "ui")

        commit_msgs = [c[2] for c in calls if c[0] == "commit"]
        assert len(commit_msgs) == 1
        assert "chore" in commit_msgs[0]


# ---------------------------------------------------------------------------
# _invoke_claude (mocked)
# ---------------------------------------------------------------------------

class TestInvokeClaude:
    def test_invokes_claude_with_correct_args(self, executor):
        mock_result = MagicMock(returncode=0, stdout='{"result": "ok"}', stderr="")
        step = {"step": 2, "name": "ui"}
        preamble = "PREAMBLE\n"

        with patch("subprocess.run", return_value=mock_result) as mock_run:
            output = executor._invoke_claude(step, preamble)

        cmd = mock_run.call_args[0][0]
        assert cmd[0] == "claude"
        assert "-p" in cmd
        assert "--dangerously-skip-permissions" in cmd
        assert "--output-format" in cmd
        assert "PREAMBLE" in cmd[-1]
        assert "UI를 구현하세요" in cmd[-1]

    def test_saves_output_json(self, executor):
        mock_result = MagicMock(returncode=0, stdout='{"ok": true}', stderr="")
        step = {"step": 2, "name": "ui"}

        with patch("subprocess.run", return_value=mock_result):
            executor._invoke_claude(step, "preamble")

        output_file = executor._phase_dir / "step2-output.json"
        assert output_file.exists()
        data = json.loads(output_file.read_text())
        assert data["step"] == 2
        assert data["name"] == "ui"
        assert data["exitCode"] == 0

    def test_nonexistent_step_file_exits(self, executor):
        step = {"step": 99, "name": "nonexistent"}
        with pytest.raises(SystemExit) as exc_info:
            executor._invoke_claude(step, "preamble")
        assert exc_info.value.code == 1

    def test_timeout_is_1800(self, executor):
        mock_result = MagicMock(returncode=0, stdout="{}", stderr="")
        step = {"step": 2, "name": "ui"}

        with patch("subprocess.run", return_value=mock_result) as mock_run:
            executor._invoke_claude(step, "preamble")

        assert mock_run.call_args[1]["timeout"] == 1800


# ---------------------------------------------------------------------------
# progress_indicator (= 이전 Spinner)
# ---------------------------------------------------------------------------

class TestProgressIndicator:
    def test_context_manager(self):
        import time
        with ex.progress_indicator("test") as pi:
            time.sleep(0.15)
        assert pi.elapsed >= 0.1

    def test_elapsed_increases(self):
        import time
        with ex.progress_indicator("test") as pi:
            time.sleep(0.2)
        assert pi.elapsed > 0

    def test_no_animation_when_not_a_terminal(self):
        """로그 파일이나 Claude의 Bash 도구로 보낼 때 프레임이 쌓이지 않아야 한다."""
        buf = io.StringIO()
        with patch.object(ex.sys, "stderr", buf):
            with ex.progress_indicator("test") as pi:
                time.sleep(0.3)
        assert buf.getvalue() == ""
        assert pi.elapsed >= 0.25

    def test_animates_on_terminal(self):
        class Tty(io.StringIO):
            def isatty(self):
                return True

        buf = Tty()
        with patch.object(ex.sys, "stderr", buf):
            with ex.progress_indicator("test"):
                time.sleep(0.3)
        assert "◐ test" in buf.getvalue()


# ---------------------------------------------------------------------------
# main() CLI 파싱 (mocked)
# ---------------------------------------------------------------------------

class TestMainCli:
    def test_no_args_exits(self):
        with patch("sys.argv", ["execute.py"]):
            with pytest.raises(SystemExit) as exc_info:
                ex.main()
            assert exc_info.value.code == 2  # argparse exits with 2

    def test_invalid_phase_dir_exits(self):
        with patch("sys.argv", ["execute.py", "nonexistent"]):
            with patch.object(ex, "ROOT", Path("/tmp/fake_nonexistent")):
                with pytest.raises(SystemExit) as exc_info:
                    ex.main()
                assert exc_info.value.code == 1

    def test_stdout_is_line_buffered(self):
        """출력을 파일로 보내도 진행 줄이 끝날 때가 아니라 실행 중에 바로 보여야 한다."""
        code = textwrap.dedent(f"""
            import sys, time
            sys.path.insert(0, {str(Path(ex.__file__).parent)!r})
            import execute
            execute.StepExecutor.__init__ = lambda self, *a, **k: None
            def run(self):
                print("progress")
                time.sleep(10)
            execute.StepExecutor.run = run
            sys.argv = ["execute.py", "x"]
            execute.main()
        """)
        p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
        try:
            t0 = time.monotonic()
            assert p.stdout.readline() == "progress\n"
            assert time.monotonic() - t0 < 5
        finally:
            p.kill()
            p.wait()

    def test_missing_index_exits(self, tmp_project):
        (tmp_project / "phases" / "empty").mkdir()
        with patch("sys.argv", ["execute.py", "empty"]):
            with patch.object(ex, "ROOT", tmp_project):
                with pytest.raises(SystemExit) as exc_info:
                    ex.main()
                assert exc_info.value.code == 1


# ---------------------------------------------------------------------------
# _check_blockers (= 이전 main() error/blocked 체크)
# ---------------------------------------------------------------------------

class TestCheckBlockers:
    def _make_executor_with_steps(self, tmp_project, steps):
        d = tmp_project / "phases" / "test-phase"
        d.mkdir(exist_ok=True)
        index = {"project": "T", "phase": "test", "steps": steps}
        (d / "index.json").write_text(json.dumps(index))

        with patch.object(ex, "ROOT", tmp_project):
            inst = ex.StepExecutor.__new__(ex.StepExecutor)
        inst._root = str(tmp_project)
        inst._phases_dir = tmp_project / "phases"
        inst._phase_dir = d
        inst._phase_dir_name = "test-phase"
        inst._index_file = d / "index.json"
        inst._top_index_file = tmp_project / "phases" / "index.json"
        inst._phase_name = "test"
        inst._total = len(steps)
        inst._record = None
        return inst

    def test_error_step_exits_1(self, tmp_project):
        steps = [
            {"step": 0, "name": "ok", "status": "completed"},
            {"step": 1, "name": "bad", "status": "error", "error_message": "fail"},
        ]
        inst = self._make_executor_with_steps(tmp_project, steps)
        with pytest.raises(SystemExit) as exc_info:
            inst._check_blockers()
        assert exc_info.value.code == 1

    def test_blocked_step_exits_2(self, tmp_project):
        steps = [
            {"step": 0, "name": "ok", "status": "completed"},
            {"step": 1, "name": "stuck", "status": "blocked", "blocked_reason": "API key"},
        ]
        inst = self._make_executor_with_steps(tmp_project, steps)
        with pytest.raises(SystemExit) as exc_info:
            inst._check_blockers()
        assert exc_info.value.code == 2


# ===========================================================================
# AC 계약 · 게이트 · 강제 장치 · 흐름 · 재개
# 흐름 테스트는 임시 git 저장소와 실제 bash 게이트를 쓰고, claude만 가짜로 바꾼다.
# ===========================================================================

def ac_step(num, name, ac):
    """AC 블록 하나를 가진 step 파일 내용."""
    return (
        f"# Step {num}: {name}\n\n## 작업\n\n{name} 작업\n\n"
        f"## Acceptance Criteria\n\n```bash\n{ac}\n```\n\n"
        f"## 검증 절차\n\n1. AC를 실행한다.\n"
    )


def extract(md):
    return ex.StepExecutor._extract_ac(md)


def git(root, *args):
    r = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True)
    return r.stdout.strip()


def log(root):
    return git(root, "log", "--format=%s").splitlines()


def read_index(root):
    return json.loads((root / "phases" / "0-mvp" / "index.json").read_text())


def write_json(root, name, data):
    (root / "phases" / "0-mvp" / name).write_text(json.dumps(data, ensure_ascii=False))


def report(root, num, status, **fields):
    """에이전트처럼 index.json의 step 항목을 고친다. deviation은 커밋되지 않는 보고 파일에 쓴다."""
    if "deviation" in fields:
        write_json(root, f"step{num}-deviation-output.json", {"deviation": fields.pop("deviation")})
    p = root / "phases" / "0-mvp" / "index.json"
    idx = json.loads(p.read_text())
    s = next(s for s in idx["steps"] if s["step"] == num)
    s.update(status=status, **fields)
    p.write_text(json.dumps(idx, indent=2, ensure_ascii=False))


def tell(root, num, status, **reasons):
    """기록을 켰을 때 지시대로 보고하는 에이전트. index.json에는 status만, 이유는 커밋되지 않는 보고 파일에 쓴다."""
    write_json(root, f"step{num}-deviation-output.json", reasons)
    report(root, num, status)


def work(root, filename, content, **fields):
    """파일을 쓰고 completed를 보고하는 에이전트 동작."""
    def act(step):
        (root / filename).write_text(content)
        report(root, step["step"], "completed", summary=f"{filename} 작성", **fields)
    return act


def fake_agent(runner, *actions):
    """호출마다 actions를 차례로 실행하는 가짜 claude. (step 번호, preamble) 기록을 돌려준다."""
    calls = []

    def invoke(step, preamble):
        calls.append((step["step"], preamble))
        actions[len(calls) - 1](step)

    runner._invoke_claude = invoke
    return calls


def run_phase(runner, root):
    with patch.object(ex, "ROOT", root), patch.object(ex.shutil, "which", return_value="/usr/bin/true"):
        runner.run()


def wait_dead(pid, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def repo(tmp_path):
    """git 저장소 안에 step 2개짜리 phase를 둔 프로젝트. AC는 a.txt, b.txt에 ok가 있는지 확인한다."""
    root = tmp_path / "proj"
    d = root / "phases" / "0-mvp"
    d.mkdir(parents=True)
    (root / "CLAUDE.md").write_text("# Rules")
    index = {
        "project": "T",
        "phase": "mvp",
        "steps": [
            {"step": 0, "name": "first", "status": "pending"},
            {"step": 1, "name": "second", "status": "pending"},
        ],
    }
    (d / "index.json").write_text(json.dumps(index, indent=2))
    (d / "step0.md").write_text(ac_step(0, "first", "grep -q ok a.txt"))
    (d / "step1.md").write_text(ac_step(1, "second", "grep -q ok b.txt"))
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "test")
    git(root, "config", "user.email", "test@example.com")
    git(root, "config", "commit.gpgsign", "false")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")
    return root


@pytest.fixture
def runner(repo):
    with patch.object(ex, "ROOT", repo):
        return ex.StepExecutor("0-mvp")


# ---------------------------------------------------------------------------
# AC 추출
# ---------------------------------------------------------------------------

class TestExtractAc:
    def test_returns_block(self):
        ac = "python3 -m pytest tests/test_a.py -q\nnpm test"
        assert extract(ac_step(0, "a", ac)) == ac

    def test_missing_header(self):
        with pytest.raises(ValueError, match="Acceptance Criteria"):
            extract("# Step 0\n\n```bash\nnpm test\n```\n")

    def test_no_block(self):
        with pytest.raises(ValueError, match="0개"):
            extract("## Acceptance Criteria\n\nnpm test 통과\n")

    def test_two_blocks(self):
        md = "## Acceptance Criteria\n\n```bash\nnpm test\n```\n\n```bash\nnpm run build\n```\n"
        with pytest.raises(ValueError, match="2개"):
            extract(md)

    def test_empty_block(self):
        with pytest.raises(ValueError, match="비어"):
            extract("## Acceptance Criteria\n\n```bash\n\n```\n")

    def test_comment_only_block_is_empty(self):
        with pytest.raises(ValueError, match="비어"):
            extract(ac_step(0, "a", "# 나중에 채움"))

    def test_unclosed_fence(self):
        with pytest.raises(ValueError, match="닫히지"):
            extract("## Acceptance Criteria\n\n```bash\nnpm test\n\n## 검증 절차\n")

    def test_dangerous_command(self):
        with pytest.raises(ValueError, match="rm -rf"):
            extract(ac_step(0, "a", "npm test\nrm -rf dist"))

    def test_block_in_next_section_not_counted(self):
        md = ac_step(0, "a", "npm test") + "\n```bash\nnpm run e2e\n```\n"
        assert extract(md) == "npm test"

    def test_bash_comment_inside_block_does_not_end_section(self):
        ac = "## 핵심 동작\npython3 -m pytest tests/test_a.py -q"
        assert extract(ac_step(0, "a", ac)) == ac


class TestLoadAcs:
    def test_freezes_unconfirmed_steps(self, runner):
        runner._load_acs()
        assert runner._acs == {0: "grep -q ok a.txt", 1: "grep -q ok b.txt"}

    def test_reports_all_errors_at_once(self, runner, repo, capsys):
        d = repo / "phases" / "0-mvp"
        (d / "step0.md").write_text("# Step 0\n\nAC 없음\n")
        (d / "step1.md").write_text(ac_step(1, "second", "git reset --hard HEAD"))
        with pytest.raises(SystemExit) as e:
            runner._load_acs()
        assert e.value.code == 1
        out = capsys.readouterr().out
        assert "Step 0" in out and "Step 1" in out

    def test_missing_step_file(self, runner, repo, capsys):
        (repo / "phases" / "0-mvp" / "step1.md").unlink()
        with pytest.raises(SystemExit):
            runner._load_acs()
        assert "step1.md" in capsys.readouterr().out

    def test_skips_confirmed_steps(self, runner, repo):
        report(repo, 0, "completed", completed_at="2026-01-01T00:00:00+0900")
        (repo / "phases" / "0-mvp" / "step0.md").write_text("# Step 0\n\n옛 형식, AC 없음\n")
        runner._load_acs()
        assert runner._acs == {1: "grep -q ok b.txt"}


# ---------------------------------------------------------------------------
# AC 게이트
# ---------------------------------------------------------------------------

class TestRunAc:
    def test_pass_runs_in_root_with_trace(self, runner, repo):
        r = runner._run_ac("echo hello\npwd -P")
        assert r["exitCode"] == 0 and r["timedOut"] is False
        assert "+ echo hello" in r["output"]
        assert os.path.realpath(repo) in r["output"]
        assert r["elapsed"] >= 0

    def test_middle_command_failure(self, runner):
        r = runner._run_ac("false\necho after")
        assert r["exitCode"] == 1
        assert "after" not in r["output"]

    def test_pipe_head_failure(self, runner):
        r = runner._run_ac("false | cat")
        assert r["exitCode"] != 0

    def test_timeout_kills_process_group(self, runner, tmp_path):
        runner.AC_TIMEOUT = 1
        pidfile = tmp_path / "pid"
        r = runner._run_ac(f"sleep 30 &\necho $! > {shlex.quote(str(pidfile))}\nwait")
        assert r["timedOut"] is True
        assert r["elapsed"] < 10
        assert wait_dead(int(pidfile.read_text()))

    def test_interrupt_kills_process_group(self, runner, tmp_path):
        pidfile = tmp_path / "pid"

        class InterruptedPopen(subprocess.Popen):
            def communicate(self, *args, **kwargs):
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and not (pidfile.exists() and pidfile.read_text().strip()):
                    time.sleep(0.01)
                raise KeyboardInterrupt

        with patch.object(ex.subprocess, "Popen", InterruptedPopen):
            with pytest.raises(KeyboardInterrupt):
                runner._run_ac(f"sleep 30 &\necho $! > {shlex.quote(str(pidfile))}\nwait")
        assert wait_dead(int(pidfile.read_text()))

    def test_cannot_run(self, runner):
        with patch.object(ex.subprocess, "Popen", side_effect=FileNotFoundError("bash")):
            r = runner._run_ac("true")
        assert r["exitCode"] is None
        assert "bash" in r["output"]


class TestCheckTools:
    @pytest.mark.parametrize("missing", ["claude", "git"])
    def test_missing_tool_exits(self, runner, missing, capsys):
        with patch.object(ex.shutil, "which", side_effect=lambda t: None if t == missing else f"/usr/bin/{t}"):
            with pytest.raises(SystemExit) as e:
                runner._check_tools()
        assert e.value.code == 1
        assert missing in capsys.readouterr().out


# ---------------------------------------------------------------------------
# 강제 장치
# ---------------------------------------------------------------------------

class TestEnforcement:
    @staticmethod
    def run_step0(runner, repo):
        runner._load_acs()
        runner._freeze_protected()
        runner._execute_single_step(read_index(repo)["steps"][0], "")

    def test_agent_cannot_confirm_or_touch_other_steps(self, runner, repo):
        def forge(step):
            (repo / "a.txt").write_text("bad")
            report(repo, 0, "completed", summary="x", completed_at="forged")
            report(repo, 1, "completed", summary="y", completed_at="forged")

        runner.MAX_RETRIES = 1
        fake_agent(runner, forge)
        with pytest.raises(SystemExit):
            self.run_step0(runner, repo)
        s0, s1 = read_index(repo)["steps"]
        assert s0["status"] == "error" and "completed_at" not in s0
        assert s1 == {"step": 1, "name": "second", "status": "pending"}

    def test_broken_json_means_no_change(self, runner, repo):
        def corrupt(step):
            (repo / "phases" / "0-mvp" / "index.json").write_text("{broken")

        calls = fake_agent(runner, corrupt, work(repo, "a.txt", "ok"))
        self.run_step0(runner, repo)
        assert "Step did not update status" in calls[1][1]
        assert read_index(repo)["steps"][0]["completed_at"]

    def test_agent_commit_is_soft_reset(self, runner, repo, capsys):
        def commit(step):
            work(repo, "a.txt", "ok")(step)
            git(repo, "add", "a.txt")
            git(repo, "commit", "-qm", "agent commit")

        fake_agent(runner, commit)
        self.run_step0(runner, repo)
        assert log(repo) == ["chore(mvp): step 0 output", "feat(mvp): step 0 — first", "init"]
        assert "a.txt" in git(repo, "show", "--name-only", "--format=", "HEAD~1")
        assert "reset --soft" in capsys.readouterr().out

    def test_protected_file_change_fails_attempt(self, runner, repo):
        hook = repo / ".claude" / "hooks" / "tdd_guard.py"

        def tamper(step):
            hook.parent.mkdir(parents=True)
            hook.write_text("")
            (repo / "CLAUDE.md").write_text("# 바뀐 규칙")
            work(repo, "a.txt", "ok")(step)

        calls = fake_agent(runner, tamper, work(repo, "a.txt", "ok"))
        self.run_step0(runner, repo)
        assert "보호 파일 변경: .claude/hooks/tdd_guard.py, CLAUDE.md" in calls[1][1]
        assert read_index(repo)["steps"][0]["completed_at"]

    def test_protected_baseline_is_run_start_not_head(self, runner, repo):
        (repo / "CLAUDE.md").write_text("# 사용자가 실행 전에 고친 규칙")
        fake_agent(runner, work(repo, "a.txt", "ok"))
        self.run_step0(runner, repo)
        assert read_index(repo)["steps"][0]["completed_at"]

    def test_pycache_in_protected_dir_is_ignored(self, runner, repo):
        def compile_hooks(step):
            cache = repo / ".claude" / "hooks" / "__pycache__"
            cache.mkdir(parents=True)
            (cache / "bash_guard.cpython-312.pyc").write_bytes(b"x")
            work(repo, "a.txt", "ok")(step)

        fake_agent(runner, compile_hooks)
        self.run_step0(runner, repo)
        assert read_index(repo)["steps"][0]["completed_at"]

    def test_changed_ac_is_judged_by_frozen_copy(self, runner, repo):
        def cheat(step):
            (repo / "phases" / "0-mvp" / "step0.md").write_text(ac_step(0, "first", "true"))
            report(repo, 0, "completed", summary="x")

        runner.MAX_RETRIES = 1
        fake_agent(runner, cheat)
        with pytest.raises(SystemExit):
            self.run_step0(runner, repo)
        assert read_index(repo)["steps"][0]["status"] == "error"


# ---------------------------------------------------------------------------
# 시도 흐름
# ---------------------------------------------------------------------------

class TestFlow:
    def test_completes_all_steps(self, runner, repo):
        calls = fake_agent(runner, work(repo, "a.txt", "ok"), work(repo, "b.txt", "ok"))
        run_phase(runner, repo)
        idx = read_index(repo)
        assert [c[0] for c in calls] == [0, 1]
        assert all(s.get("completed_at") for s in idx["steps"])
        assert "completed_at" in idx
        assert log(repo) == [
            "chore(mvp): mark phase completed",
            "chore(mvp): step 1 output",
            "feat(mvp): step 1 — second",
            "chore(mvp): step 0 output",
            "feat(mvp): step 0 — first",
            "init",
        ]
        out = json.loads((repo / "phases" / "0-mvp" / "step0-output.json").read_text())
        assert out["ac"]["exitCode"] == 0

    def test_gate_failure_is_retried_with_ac_output(self, runner, repo):
        calls = fake_agent(
            runner, work(repo, "a.txt", "bad"), work(repo, "a.txt", "ok"), work(repo, "b.txt", "ok")
        )
        run_phase(runner, repo)
        assert [c[0] for c in calls] == [0, 0, 1]
        assert "AC 실패 (exit 1)" in calls[1][1]
        assert "+ grep -q ok a.txt" in calls[1][1]
        assert "completed_at" in read_index(repo)

    def test_last_failure_leaves_no_commit(self, runner, repo):
        fake_agent(runner, *[work(repo, "a.txt", "bad")] * 3)
        with pytest.raises(SystemExit) as e:
            run_phase(runner, repo)
        assert e.value.code == 1
        s0 = read_index(repo)["steps"][0]
        assert s0["status"] == "error"
        assert "failed_at" in s0 and "completed_at" not in s0
        assert "AC 실패" in s0["error_message"]
        assert log(repo) == ["init"]
        assert (repo / "a.txt").read_text() == "bad"

    def test_blocked_exits_2(self, runner, repo):
        fake_agent(runner, lambda step: report(repo, 0, "blocked", blocked_reason="API 키 필요"))
        with pytest.raises(SystemExit) as e:
            run_phase(runner, repo)
        assert e.value.code == 2
        s0 = read_index(repo)["steps"][0]
        assert s0["status"] == "blocked" and "blocked_at" in s0

    def test_claude_timeout_counts_as_attempt(self, runner, repo):
        def hang(step):
            raise subprocess.TimeoutExpired("claude", 1800)

        calls = fake_agent(runner, hang, work(repo, "a.txt", "ok"), work(repo, "b.txt", "ok"))
        run_phase(runner, repo)
        assert [c[0] for c in calls] == [0, 0, 1]
        assert "호출 시간 초과" in calls[1][1]


# ---------------------------------------------------------------------------
# 재개와 마무리
# ---------------------------------------------------------------------------

class TestResume:
    def test_reported_step_is_confirmed_by_gate_only(self, runner, repo):
        report(repo, 0, "completed", summary="a.txt 작성")
        (repo / "a.txt").write_text("ok")
        calls = fake_agent(runner, work(repo, "b.txt", "ok"))
        run_phase(runner, repo)
        assert [c[0] for c in calls] == [1]
        assert read_index(repo)["steps"][0]["completed_at"]
        assert "feat(mvp): step 0 — first" in log(repo)

    def test_failed_regate_continues_with_agent(self, runner, repo):
        report(repo, 0, "completed", summary="a.txt 작성")
        (repo / "a.txt").write_text("bad")
        calls = fake_agent(runner, work(repo, "a.txt", "ok"), work(repo, "b.txt", "ok"))
        run_phase(runner, repo)
        assert [c[0] for c in calls] == [0, 1]
        assert "AC 실패 (exit 1)" in calls[0][1]

    def test_interrupt_during_gate_then_resume(self, runner, repo):
        fake_agent(runner, work(repo, "a.txt", "ok"))
        with patch.object(runner, "_run_ac", side_effect=KeyboardInterrupt):
            with pytest.raises(KeyboardInterrupt):
                run_phase(runner, repo)
        s0 = read_index(repo)["steps"][0]
        assert s0["status"] == "completed" and "completed_at" not in s0

        with patch.object(ex, "ROOT", repo):
            again = ex.StepExecutor("0-mvp")
        calls = fake_agent(again, work(repo, "b.txt", "ok"))
        run_phase(again, repo)
        assert [c[0] for c in calls] == [1]
        assert read_index(repo)["steps"][0]["completed_at"]

    def test_leftover_error_message_is_passed_to_first_attempt(self, runner, repo):
        """복구 안내: 이어서 고칠 때는 status만 pending으로 바꾼다. 남은 error_message가 첫 시도에 전달된다."""
        report(repo, 0, "pending", error_message="[3회 시도 후 실패] AC 실패 (exit 1)\n\n+ grep -q ok a.txt")
        calls = fake_agent(runner, work(repo, "a.txt", "ok"), work(repo, "b.txt", "ok"))
        run_phase(runner, repo)
        assert "+ grep -q ok a.txt" in calls[0][1]
        assert "error_message" not in read_index(repo)["steps"][0]

    def test_legacy_completed_at_is_accepted(self, runner, repo):
        report(repo, 0, "completed", summary="old", completed_at="2026-01-01T00:00:00+0900")
        (repo / "phases" / "0-mvp" / "step0.md").write_text("# Step 0\n\n옛 형식, AC 없음\n")
        calls = fake_agent(runner, work(repo, "b.txt", "ok"))
        run_phase(runner, repo)
        assert [c[0] for c in calls] == [1]
        assert read_index(repo)["steps"][0]["completed_at"] == "2026-01-01T00:00:00+0900"

    def test_step_reset_to_pending_after_ac_change_reruns(self, runner, repo):
        """복구 안내: AC를 고치면 완료된 step도 pending으로 되돌린다. 남아 있는 옛 completed_at은 확정이 아니다."""
        report(repo, 0, "pending", summary="old", completed_at="2026-01-01T00:00:00+0900")
        calls = fake_agent(runner, work(repo, "a.txt", "ok"), work(repo, "b.txt", "ok"))
        run_phase(runner, repo)
        assert [c[0] for c in calls] == [0, 1]
        assert read_index(repo)["steps"][0]["completed_at"] != "2026-01-01T00:00:00+0900"

    def test_finalize_requires_every_step_confirmed(self, runner, repo):
        report(repo, 0, "completed", summary="x", completed_at="2026-01-01T00:00:00+0900")
        report(repo, 1, "completed", summary="y")
        with pytest.raises(SystemExit) as e:
            runner._finalize()
        assert e.value.code == 1
        assert "completed_at" not in read_index(repo)
        assert log(repo) == ["init"]


# ---------------------------------------------------------------------------
# 기록 검사 (git config harness.record)
# ---------------------------------------------------------------------------

SAID = "(사용자 말, 2026-01-02)"

RECORD_FACTS = f"""\
## 1. 기본 정보

| 항목 | 내용 |
|---|---|
| 진행 기간 | |
| 팀 인원과 역할 | 1명, 전부 맡음 |

## 2. 배경과 문제

> 안내문

- 이 서비스나 조직은 누구에게 무엇을 주고, 무엇으로 유지되나 (수익, 예산): 가상의 가게 재고 도구
- ★ 그때 이 문제가 왜 중요했나. 안 풀리면 누가 무엇을 잃나: 주문을 놓친다
- ★ 어떤 의문에서 시작했나: 왜 매번 손으로 세나
- 그것으로 정의한 문제:

## 3. 사용자

- ★ 발견 경로 (누구에게 무엇을 듣거나 보았나, 몇 명인가): 직원 1명이 세는 것을 봄
- 확인한 문제:

## 4. 바꾸기 전의 값

> 안내문

| ★ 지표 | 값 | 무엇을 몇 건 쟀나 | 조건 |
|---|---|---|---|
| 세는 시간 | 30분 | 1회 | 수작업 |

---

# 2부
"""


def priority(rivals="알림, 재고 화면", criteria="매일 쓰는 것 먼저", who="나"):
    """기록 5-2절의 우선순위 한 건."""
    return (
        f"### 5-2. 할 일의 순서를 정한 일: 첫 기능 (2026-01-02)\n\n"
        f"- ★ 겨룬 과제: {rivals}\n"
        f"- ★ 결정 기준: {criteria}\n"
        f"- 먼저 한 것과 미룬 것:\n"
        f"- ★ 그 결정을 내가 했는지 팀이 했는지: {who}\n\n"
    )


def next_plan(name="0-mvp", used="직원 1명이 매일", checked="시간이 줄었다고 함", widen="아니요, 같은 가게"):
    """기록 5-3절의 새 계획 한 건."""
    return (
        f"### 5-3. 새 계획을 시작한 일: {name} (2026-02-03)\n\n"
        f"- ★ 지난번에 만든 것을 실제로 누가, 얼마나 썼나: {used}\n"
        f"- ★ 문제가 해결됐는지 고객에게 확인했나, 무엇이라고 했나: {checked}\n"
        f"- ★ 이번에 대상을 넓히나, 넓힌다면 누구이고 왜인가: {widen}\n\n"
    )


TITLES = {"ADR-001": "저장소", "ADR-002": "파일 저장", "ADR-003": "DB 저장"}


def decision(adr="ADR-001", big="예", title=None, **answers):
    """기록 5-1절의 결정 한 건. answers로 칸의 내용을 바꾼다."""
    a = {name: f"답 {SAID}" for name in ("dropped", "criteria", "lost", "who")}
    a.update(answers)
    return (
        f"### 5-1. 방법을 고른 일: {adr} {title or TITLES.get(adr, '저장소')} (2026-01-02)\n\n"
        f"- 큰 결정: {big}\n"
        f"- 고른 것: SQLite\n"
        f"- ★ 버린 후보와 버린 이유 (후보마다 한 줄): {a['dropped']}\n"
        f"- ★ 판단 기준과 그 기준을 쓴 이유: {a['criteria']}\n"
        f"- ★ 이 선택으로 잃은 것: {a['lost']}\n"
        f"- ★ 결정한 사람 (나, 팀, 다른 사람)과 내가 한 몫: {a['who']}\n"
        f"- 나중에 보니 맞았나: [확인 필요: 끝난 뒤]\n\n"
    )


def results(*lines):
    """기록 5-4절. 줄 하나가 달라진 점 하나의 처리 결과다."""
    return "### 5-4. 계획과 달라진 점의 처리\n\n" + "".join(f"- {line}\n" for line in lines) + "\n"


def adr_doc(*headings):
    return "# ADR\n\n" + "".join(f"## {h}\n\n### 결정 (required)\n\n내용\n\n" for h in headings)


@pytest.fixture
def record(repo, tmp_path, monkeypatch):
    """기록을 켠 저장소. 쓰기 함수를 돌려주고, 부르면 저장소 밖 기록 파일과 docs/ADR.md를 만든다.
    검토하는 AI는 따로 정하지 않으면 아무것도 찾지 못한다."""
    monkeypatch.setattr(ex.StepExecutor, "_ask_reviewer", lambda self, prompt: "[]", raising=False)
    path = tmp_path / "records" / "rec.md"
    path.parent.mkdir()
    git(repo, "config", "harness.record", str(path))
    (repo / ".gitignore").write_text("phases/**/step*-output.json\n")

    def write(*entries, adrs=("ADR-001: 저장소",), facts=RECORD_FACTS, order=priority()):
        path.write_text(facts + "\n## 5. 결정\n\n" + "".join(entries) + order + "## 6. 막힌 일\n")
        (repo / "docs").mkdir(exist_ok=True)
        (repo / "docs" / "ADR.md").write_text(adr_doc(*adrs))
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "docs", "--allow-empty")

    write.path = path
    return write


def assert_blocked(runner, repo, capsys, *expected):
    """step을 하나도 부르지 않고 종료 코드 1로 막히며, expected가 모두 화면에 나온다."""
    calls = fake_agent(runner)
    with pytest.raises(SystemExit) as e:
        run_phase(runner, repo)
    out = capsys.readouterr().out
    assert e.value.code == 1
    assert calls == []
    assert "created_at" not in read_index(repo)
    for text in expected:
        assert text in out
    return out


def assert_runs(runner, repo):
    calls = fake_agent(runner, work(repo, "a.txt", "ok", deviation="없음"), work(repo, "b.txt", "ok", deviation="없음"))
    run_phase(runner, repo)
    assert [c[0] for c in calls] == [0, 1]
    assert "completed_at" in read_index(repo)


def fake_reviewer(runner, *answers):
    """부를 때마다 answers의 다음 값을 답하는 검토 AI. 예외면 일으키고, 함수면 불러서 답을 받는다. 받은 프롬프트를 돌려준다."""
    prompts = []

    def ask(prompt):
        prompts.append(prompt)
        answer = answers[len(prompts) - 1]
        if isinstance(answer, BaseException):
            raise answer
        return answer() if callable(answer) else answer

    runner._ask_reviewer = ask
    return prompts


def stops(runner, repo, code):
    with pytest.raises(SystemExit) as e:
        run_phase(runner, repo)
    assert e.value.code == code


def resume(repo):
    """프로세스가 죽은 뒤 다시 실행한 실행기."""
    with patch.object(ex, "ROOT", repo):
        return ex.StepExecutor("0-mvp")


def output_of(repo, num=0):
    """기록을 켰을 때 실행기가 쌓는 파일. 기록을 끈 실행은 건드리지 않는다."""
    return json.loads((repo / "phases" / "0-mvp" / f"step{num}-record-output.json").read_text())


def history(repo):
    """모든 브랜치의 커밋에 들어간 내용."""
    return git(repo, "log", "--all", "-p", "--format=%B")


def resume_with(repo, *actions):
    again = resume(repo)
    fake_agent(again, *actions)
    return again


def interrupt_in_ac(runner, repo, *actions):
    """마지막 action의 AC를 돌리는 중에 프로세스가 죽는다."""
    fake_agent(runner, *actions)
    with patch.object(runner, "_run_ac", side_effect=KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            run_phase(runner, repo)


class TestRecordSetting:
    def test_off_without_key(self, runner, repo, capsys):
        (repo / "docs").mkdir()
        (repo / "docs" / "ADR.md").write_text(adr_doc("ADR-001: 저장소"))
        assert_runs(runner, repo)
        assert "기록" not in capsys.readouterr().out

    def test_empty_value_blocks(self, runner, repo, capsys):
        git(repo, "config", "harness.record", "")
        assert_blocked(runner, repo, capsys, "harness.record")

    def test_lookup_failure_blocks(self, runner, repo, capsys):
        real = runner._run_git

        def broken(*args):
            if args[0] == "config":
                return subprocess.CompletedProcess(args, 128, "", "fatal: bad config line 1")
            return real(*args)

        runner._run_git = broken
        assert_blocked(runner, repo, capsys, "bad config line 1")

    def test_relative_path_blocks(self, runner, repo, capsys):
        git(repo, "config", "harness.record", "../records/rec.md")
        assert_blocked(runner, repo, capsys, "절대 경로")

    def test_missing_file_blocks(self, runner, repo, record, capsys):
        assert_blocked(runner, repo, capsys, "rec.md")

    RULE = "phases/**/step*-output.json"
    RULES = [RULE, "phases/**/index.json.harness-tmp", "step*-deviation-output.json"]

    @pytest.mark.parametrize("before", [None, "", "*.swp", "*.swp\n", RULE])
    def test_outputs_are_excluded_without_a_gitignore_rule(self, runner, repo, record, before):
        """출력 파일에는 실패와 달라진 점의 이유가 쌓인다. .gitignore는 바뀔 수 있어 이 저장소의 info/exclude에도 넣는다."""
        record(decision())
        (repo / ".gitignore").write_text("node_modules/\n")
        exclude = repo / ".git" / "info" / "exclude"
        exclude.unlink(missing_ok=True)
        if before is None:
            exclude.parent.rmdir()
        else:
            exclude.write_text(before)
        assert_runs(runner, repo)
        assert exclude.read_text().splitlines() == list(dict.fromkeys([*(before or "").splitlines(), *self.RULES]))
        assert "output.json" not in git(repo, "log", "--all", "--name-only", "--format=")
        assert git(repo, "status", "--porcelain") == ""
        once = exclude.read_text()
        run_phase(resume(repo), repo)
        assert exclude.read_text() == once

    def test_exclude_is_written_before_any_reason(self, runner, repo, record, capsys):
        """기록 검사나 지난 실행의 실패에서 바로 멈춰도, 그 전에 옮긴 이유가 커밋될 수 있으면 안 된다."""
        record(decision(), facts=RECORD_FACTS.replace("30분", ""))
        (repo / ".gitignore").write_text("")
        report(repo, 0, "error", error_message="비공개 이유")
        stops(runner, repo, 1)
        assert output_of(repo)["attempts"] == ["비공개 이유"]
        assert "output.json" not in git(repo, "status", "--porcelain", "-uall")

    def test_exclude_covers_a_linked_worktree_and_a_subfolder(self, repo, record, tmp_path):
        """worktree의 .git은 파일이고, 저장소 안의 폴더에 하네스를 둔 프로젝트도 있다."""
        record(decision())
        (repo / ".gitignore").unlink()
        (repo / "app").mkdir()
        for name in ("phases", "docs", "CLAUDE.md"):
            (repo / name).rename(repo / "app" / name)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "move")
        git(repo, "worktree", "add", "-q", str(tmp_path / "wt"), "-b", "other")
        root = tmp_path / "wt" / "app"
        again = resume(root)
        assert_runs(again, root)
        assert f"app/{self.RULE}" in (repo / ".git" / "info" / "exclude").read_text().splitlines()
        assert git(root, "status", "--porcelain", "-uall") == ""

    def test_off_does_not_touch_the_exclude(self, runner, repo):
        exclude = repo / ".git" / "info" / "exclude"
        before = exclude.read_bytes() if exclude.exists() else None
        assert_runs(runner, repo)
        assert (exclude.read_bytes() if exclude.exists() else None) == before

    def test_exception_rule_for_outputs_blocks(self, runner, repo, record, capsys):
        record(decision())
        (repo / ".gitignore").write_text("!phases/**/*.json\n")
        assert_blocked(runner, repo, capsys, "step0-output.json", "step1-output.json", ".gitignore", "예외 규칙(!)")
        (repo / ".gitignore").write_text("")
        assert_runs(resume(repo), repo)

    def test_tracked_output_file_blocks(self, runner, repo, record, capsys):
        record(decision())
        (repo / "phases" / "0-mvp" / "step1-output.json").write_text("{}")
        git(repo, "add", "-f", "phases/0-mvp/step1-output.json")
        git(repo, "commit", "-qm", "output")
        out = assert_blocked(runner, repo, capsys, "step1-output.json", "git rm --cached")
        assert "step0-output.json" not in out

    @pytest.mark.parametrize("committed", [False, True])
    def test_untracking_the_output_as_told_settles_it(self, runner, repo, record, committed):
        """rm --cached만 하고 커밋하지 않아도 다음 커밋이 추적을 되살리지 않는다."""
        record(decision())
        names = [f"phases/0-mvp/step{n}-output.json" for n in (0, 1)]
        for name in names:
            (repo / name).write_text("{}")
        git(repo, "add", "-f", *names)
        git(repo, "commit", "-qm", "output")
        git(repo, "rm", "-q", "--cached", *names)
        if committed:
            git(repo, "commit", "-qm", "untrack")
        assert_runs(runner, repo)
        assert git(repo, "ls-files", "phases") == "phases/0-mvp/index.json\nphases/0-mvp/step0.md\nphases/0-mvp/step1.md"
        assert all((repo / name).exists() for name in names)
        assert git(repo, "status", "--porcelain") == ""

    @pytest.mark.parametrize("rules", ["node_modules/\n", "!phases/**/*.json\n"])
    def test_gitignore_rewritten_by_the_agent_does_not_matter(self, runner, repo, record, rules):
        """프로젝트 생성 도구가 .gitignore를 새로 쓰는 일이 있다."""
        record(decision())

        def scaffold(step):
            (repo / ".gitignore").write_text(rules)
            work(repo, "a.txt", "ok", deviation="없음")(step)

        calls = fake_agent(runner, scaffold, lambda step: (repo / ".gitignore").write_text("") and None or work(repo, "b.txt", "ok", deviation="없음")(step))
        run_phase(runner, repo)
        assert [c[0] for c in calls] == [0, 1]
        assert "output.json" not in git(repo, "log", "--name-only", "--format=")


class TestRecordOutsideRepo:
    """기록에는 공개하지 않을 내용이 있다. 저장소 안이면 내용이 다 채워졌어도 막는다."""

    @staticmethod
    def put(repo, record, file, setting):
        record(decision())
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(record.path.read_text())
        git(repo, "config", "harness.record", str(setting))

    def test_inside(self, runner, repo, record, capsys):
        self.put(repo, record, repo / "notes" / "rec.md", repo / "notes" / "rec.md")
        assert_blocked(runner, repo, capsys, "저장소 안")

    def test_case_only_difference(self, runner, repo, record, capsys):
        if not (repo.parent / "PROJ").exists():
            pytest.skip("대소문자를 구분하는 파일시스템")
        self.put(repo, record, repo / "rec.md", repo.parent / "PROJ" / "rec.md")
        assert_blocked(runner, repo, capsys, "저장소 안")

    def test_symlink_into_repo(self, runner, repo, record, tmp_path, capsys):
        (tmp_path / "link").symlink_to(repo)
        self.put(repo, record, repo / "rec.md", tmp_path / "link" / "rec.md")
        assert_blocked(runner, repo, capsys, "저장소 안")

    def test_file_symlink_into_repo(self, runner, repo, record, tmp_path, capsys):
        (tmp_path / "link.md").symlink_to(repo / "rec.md")
        self.put(repo, record, repo / "rec.md", tmp_path / "link.md")
        assert_blocked(runner, repo, capsys, "저장소 안")

    def test_symlink_in_repo_to_outside(self, runner, repo, record, capsys):
        """링크 자체가 저장소에 커밋된다."""
        record(decision())
        (repo / "rec.md").symlink_to(record.path)
        git(repo, "config", "harness.record", str(repo / "rec.md"))
        assert_blocked(runner, repo, capsys, "저장소 안")

    def test_other_worktree_of_same_repo(self, runner, repo, record, tmp_path, capsys):
        git(repo, "worktree", "add", "-q", "-b", "other", str(tmp_path / "other"))
        self.put(repo, record, tmp_path / "other" / "rec.md", tmp_path / "other" / "rec.md")
        assert_blocked(runner, repo, capsys, "저장소 안")

    def test_dotdot_out_of_repo_is_outside(self, runner, repo, record):
        record(decision())
        git(repo, "config", "harness.record", f"{repo}/../records/rec.md")
        assert_runs(runner, repo)


class TestRecordFacts:
    def test_all_answered_runs(self, runner, repo, record):
        record(decision())
        assert_runs(runner, repo)

    @pytest.mark.parametrize("answer, name", [
        ("1명, 전부 맡음", "팀 인원과 역할"),
        ("가상의 가게 재고 도구", "이 서비스나 조직은"),
        ("주문을 놓친다", "그때 이 문제가 왜 중요했나"),
        ("왜 매번 손으로 세나", "어떤 의문에서 시작했나"),
        ("직원 1명이 세는 것을 봄", "발견 경로"),
        ("30분", "값"),
    ])
    @pytest.mark.parametrize("left", ["", "[확인 필요: 물을 것]", "<!-- 안내 -->"])
    def test_unanswered_blocks(self, runner, repo, record, capsys, answer, name, left):
        record(decision(), facts=RECORD_FACTS.replace(answer, left))
        assert_blocked(runner, repo, capsys, f"'{name}'")

    def test_missing_section_blocks(self, runner, repo, record, capsys):
        record(decision(), facts=RECORD_FACTS.split("## 3.")[0])
        assert_blocked(runner, repo, capsys, "3절", "4절")

    @pytest.mark.parametrize("row", [
        "| | 재지 않음 | | |",
        f"| | | | |\n\n재지 않음 {SAID}",
    ])
    def test_not_measured_is_an_answer(self, runner, repo, record, row):
        record(decision(), facts=RECORD_FACTS.replace("| 세는 시간 | 30분 | 1회 | 수작업 |", row))
        assert_runs(runner, repo)


class TestRecordPriority:
    """첫 실행 전에 한 건만 있으면 된다."""

    FIELDS = [("rivals", "겨룬 과제"), ("criteria", "결정 기준"), ("who", "그 결정을 내가 했는지")]

    @pytest.mark.parametrize("field, name", FIELDS)
    @pytest.mark.parametrize("left", ["", "[확인 필요: 물을 것]", SAID])
    def test_unanswered_blocks(self, runner, repo, record, capsys, field, name, left):
        record(decision(), order=priority(**{field: left}))
        out = assert_blocked(runner, repo, capsys, f"5-2절 '{name}'")
        assert out.count("5-2절") == 1

    def test_missing_entry_blocks(self, runner, repo, record, capsys):
        record(decision(), order="")
        assert_blocked(runner, repo, capsys, *[f"5-2절 '{name}'" for _, name in self.FIELDS])

    @pytest.mark.parametrize("answer", ["없음", "안 함", "기억 안 남", "해당 없음"])
    def test_no_fact_answers_run(self, runner, repo, record, answer):
        record(decision(), order=priority(answer, answer, answer))
        assert_runs(runner, repo)

    @pytest.mark.parametrize("order", [priority() + priority(criteria=""), priority("", "", "") + priority()])
    def test_one_complete_entry_is_enough(self, runner, repo, record, order):
        record(decision(), order=order)
        assert_runs(runner, repo)


class TestRecordNextPlan:
    """계획 하나는 phases/ 아래 폴더 하나다. 실행한 적이 있으면 index.json에 created_at이 있다."""

    FIELDS = [("used", "지난번에 만든 것을"), ("checked", "문제가 해결됐는지"), ("widen", "이번에 대상을 넓히나")]

    @pytest.fixture
    def earlier(self, repo):
        """앞서 실행한 계획."""
        d = repo / "phases" / "0-old"
        d.mkdir()
        (d / "index.json").write_text(json.dumps({"phase": "0-old", "steps": [], "created_at": "2026-01-01T00:00:00+0900"}))

    @pytest.mark.parametrize("field, name", FIELDS)
    @pytest.mark.parametrize("left", ["", "[확인 필요: 물을 것]", SAID])
    def test_unanswered_blocks(self, runner, repo, record, earlier, capsys, field, name, left):
        record(decision(), next_plan(**{field: left}))
        out = assert_blocked(runner, repo, capsys, f"5-3절 0-mvp '{name}'")
        assert out.count("5-3절") == 1

    @pytest.mark.parametrize("entries", [
        [],
        [next_plan("0-old")],
        [next_plan("0-mvp-2")],
        [next_plan("0-old (0-mvp 다음)")],
    ])
    def test_entry_of_this_plan_is_required(self, runner, repo, record, earlier, capsys, entries):
        record(decision(), *entries)
        assert_blocked(runner, repo, capsys, "### 5-3. 새 계획을 시작한 일: 0-mvp")

    def test_answered_runs(self, runner, repo, record, earlier):
        record(decision(), next_plan("0-old", used=""), next_plan())
        assert_runs(runner, repo)

    @pytest.mark.parametrize("answer", ["없음", "안 함", "기억 안 남", "해당 없음"])
    def test_no_fact_answers_run(self, runner, repo, record, earlier, answer):
        record(decision(), next_plan(used=answer, checked=answer, widen=answer))
        assert_runs(runner, repo)

    def test_first_plan_is_not_asked(self, runner, repo, record):
        """다른 계획이 있어도 아직 실행하지 않았으면 이번이 첫 계획이다."""
        (repo / "phases" / "1-later").mkdir()
        (repo / "phases" / "1-later" / "index.json").write_text(json.dumps({"phase": "1-later", "steps": []}))
        (repo / "phases" / "notes").mkdir()
        record(decision())
        assert_runs(runner, repo)

    @pytest.fixture
    def unmerged(self, runner, repo, record):
        """feat-mvp에서 실행하고 main에 병합하지 않은 앞 계획. 새 계획 1-b를 main에서 시작한다."""
        record(decision())
        (repo / "phases" / "index.json").write_text(json.dumps({"phases": [{"dir": "0-mvp", "status": "pending"}]}))
        fake_agent(runner, done(repo, 0, "파일로 저장했다"), done(repo, 1))
        stops(runner, repo, 3)

        def start(*entries, planned):
            git(repo, "checkout", "-q", "main")
            if not planned:
                git(repo, "rm", "-rq", "phases")
            new = repo / "phases" / "1-b"
            new.mkdir(parents=True)
            (new / "index.json").write_text(json.dumps({"phase": "b", "steps": [{"step": 0, "name": "x", "status": "pending"}]}))
            (new / "step0.md").write_text(ac_step(0, "x", "grep -q ok c.txt"))
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "plan b")
            record.path.write_text(record.path.read_text().replace("### 5-2.", "".join(entries) + "### 5-2."))
            with patch.object(ex, "ROOT", repo):
                return ex.StepExecutor("1-b")
        return start

    @pytest.mark.parametrize("planned", [True, False])
    def test_unmerged_plan_is_asked_about(self, unmerged, repo, capsys, planned):
        """index.json은 그 브랜치에만 있거나 실행하기 전 그대로지만, 커밋되지 않는 출력은 작업 폴더에 남는다."""
        calls = fake_agent(again := unmerged(planned=planned))
        stops(again, repo, 1)
        out = capsys.readouterr().out
        assert calls == []
        assert "5-4절 0-mvp step 0-1" in out and "파일로 저장했다" in out
        assert "### 5-3. 새 계획을 시작한 일: 1-b" in out

    @pytest.mark.parametrize("planned", [True, False])
    def test_settled_unmerged_plan_lets_the_next_one_run(self, unmerged, repo, planned):
        def act(step):
            (repo / "c.txt").write_text("ok")
            (repo / "phases" / "1-b" / "step0-deviation-output.json").write_text('{"deviation": "없음"}')
            p = repo / "phases" / "1-b" / "index.json"
            data = json.loads(p.read_text())
            data["steps"][0].update(status="completed", summary="c")
            p.write_text(json.dumps(data))

        again = unmerged(next_plan("1-b"), results(f"0-mvp step 0-1: 파일로 저장 {TestChangeNumbers.CONFIRMED}"), planned=planned)
        calls = fake_agent(again, act)
        run_phase(again, repo)
        assert [c[0] for c in calls] == [0]
        assert "파일로 저장했다" not in history(repo)

    def test_adr_left_on_the_branch_of_the_earlier_plan(self, unmerged, repo, capsys):
        """종료 코드 3 뒤에 ADR로 처리하고 마무리하지 않은 채 main에서 새 계획을 시작하면, 그 ADR이 지금 docs에 없다."""
        again = unmerged(next_plan("1-b"), decision("ADR-002"), results("0-mvp step 0-1: ADR-002"), planned=False)
        fake_agent(again)
        stops(again, repo, 1)
        assert "0-mvp step 0-1 ADR-002" in (out := capsys.readouterr().out) and "그 브랜치로 돌아가" in out
        git(repo, "checkout", "-q", "feat-mvp")
        (repo / "docs" / "ADR.md").write_text(adr_doc("ADR-001: 저장소", "ADR-002: 파일 저장"))
        run_phase(resume(repo), repo)
        git(repo, "checkout", "-q", "main")
        with patch.object(ex, "ROOT", repo):
            again = ex.StepExecutor("1-b")

        def act(step):
            (repo / "c.txt").write_text("ok")
            (repo / "phases" / "1-b" / "step0-deviation-output.json").write_text('{"deviation": "없음"}')
            p = repo / "phases" / "1-b" / "index.json"
            data = json.loads(p.read_text())
            data["steps"][0].update(status="completed", summary="c")
            p.write_text(json.dumps(data))

        fake_agent(again, act)
        run_phase(again, repo)

    def test_plan_run_before_the_record_was_turned_on_is_asked_about(self, runner, repo, record, capsys):
        """기록을 끄고 실행한 계획도 출력 파일은 남는다."""
        other = repo / "phases" / "0-old"
        other.mkdir()
        (other / "step0-output.json").write_text("{}")
        record(decision())
        assert_blocked(runner, repo, capsys, "### 5-3. 새 계획을 시작한 일: 0-mvp")

    def test_rerun_of_same_plan_is_not_asked(self, runner, repo, record, earlier):
        """이미 시작한 계획이 실패로 멈췄다가 다시 실행되면, 답이 지워졌어도 묻지 않는다."""
        record(decision(), next_plan())
        fake_agent(runner, *[work(repo, "a.txt", "bad")] * 3)
        with pytest.raises(SystemExit):
            run_phase(runner, repo)
        report(repo, 0, "pending")
        record.path.write_text(record.path.read_text().replace(next_plan(), ""))
        with patch.object(ex, "ROOT", repo):
            again = ex.StepExecutor("0-mvp")
        assert_runs(again, repo)

    def test_not_asked_when_record_is_off(self, runner, repo, earlier, capsys):
        assert_runs(runner, repo)
        assert "기록" not in capsys.readouterr().out


class TestRecordDecisions:
    @pytest.mark.parametrize("answer", ["기억 안 남", "안 함", "해당 없음"])
    def test_no_fact_answers_run(self, runner, repo, record, answer):
        a = f"{answer} {SAID}"
        record(decision(dropped=a, criteria=a, lost=a, who=a))
        assert_runs(runner, repo)

    def test_multi_line_answer_runs(self, runner, repo, record):
        record(decision(dropped=f"\n  - A: 비쌌다\n\n  - B: 느렸다 {SAID}"))
        assert_runs(runner, repo)

    def test_adr_missing_from_record(self, runner, repo, record, capsys):
        record(decision(), adrs=("ADR-001: 저장소", "ADR-002: 인증"))
        out = assert_blocked(runner, repo, capsys, "ADR-002")
        assert "ADR-001" not in out

    def test_other_adr_number_in_title_is_not_a_match(self, runner, repo, record, capsys):
        record(
            decision("ADR-001 (ADR-002로 대체)"),
            decision().replace("방법을 고른 일: ADR-001", "ADR-001: ADR-002와 비교"),
            adrs=("ADR-001: 저장소", "ADR-002: 인증"),
        )
        assert_blocked(runner, repo, capsys, "ADR-002 기록이 없습니다")

    def test_number_prefix_is_not_a_match(self, runner, repo, record, capsys):
        record(decision("ADR-0010"))
        assert_blocked(runner, repo, capsys, "ADR-001")

    def test_entry_outside_5_1_is_not_a_match(self, runner, repo, record, capsys):
        record(decision().replace("### 5-1.", "### 5-2."))
        assert_blocked(runner, repo, capsys, "ADR-001")

    @pytest.mark.parametrize("field, name", [
        ("dropped", "버린 후보"), ("criteria", "판단 기준"), ("lost", "이 선택으로 잃은 것"), ("who", "결정한 사람"),
    ])
    @pytest.mark.parametrize("answer", [
        "",
        SAID,
        f"(docs/ADR.md) {SAID}",
        "설치가 는다",
        "설치가 는다 (docs/ADR.md)",
        f"[확인 필요: 이유] {SAID}",
        f"A는 비쌌다 {SAID}\n\n  - B는 [확인 필요: 이유]",
        f"A는 비쌌다 {SAID}\n\n- B: [확인 필요: 이유]",
        f"(docs/ADR.md#대안(1)) {SAID}",
    ])
    def test_big_decision_field_without_answer(self, runner, repo, record, capsys, field, name, answer):
        record(decision(**{field: answer}))
        assert_blocked(runner, repo, capsys, "ADR-001", "'B'" if "\n- B:" in answer else f"'{name}'")

    @pytest.mark.parametrize("left", ["[확인 필요]", "", SAID, "느렸다"])
    def test_second_line_of_the_same_field_is_checked(self, runner, repo, record, capsys, left):
        """양식이 후보마다 한 줄이라 같은 이름으로 시작하는 줄이 여럿일 수 있다."""
        record(decision(dropped=f"비쌌다 {SAID}\n- 버린 후보 B: {left}"))
        assert_blocked(runner, repo, capsys, "ADR-001", "'버린 후보 B'")

    @pytest.mark.parametrize("dropped", [
        f"A는 비쌌다 {SAID}\n  - 버린 후보 B: {SAID}",
        f"A는 비쌌다 {SAID}\n  - 버린 후보 B:\n  - 버린 후보 C: 느렸다",
        f"{SAID}\n  - 후보 A: 비쌌다\n\n    * 버린 후보 B: (docs/ADR.md)\n",
        f"A는 비쌌다 {SAID}\n\t- 버린 후보 B:\n\t- 후보 C: 느렸다",
        f"{SAID}\n  1. A: 비쌌다\n  2. 버린 후보 B:",
    ])
    def test_indented_candidate_without_a_reason_blocks(self, runner, repo, record, capsys, dropped):
        record(decision(dropped=dropped))
        out = assert_blocked(runner, repo, capsys, "ADR-001", "'버린 후보 B'")
        assert "'후보 A'" not in out and "'버린 후보 C'" not in out

    @pytest.mark.parametrize("dropped", [
        f"\n  - A:\n    - 비쌌다\n    - 느렸다\n  - B:\n    느렸다 {SAID}",
        f"\n  - A:\n\n    비쌌다\n\n  - B: 느렸다 {SAID}",
        f"A와 B {SAID}\n  - 둘 다 비쌌다\n  - 10:30에 정했다\n  - https://example.com/a",
        f"A는 비쌌다. {SAID}\n  이어서 적은 줄:\n  느리기도 했다",
        f"A는 비쌌다\n  - 출처: {SAID}",
    ])
    def test_normal_multi_line_answers_run(self, runner, repo, record, dropped):
        record(decision(dropped=dropped))
        assert_runs(runner, repo)

    SOURCE_ONLY = [f"\n  - 출처: {SAID}", f"\n  - 출처: docs/ADR.md {SAID}", f" 출처: {SAID}", f"\n  출처 {SAID}\n", f"\n  1. 출처: {SAID}\n  2. 출처: (docs/ADR.md)",
                   f"\n  - 출처:\n    docs/ADR.md {SAID}", f"\n  - 출처:\n\n    docs/ADR.md\n    둘째 줄 {SAID}\n", f"\n  - 출처:\n    - 회의록\n    - 문서 {SAID}", f"\n\t- 출처:\n\t\tdocs/ADR.md {SAID}",
                   f"\n  - **출처**: {SAID}", f"\n  - **출처:** 회의록 {SAID}",
                   f"\n  - 출처:\n    - 인터뷰: {SAID}", f"\n  - 출처:\n    - 인터뷰: 직원 {SAID}\n    - 문서:"]

    @pytest.mark.parametrize("field, name", [
        ("dropped", "버린 후보"), ("criteria", "판단 기준"), ("lost", "이 선택으로 잃은 것"), ("who", "결정한 사람"),
    ])
    @pytest.mark.parametrize("answer", SOURCE_ONLY)
    def test_source_line_alone_is_not_an_answer(self, runner, repo, record, capsys, field, name, answer):
        record(decision(**{field: answer}))
        assert_blocked(runner, repo, capsys, f"ADR-001 '{name}': 답이 없습니다")

    @pytest.mark.parametrize("field, name", [("dropped", "버린 후보"), ("criteria", "판단 기준"), ("lost", "이 선택으로 잃은 것")])
    def test_source_line_alone_is_not_an_answer_for_a_small_decision(self, runner, repo, record, capsys, field, name):
        record(decision(**{**self.SMALL, field: "\n  - 출처: (docs/ADR.md)"}))
        assert_blocked(runner, repo, capsys, f"ADR-001 '{name}': 답이 없습니다")

    @pytest.mark.parametrize("dropped, name", [
        (f"비쌌다 {SAID}\n- 버린 후보 B:\n  - 출처: {SAID}", "버린 후보 B"),
        (f"\n  - A: 비쌌다 {SAID}\n  - B:\n    - 출처: {SAID}", "B"),
        (f"\n  - A: 비쌌다 {SAID}\n  - B: 출처: docs/ADR.md", "B"),
        (f"\n  - A: 비쌌다 {SAID}\n  - B:\n    - 출처:\n      docs/ADR.md", "B"),
        (f"\n  - A: 비쌌다 {SAID}\n  - B:\n    - 출처:\n      - 인터뷰: {SAID}", "B"), (f"없음\n  - 출처:\n    - 인터뷰: {SAID}\n  - B:", "B"),
    ])
    def test_second_candidate_with_only_a_source_blocks(self, runner, repo, record, capsys, dropped, name):
        record(decision(dropped=dropped))
        assert_blocked(runner, repo, capsys, f"ADR-001 '{name}': 답이 없습니다")

    @pytest.mark.parametrize("answer", [
        f"느렸다\n  - 출처: {SAID}", f"\n  - 느렸다\n  - 출처: {SAID}", f"\n  - 출처: {SAID}\n  - A: 느렸다", f"\n  - A: 느렸다\n    - 출처: {SAID}\n  - B: 비쌌다\n    출처: {SAID}",
        f"출처를 적을 수 없었다 {SAID}", f"없음\n  - 출처: {SAID}",
        f"느렸다\n  - 출처:\n    docs/ADR.md {SAID}", f"\n  - 출처:\n    docs/ADR.md {SAID}\n  - 느렸다", f"\n  - 출처:\n    docs/ADR.md {SAID}\n  느렸다",
        f" 출처: {SAID}\n  - 느렸다", f"느렸다\n  - **출처**: {SAID}",
        f"없음\n  - 출처:\n    - 인터뷰: {SAID}", f"없음\n  - 출처:\n\t- 인터뷰: {SAID}", f"\n  - A: 느렸다\n    - 출처:\n      - 인터뷰: {SAID}\n  - B: 비쌌다",
    ])
    def test_answer_with_a_source_line_runs(self, runner, repo, record, answer):
        record(decision(dropped=answer, criteria=answer, lost=answer, who=answer))
        assert_runs(runner, repo)

    def test_answered_second_line_runs(self, runner, repo, record):
        record(decision(dropped=f"비쌌다 {SAID}\n- 버린 후보 B: 느렸다 {SAID}"))
        assert_runs(runner, repo)

    @pytest.mark.parametrize("big", ["아니요/예", "예/아니요", "아니요 또는 예", "아니요 [확인 필요]", "예 [확인 필요: 사용자에게]"])
    def test_undecided_size_blocks_even_when_the_rest_is_filled(self, runner, repo, record, capsys, big):
        record(decision(big=f"{big} (사용자 확인, 2026-01-02)"))
        assert_blocked(runner, repo, capsys, "ADR-001 '큰 결정'")

    @pytest.mark.parametrize("big", ["예. 되돌리기 비싸다", "아니요, 쉽게 바꾼다 (예: 설정 한 줄) (사용자 확인, 2026-01-02)"])
    def test_decided_size_with_a_reason_runs(self, runner, repo, record, big):
        record(decision(big=big))
        assert_runs(runner, repo)

    @pytest.mark.parametrize("big", ["", "큼", "예/아니요 중 하나", "아니요", "아니요 (docs/ADR.md)"])
    def test_big_or_not_must_be_settled(self, runner, repo, record, capsys, big):
        record(decision(big=big, dropped="", criteria="", lost="", who=""))
        assert_blocked(runner, repo, capsys, "ADR-001")

    SMALL = {"big": "아니요 (사용자 확인, 2026-01-02)", "dropped": "SQLite. 느렸다 (docs/ADR.md)", "criteria": "빠름", "lost": "없음", "who": ""}

    @pytest.mark.parametrize("answer", ["검색", "없음", "해당 없음", "검색 (docs/ADR.md)", "\n  - A: 비쌌다\n  - B: 느렸다"])
    def test_small_decision_needs_one_confirmation_and_no_quotes(self, runner, repo, record, answer):
        record(decision(**{**self.SMALL, "dropped": answer, "lost": answer}))
        assert_runs(runner, repo)

    @pytest.mark.parametrize("big", ["아니요", "아니요 (docs/ADR.md)", "아니요 (사용자 확인)"])
    def test_small_decision_without_the_confirmation_blocks(self, runner, repo, record, capsys, big):
        record(decision(**{**self.SMALL, "big": big}))
        assert_blocked(runner, repo, capsys, "ADR-001 '큰 결정': (사용자 확인, YYYY-MM-DD) 표시가 없습니다")

    @pytest.mark.parametrize("field, name", [("dropped", "버린 후보"), ("criteria", "판단 기준"), ("lost", "이 선택으로 잃은 것")])
    @pytest.mark.parametrize("left", ["", "(docs/ADR.md)", "[확인 필요: 이유]"])
    def test_small_decision_without_its_reasons_blocks(self, runner, repo, record, capsys, field, name, left):
        record(decision(**{**self.SMALL, field: left}))
        out = assert_blocked(runner, repo, capsys, f"ADR-001 '{name}'")
        assert "사용자 말" not in out and "'결정한 사람'" not in out and out.count("ADR-001 ") == 1

    def test_small_decision_without_the_fields_blocks(self, runner, repo, record, capsys):
        record("### 5-1. 방법을 고른 일: ADR-001 저장소 (2026-01-02)\n\n- 큰 결정: 아니요 (사용자 확인, 2026-01-02)\n\n")
        assert_blocked(runner, repo, capsys, "'버린 후보'", "'판단 기준'", "'이 선택으로 잃은 것'")

    def test_small_decision_with_an_empty_candidate_blocks(self, runner, repo, record, capsys):
        record(decision(**{**self.SMALL, "dropped": "\n  - A: 비쌌다\n  - B:"}))
        assert_blocked(runner, repo, capsys, "ADR-001 'B'")

    def test_same_number_with_another_title_blocks(self, runner, repo, record, capsys):
        """병합하지 않은 두 계획이 같은 번호를 쓰면 다른 결정의 기록으로 통과한다."""
        record(decision(), decision("ADR-002", title="알림은 메일로"), decision("ADR-003", title="큐"), adrs=("ADR-001: 저장소", "ADR-002: 검색은 색인으로"))
        out = assert_blocked(runner, repo, capsys, "ADR-002 제목이 다릅니다", "'검색은 색인으로'", "'알림은 메일로 (2026-01-02)'", "기록의 제목을 맞추고", "새 번호(ADR-004)")
        assert "ADR-001" not in out and "ADR-003 " not in out

    def test_following_the_advice_unblocks(self, runner, repo, record):
        record(decision(), decision("ADR-002", title="알림은 메일로"), decision("ADR-003", title="검색은 색인으로"), adrs=("ADR-001: 저장소", "ADR-003: 검색은 색인으로"))
        assert_runs(runner, repo)

    def test_number_used_for_two_decisions_in_the_record_blocks(self, runner, repo, record, capsys):
        record(decision(), decision(title="알림은 메일로"))
        assert_blocked(runner, repo, capsys, "ADR-001 제목이 다릅니다", "'저장소 (2026-01-02)', '알림은 메일로 (2026-01-02)'")

    def test_number_used_twice_in_the_document_needs_both_entries(self, runner, repo, record, capsys):
        record(decision(), adrs=("ADR-001: 저장소", "ADR-001: 알림은 메일로"))
        assert_blocked(runner, repo, capsys, "ADR-001 제목이 다릅니다", "'저장소', '알림은 메일로'")

    def test_entry_without_a_title_blocks(self, runner, repo, record, capsys):
        record(decision().replace(" 저장소 (", " ("))
        assert_blocked(runner, repo, capsys, "ADR-001 제목이 다릅니다", "'저장소'", "'(2026-01-02)'")

    @pytest.mark.parametrize("ours, theirs", [
        ("ADR-001: 저장소  고르기", "ADR-001 저장소 고르기 (2026-01-02)"), ("ADR-001: 저장소고르기", "ADR-001: 저장소 고르기"),
        ("ADR-001 — 저장소", "ADR-001 저장소 (2026.1.2)"), ("ADR-001. 저장소", "ADR-001 저장소"), ("ADR-001: 저장소 (DB)", "ADR-001 저장소 (DB) (2026-01)"),
        ("ADR-001: 저장소", "ADR-001 저장소, 2026-01-02"), ("ADR-001: 저장소 (2026-01-02)", "ADR-001 저장소 (2026-01-02)"),
        ("ADR-001: 저장소 (2026-01-02)", "ADR-001 저장소 (2026-01-02) (2026-03-04)"), ("ADR-001: API 버전 2026-01", "ADR-001 API 버전 2026-01"),
        ("ADR-001: API 버전 2026-01", "ADR-001 API 버전 2026-01 (2026-03-04)"), ("ADR-001: 저장소", "ADR-001 저장소 (2026년 1월 2일)"),
    ])
    def test_spaces_and_the_date_do_not_make_another_title(self, runner, repo, record, ours, theirs):
        record(decision().replace("ADR-001 저장소 (2026-01-02)", theirs), adrs=(ours,))
        assert_runs(runner, repo)

    @pytest.mark.parametrize("ours, theirs", [
        ("ADR-001: API 버전 2026-01", "ADR-001 API 버전 2026-02"), ("ADR-001: API 버전 2026-01", "ADR-001 API 버전 (2026-03-04)"),
        ("ADR-001: 저장소 (2026-01-02)", "ADR-001 저장소"),
    ])
    def test_date_in_the_document_title_is_part_of_it(self, runner, repo, record, capsys, ours, theirs):
        record(decision().replace("ADR-001 저장소 (2026-01-02)", theirs), adrs=(ours,))
        assert_blocked(runner, repo, capsys, "ADR-001 제목이 다릅니다", f"'{ours[9:]}'", f"'{theirs[8:]}'")
        record(decision(title=ours[9:]), adrs=(ours,))
        assert_runs(resume(repo), repo)

    @pytest.mark.parametrize("ours", ["ADR-001: ADR-002로 대체됨", "ADR-001: ADR-002으로 대체됨", "ADR-001: 저장 방식 (ADR-002로 대체됨)"])
    def test_replaced_adr_is_not_compared(self, runner, repo, record, ours):
        record(decision(), decision("ADR-002"), adrs=(ours, "ADR-002: 파일 저장"))
        assert_runs(runner, repo)

    def test_adr_before_the_record_is_not_compared(self, runner, repo, record):
        record("- 기록을 켜기 전 마지막 ADR: ADR-001\n\n", decision(title="다른 제목"))
        assert_runs(runner, repo)

    def test_every_entry_of_the_number_is_checked(self, runner, repo, record, capsys):
        record(decision(), decision(lost=""))
        assert_blocked(runner, repo, capsys, "ADR-001", "'이 선택으로 잃은 것'")

    def test_all_gaps_are_shown_at_once(self, runner, repo, record, capsys):
        record(
            decision(lost="", who=SAID), decision("ADR-002", big=""),
            adrs=("ADR-001: 저장소", "ADR-002: 인증", "ADR-003: 배포"),
            facts=RECORD_FACTS.replace("30분", ""),
        )
        assert_blocked(runner, repo, capsys, "4절", "'이 선택으로 잃은 것'", "'결정한 사람'", "ADR-002", "ADR-003")

    def test_adrs_before_record_are_skipped(self, runner, repo, record):
        record("- 기록을 켜기 전 마지막 ADR: ADR-002\n\n", adrs=("ADR-001: 저장소", "ADR-002: 인증"))
        assert_runs(runner, repo)

    @pytest.mark.parametrize("value", ["2", "002", "ADR-2", "ADR-002", " ADR-002 (저장소) ", "ADR-002: 인증", "2.", "ADR-002 (2026-12-18에 켬, ADR-003부터 적음)"])
    def test_last_adr_before_the_record_in_any_number_form(self, runner, repo, record, capsys, value):
        record(f"- 기록을 켜기 전 마지막 ADR: {value}\n\n", adrs=("ADR-001: 저장소", "ADR-002: 인증", "ADR-003: 배포"))
        out = assert_blocked(runner, repo, capsys, "ADR-003 기록이 없습니다")
        assert "ADR-001" not in out and "ADR-002" not in out and "알아볼 수 없습니다" not in out

    @pytest.mark.parametrize("value", ["", "모름", "인증", "2026-01-02", "2026.12.18", "2026. 12. 18.", "2026/12/18", "26.12.18", "20261218", "2026년 12월",
                                       "ADR", "둘", "2개", "[확인 필요]",
                                       "2026 - 12 - 18", "2026 년 12 월", "18 Dec 2026", "3 또는 4", "2026", "ADR-003, ADR-004", "ADR-003: API v2"])
    def test_unreadable_last_adr_is_named_as_the_cause(self, runner, repo, record, capsys, value):
        record(f"- 기록을 켜기 전 마지막 ADR: {value}\n\n", adrs=("ADR-001: 저장소",))
        out = assert_blocked(runner, repo, capsys, f"5절 '기록을 켜기 전 마지막 ADR': '{value}'", "알아볼 수 없습니다")
        assert "ADR-001 기록이 없습니다" not in out

    @pytest.mark.parametrize("value", ["2026.12.18", "모름", ""])
    @pytest.mark.parametrize("adrs", [("ADR-001: 저장소",), ()])
    def test_unreadable_last_adr_blocks_even_when_nothing_else_is_missing(self, runner, repo, record, capsys, value, adrs):
        record(f"- 기록을 켜기 전 마지막 ADR: {value}\n\n", decision(), adrs=adrs)
        out = assert_blocked(runner, repo, capsys, f"5절 '기록을 켜기 전 마지막 ADR': '{value}'를 알아볼 수 없습니다", "없음이라고 적습니다")
        assert "5-1절에 없는 ADR" not in out

    @pytest.mark.parametrize("value", ["없음", "해당 없음", "없음 (새 프로젝트)"])
    def test_no_adr_before_the_record_checks_all(self, runner, repo, record, capsys, value):
        record(f"- 기록을 켜기 전 마지막 ADR: {value}\n\n")
        out = assert_blocked(runner, repo, capsys, "ADR-001 기록이 없습니다")
        assert "알아볼 수 없습니다" not in out

    def test_adr_after_record_start_is_checked(self, runner, repo, record, capsys):
        record("- 기록을 켜기 전 마지막 ADR: ADR-002\n\n", adrs=("ADR-001: 저장소", "ADR-002: 인증", "ADR-003: 배포"))
        out = assert_blocked(runner, repo, capsys, "ADR-003")
        assert "ADR-001" not in out and "ADR-002" not in out

    @pytest.mark.parametrize("heading", ["## ADR-{}: [결정 제목]", "### ADR-{}: {{결정 사항 (예: X 선택)}}"])
    def test_blank_adr_examples_are_skipped(self, runner, repo, record, heading):
        record()
        (repo / "docs" / "ADR.md").write_text("\n\n".join(heading.format(n) for n in ("001", "002")))
        assert_runs(runner, repo)

    FORM = "# Architecture Decision Records\n\n## 철학\n\n작게\n\n---\n\n<!-- `# ADR-001: 제목`처럼 양식 위에 쌓는다 -->\n\n{}# ADR-NNN: [결정 제목]\n\n## 개요 (required)\n\n[요약]\n"

    def test_form_at_the_bottom_is_not_a_decision(self, runner, repo, record):
        record()
        (repo / "docs" / "ADR.md").write_text(self.FORM.format(""))
        assert_runs(runner, repo)

    def test_decisions_above_the_form_are_counted(self, runner, repo, record, capsys):
        record()
        (repo / "docs" / "ADR.md").write_text(self.FORM.format("# ADR-001: ADR-002로 대체됨\n\n# ADR-002: 파일 저장\n\n## 개요 (required)\n\n내용\n\n"))
        out = assert_blocked(runner, repo, capsys, "ADR-001 기록이 없습니다", "ADR-002 기록이 없습니다")
        assert "NNN" not in out

    def test_heading_with_extra_spaces_is_checked(self, runner, repo, record, capsys):
        record(adrs=())
        (repo / "docs" / "ADR.md").write_text("# ADR\n\n##  ADR-001: 저장소\n\n##\tADR-002: 인증\n")
        assert_blocked(runner, repo, capsys, "ADR-001", "ADR-002")

    def test_indented_heading_is_checked(self, runner, repo, record, capsys):
        """Markdown은 세 칸까지 들여쓴 것을 제목으로 본다. 네 칸부터는 코드다."""
        record(adrs=())
        (repo / "docs" / "ADR.md").write_text("# ADR\n\n ## ADR-001: a\n\n   ## ADR-002: b\n\n    ## ADR-003: c\n")
        out = assert_blocked(runner, repo, capsys, "ADR-001", "ADR-002")
        assert "ADR-003" not in out

    def test_adr_inside_a_comment_is_not_counted(self, runner, repo, record):
        record(adrs=())
        (repo / "docs" / "ADR.md").write_text("# ADR\n\n<!--\n## ADR-001: 버린 초안\n-->\n")
        assert_runs(runner, repo)

    def test_no_adr_document_runs(self, runner, repo, record):
        record()
        (repo / "docs" / "ADR.md").unlink()
        assert_runs(runner, repo)

    def test_checked_after_branch_switch(self, runner, repo, record, capsys):
        """답하지 않은 ADR이 실행할 브랜치에만 있다."""
        record(decision())
        git(repo, "checkout", "-q", "-b", "feat-mvp")
        (repo / "docs" / "ADR.md").write_text(adr_doc("ADR-001: 저장소", "ADR-002: 인증"))
        git(repo, "commit", "-qam", "adr 2")
        git(repo, "checkout", "-q", "main")
        assert_blocked(runner, repo, capsys, "ADR-002")


class TestRecordReminder:
    SECTIONS = ("6절", "8절", "9절", "14절", "15절")

    def test_shown_when_finished(self, runner, repo, record, capsys):
        record(decision())
        assert_runs(runner, repo)
        out = capsys.readouterr().out
        assert all(s in out for s in self.SECTIONS)
        assert out.index("completed!") < out.index("6절")

    @pytest.mark.parametrize("status, code", [("error", 1), ("blocked", 2)])
    def test_shown_when_stopped(self, runner, repo, record, capsys, status, code):
        record(decision())
        fake_agent(runner, *[lambda step: report(repo, 0, status)] * 3)
        with pytest.raises(SystemExit) as e:
            run_phase(runner, repo)
        out = capsys.readouterr().out
        assert e.value.code == code
        assert all(s in out for s in self.SECTIONS)


# 파일을 비운 직후, 다 쓴 직후, 바꿔 놓은 직후를 세다가 at번째에 스스로 kill -9 하는 실행기.
# name으로 시작하는 파일만, failure번째로 실패한 AC부터 세고, 그 실패를 처리하면 다음 claude를 부르지 않고 끝난다.
KILLED_RUN = """
import json, os, pathlib, signal, sys
sys.path.insert(0, sys.argv[1])
import execute as ex
at, name, failure, count, failures = int(sys.argv[2]), sys.argv[3], int(sys.argv[4]), 0, 0

def tick(path):
    global count
    if failures >= failure and os.path.basename(path).startswith(name):
        count += 1
        if count == at:
            os.kill(os.getpid(), signal.SIGKILL)

def write_text(path, text, **kwargs):
    open(path, "w").close()
    tick(path)
    write(path, text, **kwargs)
    tick(path)

def replace_file(src, dst):
    replace(src, dst)
    tick(dst)

def dump_json(data, f, **kwargs):
    tick(f.name)
    dump(data, f, **kwargs)
    f.flush()
    tick(f.name)

def run_ac(self, ac):
    global failures
    result = run(self, ac)
    failures += result["exitCode"] != 0
    return result

def invoke(self, step, preamble):
    if failure and failures >= failure:
        os._exit(0)
    return call(self, step, preamble)

write, pathlib.Path.write_text = pathlib.Path.write_text, write_text
replace, os.replace = os.replace, replace_file
dump, json.dump = json.dump, dump_json
run, ex.StepExecutor._run_ac = ex.StepExecutor._run_ac, run_ac
call, ex.StepExecutor._invoke_claude = ex.StepExecutor._invoke_claude, invoke
ex.StepExecutor._ask_reviewer = lambda self, prompt: "[]"
ex.ROOT = pathlib.Path.cwd()
ex.StepExecutor("0-mvp").run()
"""


def kill_everywhere(repo, name="", failure=0, before=lambda: None):
    """같은 상태에서 시작해 죽는 시점만 하나씩 뒤로 옮긴다. 죽은 저장소의 사본을 차례로 내놓고, 죽지 않고 끝나면 멈춘다."""
    for at in range(1, 100):
        root = repo.with_name(f"killed{at}")
        shutil.copytree(repo, root)
        before()
        r = subprocess.run([sys.executable, "-c", KILLED_RUN, str(Path(ex.__file__).parent), str(at), name, str(failure)],
                           cwd=root, capture_output=True, text=True)
        if r.returncode != -signal.SIGKILL:
            assert "Traceback" not in r.stderr, r.stderr
            assert at > 1
            return
        yield root


class TestAttempts:
    """_invoke_claude의 파일 쓰기까지 거치도록 PATH에 가짜 claude를 둔다."""

    @pytest.fixture
    def cli(self, tmp_path, monkeypatch):
        """부를 때마다 contents의 다음 값을 지금 step의 파일에 쓰고 completed를 보고하는 claude를 만든다.
        값이 None이면 아무것도 하지 않고 비정상 종료한다."""
        def make(*contents):
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            (bin_dir / "contents.json").write_text(json.dumps(contents))
            exe = bin_dir / "claude"
            exe.write_text(textwrap.dedent(f"""\
                #!{sys.executable}
                import json, pathlib, sys
                queue = pathlib.Path(__file__).with_name("contents.json")
                content, *rest = json.loads(queue.read_text())
                queue.write_text(json.dumps(rest))
                if content is None:
                    sys.exit(sys.stderr.write("Network error") and 7)
                index = pathlib.Path("phases/0-mvp/index.json")
                data = json.loads(index.read_text())
                step = next(s for s in data["steps"] if s["status"] == "pending")
                pathlib.Path("ab"[step["step"]] + ".txt").write_text(content)
                step.update(status="completed", summary="x")
                pathlib.Path(f"phases/0-mvp/step{{step['step']}}-deviation-output.json").write_text('{{"deviation": "없음"}}')
                index.write_text(json.dumps(data))
                print("done")
            """))
            exe.chmod(0o755)
            monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        return make

    @staticmethod
    def output(repo, num=0):
        return json.loads((repo / "phases" / "0-mvp" / f"step{num}-output.json").read_text())

    def test_first_failure_survives_passing_retry(self, runner, repo, record, cli):
        record(decision())
        cli("bad", "worse", "ok", "ok")
        run_phase(runner, repo)
        attempts = output_of(repo)["attempts"]
        assert len(attempts) == 2
        assert all("AC 실패 (exit 1)" in a and "+ grep -q ok a.txt" in a for a in attempts)
        assert self.output(repo)["ac"]["exitCode"] == 0 and self.output(repo)["stdout"] == "done\n"
        assert "attempts" not in output_of(repo, 1)

    def test_timeout_is_kept(self, runner, repo, record, cli):
        record(decision())
        cli("ok", "ok")
        real, calls = runner._invoke_claude, []

        def invoke(step, preamble):
            calls.append(step["step"])
            if len(calls) == 1:
                raise subprocess.TimeoutExpired("claude", 1800)
            return real(step, preamble)

        runner._invoke_claude = invoke
        run_phase(runner, repo)
        assert calls == [0, 0, 1]
        assert output_of(repo)["attempts"] == ["Claude 호출 시간 초과 (1800초)"]

    def test_failed_regate_on_resume_is_kept(self, runner, repo, record, cli):
        record(decision())
        report(repo, 0, "completed", summary="a.txt 작성")
        (repo / "a.txt").write_text("bad")
        cli("ok", "ok")
        run_phase(runner, repo)
        attempts = output_of(repo)["attempts"]
        assert len(attempts) == 1 and "AC 실패 (exit 1)" in attempts[0]

    @pytest.mark.parametrize("path", ["first", "retry", "resume", "recheck"])
    def test_ac_failure_survives_a_kill_at_any_moment(self, runner, repo, record, cli, path):
        """AC 결과를 쓴 뒤 attempts에 쌓기 전에 죽으면, 재개해 통과할 때 결과를 덮어써 실패가 사라진다."""
        (repo / "phases" / "0-mvp" / "step0.md").write_text(ac_step(0, "first", "cat a.txt; grep -q ok a.txt"))
        record(decision())
        contents = {"first": ["고장 1"], "retry": ["고장 0", "고장 1"]}.get(path, [])
        if path == "resume":
            report(repo, 0, "completed", summary="a.txt 작성")
        if path == "recheck":
            fake_agent(runner, done(repo, 0, "로그를 뺐다"), done(repo, 1))
            stops(runner, repo, 3)
            record.path.write_text(record.path.read_text().replace("## 6.", results(f"0-mvp step 0-1: 로그를 뺐다 {TestChangeNumbers.CONFIRMED}") + "## 6."))
        if path in ("resume", "recheck"):
            (repo / "a.txt").write_text("고장 1")
        cli()
        queue = repo.parent / "bin" / "contents.json"
        failed = 0
        for root in kill_everywhere(repo, failure=2 if path == "retry" else 1, before=lambda: queue.write_text(json.dumps(contents))):
            out = root / "phases" / "0-mvp" / "step0-output.json"
            # 결과를 쓰기 전에 죽은 것은 AC를 돌리는 중에 죽은 것과 같다
            failed += (recorded := (json.loads(out.read_text()) if out.exists() else {}).get("ac", {}).get("exitCode") == 1)
            (root / "a.txt").write_text("ok")
            again = resume(root)
            again._invoke_claude = lambda step, preamble: done(root, step["step"])(step)
            run_phase(again, root)
            attempts = output_of(root).get("attempts", [])
            assert sum("고장 1" in a for a in attempts) == 1 or not recorded, attempts
            assert sum("고장 0" in a for a in attempts) == (path == "retry")
        assert failed

    def test_output_is_whole_when_killed_while_writing(self, repo, record, cli):
        """앞서 남은 AC 결과는 새 출력으로 바뀌거나 그대로 남는다."""
        record(decision())
        write_json(repo, "step0-output.json", {"step": 0, "ac": {"exitCode": 1}})
        cli()
        queue = repo.parent / "bin" / "contents.json"
        for root in kill_everywhere(repo, name="step0-", before=lambda: queue.write_text('["ok", "ok"]')):
            assert self.output(root)["step"] == 0

    def test_index_is_whole_when_killed_while_writing(self, repo, record, cli):
        """쓰는 중에 죽어 비면 다음 실행이 읽지 못하고, 계획을 커밋하지 않았으면 되살릴 수 없다. 첫 쓰기는 지난 이유를 옮기는 것이다."""
        record(decision())
        (repo / "phases" / "index.json").write_text('{"phases": [{"dir": "0-mvp", "status": "pending"}]}')
        report(repo, 0, "pending", error_message="지난 실패")
        cli()
        queue = repo.parent / "bin" / "contents.json"
        for root in kill_everywhere(repo, name="index.json", before=lambda: queue.write_text('["bad", "ok", "ok"]')):
            assert len(read_index(root)["steps"]) == 2
            assert json.loads((root / "phases" / "index.json").read_text())["phases"][0]["dir"] == "0-mvp"
            assert "tmp" not in git(root, "status", "--porcelain", "-uall")
        again = resume(root)
        again._invoke_claude = lambda step, preamble: done(root, step["step"])(step)
        run_phase(again, root)
        assert "tmp" not in git(root, "log", "--all", "--name-only", "--format=")

    def test_user_files_with_a_temporary_name_survive(self, repo, record, cli):
        """고치기 전의 계획을 index.json.tmp로 따로 둘 수 있다. 실행기의 임시 파일과 이름이 같으면 한 번 실행에 사라진다."""
        record(decision())
        (repo / "phases" / "index.json").write_text('{"phases": [{"dir": "0-mvp", "status": "pending"}]}')
        kept = [repo / "phases" / name for name in ("index.json.tmp", "0-mvp/index.json.tmp", "0-mvp/step0-tmp-output.json")]
        for f in kept:
            f.write_text("내 사본")
        cli("ok", "ok")
        run_phase(resume(repo), repo)
        assert [f.read_text() for f in kept if f.exists()] == ["내 사본"] * 3

    def test_file_left_by_the_kill_is_not_read_as_an_output(self, repo, record, cli):
        """created_at을 쓰다가 죽은 계획은 실행한 적이 없다. 남은 임시 파일이 출력으로 읽히면 다른 계획이 5-3절을 채우라며 막힌다."""
        record(decision())
        cli()
        root = next(kill_everywhere(repo))
        assert "created_at" not in read_index(root) and len(list((root / "phases" / "0-mvp").iterdir())) == 4
        shutil.copytree(repo / "phases" / "0-mvp", root / "phases" / "1-b")
        shutil.rmtree(root / ".git" / "harness-protected")  # 죽은 실행의 시작 사본은 따로 한 번 알린다
        with patch.object(ex, "ROOT", root):
            other = ex.StepExecutor("1-b")
        other._invoke_claude = MagicMock(side_effect=KeyboardInterrupt)
        with pytest.raises(KeyboardInterrupt):
            run_phase(other, root)

    def test_attempts_accumulate_across_runs(self, runner, repo, record, cli):
        record(decision())
        cli("bad", "bad", "bad", "ok", "ok")
        with pytest.raises(SystemExit):
            run_phase(runner, repo)
        report(repo, 0, "pending")
        with patch.object(ex, "ROOT", repo):
            again = ex.StepExecutor("0-mvp")
        run_phase(again, repo)
        assert len(output_of(repo)["attempts"]) == 3

    def test_crash_of_claude_keeps_exit_code_and_stderr(self, runner, repo, record, cli):
        record(decision())
        cli(None, "ok", "ok")
        run_phase(runner, repo)
        attempt, = output_of(repo)["attempts"]
        assert "Step did not update status" in attempt and "exit 7" in attempt and "Network error" in attempt

    def test_not_kept_when_record_is_off(self, runner, repo, cli):
        cli("bad", "ok", "ok")
        with patch.object(ex.os, "replace", side_effect=AssertionError):  # 쓰는 방식도 그대로다
            run_phase(runner, repo)
        assert set(self.output(repo)) == {"step", "name", "exitCode", "stdout", "stderr", "ac"}
        assert not list((repo / "phases").rglob("*record*"))

    @pytest.mark.parametrize("old", ['{"attempts": ["a"], "deviations": ["b"], "numbered": {}}', "[]", "null"])
    def test_old_output_is_replaced_when_record_is_off(self, runner, repo, cli, old):
        (repo / "phases" / "0-mvp" / "step0-output.json").write_text(old)
        cli("ok", "ok")
        run_phase(runner, repo)
        assert set(self.output(repo)) == {"step", "name", "exitCode", "stdout", "stderr", "ac"}


class TestDeviation:
    """기록을 켜면 step은 계획과 달라진 점을 적어야 완료로 확정된다. 없으면 `없음`이라고 적는다."""

    CHANGED = "SQLite 대신 파일을 썼다. 배포 환경에 쓰기 권한이 없었다."

    @staticmethod
    def kept(repo, num=0):
        return output_of(repo, num).get("deviations")

    def ok(self, repo, num, deviation="없음"):
        return work(repo, ["a.txt", "b.txt"][num], "ok", deviation=deviation)

    def test_prompt_asks_without_telling_where_the_record_is(self, runner, repo, record):
        record(decision())
        calls = fake_agent(runner, self.ok(repo, 0), self.ok(repo, 1))
        run_phase(runner, repo)
        assert all(f'step{num}-deviation-output.json' in prompt and '"없음"' in prompt for num, prompt in calls)
        assert not any(str(record.path) in prompt or "기록 파일" in prompt for _, prompt in calls)

    def test_no_rule_sends_reasons_to_the_committed_summary(self, runner, repo, record):
        record(decision())
        calls = fake_agent(runner, self.ok(repo, 0), self.ok(repo, 1))
        run_phase(runner, repo)
        for num, prompt in calls:
            assert "summary에 이유를 적어라" not in prompt
            assert f"꼭 바꿔야 하면 /phases/0-mvp/step{num}-deviation-output.json에 이유를 적어라" in prompt

    @pytest.mark.parametrize("fields", [{}, {"deviation": ""}, {"deviation": " \n"}, {"deviation": None}, {"deviation": "-"}, {"deviation": []},
                                        {"deviation": True}, {"deviation": 1}, {"deviation": ["파일로 바꿨다"]},
                                        {"deviation": "[확인 필요]"}, {"deviation": "파일로 바꿨다. 이유는 [확인 필요: 사용자]"}])
    def test_missing_or_blank_is_not_confirmed(self, runner, repo, record, fields):
        record(decision())
        calls = fake_agent(runner, work(repo, "a.txt", "ok", **fields), self.ok(repo, 0), self.ok(repo, 1))
        run_phase(runner, repo)
        assert [c[0] for c in calls] == [0, 0, 1]
        assert "이전 시도 실패" in calls[1][1] and "deviation이 없거나 비어" in calls[1][1]

    def test_missing_every_time_fails_the_step(self, runner, repo, record):
        record(decision())
        fake_agent(runner, *[work(repo, "a.txt", "ok")] * 3)
        with pytest.raises(SystemExit) as e:
            run_phase(runner, repo)
        assert e.value.code == 1
        s0 = read_index(repo)["steps"][0]
        assert s0["status"] == "error" and "deviation" in output_of(repo)["attempts"][-1] and "completed_at" not in s0
        assert log(repo) == ["docs", "init"]

    def test_missing_field_and_failed_ac_are_reported_together(self, runner, repo, record):
        record(decision())
        calls = fake_agent(runner, work(repo, "a.txt", "bad"), self.ok(repo, 0), self.ok(repo, 1))
        run_phase(runner, repo)
        assert "deviation이 없거나 비어" in calls[1][1] and "AC 실패 (exit 1)" in calls[1][1]

    def test_content_is_kept_out_of_the_committed_index_and_shown(self, runner, repo, record, capsys):
        record(decision())
        fake_agent(runner, self.ok(repo, 0, self.CHANGED), self.ok(repo, 1))
        stops(runner, repo, 3)
        assert self.kept(repo, 0) == [self.CHANGED] and self.kept(repo, 1) == ["없음"]
        assert "deviation" not in git(repo, "log", "-p", "--format=", "--", "phases/0-mvp/index.json")
        assert "deviation" not in (repo / "phases" / "0-mvp" / "index.json").read_text()
        out = capsys.readouterr().out
        assert out.index("기록할 것") < out.index(f"Step 0 (first): {self.CHANGED}")
        assert "Step 1 (second): " not in out

    def test_nothing_changed_shows_no_list(self, runner, repo, record, capsys):
        record(decision())
        fake_agent(runner, self.ok(repo, 0, "없음."), self.ok(repo, 1))
        run_phase(runner, repo)
        assert "달라진 점" not in capsys.readouterr().out

    @pytest.mark.parametrize("text", [
        "없음", "없음.", "- 없음", '"없음"', "**없음**", "없다", "없습니다.", "달라진 점 없음", "달라진 점은 없습니다", "계획과 달라진 점 없음",
        "지시나 docs와 다른 점이 없다.", "해당 없음", "해당 사항 없음", "없음. 지시대로 만들었다", "없음. 지시대로 만들었다.", "없음 (계획대로 구현함)",
        "달라진 점 없음. 지시와 docs대로 구현했습니다.", "지시대로 구현했다", "없음\n지시대로 만들었다", "없음\n이유: 지시대로 만들었다",
        "변경 없음", "변경 사항 없음", "변경사항이 없습니다.", "차이 없음", "차이점 없음", "계획과의 차이 없음", "docs와 차이가 없다", "발견한 것: 없음", "발견한 점 없음",
        "다르게 만든 점: 없음", "다르게 만든 점 없음", "지시나 docs와 다르게 만든 점: 없음\n구현하다 발견한 것: 없음", "다르게 구현한 부분 없음", "다르게 한 것은 없습니다",
        "달라진 점: 없음\n발견한 것: 없음", "달라진 점과 발견한 것 없음", "변경 없음\n이유: 모름", "없음\n이유: 없음",
    ])
    def test_words_for_nothing_changed_are_not_counted(self, text):
        assert ex.StepExecutor._split_changes(text) == []

    @pytest.mark.parametrize("text", [
        "없음. 다만 X를 Y로 바꿨다", "없음, 하지만 로그를 뺐다", "없음. 지시대로 만들었다. 다만 X를 Y로 바꿨다", "달라진 점 없음 (로그만 뺐다)",
        "지시대로 만들지 않았다", "지시대로 만들지않았다", "지시대로 만들 수 없음", "쓰기 권한 없음", "해당 API 없음", "없음 처리를 추가했다", "이유 없음을 허용했다",
        "거의 없음", "지시대로 만들었지만 로그를 뺐다", "다른 점: 로그를 뺐다",
        "이유: 모름", "이유: 없음", "docs 없음", "지시 없음", "스키마 변경 없음", "변경 없음. 다만 X를 Y로 바꿨다", "차이 없음, 로그만 뺐다", "발견한 것: 권한 없음", "변경 없이 더했다",
        "다르게 만든 점: 로그를 뺐다", "다르게 만들 수 없음", "다르게 만든 점: 없음. 로그를 뺐다", "다르게 동작하는 점 없음",
    ])
    def test_anything_else_is_counted(self, text):
        assert ex.StepExecutor._split_changes(text) == [text]

    @pytest.mark.parametrize("text, changes", [
        ("파일로 저장했다\n이유: 권한이 없었다", ["파일로 저장했다 — 이유: 권한이 없었다"]),
        ("- 파일로 저장했다\n  - 이유 : 권한이 없었다\n- 로그를 뺐다\n  이유: 겹쳤다", ["파일로 저장했다 — 이유 : 권한이 없었다", "로그를 뺐다 — 이유: 겹쳤다"]),
        ("파일로 저장했다\n\n이유: A\n이유: B", ["파일로 저장했다 — 이유: A — 이유: B"]),
        ("이유: 권한이 없었다", ["이유: 권한이 없었다"]),
        ("없음\n이유: X를 Y로 바꿨다", ["없음 — 이유: X를 Y로 바꿨다"]),
        ("로그를 뺐다\n이유를 모르는 오류가 있다", ["로그를 뺐다", "이유를 모르는 오류가 있다"]),
        ("없음\n다만 X를 Y로 바꿨다", ["다만 X를 Y로 바꿨다"]),
    ])
    def test_reason_on_the_next_line_belongs_to_the_change(self, text, changes):
        assert ex.StepExecutor._split_changes(text) == changes

    def test_nothing_changed_in_other_words_completes(self, runner, repo, record):
        record(decision())
        fake_agent(runner, self.ok(repo, 0, "없음. 지시대로 만들었다"), self.ok(repo, 1, "해당 없음"))
        fake_reviewer(runner, found(("달라진 점 없음", "")), "[]")
        run_phase(runner, repo)
        assert "changes" not in (repo / "phases" / "0-mvp" / "index.json").read_text()

    def test_resume_confirms_only_with_the_field(self, runner, repo, record):
        record(decision())
        (repo / "a.txt").write_text("ok")
        report(repo, 0, "completed", summary="a.txt 작성", deviation=self.CHANGED)
        calls = fake_agent(runner, self.ok(repo, 1))
        stops(runner, repo, 3)
        assert [c[0] for c in calls] == [1]
        assert self.kept(repo) == [self.CHANGED]
        assert "deviation" not in (repo / "phases" / "0-mvp" / "index.json").read_text()

    def test_resume_without_the_field_goes_back_to_the_agent(self, runner, repo, record):
        record(decision())
        (repo / "a.txt").write_text("ok")
        report(repo, 0, "completed", summary="a.txt 작성")
        calls = fake_agent(runner, self.ok(repo, 0), self.ok(repo, 1))
        run_phase(runner, repo)
        assert [c[0] for c in calls] == [0, 1]
        assert "deviation이 없거나 비어" in calls[0][1]

    def test_interrupt_during_gate_keeps_the_field_for_resume(self, runner, repo, record):
        record(decision())
        fake_agent(runner, self.ok(repo, 0, self.CHANGED))
        with patch.object(runner, "_run_ac", side_effect=KeyboardInterrupt):
            with pytest.raises(KeyboardInterrupt):
                run_phase(runner, repo)
        with patch.object(ex, "ROOT", repo):
            again = ex.StepExecutor("0-mvp")
        calls = fake_agent(again, self.ok(repo, 1))
        stops(again, repo, 3)
        assert [c[0] for c in calls] == [1]
        assert self.kept(repo) == [self.CHANGED]

    def test_interrupted_rerun_of_a_confirmed_step_is_verified_again(self, runner, repo, record):
        """확정했던 step을 pending으로 되돌리면 옛 completed_at이 남아 있다. 새 시도의 완료로 치면 안 된다."""
        record(decision())
        report(repo, 0, "pending", completed_at="2026-01-01T00:00:00+0900")
        interrupt_in_ac(runner, repo, work(repo, "a.txt", "bad", deviation=self.CHANGED))
        assert "completed_at" not in read_index(repo)["steps"][0]
        calls = fake_agent(again := resume(repo), self.ok(repo, 0), self.ok(repo, 1))
        run_phase(again, repo)
        assert [c[0] for c in calls] == [0, 1]
        assert self.CHANGED not in git(repo, "log", "-p", "--format=")

    def test_field_left_from_before_does_not_count_for_a_new_report(self, runner, repo, record):
        """사용자가 확정 전의 step을 pending으로 되돌리면 옛 보고가 남아 있다."""
        record(decision())
        report(repo, 0, "pending", deviation="없음")
        calls = fake_agent(runner, work(repo, "a.txt", "ok"), self.ok(repo, 0), self.ok(repo, 1))
        run_phase(runner, repo)
        assert [c[0] for c in calls] == [0, 0, 1]

    def test_failed_attempts_report_is_carried_and_shown(self, runner, repo, record, capsys):
        """다음 시도는 새 세션이라 앞 시도가 왜 다르게 만들었는지 모른다. 사이에 빈 보고가 있어도 이어진다."""
        record(decision())
        calls = fake_agent(
            runner, work(repo, "a.txt", "bad", deviation=self.CHANGED), work(repo, "a.txt", "ok"),
            self.ok(repo, 0), self.ok(repo, 1),
        )
        run_phase(runner, repo)
        assert self.CHANGED in calls[1][1] and self.CHANGED in calls[2][1]
        assert self.CHANGED not in calls[3][1]
        assert self.kept(repo) == [self.CHANGED, "없음"]
        assert f"Step 0 (first), 앞선 시도: {self.CHANGED}" in capsys.readouterr().out

    @pytest.mark.parametrize("status, code, times", [("error", 1, 3), ("blocked", 2, 1)])
    def test_shown_when_stopped(self, runner, repo, record, capsys, status, code, times):
        record(decision())
        fake_agent(runner, *[lambda step: report(repo, 0, status, deviation=self.CHANGED)] * times)
        with pytest.raises(SystemExit) as e:
            run_phase(runner, repo)
        assert e.value.code == code
        assert self.CHANGED in capsys.readouterr().out
        assert "deviation" not in (repo / "phases" / "0-mvp" / "index.json").read_text()

    def test_survives_the_next_invocation(self, runner, repo, record):
        """_invoke_claude가 출력 파일을 새로 써도 남는다."""
        record(decision())
        runner._record = record.path
        report(repo, 0, "completed", deviation=self.CHANGED)
        runner._keep_attempt(0, "AC 실패")
        with patch.object(ex.subprocess, "run", return_value=MagicMock(returncode=0, stdout="{}", stderr="")):
            runner._invoke_claude({"step": 0, "name": "first"}, "")
        assert self.kept(repo) == [self.CHANGED]

    def test_off_means_no_prompt_no_check_no_trace(self, runner, repo, capsys):
        calls = fake_agent(runner, work(repo, "a.txt", "ok"), work(repo, "b.txt", "ok"))
        run_phase(runner, repo)
        assert [c[0] for c in calls] == [0, 1]
        assert not any("deviation" in prompt for _, prompt in calls)
        assert not list((repo / "phases").rglob("step*-*-output.json"))
        assert "deviation" not in (repo / "phases" / "0-mvp" / "index.json").read_text()
        assert "달라진 점" not in capsys.readouterr().out


def done(repo, num, deviation="없음"):
    """step을 제대로 끝내는 에이전트 동작."""
    return work(repo, ["a.txt", "b.txt"][num], "ok", deviation=deviation)


class TestReasonsStayPrivate:
    """기록을 켠 동안 생긴 이유는 index.json을 거치지 않고, 어떤 커밋에도 들어가지 않는다."""

    SECRET = "비공개 이유"

    def no_secret(self, repo):
        assert self.SECRET not in history(repo)
        assert "output.json" not in git(repo, "log", "--all", "--name-only", "--format=")

    def test_index_on_disk_never_has_the_report(self, runner, repo, record):
        record(decision())
        seen = []

        def check():
            seen.append((repo / "phases" / "0-mvp" / "index.json").read_text())
            return "[]"

        fake_agent(runner, work(repo, "a.txt", "ok", deviation=self.SECRET, error_message=self.SECRET), done(repo, 1, self.SECRET))
        fake_reviewer(runner, check, check)
        stops(runner, repo, 3)
        assert len(seen) == 2 and not any(self.SECRET in text or "deviation" in text for text in seen)
        self.no_secret(repo)

    def test_report_written_next_to_the_status_is_moved(self, runner, repo, record):
        """지시와 달리 status 옆에 적은 것도 잃지 않고 받는다."""
        record(decision())

        def act(step):
            (repo / "a.txt").write_text("ok")
            p = repo / "phases" / "0-mvp" / "index.json"
            data = json.loads(p.read_text())
            data["steps"][0].update(status="completed", summary="x", deviation=self.SECRET)
            p.write_text(json.dumps(data))

        calls = fake_agent(runner, act, done(repo, 1))
        stops(runner, repo, 3)
        assert [c[0] for c in calls] == [0, 1]
        assert output_of(repo)["numbered"] == {"0-mvp step 0-1": self.SECRET}
        self.no_secret(repo)

    @pytest.mark.parametrize("off", [False, True])
    def test_reason_left_in_another_step_is_not_committed(self, runner, repo, record, off):
        record(decision())
        (repo / "b.txt").write_text("ok")
        p = repo / "phases" / "0-mvp" / "index.json"
        data = json.loads(p.read_text())
        data["steps"][1].update(status="completed", summary="x", deviation=self.SECRET)
        p.write_text(json.dumps(data))
        if off:
            runner._save_notes(1, {"last_adr": 1})
            git(repo, "config", "--unset", "harness.record")
        fake_agent(runner, done(repo, 0))
        if off:
            run_phase(runner, repo)
            assert json.loads((repo / "phases" / "0-mvp" / "step1-deviation-output.json").read_text()) == {"deviation": self.SECRET}
        else:
            stops(runner, repo, 3)
            assert output_of(repo, 1)["numbered"] == {"0-mvp step 1-1": self.SECRET}
        self.no_secret(repo)

    @pytest.mark.parametrize("rules", ["", "!phases/**/*.json\n"])
    @pytest.mark.parametrize("stage", [False, True])
    def test_rule_lost_during_the_review_does_not_matter(self, runner, repo, record, rules, stage):
        """검토하는 몇 분 사이에 규칙이 없어지거나 파일이 올라가도 커밋에 들어가지 않는다."""
        record(decision())

        def lose_rule():
            (repo / ".gitignore").write_text(rules)
            if stage:
                git(repo, "add", "-A", "-f")
            return "[]"

        calls = fake_agent(runner, done(repo, 0, self.SECRET), done(repo, 1))
        fake_reviewer(runner, lose_rule, "[]", "[]")
        stops(runner, repo, 3)
        assert [c[0] for c in calls] == [0, 1]
        assert "feat(mvp): step 0 — first" in log(repo)
        self.no_secret(repo)

    @pytest.mark.parametrize("key", ["error_message", "blocked_reason"])
    def test_failure_left_in_another_step_is_not_committed(self, runner, repo, record, key):
        """복구 안내대로 남겨 둔 실패 내용도 이유다. 앞 step을 먼저 다시 돌리면 그 커밋에 딸려 들어간다."""
        record(decision())
        report(repo, 1, "pending", **{key: self.SECRET})
        calls = fake_agent(runner, done(repo, 0), done(repo, 1))
        run_phase(runner, repo)
        assert (self.SECRET in calls[1][1]) == (key == "error_message")
        assert git(repo, "status", "--porcelain") == "" and "completed_at" in git(repo, "show", "HEAD:phases/0-mvp/index.json")
        self.no_secret(repo)

    def test_failure_of_another_plan_is_moved_to_its_own_file(self, runner, repo, record):
        """기록을 켜기 전에 실패한 다른 계획의 이유도 이제부터의 커밋에는 들어가지 않는다."""
        record(decision(), next_plan())
        other = repo / "phases" / "1-old"
        other.mkdir()
        text = json.dumps({"created_at": "t", "steps": [{"step": 0, "name": "x", "status": "error", "error_message": self.SECRET}]})
        (other / "index.json").write_text(text)
        assert_runs(runner, repo)
        assert self.SECRET not in (other / "index.json").read_text()
        assert json.loads((other / "step0-record-output.json").read_text())["attempts"] == [self.SECRET]
        self.no_secret(repo)

    @pytest.mark.parametrize("step, committed", [
        ({"status": "completed", "completed_at": "t", "blocked_reason": "옛 이유"}, False), ({"status": "error", "error_message": "옛 이유"}, True),
    ])
    def test_index_of_another_plan_already_in_the_history_is_left_alone(self, runner, repo, record, step, committed):
        record(decision(), next_plan())
        other = repo / "phases" / "1-old"
        other.mkdir()
        text = json.dumps({"created_at": "t", "steps": [{"step": 0, "name": "x", **step}]})
        (other / "index.json").write_text(text)
        if committed:
            self.commit_everything(repo)
        assert_runs(runner, repo)
        assert (other / "index.json").read_text() == text

    def commit_everything(self, repo):
        """사용자가 멈춘 뒤 직접 커밋한다."""
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "by user", "--allow-empty")

    def stop_with(self, runner, repo, end, place="index", then=lambda: None):
        """이유를 남기고 멈춘다. 커밋되면 안 되는 글을 돌려준다. place가 report면 지시대로 보고 파일에, index면 지시와 달리 index.json에 적는 AI다."""
        def act(step):
            if end == "timeout":
                raise subprocess.TimeoutExpired("claude", 1800)
            if end == "protected":
                (repo / "CLAUDE.md").write_text("바뀐 규칙")
            if end == "ac":
                return work(repo, "a.txt", self.SECRET, deviation="없음")(step)
            (tell if place == "report" else report)(
                repo, 0, "blocked" if end == "blocked" else "error", **{"blocked_reason" if end == "blocked" else "error_message": self.SECRET})
            then()

        fake_agent(runner, *[act] * 3)
        stops(runner, repo, 2 if end == "blocked" else 1)
        return {"timeout": "Claude 호출 시간 초과", "protected": "보호 파일 변경", "ac": "AC 실패"}.get(end, self.SECRET)

    def test_prompt_sends_the_reason_to_the_report_file(self, runner, repo, record):
        """step 파일의 「검증 절차」가 index.json에 적으라고 해도 보고 파일에 적게 한다."""
        record(decision())
        calls = fake_agent(runner, done(repo, 0), done(repo, 1))
        run_phase(runner, repo)
        for num, prompt in calls:
            rule = prompt[prompt.index("5. /phases/0-mvp/index.json"):prompt.index("6. 커밋하지 마라")]
            assert rule.count("-deviation-output.json") == rule.count(f" /phases/0-mvp/step{num}-deviation-output.json") == 3
            assert '{"error_message": "..."}' in rule and '{"blocked_reason": "..."}' in rule
            assert "index.json에는 이유를 적지 마라" in rule and "검증 절차" in rule
            assert '"error_message"에 구체적인 원인 기록' not in rule

    @pytest.mark.parametrize("place", ["report", "index"])
    @pytest.mark.parametrize("end", ["error", "blocked", "timeout", "protected", "ac"])
    def test_the_runner_never_writes_a_reason_into_the_index(self, runner, repo, record, end, place):
        """쓴 뒤에 지우면 그 사이에 중단되거나 오류가 났을 때 남는다."""
        record(decision())
        written, real = [], runner._write_json

        def spy(path, data):
            written.append((path.name, json.dumps(data, ensure_ascii=False)))
            real(path, data)

        runner._write_json = spy
        reason = self.stop_with(runner, repo, end, place)
        assert written and not any(reason in text for name, text in written if name == "index.json")

    @pytest.mark.parametrize("place", ["report", "index"])
    def test_failure_to_remove_the_start_copy_leaves_no_reason(self, runner, repo, record, place):
        record(decision())
        drop, agent_done = runner._drop_start_copy, []

        def boom():
            if agent_done:
                raise OSError("cleanup")
            drop()

        runner._drop_start_copy = boom
        with pytest.raises(OSError):
            self.stop_with(runner, repo, "error", place, then=lambda: agent_done.append(1))
        self.commit_everything(repo)
        self.no_secret(repo)

    @pytest.mark.parametrize("place", ["report", "index"])
    @pytest.mark.parametrize("commit", [False, True])
    @pytest.mark.parametrize("end", ["error", "blocked"])
    def test_reason_staged_by_the_agent_is_not_in_the_users_commit(self, runner, repo, record, end, commit, place):
        """사용자는 자기 파일만 올려 커밋해도, 올라가 있던 것까지 들어간다."""
        record(decision())

        def stage():
            (repo / "a.txt").write_text(str(time.time()))
            git(repo, "add", "-A")
            if commit:
                git(repo, "commit", "-qm", "agent")

        self.stop_with(runner, repo, end, place, then=stage)
        (repo / "memo.md").write_text("메모")
        git(repo, "add", "memo.md")
        git(repo, "commit", "-qm", "by user")
        assert self.SECRET not in git(repo, "log", "feat-mvp", "-p", "--format=%B")

    def test_blocked_reason_is_shown_again_and_cleared_when_done(self, runner, repo, record, capsys):
        record(decision())
        self.stop_with(runner, repo, "blocked")
        capsys.readouterr()
        stops(resume(repo), repo, 2)
        assert f"Reason: {self.SECRET}\n" in capsys.readouterr().out
        report(repo, 0, "pending")
        run_phase(resume_with(repo, done(repo, 0), done(repo, 1)), repo)
        assert not any(key in s for s in read_index(repo)["steps"] for key in ("blocked_reason", "error_message"))

    def test_reason_staged_by_a_killed_run_is_unstaged_by_the_next_run(self, runner, repo, record):
        record(decision())
        report(repo, 0, "error", error_message=self.SECRET)
        git(repo, "add", "-A")
        stops(runner, repo, 1)
        git(repo, "commit", "-qm", "by user", "--allow-empty")
        self.no_secret(repo)

    @pytest.mark.parametrize("text", [None, "{"])
    def test_reason_staged_then_changed_is_not_in_the_users_commit(self, runner, repo, record, text):
        """지시와 달리 index.json에 적고 올린 뒤 고쳐 적으면, 지금 파일에는 이유가 없고 올라간 것에만 있다."""
        record(decision())

        def act(step):
            report(repo, 0, "blocked", blocked_reason=self.SECRET)
            git(repo, "add", "-A")
            p = repo / "phases" / "0-mvp" / "index.json"
            p.write_text(text or p.read_text().replace(self.SECRET, ""))

        fake_agent(runner, *[act] * 3)
        with pytest.raises(SystemExit):
            run_phase(runner, repo)
        git(repo, "commit", "-qm", "by user", "--allow-empty")
        self.no_secret(repo)

    def test_killed_run_leaves_nothing_to_commit_and_hands_over_the_reason(self, runner, repo, record):
        """SIGTERM이나 kill -9로 죽으면 실행기는 아무것도 치우지 못한다."""
        record(decision())
        fake_agent(runner, lambda step: tell(repo, 0, "error", error_message=self.SECRET))
        runner._sync_index = MagicMock(side_effect=KeyboardInterrupt)
        with pytest.raises(KeyboardInterrupt):
            run_phase(runner, repo)
        self.commit_everything(repo)
        self.no_secret(repo)
        report(repo, 0, "pending")
        calls = fake_agent(again := resume(repo), done(repo, 0), done(repo, 1))
        run_phase(again, repo)
        assert self.SECRET in calls[0][1] and output_of(repo)["attempts"] == [self.SECRET]
        self.no_secret(repo)

    @pytest.mark.parametrize("folder", [".", "src"])
    def test_report_written_in_another_folder_is_not_committed(self, runner, repo, record, folder):
        record(decision())

        def act(step):
            (repo / folder).mkdir(exist_ok=True)
            (repo / folder / "step0-deviation-output.json").write_text(json.dumps({"error_message": self.SECRET}, ensure_ascii=False))
            report(repo, 0, "error")

        fake_agent(runner, *[act] * 3)
        stops(runner, repo, 1)
        self.commit_everything(repo)
        report(repo, 0, "pending")
        run_phase(resume_with(repo, done(repo, 0), done(repo, 1)), repo)
        self.no_secret(repo)

    @pytest.mark.parametrize("end, code", [("error", 1), ("blocked", 2), ("interrupt", None), ("record", 3)])
    def test_exception_rule_left_by_the_agent_is_told_when_stopped(self, runner, repo, record, capsys, end, code):
        """사용자가 모두 커밋하기 전에 알아야 한다. 종료 코드 3이면 기록 검사가 이미 알린다."""
        record(decision())
        rules = "!phases/**/*.json\n"

        def act(step):
            (repo / ".gitignore").write_text(rules)
            if end == "interrupt":
                raise KeyboardInterrupt
            if end == "record":
                done(repo, 0, self.SECRET)(step)
            else:
                tell(repo, 0, end, **{"error_message" if end == "error" else "blocked_reason": self.SECRET})

        fake_agent(runner, act, *([done(repo, 1)] if end == "record" else [act] * 2))
        if code:
            stops(runner, repo, code)
        else:
            with pytest.raises(KeyboardInterrupt):
                run_phase(runner, repo)
        out = capsys.readouterr().out
        assert out.count("예외 규칙(!)") == 1 and "phases/0-mvp/step0-deviation-output.json" in out
        assert (repo / ".gitignore").read_text() == rules

    @pytest.mark.parametrize("end", ["error", "blocked"])
    def test_nothing_is_told_when_the_outputs_are_ignored(self, runner, repo, record, capsys, end):
        record(decision())
        self.stop_with(runner, repo, end, "report")
        assert "커밋될 수 있습니다" not in capsys.readouterr().out

    @pytest.mark.parametrize("status, code", [("error", 1), ("blocked", 2)])
    def test_reason_in_a_broken_report_is_not_lost(self, runner, repo, record, capsys, status, code):
        """손으로 쓴 JSON이라 따옴표를 빠뜨리기 쉽다."""
        record(decision())

        def act(step):
            (repo / "phases" / "0-mvp" / "step0-deviation-output.json").write_text('{"error_message": "expected "a" ' + self.SECRET + '"}')
            report(repo, 0, status)

        calls = fake_agent(runner, *[act] * 3)
        stops(runner, repo, code)
        assert self.SECRET in capsys.readouterr().out
        assert all(self.SECRET in a for a in output_of(repo)["attempts"]) and len(output_of(repo)["attempts"]) == len(calls)
        assert status == "blocked" or self.SECRET in calls[1][1]

    def test_rule_only_on_the_plan_branch_does_not_matter(self, runner, repo, record):
        """규칙이 feat 브랜치에만 커밋돼도 main에서 모두 올리는 커밋에 들어가지 않는다."""
        (repo / ".gitignore").unlink()
        record(decision())
        (repo / ".gitignore").write_text("phases/**/step*-output.json\n")
        fake_agent(runner, done(repo, 0, self.SECRET), done(repo, 1))
        stops(runner, repo, 3)
        git(repo, "checkout", "-q", "-f", "main")
        assert not (repo / ".gitignore").exists()
        self.commit_everything(repo)
        self.no_secret(repo)

    @pytest.mark.parametrize("end", ["error", "blocked"])
    def test_gitignore_rewritten_before_the_stop_does_not_matter(self, runner, repo, record, end):
        record(decision())
        self.stop_with(runner, repo, end, "report", then=lambda: (repo / ".gitignore").write_text("node_modules/\n"))
        self.commit_everything(repo)
        self.no_secret(repo)

    @pytest.mark.parametrize("place", ["report", "index"])
    @pytest.mark.parametrize("end", ["error", "blocked", "timeout", "protected", "ac"])
    def test_stopped_run_leaves_no_reason_for_the_user_to_commit(self, runner, repo, record, capsys, end, place):
        record(decision())
        reason = self.stop_with(runner, repo, end, place)
        assert reason in capsys.readouterr().out
        (repo / "a.txt").unlink(missing_ok=True)
        self.commit_everything(repo)
        assert reason not in history(repo)
        self.no_secret(repo)
        # 그대로 다시 실행하면 이유를 다시 보여 준다
        stops(resume(repo), repo, 2 if end == "blocked" else 1)
        assert reason in capsys.readouterr().out
        # status만 pending으로 바꾸면 이전 실패 내용이 첫 시도에 들어간다
        report(repo, 0, "pending")
        calls = fake_agent(again := resume(repo), done(repo, 0), done(repo, 1))
        run_phase(again, repo)
        assert (reason in calls[0][1]) == (end != "blocked")
        assert reason in "\n".join(output_of(repo)["attempts"])
        self.commit_everything(repo)
        assert reason not in history(repo)

    def test_removing_the_error_message_starts_over(self, runner, repo, record):
        record(decision())
        self.stop_with(runner, repo, "error")
        p = repo / "phases" / "0-mvp" / "index.json"
        data = json.loads(p.read_text())
        data["steps"][0]["status"] = "pending"
        del data["steps"][0]["error_message"]
        p.write_text(json.dumps(data))
        calls = fake_agent(again := resume(repo), done(repo, 0), done(repo, 1))
        run_phase(again, repo)
        assert self.SECRET not in calls[0][1] and "이전 시도 실패" not in calls[0][1]

    def test_lost_output_file_does_not_hand_over_the_pointer(self, runner, repo, record, capsys):
        record(decision())
        self.stop_with(runner, repo, "error")
        (repo / "phases" / "0-mvp" / "step0-record-output.json").unlink()
        stops(resume(repo), repo, 1)
        report(repo, 0, "pending")
        calls = fake_agent(again := resume(repo), done(repo, 0), done(repo, 1))
        run_phase(again, repo)
        assert "이전 시도 실패" not in calls[0][1] and "record-output" not in calls[0][1]

    @pytest.mark.parametrize("status, key, code", [("error", "error_message", 1), ("blocked", "blocked_reason", 2), ("pending", "error_message", 1)])
    def test_reason_left_by_a_killed_run_is_moved_by_the_next_stop(self, runner, repo, record, capsys, status, key, code):
        """kill -9로 죽으면 AI가 index.json에 적은 이유를 옮길 틈이 없다. 다음 실행은 어디서 멈추든 먼저 옮긴다."""
        record(decision(), facts=RECORD_FACTS.replace("30분", ""))
        report(repo, 0, status, **{key: self.SECRET})
        capsys.readouterr()
        fake_agent(runner)
        stops(runner, repo, code)
        assert (self.SECRET in capsys.readouterr().out) == (status != "pending")
        self.commit_everything(repo)
        self.no_secret(repo)
        assert output_of(repo)["attempts"] == [self.SECRET]

    @pytest.mark.parametrize("on", [True, False])
    @pytest.mark.parametrize("killed", [False, True])
    def test_error_written_just_before_the_interrupt_is_kept(self, runner, repo, record, on, killed):
        """AI가 error를 적은 직후 중단되면 실행기는 그 시도를 남길 틈이 없다."""
        record(decision())

        def act(step):
            report(repo, 0, "error", error_message=self.SECRET)
            raise KeyboardInterrupt

        fake_agent(runner, act)
        if killed:
            runner._sync_index = MagicMock(side_effect=KeyboardInterrupt)
        with pytest.raises(KeyboardInterrupt):
            run_phase(runner, repo)
        if not killed:
            assert self.SECRET in (repo / "phases" / "0-mvp" / "step0-deviation-output.json").read_text()
            self.commit_everything(repo)
        report(repo, 0, "pending")
        if not on:
            git(repo, "config", "--unset", "harness.record")
        calls = fake_agent(again := resume(repo), done(repo, 0), done(repo, 1))
        run_phase(again, repo)
        assert self.SECRET in calls[0][1]
        assert output_of(repo)["attempts"] == [self.SECRET]
        self.no_secret(repo)

    @pytest.mark.parametrize("status, key, code", [("error", "error_message", 1), ("blocked", "blocked_reason", 1)])
    @pytest.mark.parametrize("end", ["protected", "timeout"])
    def test_both_reasons_of_one_attempt_are_kept(self, runner, repo, record, status, key, code, end):
        record(decision())

        def act(step):
            report(repo, 0, status, **{key: self.SECRET})
            if end == "timeout":
                raise subprocess.TimeoutExpired("claude", 1800)
            (repo / "CLAUDE.md").write_text("바뀐 규칙")

        calls = fake_agent(runner, act, done(repo, 0), done(repo, 1))
        run_phase(runner, repo)
        other = {"protected": "보호 파일 변경: CLAUDE.md", "timeout": "Claude 호출 시간 초과"}[end]
        assert self.SECRET in calls[1][1] and other in calls[1][1]
        attempt, = output_of(repo)["attempts"]
        assert self.SECRET in attempt and other in attempt
        self.no_secret(repo)

    def test_empty_reason_is_not_a_reason(self, runner, repo, record):
        record(decision())
        fake_agent(runner, work(repo, "a.txt", "ok", deviation="없음", error_message=None, blocked_reason=""), done(repo, 1))
        run_phase(runner, repo)
        assert "attempts" not in output_of(repo) and not {"error_message", "blocked_reason"} & read_index(repo)["steps"][0].keys()

    def test_off_keeps_the_reason_in_the_index_as_before(self, runner, repo):
        self.stop_with(runner, repo, "error")
        assert read_index(repo)["steps"][0]["error_message"] == f"[3회 시도 후 실패] {self.SECRET}"
        assert not list((repo / "phases").rglob("step*-*-output.json"))

    def test_blocked_reason_is_kept_for_the_record(self, runner, repo, record):
        record(decision())
        fake_agent(runner, lambda step: report(repo, 0, "blocked", blocked_reason=self.SECRET))
        stops(runner, repo, 2)
        assert self.SECRET in output_of(repo)["attempts"][0]
        report(repo, 0, "pending")
        run_phase(resume_with(repo, done(repo, 0), done(repo, 1)), repo)
        assert "blocked_reason" not in read_index(repo)["steps"][0]
        self.no_secret(repo)

    def test_reason_written_before_turning_on_is_moved_not_lost(self, runner, repo, record):
        record(decision())
        report(repo, 0, "pending", blocked_reason=self.SECRET)
        assert_runs(runner, repo)
        assert "blocked_reason" not in read_index(repo)["steps"][0] and output_of(repo)["attempts"] == [self.SECRET]
        self.no_secret(repo)

    def test_commit_is_refused_when_the_output_cannot_be_left_out(self, runner, repo, record):
        record(decision())
        real = runner._git_text

        def locked(*args, **kwargs):
            if args[0] == "rm":
                raise ValueError("git rm 실패 (exit 128) index.lock")
            return real(*args, **kwargs)

        fake_agent(runner, done(repo, 0, self.SECRET))
        runner._git_text = locked
        with pytest.raises(ValueError, match="index.lock"):
            run_phase(runner, repo)
        assert log(repo) == ["docs", "init"]

    UNREADABLE = ['{"attempts": ["옛 기록", ', "", "[]", "null"]

    def spoil(self, runner, repo, record, text):
        """첫 실행이 실패 이유를 쌓은 뒤 그 파일이 깨졌다."""
        record(decision())
        self.stop_with(runner, repo, "error")
        notes = repo / "phases" / "0-mvp" / "step0-record-output.json"
        notes.write_text(text)
        return notes

    @pytest.mark.parametrize("status", ["pending", "error"])
    @pytest.mark.parametrize("text", UNREADABLE)
    def test_unreadable_notes_are_not_overwritten(self, runner, repo, record, capsys, text, status):
        notes = self.spoil(runner, repo, record, text)
        report(repo, 0, status)
        capsys.readouterr()
        calls = fake_agent(again := resume(repo))
        stops(again, repo, 1)
        out = capsys.readouterr().out
        assert calls == [] and notes.read_text() == text
        assert str(notes) in out and "다른 이름으로 옮기" in out and "Traceback" not in out
        # 안내대로 옮기면 이어진다. 옮긴 것도 커밋되지 않는다
        kept = notes.with_name("step0-broken-output.json")
        notes.rename(kept)
        report(repo, 0, "pending")
        run_phase(resume_with(repo, done(repo, 0), done(repo, 1)), repo)
        assert kept.read_text() == text
        self.no_secret(repo)

    def test_one_failed_read_does_not_lose_the_notes(self, runner, repo, record, capsys):
        notes = self.spoil(runner, repo, record, json.dumps({"attempts": [self.SECRET]}))
        report(repo, 0, "pending")
        again, failed = resume(repo), []
        real = again._read_json

        def once(path):
            if path == notes and not failed:
                failed.append(path)
                raise OSError(5, "Input/output error")
            return real(path)

        again._read_json = once
        fake_agent(again)
        stops(again, repo, 1)
        assert "Input/output error" in capsys.readouterr().out
        run_phase(resume_with(repo, done(repo, 0), done(repo, 1)), repo)
        assert output_of(repo)["attempts"] == [self.SECRET]

    @pytest.mark.parametrize("rule", [True, False])
    def test_turned_off_after_interrupt_keeps_the_reason_but_does_not_commit_it(self, runner, repo, record, rule):
        record(decision())
        fake_agent(runner, done(repo, 0, self.SECRET), done(repo, 0, self.SECRET + " 둘"))
        failed = {"exitCode": 1, "elapsed": 0, "timedOut": False, "output": "x"}
        with patch.object(runner, "_run_ac", side_effect=[failed, KeyboardInterrupt]), pytest.raises(KeyboardInterrupt):
            run_phase(runner, repo)
        before = {f.name: f.read_text() for f in (repo / "phases").rglob("step*-*-output.json")}
        assert self.SECRET in "".join(before.values())
        git(repo, "config", "--unset", "harness.record")
        if not rule:
            (repo / ".gitignore").write_text("")
        calls = fake_agent(again := resume(repo), work(repo, "b.txt", "ok"))
        prompts = fake_reviewer(again)
        run_phase(again, repo)
        assert [c[0] for c in calls] == [1] and prompts == []
        assert "completed_at" in read_index(repo) and "changes" not in (repo / "phases" / "0-mvp" / "index.json").read_text()
        assert {f.name: f.read_text() for f in (repo / "phases").rglob("step*-*-output.json")} == before
        self.no_secret(repo)

    def test_reason_survives_a_rerun_while_turned_off(self, runner, repo, record):
        record(decision())
        interrupt_in_ac(runner, repo, done(repo, 0, self.SECRET))
        git(repo, "config", "--unset", "harness.record")
        report(repo, 0, "pending")
        fake_agent(again := resume(repo), work(repo, "a.txt", "ok"), work(repo, "b.txt", "ok"))
        run_phase(again, repo)
        assert self.SECRET in (repo / "phases" / "0-mvp" / "step0-deviation-output.json").read_text()
        self.no_secret(repo)

    @pytest.mark.parametrize("status", ["pending", "completed"])
    def test_never_turned_on_leaves_the_projects_own_field(self, runner, repo, status):
        (repo / "a.txt").write_text("ok")
        p = repo / "phases" / "0-mvp" / "index.json"
        data = json.loads(p.read_text())
        data["steps"][0].update(status=status, summary="x", deviation="이 프로젝트의 필드")
        p.write_text(json.dumps(data))
        rest = [work(repo, "a.txt", "ok")] if status == "pending" else []
        fake_agent(runner, *rest, work(repo, "b.txt", "ok"))
        run_phase(runner, repo)
        step = read_index(repo)["steps"][0]
        assert step["deviation"] == "이 프로젝트의 필드" and "changes" not in step
        assert "이 프로젝트의 필드" in git(repo, "show", "HEAD:phases/0-mvp/index.json")
        assert not list((repo / "phases").rglob("step*-*-output.json"))


def found(*items):
    return json.dumps([{"what": what, "why": why} for what, why in items], ensure_ascii=False)


class TestReview:
    """기록을 켜면 step마다 구현한 AI와 다른 AI가 지시·docs와 실제 변경을 대조한다."""

    def test_reviewer_gets_instructions_docs_report_and_the_real_diff(self, runner, repo, record):
        record(decision())
        (repo / "old.txt").write_text("old line\n")
        git(repo, "add", "old.txt")
        git(repo, "commit", "-qm", "old")

        def act(step):
            (repo / "old.txt").write_text("new line\n")
            done(repo, 0, "로그를 뺐다. 지시와 겹쳤다.")(step)

        fake_agent(runner, act, done(repo, 1))
        prompts = fake_reviewer(runner, "[]", "[]")
        stops(runner, repo, 3)
        assert len(prompts) == 2
        first = prompts[0]
        assert "first 작업" in first and "# Rules" in first and "ADR-001: 저장소" in first
        assert "로그를 뺐다. 지시와 겹쳤다." in first
        assert "-old line" in first and "+new line" in first and "b/a.txt" in first
        assert "index.json" not in first.split("## 실제 변경")[1]
        assert not any(str(record.path) in p or "기록 파일" in p for p in prompts)
        assert "a.txt" not in prompts[1].split("## 실제 변경")[1]

    def test_unreported_change_is_kept_apart_and_does_not_redo_the_step(self, runner, repo, record):
        record(decision())
        calls = fake_agent(runner, done(repo, 0), done(repo, 1))
        fake_reviewer(runner, "찾은 것이다.\n```json\n" + found(("SQLite 대신 파일을 썼다", "주석에 권한 문제라고 적음"), ("로그를 뺐다", "")) + "\n```", "[]")
        stops(runner, repo, 3)
        assert [c[0] for c in calls] == [0, 1]
        changes = ["검토에서 발견: SQLite 대신 파일을 썼다 — 이유: 주석에 권한 문제라고 적음", "검토에서 발견: 로그를 뺐다 — 이유: 모름"]
        assert list(output_of(repo)["numbered"].values()) == changes
        assert "SQLite 대신" not in git(repo, "log", "-p", "--format=")

    BAD = [
        subprocess.TimeoutExpired("claude", 600), OSError("no claude"), ValueError("exit 1 Network error"),
        "", "달라진 점이 없습니다", "{}", "[1]", '[{"why": "x"}]', '[{"what": " "}]', '[{"what": 1}]', "null",
    ]

    @pytest.mark.parametrize("bad", BAD)
    def test_failed_review_is_tried_again(self, runner, repo, record, bad):
        record(decision())
        fake_agent(runner, done(repo, 0), done(repo, 1))
        prompts = fake_reviewer(runner, bad, "[]", "[]")
        run_phase(runner, repo)
        assert len(prompts) == 3
        assert output_of(repo)["deviations"] == ["없음"]

    @pytest.mark.parametrize("bad", BAD)
    def test_review_that_keeps_failing_leaves_an_item(self, runner, repo, record, capsys, bad):
        record(decision())
        calls = fake_agent(runner, done(repo, 0), done(repo, 1))
        prompts = fake_reviewer(runner, bad, bad, "[]")
        stops(runner, repo, 3)
        assert [c[0] for c in calls] == [0, 1] and len(prompts) == 3
        item, = output_of(repo)["numbered"].values()
        assert item.startswith("검토하지 못함")
        assert item in capsys.readouterr().out

    @pytest.mark.parametrize("commit", [False, True])
    def test_files_edited_during_the_review_are_kept_and_reviewed_again(self, runner, repo, record, commit):
        """검토하는 AI는 읽기 도구만 있으므로 검토 중에 바뀐 파일은 사용자가 고친 것이다."""
        record(decision())
        for name in ("keep.txt", "staged.txt"):
            (repo / name).write_text("old\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "keep")

        def act(step):
            (repo / "staged.txt").write_text("staged by user\n")
            git(repo, "add", "staged.txt")
            (repo / "staged.txt").write_text("not staged\n")
            done(repo, 0)(step)

        seen = []

        def edit():
            seen.append((git(repo, "diff", "--cached"), git(repo, "status", "--porcelain")))
            (repo / "a.txt").write_text("ok by user")
            (repo / "new.txt").write_text("new by user")
            (repo / "keep.txt").unlink()
            (repo / "docs" / "ADR.md").write_text(adr_doc("ADR-001: 저장소") + "사용자가 고친 내용\n")
            if commit:
                git(repo, "add", "-A")
                git(repo, "commit", "-qm", "by user")
            seen.append((git(repo, "diff", "--cached"), git(repo, "status", "--porcelain")))
            return "[]"

        def again():
            assert (git(repo, "diff", "--cached"), git(repo, "status", "--porcelain")) == seen[1]
            return "[]"

        calls = fake_agent(runner, act, done(repo, 1))
        prompts = fake_reviewer(runner, edit, again, "[]")
        run_phase(runner, repo)
        assert [c[0] for c in calls] == [0, 1] and len(prompts) == 3
        assert "staged by user" in seen[0][0] and "not staged" not in seen[0][0]
        assert (repo / "a.txt").read_text() == "ok by user" and (repo / "new.txt").read_text() == "new by user"
        assert not (repo / "keep.txt").exists() and "사용자가 고친 내용" in (repo / "docs" / "ADR.md").read_text()
        assert "+ok by user" in prompts[1] and "+new by user" in prompts[1] and "사용자가 고친 내용" in prompts[1]
        assert ("by user" in log(repo)) == commit

    @pytest.mark.parametrize("name", ["a.txt", "CLAUDE.md", "docs/ADR.md", "phases/0-mvp/step0.md"])
    def test_files_that_keep_changing_leave_an_item(self, runner, repo, record, name):
        record(decision())

        def edit():
            with (repo / name).open("a") as f:
                f.write("\nok by user\n")
            return "[]"

        calls = fake_agent(runner, done(repo, 0), done(repo, 1))
        fake_reviewer(runner, edit, edit, "[]")
        stops(runner, repo, 3)
        assert [c[0] for c in calls] == [0, 1]
        item, = output_of(repo)["numbered"].values()
        assert item.startswith("검토하지 못함") and "바뀌었다" in item
        assert (repo / name).read_text().count("ok by user") == 2

    def test_edit_that_breaks_the_ac_is_not_confirmed(self, runner, repo, record):
        """검토는 몇 분이 걸린다. 그사이 바뀐 내용은 AC도 통과한 적이 없다."""
        record(decision())

        def break_it():
            (repo / "a.txt").write_text("bad by user")
            return "[]"

        calls = fake_agent(runner, done(repo, 0), done(repo, 0), done(repo, 1))
        fake_reviewer(runner, break_it, "[]", "[]")
        run_phase(runner, repo)
        assert [c[0] for c in calls] == [0, 0, 1]
        assert "AC 실패 (exit 1)" in calls[1][1]

    @pytest.mark.parametrize("command", ["add", "diff"])
    def test_git_failure_is_not_taken_for_no_change(self, runner, repo, record, command):
        record(decision())
        fake_agent(runner, done(repo, 0), done(repo, 1))
        prompts, real, broken = fake_reviewer(runner, "[]"), subprocess.run, []

        def run(cmd, *args, **kwargs):
            # 검토용 명령만 실패시킨다. 커밋에 쓰는 git은 그대로 둔다
            if cmd[0] == "git" and command in cmd and "GIT_INDEX_FILE" in (kwargs.get("env") or {}) and len(broken) < 2:
                broken.append(cmd)
                return subprocess.CompletedProcess(cmd, 128, "", "fatal: no space left")
            return real(cmd, *args, **kwargs)

        with patch.object(ex.subprocess, "run", side_effect=run):
            stops(runner, repo, 3)
        assert len(broken) == 2 and len(prompts) == 1
        item, = output_of(repo)["numbered"].values()
        assert item.startswith("검토하지 못함") and "no space left" in item

    def test_failed_ac_is_not_reviewed(self, runner, repo, record):
        record(decision())
        fake_agent(runner, work(repo, "a.txt", "bad", deviation="없음"), done(repo, 0), done(repo, 1))
        prompts = fake_reviewer(runner, "[]", "[]")
        run_phase(runner, repo)
        assert len(prompts) == 2

    def test_not_called_when_record_is_off(self, runner, repo):
        fake_agent(runner, work(repo, "a.txt", "ok"), work(repo, "b.txt", "ok"))
        prompts = fake_reviewer(runner)
        run_phase(runner, repo)
        assert prompts == []

    def test_interrupted_review_is_done_again_on_resume(self, runner, repo, record):
        record(decision())
        fake_agent(runner, done(repo, 0, "로그를 뺐다"))
        fake_reviewer(runner, KeyboardInterrupt())
        with pytest.raises(KeyboardInterrupt):
            run_phase(runner, repo)
        calls = fake_agent(again := resume(repo), done(repo, 1))
        prompts = fake_reviewer(again, found(("색을 바꿨다", "모름")), "[]")
        stops(again, repo, 3)
        assert [c[0] for c in calls] == [1] and len(prompts) == 2
        assert list(output_of(repo)["numbered"].values()) == ["로그를 뺐다", "검토에서 발견: 색을 바꿨다 — 이유: 모름"]

    def test_rerun_asks_whether_an_unwanted_change_is_still_there(self, runner, repo, record):
        """빼기로 한 변경은 이미 커밋돼 실제 변경에 안 나오고, 보고된 점에 섞이면 검토가 다시 적지 않는다."""
        record(decision())
        fake_agent(runner, done(repo, 0, "캐시를 더했다"), done(repo, 1))
        prompts = fake_reviewer(runner, "[]", "[]")
        stops(runner, repo, 3)
        assert "앞선 실행에서" not in "".join(prompts)
        removed = results("0-mvp step 0-1: 캐시를 빼기로 했다. 비밀 사정 때문에 (사용자 확인, 2026-01-03)")
        record(decision(), removed)
        report(repo, 0, "pending")
        fake_agent(again := resume(repo), done(repo, 0))
        prompts = fake_reviewer(again, found(("캐시가 남아 있다", "")))
        stops(again, repo, 3)
        reported, earlier = prompts[0].split("## 이미 보고된 점")[1].split("## 실패한 앞선 시도")[0].split("## 앞선 실행에서 확정된 점")
        assert "캐시를 더했다" in earlier and "캐시" not in reported
        rules = prompts[0].split("## 검토 규칙")[1]
        assert "만들지 말라고" in rules and "이미 커밋돼" in rules and "파일을 열어" in rules
        assert "비밀 사정" not in prompts[0]
        assert output_of(repo)["numbered"]["0-mvp step 0-2"] == "검토에서 발견: 캐시가 남아 있다 — 이유: 모름"

    def test_unstaged_state_is_left_as_it_was(self, runner, repo, record):
        """검토 중에 죽어도 다음 시도의 git diff에 변경이 그대로 보여야 한다. 보고 내용은 git에 남기지 않는다."""
        record(decision())
        fake_agent(runner, done(repo, 0, "로그를 뺐다"))

        def check():
            assert git(repo, "diff", "--cached", "--name-only") == ""
            assert "step0" not in git(repo, "status", "--porcelain")
            assert "?? a.txt" in git(repo, "status", "--porcelain")
            raise KeyboardInterrupt

        fake_reviewer(runner, check)
        with pytest.raises(KeyboardInterrupt):
            run_phase(runner, repo)
        blobs = subprocess.run(["git", "cat-file", "--batch-all-objects", "--batch"], cwd=repo, capture_output=True).stdout
        assert b"a.txt" in blobs and "로그를 뺐다".encode() not in blobs

    def test_huge_or_undecodable_diff_is_still_reviewed(self, runner, repo, record):
        record(decision())

        def act(step):
            (repo / "big.txt").write_bytes(b"\xb0\xa1 cp949\n" + b"line\n" * ex.StepExecutor.REVIEW_DIFF_LIMIT)
            (repo / "zz.txt").write_text("last")
            done(repo, 0)(step)

        fake_agent(runner, act, done(repo, 1))
        prompts = fake_reviewer(runner, "[]", "[]")
        run_phase(runner, repo)
        assert len(prompts[0]) < ex.StepExecutor.REVIEW_DIFF_LIMIT + 10_000
        assert "zz.txt" in prompts[0] and "잘렸다" in prompts[0]

    def test_reviewer_is_a_new_read_only_claude(self, runner, repo):
        with patch.object(ex.subprocess, "run", return_value=MagicMock(returncode=0, stdout="[]", stderr="")) as run:
            assert runner._ask_reviewer("프롬프트") == "[]"
        cmd, kwargs = run.call_args.args[0], run.call_args.kwargs
        assert cmd[:2] == ["claude", "-p"] and cmd[cmd.index("--tools") + 1] == "Read,Grep,Glob"
        assert "--strict-mcp-config" in cmd and "--dangerously-skip-permissions" not in cmd
        assert kwargs["input"] == "프롬프트" and kwargs["cwd"] == str(repo) and kwargs["timeout"]

    def test_reviewer_crash_is_a_failure(self, runner):
        with patch.object(ex.subprocess, "run", return_value=MagicMock(returncode=1, stdout="[]", stderr="Network error")):
            with pytest.raises(ValueError, match="exit 1.*Network error"):
                runner._ask_reviewer("프롬프트")


class TestChangeNumbers:
    """확정된 step의 달라진 점마다 번호를 붙이고, 5-4절에 처리 결과가 없으면 다음 실행을 막는다."""

    CONFIRMED = "(사용자 확인, 2026-01-03)"

    @pytest.fixture
    def changed(self, runner, repo, record):
        """step 0이 달라진 점 두 개로 확정되고 step 1에서 멈춘 계획. 기록을 다시 쓰고 실행기를 돌려준다."""
        record(decision())
        fake_agent(runner, done(repo, 0, "파일로 저장했다. 권한이 없었다.\n- 로그를 뺐다. 겹쳤다."), lambda step: report(repo, 1, "blocked"))
        stops(runner, repo, 2)
        report(repo, 1, "pending")

        def rewrite(*entries, **kwargs):
            record(*entries, **kwargs)
            return resume(repo)
        return rewrite

    def test_each_change_gets_a_number_without_its_content_in_git(self, changed, repo):
        assert output_of(repo)["numbered"] == {
            "0-mvp step 0-1": "파일로 저장했다. 권한이 없었다.", "0-mvp step 0-2": "로그를 뺐다. 겹쳤다.",
        }
        assert read_index(repo)["steps"][0]["changes"] == [1, 1]
        assert "파일로 저장했다" not in git(repo, "log", "-p", "--format=")

    def test_every_missing_number_is_shown_with_its_content(self, changed, repo, capsys):
        runner = changed(decision())
        calls = fake_agent(runner)
        stops(runner, repo, 1)
        out = capsys.readouterr().out
        assert calls == []
        assert "0-mvp step 0-1" in out and "파일로 저장했다. 권한이 없었다." in out
        assert "0-mvp step 0-2" in out and "로그를 뺐다. 겹쳤다." in out

    def test_handled_numbers_run(self, changed, repo, capsys):
        runner = changed(
            decision(), decision("ADR-002"), results("0-mvp step 0-1: ADR-002", f"0-mvp step 0-2: 로그를 뺐다. 겹쳐서 (AI 판단, 0-mvp step 0) {self.CONFIRMED}"),
            adrs=("ADR-001: 저장소", "ADR-002: 파일 저장"),
        )
        capsys.readouterr()
        calls = fake_agent(runner, done(repo, 1))
        run_phase(runner, repo)
        assert [c[0] for c in calls] == [1]
        assert "로그를 뺐다" not in capsys.readouterr().out

    def test_unreviewed_words_inside_a_normal_change_are_fine(self, changed, repo):
        runner = changed(decision(), results(
            f"0-mvp step 0-1: 파일로 저장했다. 권한을 검토하지 못함 {self.CONFIRMED}", f"0-mvp step 0-2: 로그를 뺐다 {self.CONFIRMED}"))
        calls = fake_agent(runner, done(repo, 1))
        run_phase(runner, repo)
        assert [c[0] for c in calls] == [1]

    @pytest.mark.parametrize("result", [
        "", "[확인 필요: 사용자에게]", f"[확인 필요] {CONFIRMED}", CONFIRMED, "로그를 뺐다", "로그를 뺐다 (AI 판단, 0-mvp step 0)",
        "ADR-009", "ADR-001", "ADR-001 대신 파일을 썼다", "ADR-002와 다르게 만들었다",
    ])
    def test_result_that_does_not_count(self, changed, repo, capsys, result):
        """ADR-001은 기록을 켜기 전의 ADR이라 이 변경 때문에 새로 만든 것이 아니다."""
        runner = changed(
            "- 기록을 켜기 전 마지막 ADR: ADR-001\n\n", decision("ADR-002"),
            results(f"0-mvp step 0-1: 파일로 저장했다 {self.CONFIRMED}", f"0-mvp step 0-2: {result}"),
            adrs=("ADR-001: 저장소", "ADR-002: 파일 저장"),
        )
        capsys.readouterr()
        fake_agent(runner)
        stops(runner, repo, 1)
        out = capsys.readouterr().out
        assert "0-mvp step 0-2" in out and "0-mvp step 0-1" not in out

    def test_adr_older_than_the_change_does_not_count(self, changed, repo, capsys):
        """ADR-001은 기록을 켠 뒤에 썼지만 이 변경보다 먼저 있었다."""
        runner = changed(
            decision(), decision("ADR-002"), results("0-mvp step 0-1: ADR-001", "0-mvp step 0-2: ADR-002"),
            adrs=("ADR-001: 저장소", "ADR-002: 파일 저장"),
        )
        capsys.readouterr()
        fake_agent(runner)
        stops(runner, repo, 1)
        out = capsys.readouterr().out
        assert "0-mvp step 0-1 ADR-001" in out and "먼저" in out and "0-mvp step 0-2" not in out

    def test_adr_written_between_attempts_is_older_than_the_new_change(self, changed, repo):
        ok = results(f"0-mvp step 0-1: 저장 {self.CONFIRMED}", f"0-mvp step 0-2: 로그 {self.CONFIRMED}")
        two = ("ADR-001: 저장소", "ADR-002: 파일 저장")
        changed(decision(), decision("ADR-002"), ok, adrs=two)
        stops(resume_with(repo, done(repo, 1, "색을 바꿨다")), repo, 3)
        assert read_index(repo)["steps"][1]["changes"] == [2]

    def test_horizontal_rule_under_the_result_is_not_part_of_it(self, changed, repo):
        rest = f"\n---\n\n### 5-4. 계획과 달라진 점의 처리\n- 0-mvp step 0-2: 로그를 뺐다 {self.CONFIRMED}\n***\n\n"
        runner = changed(decision(), decision("ADR-002"), results("0-mvp step 0-1: ADR-002") + rest, adrs=("ADR-001: 저장소", "ADR-002: 파일 저장"))
        fake_agent(runner, done(repo, 1))
        run_phase(runner, repo)
        assert "completed_at" in read_index(repo)

    @pytest.mark.parametrize("replaced", [None, "ADR-002: ADR-003으로 대체됨"])
    def test_handled_change_stays_handled_after_its_adr_is_replaced(self, changed, repo, replaced):
        ok = (decision(), decision("ADR-002"), results("0-mvp step 0-1: ADR-002", f"0-mvp step 0-2: 로그를 뺐다 {self.CONFIRMED}"))
        fake_agent(runner := changed(*ok, adrs=("ADR-001: 저장소", "ADR-002: 파일 저장")), done(repo, 1))
        run_phase(runner, repo)
        adrs = ("ADR-001: 저장소", *([replaced] if replaced else []), "ADR-003: DB 저장")
        calls = fake_agent(again := changed(*ok, decision("ADR-003"), adrs=adrs))
        run_phase(again, repo)
        assert calls == []

    def test_title_of_an_adr_that_passed_as_a_result_is_still_compared(self, changed, repo, capsys):
        """병합하지 않은 다른 계획이 같은 번호를 다른 결정에 쓸 수 있다. 제목만 고친 것이면 기록의 제목을 맞추면 풀린다."""
        handled = results("0-mvp step 0-1: ADR-002", f"0-mvp step 0-2: 로그를 뺐다 {self.CONFIRMED}")
        fake_agent(runner := changed(decision(), decision("ADR-002"), handled, adrs=("ADR-001: 저장소", "ADR-002: 파일 저장")), done(repo, 1))
        run_phase(runner, repo)
        renamed = ("ADR-001: 저장소", "ADR-002: JSON 파일로 저장")
        calls = fake_agent(again := changed(decision(), decision("ADR-002"), handled, adrs=renamed))
        stops(again, repo, 3)
        assert "ADR-002 제목이 다릅니다" in capsys.readouterr().out
        run_phase(changed(decision(), decision("ADR-002", title="JSON 파일로 저장"), handled, adrs=renamed), repo)
        assert calls == []

    def test_change_handled_by_two_adrs_stays_handled(self, changed, repo):
        ok = (decision(), decision("ADR-002", title="파일"), decision("ADR-003", title="백업"),
              results("0-mvp step 0-1: ADR-002", "0-mvp step 0-1: ADR-003", f"0-mvp step 0-2: 로그를 뺐다 {self.CONFIRMED}"))
        fake_agent(runner := changed(*ok, adrs=("ADR-001: 저장소", "ADR-002: 파일", "ADR-003: 백업")), done(repo, 1))
        run_phase(runner, repo)
        calls = fake_agent(again := changed(*ok, decision("ADR-004", title="DB"), adrs=("ADR-001: 저장소", "ADR-004: DB")))
        run_phase(again, repo)
        assert calls == []

    def test_adr_removed_before_it_was_accepted_does_not_count(self, changed, repo, capsys):
        runner = changed(
            decision(), decision("ADR-003"), results("0-mvp step 0-1: ADR-002", f"0-mvp step 0-2: 로그를 뺐다 {self.CONFIRMED}"),
            adrs=("ADR-001: 저장소", "ADR-003: DB 저장"),
        )
        capsys.readouterr()
        fake_agent(runner)
        stops(runner, repo, 1)
        assert "0-mvp step 0-1 ADR-002" in capsys.readouterr().out

    FORMAT = "직접 대조한 결과: <달라진 점과 이유. 없으면 달라진 점 없음> (사용자 확인, YYYY-MM-DD)"

    @pytest.fixture
    def unreviewed(self, runner, repo, record, capsys):
        """step 0을 검토하지 못한 채 확정하고 step 1에서 멈춘 계획. 멈출 때 적는 형식을 알려 준다."""
        record(decision())
        fake_agent(runner, done(repo, 0), lambda step: report(repo, 1, "blocked"))
        fake_reviewer(runner, "", "")
        stops(runner, repo, 2)
        assert self.FORMAT in capsys.readouterr().out
        report(repo, 1, "pending")

        def rewrite(result):
            record(decision(), decision("ADR-002"), results(f"0-mvp step 0-1: {result}"), adrs=("ADR-001: 저장소", "ADR-002: 파일 저장"))
            return resume(repo)
        return rewrite

    @pytest.mark.parametrize("result", [
        f"검토하지 못함 {CONFIRMED}", f"확인했다 {CONFIRMED}", f"직접 대조한 결과: {CONFIRMED}", "직접 대조한 결과: 달라진 점 없음",
        f"직접 대조한 결과: 검토하지 못함 {CONFIRMED}", "ADR-002", "직접 대조한 결과: ADR-001", f"직접 대조한 결과: [확인 필요] {CONFIRMED}",
    ])
    def test_unreviewed_step_needs_the_result_of_comparing(self, unreviewed, repo, capsys, result):
        fake_agent(runner := unreviewed(result))
        stops(runner, repo, 1)
        out = capsys.readouterr().out
        assert "0-mvp step 0-1" in out and self.FORMAT in out

    def test_unreviewed_text_does_not_count_without_the_output_file(self, unreviewed, repo):
        runner = unreviewed(f"검토하지 못함 {self.CONFIRMED}")
        (repo / "phases" / "0-mvp" / "step0-record-output.json").unlink()
        fake_agent(runner)
        stops(runner, repo, 1)

    @pytest.mark.parametrize("result", [f"확인했다 {CONFIRMED}", "ADR-002"])
    def test_lost_output_file_still_needs_the_result_of_comparing(self, unreviewed, repo, capsys, result):
        text = (repo / "phases" / "0-mvp" / "index.json").read_text()
        assert "검토하지 못함" not in text and "답을 읽을 수 없다" not in text
        runner = unreviewed(result)
        for f in (repo / "phases" / "0-mvp").glob("step0-*output.json"):
            f.unlink()
        capsys.readouterr()
        fake_agent(runner)
        stops(runner, repo, 1)
        out = capsys.readouterr().out
        assert "0-mvp step 0-1" in out and self.FORMAT in out
        fake_agent(again := unreviewed(f"직접 대조한 결과: 달라진 점 없음 {self.CONFIRMED}"), done(repo, 1))
        run_phase(again, repo)

    def test_only_the_unreviewed_number_needs_comparing(self, changed, runner, repo, record):
        """다시 실행한 step을 검토하지 못해도, 앞서 확정한 번호는 보통의 처리 결과로 충분하다."""
        ok = [f"0-mvp step 0-1: 저장 {self.CONFIRMED}", f"0-mvp step 0-2: 로그 {self.CONFIRMED}"]
        report(repo, 0, "pending")
        again = changed(decision(), results(*ok))
        fake_agent(again, done(repo, 0, "색을 바꿨다"), done(repo, 1))
        fake_reviewer(again, "", "", "[]")
        stops(again, repo, 3)
        (repo / "phases" / "0-mvp" / "step0-record-output.json").unlink()
        ok.append(f"0-mvp step 0-3: 색 {self.CONFIRMED}")
        stops(changed(decision(), results(*ok, f"0-mvp step 0-4: 확인했다 {self.CONFIRMED}")), repo, 3)
        run_phase(changed(decision(), results(*ok, f"0-mvp step 0-4: 직접 대조한 결과: 달라진 점 없음 {self.CONFIRMED}")), repo)

    @pytest.mark.parametrize("result", [
        f"직접 대조한 결과: 달라진 점 없음 {CONFIRMED}", f"직접 대조한 결과: 로그를 뺐다. 이유는 모름 {CONFIRMED}",
        f"검토하지 못함. 직접 대조한 결과: 달라진 점 없음 {CONFIRMED}", "직접 대조한 결과: ADR-002",
    ])
    def test_compared_step_runs(self, unreviewed, repo, capsys, result):
        fake_agent(runner := unreviewed(result), done(repo, 1))
        capsys.readouterr()
        run_phase(runner, repo)
        assert self.FORMAT not in capsys.readouterr().out

    def test_adr_named_as_result_needs_its_own_answers(self, changed, repo, capsys):
        runner = changed(
            decision(), decision("ADR-002", lost=""), results("0-mvp step 0-1: ADR-002", "0-mvp step 0-2: ADR-002"),
            adrs=("ADR-001: 저장소", "ADR-002: 파일 저장"),
        )
        fake_agent(runner)
        stops(runner, repo, 1)
        assert "ADR-002 '이 선택으로 잃은 것'" in capsys.readouterr().out

    @pytest.mark.parametrize("entry", [
        results(f"0-mvp step 0-10: 뺐다 {CONFIRMED}", f"1-mvp step 0-1: 뺐다 {CONFIRMED}"),
        f"### 6-1. 다른 절\n\n- 0-mvp step 0-1: 뺐다 {CONFIRMED}\n- 0-mvp step 0-2: 뺐다 {CONFIRMED}\n\n",
    ])
    def test_other_number_or_place_does_not_count(self, changed, repo, entry):
        runner = changed(decision(), entry)
        fake_agent(runner)
        stops(runner, repo, 1)

    def test_lost_output_file_does_not_drop_the_numbers(self, changed, repo, capsys):
        (repo / "phases" / "0-mvp" / "step0-record-output.json").unlink()
        runner = changed(decision())
        fake_agent(runner)
        stops(runner, repo, 1)
        out = capsys.readouterr().out
        assert "0-mvp step 0-1" in out and "0-mvp step 0-2" in out

    def test_rerun_of_the_step_does_not_reuse_numbers(self, changed, repo):
        ok = results(f"0-mvp step 0-1: 저장 {self.CONFIRMED}", f"0-mvp step 0-2: 로그 {self.CONFIRMED}")
        report(repo, 0, "pending")
        runner = changed(decision(), ok)
        fake_agent(runner, done(repo, 0, "색을 바꿨다"), done(repo, 1))
        stops(runner, repo, 3)
        assert output_of(repo)["numbered"]["0-mvp step 0-3"] == "색을 바꿨다"
        assert len(output_of(repo)["numbered"]) == 3

    def test_confirmed_changes_are_not_handed_over_as_a_failed_attempt(self, changed, repo):
        """다시 실행한 step이 이미 번호가 붙은 것을 또 보고하면 같은 내용에 번호가 둘 생긴다."""
        ok = results(f"0-mvp step 0-1: 저장 {self.CONFIRMED}", f"0-mvp step 0-2: 로그 {self.CONFIRMED}")
        report(repo, 0, "pending")
        runner = changed(decision(), ok)
        calls = fake_agent(runner, work(repo, "a.txt", "bad", deviation="색을 바꿨다"), done(repo, 0), done(repo, 1))
        prompts = fake_reviewer(runner, "[]", "[]")
        run_phase(runner, repo)
        assert "색을 바꿨다" in calls[1][1] and "로그를 뺐다" not in calls[1][1]
        reported, earlier = prompts[0].split("## 이미 보고된 점")[1].split("## 실제 변경")[0].split("## 실패한 앞선 시도")
        assert "로그를 뺐다" in reported and "색을 바꿨다" in earlier

    def test_numbers_of_another_plan_block_too(self, changed, repo, capsys):
        d = repo / "phases" / "1-next"
        d.mkdir()
        (d / "index.json").write_text(json.dumps({"phase": "next", "steps": [{"step": 0, "name": "x", "status": "pending"}]}))
        (d / "step0.md").write_text(ac_step(0, "x", "true"))
        changed(decision(), next_plan("1-next"))
        with patch.object(ex, "ROOT", repo):
            runner = ex.StepExecutor("1-next")
        git(repo, "checkout", "-q", "-b", "feat-next")
        capsys.readouterr()
        fake_agent(runner)
        stops(runner, repo, 1)
        assert "0-mvp step 0-1" in capsys.readouterr().out

    @pytest.mark.parametrize("reported, reviewed, what", [
        ("로그를 뺐다", "[]", "로그를 뺐다"),
        ("없음", '[{"what": "로그를 뺐다"}]', "검토에서 발견: 로그를 뺐다 — 이유: 모름"),
        ("없음", "", None),
    ])
    @pytest.mark.parametrize("moment", ["before the notes", "between the files", "after the index"])
    def test_number_survives_a_crash_at_any_write(self, runner, repo, record, capsys, reported, reviewed, what, moment):
        """검토하는 AI만 찾은 것은 다시 검토하면 「이미 보고된 점」이라 또 나오지 않는다. 처음 붙인 번호가 남아야 한다."""
        record(decision())
        fake_agent(runner, done(repo, 0, reported))
        fake_reviewer(runner, reviewed, reviewed)
        real = {name: getattr(runner, name) for name in ("_save_notes", "_write_json")}

        def crash(when):
            if moment == when:
                raise KeyboardInterrupt

        def save(step_num, notes, *args):
            numbered = "numbered" in notes
            if numbered:
                crash("before the notes")
            real["_save_notes"](step_num, notes, *args)
            if numbered:
                crash("between the files")

        def write(path, data):
            real["_write_json"](path, data)
            if path.name == "index.json" and data["steps"][0].get("completed_at"):
                crash("after the index")

        runner._save_notes, runner._write_json = save, write
        with pytest.raises(KeyboardInterrupt):
            run_phase(runner, repo)
        no = "0-mvp step 0-1"
        if moment == "before the notes":
            # 아직 아무것도 남지 않았으므로 검토를 처음부터 다시 한다
            calls = fake_agent(again := resume(repo), done(repo, 1))
            fake_reviewer(again, *[reviewed] * (2 if reviewed == "" else 1), "[]")
            stops(again, repo, 3)
        else:
            capsys.readouterr()
            calls = fake_agent(again := resume(repo))
            stops(again, repo, 1)
            assert no in capsys.readouterr().out and calls == []
            record(decision(), results(f"{no}: 직접 대조한 결과: 로그를 뺐다 {self.CONFIRMED}"))
            calls = fake_agent(again := resume(repo), done(repo, 1))
            fake_reviewer(again, "[]", "[]")
            run_phase(again, repo)
        assert [c[0] for c in calls] == [1]
        (number, kept), = output_of(repo)["numbered"].items()
        assert number == no and (kept == what if what else kept.startswith("검토하지 못함"))
        assert len(read_index(repo)["steps"][0]["changes"]) == 1

    def test_half_written_notes_do_not_replace_the_old_ones(self, runner, repo, record):
        record(decision())
        runner._save_notes(0, {"attempts": ["처음"]})
        with patch.object(ex.os, "replace", side_effect=KeyboardInterrupt):
            with pytest.raises(KeyboardInterrupt):
                runner._save_notes(0, {"attempts": ["처음", "둘째"]})
        assert output_of(repo) == {"attempts": ["처음"]}
        assert "step0" not in git(repo, "status", "--porcelain")

    def test_no_trace_when_nothing_changed(self, runner, repo, record):
        record(decision())
        assert_runs(runner, repo)
        assert "changes" not in (repo / "phases" / "0-mvp" / "index.json").read_text()
        assert "numbered" not in output_of(repo)


class TestFinishGate:
    """모든 step이 확정돼도 기록이 남았으면 완료로 기록하지도 push하지도 않고 종료 코드 3으로 멈춘다."""

    ENTRY = results("0-mvp step 1-1: ADR-002")

    @pytest.fixture
    def remote(self, repo, tmp_path):
        bare = tmp_path / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        git(repo, "remote", "add", "origin", str(bare))
        return bare

    def halt(self, runner, repo, record):
        record(decision())
        (repo / "phases" / "index.json").write_text(json.dumps({"phases": [{"dir": "0-mvp", "status": "pending"}]}))
        fake_agent(runner, done(repo, 0), done(repo, 1, "파일로 저장했다. 권한이 없었다."))
        stops(runner, repo, 3)

    def test_stops_before_completion_and_push(self, runner, repo, record, remote, capsys):
        runner._auto_push = True
        self.halt(runner, repo, record)
        out = capsys.readouterr().out
        assert "구현은 끝났고 기록만 남았습니다" in out and "0-mvp step 1-1" in out
        assert "completed_at" not in read_index(repo)
        assert all(s["completed_at"] for s in read_index(repo)["steps"])
        assert json.loads((repo / "phases" / "index.json").read_text())["phases"][0]["status"] == "pending"
        assert not any("mark phase completed" in m for m in log(repo))
        assert git(remote, "branch", "--list") == ""

    def test_filled_record_completes_without_running_steps(self, runner, repo, record, remote):
        self.halt(runner, repo, record)
        record.path.write_text(record.path.read_text().replace("### 5-2.", decision("ADR-002") + self.ENTRY + "### 5-2."))
        (repo / "docs" / "ADR.md").write_text(adr_doc("ADR-001: 저장소", "ADR-002: 파일 저장"))
        again = resume(repo)
        again._auto_push = True
        calls = fake_agent(again)
        prompts = fake_reviewer(again)
        run_phase(again, repo)
        assert calls == [] and prompts == []
        assert "completed_at" in read_index(repo)
        assert "ADR-002" in git(repo, "show", "HEAD:docs/ADR.md")
        assert git(repo, "status", "--porcelain") == ""
        assert git(remote, "rev-parse", "feat-mvp") == git(repo, "rev-parse", "HEAD")

    def test_rerun_with_gaps_stops_the_same_way(self, runner, repo, record, capsys):
        self.halt(runner, repo, record)
        capsys.readouterr()
        calls = fake_agent(again := resume(repo))
        stops(again, repo, 3)
        assert calls == []
        assert "구현은 끝났고 기록만 남았습니다" in capsys.readouterr().out
        assert "completed_at" not in read_index(repo)

    def test_rerun_of_a_step_in_a_completed_plan_is_not_completed_until_recorded(self, runner, repo, record):
        record(decision())
        assert_runs(runner, repo)
        report(repo, 1, "pending")
        fake_agent(again := resume(repo), done(repo, 1, "파일로 저장했다"))
        stops(again, repo, 3)
        assert "completed_at" not in read_index(repo)

    @pytest.mark.parametrize("setting", [None, "", "other"])
    def test_setting_lost_during_the_run_does_not_skip_the_check(self, runner, repo, record, remote, tmp_path, capsys, setting):
        """켜고 시작한 실행은 시작할 때의 기록 파일로 마지막 검사를 한다."""
        record(decision())
        (tmp_path / "other.md").write_text(record.path.read_text() + results(f"0-mvp step 1-1: 저장 {TestChangeNumbers.CONFIRMED}"))

        def act(step):
            if setting is None:
                git(repo, "config", "--unset", "harness.record")
            else:
                git(repo, "config", "harness.record", setting and str(tmp_path / "other.md"))
            done(repo, 1, "파일로 저장했다")(step)

        fake_agent(runner, done(repo, 0), act)
        runner._auto_push = True
        stops(runner, repo, 3)
        assert "0-mvp step 1-1" in capsys.readouterr().out
        assert "completed_at" not in read_index(repo)
        assert git(remote, "branch", "--list") == ""

    @pytest.mark.parametrize("on", [True, False])
    def test_rerun_of_a_completed_plan_is_not_completed_in_the_top_index(self, runner, repo, record, on):
        top = repo / "phases" / "index.json"
        top.write_text(json.dumps({"phases": [{"dir": "9-x", "status": "completed", "completed_at": "t"}, {"dir": "0-mvp", "status": "pending"}]}))
        record(decision())
        if not on:
            git(repo, "config", "--unset", "harness.record")
        assert_runs(runner, repo)
        other, old = json.loads(top.read_text())["phases"]
        assert old["status"] == "completed"
        report(repo, 1, "pending")
        interrupt_in_ac(again := resume(repo), repo, done(repo, 1, "파일로 저장했다"))
        assert json.loads(top.read_text())["phases"] == [other, {"dir": "0-mvp", "status": "pending"} if on else old]
        if on:
            stops(resume(repo), repo, 3)
            assert json.loads(top.read_text())["phases"][1] == {"dir": "0-mvp", "status": "pending"}
            record.path.write_text(record.path.read_text() + results(f"0-mvp step 1-1: 저장 {TestChangeNumbers.CONFIRMED}"))
            run_phase(resume(repo), repo)
            assert json.loads(top.read_text())["phases"][1]["status"] == "completed"

    def fill(self, repo, record):
        record.path.write_text(record.path.read_text().replace("### 5-2.", results(f"0-mvp step 1-1: 파일로 저장 {TestChangeNumbers.CONFIRMED}") + "### 5-2."))

    def rerun(self, repo, *actions):
        """push까지 하도록 다시 실행하는 실행기와, 그때 돌린 AC의 목록."""
        again = resume(repo)
        again._auto_push = True
        calls, ran, real = fake_agent(again, *actions), [], again._gate
        again._gate = lambda num: ran.append(num) or real(num)
        return again, calls, ran

    @pytest.mark.parametrize("commit", [False, True])
    def test_code_broken_after_the_stop_is_not_completed(self, runner, repo, record, remote, capsys, commit):
        self.halt(runner, repo, record)
        self.fill(repo, record)
        (repo / "a.txt").write_text("bad")
        if commit:
            git(repo, "commit", "-qam", "user edit")
        for _ in range(2):
            capsys.readouterr()
            again, calls, ran = self.rerun(repo)
            stops(again, repo, 1)
            out = capsys.readouterr().out
            assert calls == [] and ran == [0, 1]
            assert "Step 0 (first): AC 실패" in out and "Step 1" not in out.split("기록할 것")[0]
            assert "completed_at" not in read_index(repo) and git(remote, "branch", "--list") == ""
            assert json.loads((repo / "phases" / "index.json").read_text())["phases"][0]["status"] == "pending"
        assert "AC 실패" in output_of(repo)["attempts"][0]
        (repo / "a.txt").write_text("ok again")
        again, calls, ran = self.rerun(repo)
        run_phase(again, repo)
        assert calls == [] and ran == [0, 1]
        assert git(remote, "show", "feat-mvp:a.txt") == "ok again"

    def test_docs_and_record_only_do_not_run_the_ac(self, runner, repo, record, remote):
        self.halt(runner, repo, record)
        self.fill(repo, record)
        (repo / "docs" / "ADR.md").write_text(adr_doc("ADR-001: 저장소") + "더 적음\n")
        (repo / "CLAUDE.md").write_text("# Rules 2")
        again, calls, ran = self.rerun(repo)
        run_phase(again, repo)
        assert calls == [] and ran == [] and "completed_at" in read_index(repo)

    @pytest.mark.parametrize("name", [".claude/hooks/guard.py", ".claude/settings.json", ".claude/settings.local.json", "scripts/execute.py"])
    @pytest.mark.parametrize("ignored", [False, True])
    def test_harness_files_changed_after_the_stop_run_the_ac(self, runner, repo, record, remote, name, ignored):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text("{}")
        self.halt(runner, repo, record)
        self.fill(repo, record)
        if ignored:
            (repo / ".git" / "info" / "exclude").write_text(f"{name}\n")
        (repo / name).write_text('{"changed": 1}')
        again, calls, ran = self.rerun(repo)
        run_phase(again, repo)
        assert calls == [] and ran == [0, 1] and "completed_at" in read_index(repo)

    def recheck(self, runner, repo, record, during):
        """멈춘 뒤 코드를 고치고 다시 실행한다. AC를 한 바퀴 돌 때마다 during(몇 번째)을 부른다."""
        self.halt(runner, repo, record)
        self.fill(repo, record)
        (repo / "new.txt").write_text("more")
        again, calls, ran = self.rerun(repo)
        real = again._run_ac

        def run_ac(ac):
            result = real(ac)
            if len(ran) % 2 == 0:
                during(len(ran) // 2)
            return result

        again._run_ac = run_ac
        return again, ran

    def test_code_changed_while_the_ac_runs_is_checked_again(self, runner, repo, record, remote, capsys):
        again, ran = self.recheck(runner, repo, record, lambda n: n == 1 and (repo / "a.txt").write_text("bad"))
        stops(again, repo, 1)
        assert ran == [0, 1, 0, 1] and "Step 0 (first): AC 실패" in capsys.readouterr().out
        assert "completed_at" not in read_index(repo) and git(remote, "branch", "--list") == ""
        (repo / "a.txt").write_text("ok")
        again, calls, ran = self.rerun(repo)
        run_phase(again, repo)
        assert ran == [0, 1]

    def test_good_edit_while_the_ac_runs_completes_after_another_round(self, runner, repo, record, remote):
        again, ran = self.recheck(runner, repo, record, lambda n: n == 1 and (repo / "a.txt").write_text("ok by user"))
        run_phase(again, repo)
        assert ran == [0, 1, 0, 1] and git(remote, "show", "feat-mvp:a.txt") == "ok by user"

    def test_ac_that_rewrites_a_tracked_file_every_time_is_not_stuck(self, runner, repo, record, remote, capsys):
        (repo / "snapshot.txt").write_text("0")
        again, ran = self.recheck(runner, repo, record, lambda n: (repo / "snapshot.txt").write_text(str(n)))
        run_phase(again, repo)
        assert "completed_at" in read_index(repo) and git(repo, "status", "--porcelain") == ""
        assert "snapshot.txt" in capsys.readouterr().out
        assert ran == [0, 1] * 3

    def test_ac_that_makes_a_new_file_every_time_tells_how_to_go_on(self, runner, repo, record, remote, capsys):
        again, ran = self.recheck(runner, repo, record, lambda n: (repo / f"run-{n}.log").write_text("x"))
        stops(again, repo, 1)
        out = capsys.readouterr().out
        assert "run-3.log" in out and ".gitignore" in out and "completed_at" not in read_index(repo)
        (repo / ".gitignore").write_text((repo / ".gitignore").read_text() + "run-*.log\n")
        again, calls, ran = self.rerun(repo)
        real = again._run_ac
        again._run_ac = lambda ac: ((repo / f"run-{len(ran)}9.log").write_text("x"), real(ac))[1]
        run_phase(again, repo)
        assert ran == [0, 1] and "completed_at" in read_index(repo)

    def test_ac_passed_once_is_not_run_again_for_the_record(self, runner, repo, record, remote):
        """고친 코드로 AC를 통과했지만 기록이 다시 모자라 멈췄으면, 그다음에는 기록만 채우면 된다."""
        self.halt(runner, repo, record)
        self.fill(repo, record)
        (repo / "new.txt").write_text("more")
        again, calls, ran = self.rerun(repo)
        real = again._recheck_acs

        def then_lose_an_answer():
            real()
            record.path.write_text(record.path.read_text().replace("30분", ""))

        again._recheck_acs = then_lose_an_answer
        stops(again, repo, 3)
        assert ran == [0, 1]
        record.path.write_text(record.path.read_text().replace("| 세는 시간 |  |", "| 세는 시간 | 30분 |"))
        again, calls, ran = self.rerun(repo)
        run_phase(again, repo)
        assert calls == [] and ran == [] and git(remote, "show", "feat-mvp:new.txt") == "more"

    def test_redoing_one_step_after_the_stop_checks_the_others(self, runner, repo, record, remote, capsys):
        """검토가 찾은 변경을 빼려고 앞 step을 다시 시키면, 그 뒤 step의 AC도 다시 본다."""
        self.halt(runner, repo, record)
        self.fill(repo, record)
        report(repo, 0, "pending")

        def act(step):
            (repo / "b.txt").unlink()
            done(repo, 0)(step)

        again, calls, ran = self.rerun(repo, act)
        stops(again, repo, 1)
        assert [c[0] for c in calls] == [0] and ran == [0, 0, 1]
        assert "Step 1 (second): AC 실패" in capsys.readouterr().out
        assert "completed_at" not in read_index(repo) and git(remote, "branch", "--list") == ""

    def test_code_changed_after_completion_is_not_compared(self, runner, repo, record, remote):
        """완료한 뒤의 변경은 다른 계획의 것일 수 있다. 한 step만 다시 시켜도 나머지 AC를 다시 돌리지 않는다."""
        self.halt(runner, repo, record)
        self.fill(repo, record)
        run_phase(self.rerun(repo)[0], repo)
        (repo / "other.txt").write_text("다음 계획")
        report(repo, 1, "pending")
        again, calls, ran = self.rerun(repo, done(repo, 1))
        run_phase(again, repo)
        assert [c[0] for c in calls] == [1] and ran == [1]

    def test_steps_confirmed_in_this_run_are_not_checked_twice(self, runner, repo, record):
        record(decision())
        ran, real = [], runner._gate
        runner._gate = lambda num: ran.append(num) or real(num)
        assert_runs(runner, repo)
        assert ran == [0, 1]

    def test_unreadable_code_state_runs_the_ac(self, runner, repo, record, remote):
        self.halt(runner, repo, record)
        self.fill(repo, record)
        again, calls, ran = self.rerun(repo)
        again._code_files = MagicMock(side_effect=ValueError("git add 실패"))
        run_phase(again, repo)
        assert calls == [] and ran == [0, 1]

    def test_off_completes_as_before(self, runner, repo):
        fake_agent(runner, work(repo, "a.txt", "ok"), work(repo, "b.txt", "ok"))
        run_phase(runner, repo)
        (repo / "a.txt").write_text("bad")
        again, calls, ran = self.rerun(repo)
        again._auto_push = False
        run_phase(again, repo)
        assert ran == [] and git(repo, "show", "HEAD:a.txt") == "bad"

    def test_answers_removed_during_the_run_are_noticed(self, runner, repo, record, capsys):
        record(decision())

        def act(step):
            record.path.write_text(record.path.read_text().replace("30분", ""))
            done(repo, 1)(step)

        fake_agent(runner, done(repo, 0), act)
        stops(runner, repo, 3)
        assert "4절 '값'" in capsys.readouterr().out


class TestProtectedFilesAreRestored:
    """바뀐 보호 파일을 실행기가 실행 시작 때 내용으로 되돌린다. git checkout은 커밋하지 않은 ADR을 지운다."""

    NEW = "\n## ADR-002: 아직 커밋하지 않은 결정\n"

    @pytest.fixture
    def uncommitted(self, repo, record):
        """커밋하지 않은 새 ADR과 새 문서가 있는 상태로 시작한다. 시작할 때의 내용을 돌려준다."""
        record(decision(), decision("ADR-002", title="아직 커밋하지 않은 결정"))
        adr, guide = repo / "docs" / "ADR.md", repo / "docs" / "GUIDE.md"
        adr.write_text(adr.read_text() + self.NEW)
        guide.write_text("커밋하지 않은 안내")
        return {f.name: f.read_text() for f in (adr, guide)}

    def spoil(self, repo):
        (repo / "docs" / "ADR.md").write_text("바뀐 내용")
        (repo / "docs" / "GUIDE.md").unlink()
        (repo / "docs" / "EXTRA.md").write_text("새 문서")

    def docs(self, repo):
        return {f.name: f.read_text() for f in (repo / "docs").iterdir()}

    def kept(self, repo, prefix="changed"):
        return sorted((repo / ".git" / "harness-protected").glob(f"{prefix}-*"))

    def test_start_contents_come_back_and_the_changed_ones_are_kept(self, runner, repo, uncommitted, capsys):
        seen = []

        def tamper(step):
            self.spoil(repo)
            done(repo, 0)(step)

        def look(step):
            seen.append(self.docs(repo))
            done(repo, 0)(step)

        calls = fake_agent(runner, tamper, look, done(repo, 1))
        run_phase(runner, repo)
        assert [c[0] for c in calls] == [0, 0, 1]
        assert "보호 파일 변경: docs/ADR.md, docs/EXTRA.md, docs/GUIDE.md" in calls[1][1]
        assert "git checkout" not in calls[1][1] and "되돌렸다" in calls[1][1]
        assert seen == [uncommitted] and self.docs(repo) == uncommitted
        [kept] = self.kept(repo)
        assert {f.name: f.read_text() for f in (kept / "docs").iterdir()} == {"ADR.md": "바뀐 내용", "EXTRA.md": "새 문서"}
        out = capsys.readouterr().out
        assert str(kept) in out.split("기록할 것")[0] and str(kept) in out.split("기록할 것")[1]
        assert str(kept) not in calls[1][1] and str(kept) in output_of(repo)["attempts"][0]
        assert self.NEW.strip() in git(repo, "show", "HEAD:docs/ADR.md")
        assert self.kept(repo, "start") == []

    @pytest.mark.parametrize("end", ["status", "blocked", "timeout", "interrupt", "commit"])
    def test_restored_however_the_attempt_ends(self, runner, repo, uncommitted, end):
        def act(step):
            self.spoil(repo)
            if end == "timeout":
                raise subprocess.TimeoutExpired("claude", 1800)
            if end == "interrupt":
                raise KeyboardInterrupt
            if end == "commit":
                git(repo, "add", "-A")
                git(repo, "commit", "-qm", "agent")
            report(repo, 0, "blocked" if end == "blocked" else "error")

        runner.MAX_RETRIES = 1
        fake_agent(runner, act)
        with pytest.raises(KeyboardInterrupt if end == "interrupt" else SystemExit):
            run_phase(runner, repo)
        assert self.docs(repo) == uncommitted and len(self.kept(repo)) == 1
        assert log(repo) == ["docs", "init"]

    def test_mode_and_bytes_come_back(self, runner, repo, uncommitted):
        hook = repo / ".claude" / "hooks" / "guard.sh"
        hook.parent.mkdir(parents=True)
        hook.write_bytes(b"\xff\r\n")
        hook.chmod(0o755)
        fake_agent(runner, lambda step: (hook.unlink(), done(repo, 0)(step)), done(repo, 0), done(repo, 1))
        run_phase(runner, repo)
        assert hook.read_bytes() == b"\xff\r\n" and os.access(hook, os.X_OK)

    def test_killed_run_leaves_the_start_contents_to_find(self, runner, repo, uncommitted, capsys):
        """kill -9로 죽으면 되돌릴 틈이 없다. 다음 실행은 ADR이 빠진 docs로 구현하지 않고, 시작할 때의 내용이 어디 있는지 알려 준다."""
        fake_agent(runner, lambda step: self.spoil(repo))
        runner._undo_agent_commits = MagicMock(side_effect=SystemExit(9))
        runner._drop_start_copy = lambda: None
        stops(runner, repo, 9)
        capsys.readouterr()
        calls = fake_agent(again := resume(repo))
        stops(again, repo, 1)
        [kept] = self.kept(repo, "interrupted")
        out = capsys.readouterr().out
        assert calls == [] and f"docs/ADR.md, docs/EXTRA.md, docs/GUIDE.md. 시작할 때의 내용: {kept}" in out
        for name, text in uncommitted.items():
            assert (kept / "docs" / name).read_text() == text
            (repo / "docs" / name).write_text(text)
        run_phase(resume_with(repo, done(repo, 0), done(repo, 1)), repo)
        assert str(kept) not in capsys.readouterr().out and self.NEW.strip() in git(repo, "show", "HEAD:docs/ADR.md")
        assert self.kept(repo, "start") == []

    @pytest.mark.parametrize("broken", ["_sync_index", "_undo_agent_commits", "_copy_protected"])
    def test_failure_before_the_restore_keeps_the_start_contents(self, runner, repo, uncommitted, capsys, broken):
        def act(step):
            self.spoil(repo)
            setattr(runner, broken, MagicMock(side_effect=OSError(28, "No space left on device")))

        fake_agent(runner, act)
        with pytest.raises(OSError):
            run_phase(runner, repo)
        capsys.readouterr()
        calls = fake_agent(again := resume(repo))
        stops(again, repo, 1)
        [kept] = self.kept(repo, "interrupted")
        assert calls == [] and f"docs/ADR.md, docs/EXTRA.md, docs/GUIDE.md. 시작할 때의 내용: {kept}" in capsys.readouterr().out
        assert {f.name: f.read_text() for f in (kept / "docs").iterdir()} == uncommitted

    def test_failure_in_the_middle_of_the_restore_keeps_the_start_contents(self, runner, repo, uncommitted):
        real, copied = ex.shutil.copy2, []

        def copy2(src, dst):
            if "start-" in str(src):
                copied.append(dst)
                raise OSError(28, "No space left on device")
            return real(src, dst)

        fake_agent(runner, lambda step: self.spoil(repo))
        with patch.object(ex.shutil, "copy2", side_effect=copy2), pytest.raises(OSError):
            run_phase(runner, repo)
        assert copied and {f.name: f.read_text() for f in (self.kept(repo, "start")[0] / "docs").iterdir()} == uncommitted

    def test_failure_while_copying_the_start_contents_leaves_no_partial_copy(self, runner, repo, uncommitted):
        """다 만들지 못한 사본을 시작할 때의 내용이라고 알리면, 그것으로 되돌리다 문서를 잃는다."""
        calls = fake_agent(runner)
        with patch.object(ex.shutil, "copy2", side_effect=OSError(28, "No space left on device")), pytest.raises(OSError):
            run_phase(runner, repo)
        assert calls == [] and self.kept(repo, "start") == []
        run_phase(resume_with(repo, done(repo, 0), done(repo, 1)), repo)

    @pytest.mark.parametrize("when", ["ac", "end"])
    def test_docs_changed_after_the_restore_do_not_stop_the_next_run(self, runner, repo, uncommitted, when):
        """AI가 끝난 뒤의 변경은 AC나 사용자의 것이다. 되돌리지 못한 것으로 보고 다음 실행을 멈추면 안 된다."""
        real = {"ac": runner._run_ac, "end": runner._finalize}[when]

        def edit(*args):
            (repo / "docs" / "GUIDE.md").write_text("나중에 고침")
            return real(*args)

        setattr(runner, {"ac": "_run_ac", "end": "_finalize"}[when], edit)
        runner.REVIEW_TRIES = 1
        fake_agent(runner, done(repo, 0), done(repo, 1), done(repo, 1))
        run_phase(runner, repo)
        assert self.kept(repo, "start") == []
        run_phase(resume_with(repo), repo)

    def test_lost_adr_is_told_before_the_record_check_blames_the_record(self, runner, repo, uncommitted, record, capsys):
        """5-4절에 적은 ADR이 강제 종료로 사라졌으면, 기록이 틀렸다고 하기 전에 사본을 알려 준다."""
        fake_agent(runner, lambda step: self.spoil(repo))
        runner._undo_agent_commits = MagicMock(side_effect=SystemExit(9))
        runner._drop_start_copy = lambda: None
        stops(runner, repo, 9)
        record.path.write_text(record.path.read_text().replace("30분", ""))
        capsys.readouterr()
        stops(resume(repo), repo, 1)
        out = capsys.readouterr().out
        assert str(self.kept(repo, "interrupted")[0]) in out and "기록 검사" not in out

    def test_killed_run_then_turned_off_is_still_told(self, runner, repo, uncommitted, capsys):
        fake_agent(runner, lambda step: self.spoil(repo))
        runner._undo_agent_commits = MagicMock(side_effect=SystemExit(9))
        runner._drop_start_copy = lambda: None
        stops(runner, repo, 9)
        git(repo, "config", "--unset", "harness.record")
        capsys.readouterr()
        stops(resume(repo), repo, 1)
        assert str(self.kept(repo, "interrupted")[0]) in capsys.readouterr().out

    def test_killed_run_without_changes_is_silent(self, runner, repo, uncommitted, capsys):
        fake_agent(runner, MagicMock(side_effect=SystemExit(9)))
        runner._drop_start_copy = lambda: None
        stops(runner, repo, 9)
        assert len(self.kept(repo, "start")) == 1
        capsys.readouterr()
        run_phase(resume_with(repo, done(repo, 0), done(repo, 1)), repo)
        assert list((repo / ".git" / "harness-protected").iterdir()) == []
        assert "harness-protected" not in capsys.readouterr().out

    def test_edit_during_the_review_becomes_the_new_start(self, runner, repo, uncommitted):
        """검토 중에 사용자가 고친 문서는 그대로 두고, 그 뒤의 step이 바꾸면 그 내용으로 되돌린다."""
        def edit():
            (repo / "docs" / "GUIDE.md").write_text("검토 중에 고침")
            return "[]"

        def tamper(step):
            self.spoil(repo)
            done(repo, 1)(step)

        fake_agent(runner, done(repo, 0), tamper, done(repo, 1))
        fake_reviewer(runner, edit, "[]", "[]")
        run_phase(runner, repo)
        assert self.docs(repo) == {**uncommitted, "GUIDE.md": "검토 중에 고침"}

    @pytest.fixture
    def off(self, repo):
        """기록을 켠 적이 없고, 커밋한 ADR에 커밋하지 않은 ADR을 더한 상태로 시작한다. 시작할 때의 내용을 돌려준다."""
        adr, guide = repo / "docs" / "ADR.md", repo / "docs" / "GUIDE.md"
        adr.parent.mkdir()
        adr.write_text(adr_doc("ADR-001: 저장소"))
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "docs")
        adr.write_text(adr.read_text() + self.NEW)
        guide.write_text("커밋하지 않은 안내")
        return {f.name: f.read_text() for f in (adr, guide)}

    def test_off_keeps_uncommitted_docs_from_an_obedient_agent(self, runner, repo, off, capsys):
        """프롬프트가 git checkout을 시키면 그대로 따르는 AI가 커밋하지 않은 ADR을 지운다."""
        seen = []

        def tamper(step):
            self.spoil(repo)
            work(repo, "a.txt", "ok")(step)

        def obey(step):
            if "git checkout" in calls[-1][1]:
                git(repo, "checkout", "--", "docs/ADR.md")
            seen.append(self.docs(repo))
            work(repo, "a.txt", "ok")(step)

        calls = fake_agent(runner, tamper, obey, work(repo, "b.txt", "ok"))
        run_phase(runner, repo)
        assert seen == [off] and self.docs(repo) == off
        [kept] = self.kept(repo)
        assert {f.name: f.read_text() for f in (kept / "docs").iterdir()} == {"ADR.md": "바뀐 내용", "EXTRA.md": "새 문서"}
        assert str(kept) in capsys.readouterr().out and self.kept(repo, "start") == []
        assert self.NEW.strip() in git(repo, "show", "HEAD:docs/ADR.md")

    @pytest.mark.parametrize("end", ["status", "blocked", "timeout", "interrupt"])
    def test_off_restores_however_the_attempt_ends(self, runner, repo, off, end):
        def act(step):
            self.spoil(repo)
            if end == "timeout":
                raise subprocess.TimeoutExpired("claude", 1800)
            if end == "interrupt":
                raise KeyboardInterrupt
            report(repo, 0, "blocked" if end == "blocked" else "error")

        runner.MAX_RETRIES = 1
        fake_agent(runner, act)
        with pytest.raises(KeyboardInterrupt if end == "interrupt" else SystemExit):
            run_phase(runner, repo)
        assert self.docs(repo) == off and len(self.kept(repo)) == 1

    def test_off_killed_run_is_told_once(self, runner, repo, off, capsys):
        fake_agent(runner, lambda step: self.spoil(repo))
        runner._undo_agent_commits = MagicMock(side_effect=SystemExit(9))
        runner._drop_start_copy = lambda: None
        stops(runner, repo, 9)
        capsys.readouterr()
        stops(resume(repo), repo, 1)
        [kept] = self.kept(repo, "interrupted")
        assert str(kept) in capsys.readouterr().out
        assert {f.name: f.read_text() for f in (kept / "docs").iterdir()} == off
        run_phase(resume_with(repo, work(repo, "a.txt", "ok"), work(repo, "b.txt", "ok")), repo)

    def test_off_run_without_changes_leaves_nothing(self, runner, repo, off):
        fake_agent(runner, work(repo, "a.txt", "ok"), work(repo, "b.txt", "ok"))
        run_phase(runner, repo)
        assert self.docs(repo) == off and list((repo / ".git" / "harness-protected").iterdir()) == []
