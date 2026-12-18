#!/usr/bin/env python3
"""
Harness Step Executor — phase 내 step을 순차 실행하고 자가 교정한다.

Usage:
    python3 scripts/execute.py <phase-dir> [--push]
"""

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import types
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent

# AC는 hook을 거치지 않고 실행되므로 Bash 가드와 같은 기준으로 미리 검사한다.
sys.path.insert(0, str(ROOT / ".claude" / "hooks"))
from bash_guard import find_danger  # noqa: E402

AC_HEADER = re.compile(r"^##\s+Acceptance Criteria\s*$")
SECTION_END = re.compile(r"^#{1,2}\s")
FENCE = re.compile(r"^\s*(`{3,})\s*(\S*)")

# 기록 파일의 칸: 맨 앞 칸에서 시작하는 `- ★ 이름: 내용`. 다음 칸이 나올 때까지가 내용이다.
RECORD_FIELD = re.compile(r"^- [★◇ ]*([^:\[\n]+):(.*?)(?=^- [★◇ ]*[^:\[\n]+:|\Z)", re.M | re.S)
HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)


@contextlib.contextmanager
def progress_indicator(label: str):
    """터미널 진행 표시기. with 문으로 사용하며 .elapsed 로 경과 시간을 읽는다.
    stderr가 터미널이 아니면(로그 파일, Claude의 Bash 도구) 프레임이 글자로 쌓이므로 그리지 않는다."""
    frames = "◐◓◑◒"
    stop = threading.Event()
    t0 = time.monotonic()
    animate = sys.stderr.isatty()

    def _animate():
        idx = 0
        while not stop.wait(0.12):
            sec = int(time.monotonic() - t0)
            sys.stderr.write(f"\r{frames[idx % len(frames)]} {label} [{sec}s]")
            sys.stderr.flush()
            idx += 1
        sys.stderr.write("\r" + " " * (len(label) + 20) + "\r")
        sys.stderr.flush()

    th = threading.Thread(target=_animate, daemon=True)
    if animate:
        th.start()
    info = types.SimpleNamespace(elapsed=0.0)
    try:
        yield info
    finally:
        stop.set()
        if animate:
            th.join()
        info.elapsed = time.monotonic() - t0


class StepExecutor:
    """Phase 디렉토리 안의 step들을 순차 실행하는 하네스."""

    MAX_RETRIES = 3
    AC_TIMEOUT = 600
    AGENT_FIELDS = ("status", "summary", "error_message", "blocked_reason")
    # 에이전트가 바꾸면 안 되는 경로. 이 phase의 step 파일도 함께 지킨다.
    PROTECTED = (".claude/hooks", ".claude/settings.json", ".claude/settings.local.json",
                 "scripts/execute.py", "CLAUDE.md", "docs")
    FEAT_MSG = "feat({phase}): step {num} — {name}"
    CHORE_MSG = "chore({phase}): step {num} output"
    # 기록 파일에서 검사하는 칸. (절 번호, 칸 이름의 앞부분)
    RECORD_FACTS = (("2", "이 서비스나 조직은"), ("2", "그때 이 문제가 왜 중요했나"),
                    ("2", "어떤 의문에서 시작했나"), ("3", "발견 경로"))
    RECORD_PRIORITY = ("겨룬 과제", "결정 기준", "그 결정을 내가 했는지")
    RECORD_NEXT_PLAN = ("지난번에 만든 것을", "문제가 해결됐는지", "이번에 대상을 넓히나")
    RECORD_DECISION = ("버린 후보", "판단 기준", "이 선택으로 잃은 것", "결정한 사람")
    # 기록을 켰을 때 stepN-output.json에 쌓는 키. Claude를 다시 불러도 남긴다.
    RECORD_KEYS = ("attempts", "deviations")
    TZ = timezone(timedelta(hours=9))

    def __init__(self, phase_dir_name: str, *, auto_push: bool = False):
        self._root = str(ROOT)
        self._phases_dir = ROOT / "phases"
        self._phase_dir = self._phases_dir / phase_dir_name
        self._phase_dir_name = phase_dir_name
        self._top_index_file = self._phases_dir / "index.json"
        self._auto_push = auto_push
        self._record: Optional[Path] = None  # 기록을 켰을 때만 _check_record가 채운다

        if not self._phase_dir.is_dir():
            print(f"ERROR: {self._phase_dir} not found")
            sys.exit(1)

        self._index_file = self._phase_dir / "index.json"
        if not self._index_file.exists():
            print(f"ERROR: {self._index_file} not found")
            sys.exit(1)

        idx = self._read_json(self._index_file)
        self._project = idx.get("project", "project")
        self._phase_name = idx.get("phase", phase_dir_name)
        self._total = len(idx["steps"])

    def run(self):
        self._print_header()
        self._check_tools()
        self._check_blockers()
        self._checkout_branch()
        self._check_record()
        guardrails = self._load_guardrails()
        self._load_acs()
        self._freeze_protected()
        self._ensure_created_at()
        try:
            self._execute_all_steps(guardrails)
            self._finalize()
        finally:
            self._remind_record()

    # --- timestamps ---

    def _stamp(self) -> str:
        return datetime.now(self.TZ).strftime("%Y-%m-%dT%H:%M:%S%z")

    # --- JSON I/O ---

    @staticmethod
    def _read_json(p: Path) -> dict:
        return json.loads(p.read_text(encoding="utf-8"))

    @staticmethod
    def _write_json(p: Path, data: dict):
        p.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    # --- git ---

    def _run_git(self, *args) -> subprocess.CompletedProcess:
        cmd = ["git"] + list(args)
        return subprocess.run(cmd, cwd=self._root, capture_output=True, text=True)

    def _checkout_branch(self):
        branch = f"feat-{self._phase_name}"

        r = self._run_git("rev-parse", "--abbrev-ref", "HEAD")
        if r.returncode != 0:
            print(f"  ERROR: git을 사용할 수 없거나 git repo가 아닙니다.")
            print(f"  {r.stderr.strip()}")
            sys.exit(1)

        if r.stdout.strip() == branch:
            return

        r = self._run_git("rev-parse", "--verify", branch)
        r = self._run_git("checkout", branch) if r.returncode == 0 else self._run_git("checkout", "-b", branch)

        if r.returncode != 0:
            print(f"  ERROR: 브랜치 '{branch}' checkout 실패.")
            print(f"  {r.stderr.strip()}")
            print(f"  Hint: 변경사항을 stash하거나 commit한 후 다시 시도하세요.")
            sys.exit(1)

        print(f"  Branch: {branch}")

    def _head(self) -> str:
        return self._run_git("rev-parse", "HEAD").stdout.strip()

    def _undo_agent_commits(self, head: str):
        """에이전트가 만든 커밋을 되돌린다. 변경 내용은 working tree에 남고, 판정은 게이트가 한다."""
        if self._head() != head:
            self._run_git("reset", "--soft", head)
            print(f"  WARN: 에이전트가 커밋해서 reset --soft {head[:7]}로 되돌렸습니다. 변경 내용은 working tree에 남아 있습니다.")

    def _commit_step(self, step_num: int, step_name: str):
        output_rel = f"phases/{self._phase_dir_name}/step{step_num}-output.json"
        index_rel = f"phases/{self._phase_dir_name}/index.json"

        self._run_git("add", "-A")
        self._run_git("reset", "HEAD", "--", output_rel)
        self._run_git("reset", "HEAD", "--", index_rel)

        if self._run_git("diff", "--cached", "--quiet").returncode != 0:
            msg = self.FEAT_MSG.format(phase=self._phase_name, num=step_num, name=step_name)
            r = self._run_git("commit", "-m", msg)
            if r.returncode == 0:
                print(f"  Commit: {msg}")
            else:
                print(f"  WARN: 코드 커밋 실패: {r.stderr.strip()}")

        self._run_git("add", "-A")
        if self._run_git("diff", "--cached", "--quiet").returncode != 0:
            msg = self.CHORE_MSG.format(phase=self._phase_name, num=step_num)
            r = self._run_git("commit", "-m", msg)
            if r.returncode != 0:
                print(f"  WARN: housekeeping 커밋 실패: {r.stderr.strip()}")

    # --- top-level index ---

    def _update_top_index(self, status: str):
        if not self._top_index_file.exists():
            return
        top = self._read_json(self._top_index_file)
        ts = self._stamp()
        for phase in top.get("phases", []):
            if phase.get("dir") == self._phase_dir_name:
                phase["status"] = status
                ts_key = {"completed": "completed_at", "error": "failed_at", "blocked": "blocked_at"}.get(status)
                if ts_key:
                    phase[ts_key] = ts
                break
        self._write_json(self._top_index_file, top)

    # --- 기록 (git config harness.record를 설정한 저장소에서만) ---

    def _check_record(self):
        """기록 파일에 빠진 답이 있으면 모두 보여 주고 실행하지 않는다.
        키가 없을 때만 꺼진 것으로 본다. 값이 비었거나 읽지 못하면 막는다."""
        r = self._run_git("config", "--local", "--get", "harness.record")
        if r.returncode == 1:
            return
        value = r.stdout.strip()
        path = Path(value)
        if r.returncode != 0:
            errors = [f"git config harness.record를 읽지 못했습니다: {r.stderr.strip()}"]
        elif not path.is_absolute():
            errors = [f"git config harness.record의 값이 절대 경로가 아닙니다: '{value}'"]
        elif self._inside_repo(path):
            errors = [f"기록 파일이 이 저장소 안에 있습니다. 저장소 밖으로 옮기세요: {path}"]
        else:
            errors = self._exposed_outputs([s["step"] for s in self._read_json(self._index_file)["steps"]])
            try:
                errors += self._record_errors(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                errors.append(f"기록을 읽지 못했습니다: {e}")

        if errors:
            print("\n  ERROR: 기록 검사를 통과하지 못해 실행하지 않습니다.")
            for e in errors:
                print(f"    - {e}")
            print("  대화에 없는 답은 사용자에게 묻는다. 지어내지 않는다.")
            sys.exit(1)
        self._record = path

    def _inside_repo(self, path: Path) -> bool:
        """대소문자만 다른 경로와 심볼릭 링크도 잡도록 문자열이 아니라 samefile로 견준다.
        같은 저장소의 다른 worktree도 저장소 안이다."""
        listed = self._run_git("worktree", "list", "--porcelain").stdout.splitlines()
        roots = [Path(self._root)] + [Path(line[len("worktree "):]) for line in listed if line.startswith("worktree ")]
        parents = {*Path(os.path.normpath(path)).parents, *path.resolve().parents}
        return any(p.samefile(r) for r in roots if r.exists() for p in parents if p.exists())

    def _exposed_outputs(self, step_nums: list) -> list:
        """커밋될 수 있는 stepN-output.json. 실패와 달라진 점의 이유가 들어가므로 공개되면 안 된다.
        check-ignore는 ignore 규칙이 있어도 이미 추적 중인 파일이면 무시된 것으로 치지 않는다."""
        paths = [f"phases/{self._phase_dir_name}/step{n}-output.json" for n in step_nums]
        return [
            f"{p}이 커밋될 수 있습니다. .gitignore에 'phases/**/step*-output.json'을 넣고, "
            f"이미 추적 중이면 git rm --cached로 추적을 풉니다"
            for p in paths if self._run_git("check-ignore", "-q", "--", p).returncode != 0
        ]

    def _record_errors(self, text: str) -> list:
        """1~4절의 시작 전 사실, 5-2절의 우선순위, 5-3절의 새 계획, ADR마다 5-1절의 같은 번호 칸을 검사한다."""
        text = HTML_COMMENT.sub("", text)
        sections = dict(re.findall(r"^## (\d+)\.[^\n]*\n(.*?)(?=^#{1,2} |\Z)", text, re.M | re.S))

        crew = re.search(r"^\|[★◇ ]*팀 인원과 역할[^|\n]*\|([^|\n]*)", sections.get("1", ""), re.M)
        facts = [("1절 '팀 인원과 역할'", self._answer_problem(crew.group(1) if crew else ""))]
        facts += [(f"{num}절 '{name}'", self._answer_problem(self._record_field(sections.get(num, ""), name)))
                  for num, name in self.RECORD_FACTS]
        facts.append(("4절 '값'", self._baseline_problem(sections.get("4", ""))))
        errors = [f"{where}: {problem}" for where, problem in facts if problem]

        orders = re.findall(r"^### 5-2\.(.*?)(?=^#{1,3} |\Z)", text, re.M | re.S)
        errors += [f"5-2절 {p}" for p in self._entry_problems(orders, self.RECORD_PRIORITY)]
        errors += [f"5-3절 {self._phase_dir.name} {p}" for p in self._next_plan_problems(text)]

        before = re.search(r"^- 기록을 켜기 전 마지막 ADR:[ \t]*ADR-(\d+)", sections.get("5", ""), re.M)
        entries = re.findall(r"^### 5-1\. 방법을 고른 일:[ \t]*ADR-(\d+)(.*?)(?=^#{1,3} |\Z)", text, re.M | re.S)
        for num in self._adr_numbers():
            if before and num <= int(before.group(1)):
                continue
            bodies = [body for n, body in entries if int(n) == num]
            problems = [p for body in bodies for p in self._decision_problems(body)]
            if not bodies:
                problems = [f"기록이 없습니다. 5-1절에 '### 5-1. 방법을 고른 일: ADR-{num:03d} <제목>'으로 적습니다"]
            errors += [f"ADR-{num:03d} {p}" for p in problems]
        return errors

    def _next_plan_problems(self, text: str) -> list:
        """앞서 실행한 계획이 있으면 새 계획의 첫 실행 전에 5-3절의 답을 본다.
        계획 하나는 phases/ 아래 폴더 하나이고, 한 번이라도 실행했으면 index.json에 created_at이 있다."""
        ran = [p for p in self._phases_dir.glob("*/index.json") if "created_at" in self._read_json(p)]
        if not ran or self._index_file in ran:
            return []
        heading = f"### 5-3. 새 계획을 시작한 일: {self._phase_dir.name}"
        bodies = re.findall(rf"^{re.escape(heading)}(?!\S)(.*?)(?=^#{{1,3}} |\Z)", text, re.M | re.S)
        if not bodies:
            return [f"기록이 없습니다. '{heading} (<날짜>)'로 적습니다"]
        return self._entry_problems(bodies, self.RECORD_NEXT_PLAN)

    def _entry_problems(self, bodies: list, names: tuple) -> list:
        """names 칸의 빠진 답. 여러 건이면 가장 많이 채운 한 건만 본다."""
        problems = []
        for body in bodies or [""]:
            answers = [(name, self._answer_problem(self._record_field(body, name))) for name in names]
            problems.append([f"'{name}': {problem}" for name, problem in answers if problem])
        return min(problems, key=len)

    def _adr_numbers(self) -> list:
        """docs/ADR.md의 ADR 번호. 주석 안의 것과 제목을 채우지 않은 템플릿 예시는 뺀다."""
        adr_md = Path(self._root) / "docs" / "ADR.md"
        if not adr_md.exists():
            return []
        text = HTML_COMMENT.sub("", adr_md.read_text(encoding="utf-8"))
        headings = re.findall(r"^#+[ \t]+ADR-(\d+)[: \t]*(.*)$", text, re.M)
        return sorted({int(n) for n, title in headings if not title.startswith(("[결정 제목]", "{결정 사항"))})

    def _decision_problems(self, body: str) -> list:
        """결정 한 건의 빠진 답. 큰 결정은 네 칸을 모두 보고, 나머지는 사용자가 확인했다는 표시만 본다."""
        big = self._record_field(body, "큰 결정")
        words = re.findall(r"\w+", self._without_sources(big))
        if "[확인 필요" in big or words[:1] not in (["예"], ["아니요"]) or {"예", "아니요"} <= set(words):
            return ["'큰 결정': 예 또는 아니요로 적지 않았습니다"]
        if words[0] == "아니요":
            return [] if self._has_source(big, "확인") else ["'큰 결정': (사용자 확인, YYYY-MM-DD) 표시가 없습니다"]

        problems, fields = [], RECORD_FIELD.findall(body)
        for name in self.RECORD_DECISION:
            # 후보마다 한 줄씩 적으면 같은 이름으로 시작하는 칸이 여럿이다. 모두 본다
            same = [(label.strip(), value) for label, value in fields if label.startswith(name)] or [(name, "")]
            for i, (label, value) in enumerate(same):
                problem = self._answer_problem(value)
                if problem is None and not self._has_source(value, "말"):
                    problem = "(사용자 말, YYYY-MM-DD) 출처가 없습니다"
                if problem:
                    problems.append(f"'{label if i else name}': {problem}")
        # 들여쓰지 않은 `- 후보: …` 줄은 앞 칸의 내용이 아니라 다른 칸으로 읽히므로 따로 본다
        known = (*self.RECORD_DECISION, "고른 것", "나중에 보니 맞았나")
        problems += [f"'{name}': {self._answer_problem(value)}" for name, value in fields
                     if "[확인 필요" in value and not name.startswith(known)]
        return problems

    def _baseline_problem(self, section: str) -> Optional[str]:
        """4절: 표의 모든 지표에 값이 있거나, 표 대신 쓴 문장이 있어야 한다. 재지 않았다는 답도 답이다."""
        rows = re.findall(r"^\|([^|\n]*)\|([^|\n]*)", section, re.M)[2:]  # 머리글과 구분선을 뺀다
        values = [value for name, value in rows if re.search(r"\w", name + value)]
        prose = re.sub(r"^[|>].*$", "", section, flags=re.M)
        return next(filter(None, map(self._answer_problem, values or [prose])), None)

    @staticmethod
    def _record_field(body: str, name: str) -> str:
        return next((value for label, value in RECORD_FIELD.findall(body) if label.startswith(name)), "")

    @staticmethod
    def _without_sources(value: str) -> str:
        """괄호 안의 출처를 뺀 내용. `(docs/ADR.md#대안(1))`처럼 겹친 괄호도 안쪽부터 지운다."""
        found = 1
        while found:
            value, found = re.subn(r"\([^()]*\)", "", value)
        return value

    @classmethod
    def _answer_problem(cls, value: str) -> Optional[str]:
        """답이면 None. 괄호 안의 출처는 내용으로 세지 않는다."""
        if "[확인 필요" in value:
            return "[확인 필요]가 남아 있습니다"
        if not re.search(r"\w", cls._without_sources(value)):
            return "답이 없습니다"
        return None

    @staticmethod
    def _has_source(value: str, kind: str) -> bool:
        return re.search(rf"\(사용자 {kind}, *\d{{4}}-\d{{2}}-\d{{2}}[^()]*\)", value) is not None

    def _remind_record(self):
        """실행이 끝나거나 멈추면 지금 적을 절을 띄운다. 나중에는 되살리기 어렵다."""
        if not self._record:
            return
        print(f"\n  기록할 것 → {self._record}")
        print(f"    - 6절 막힌 일: 재시도·실패·blocked의 이유. phases/{self._phase_dir_name}/step*-output.json의 attempts")
        print(f"    - 8절 실험과 측정")
        print(f"    - 9절 AI를 쓴 일")
        print(f"    - 14절 결과")
        print(f"    - 15절 배운 점")
        deviations = self._deviation_lines()
        if deviations:
            print(f"    - 계획과 달라진 점. step의 AI가 적은 판단이며 사용자가 정한 것이 아니다")
            for line in deviations:
                print(f"        {line}")
        print(f"  다시 실행하기 전에 적는다. 파일과 대화에 없는 것만 사용자에게 묻고, 이유를 지어내지 않는다.")

    def _deviation_lines(self) -> list:
        """`없음`이 아닌 달라진 점을 step별로 모은다. 확정된 step의 마지막 보고가 아니면 앞선 시도라고 적는다."""
        lines = []
        for s in self._read_json(self._index_file)["steps"]:
            reports = self._read_notes(s["step"]).get("deviations", [])
            for i, text in enumerate(reports, 1):
                if text.strip(" .") != "없음":
                    final = self._confirmed(s) and i == len(reports)
                    label = f"Step {s['step']} ({s['name']})" + ("" if final else ", 앞선 시도")
                    lines.append(f"{label}: {' '.join(text.split())}")
        return list(dict.fromkeys(lines))

    def _earlier_deviations(self, step_num: int) -> str:
        """앞선 시도가 적은 달라진 점을 다음 시도의 프롬프트에 넘긴다. 새 세션은 그 이유를 모른다."""
        reports = self._read_notes(step_num).get("deviations", []) if self._record else []
        changed = [f"- {text}" for text in reports if text.strip(" .") != "없음"]
        if not changed:
            return ""
        return "\n\n이전 시도가 적은 달라진 점이다. 지금 코드에도 해당하면 이번 deviation에 합쳐 적어라.\n" + "\n".join(changed)

    # --- guardrails & context ---

    def _load_guardrails(self) -> str:
        sections = []
        claude_md = ROOT / "CLAUDE.md"
        if claude_md.exists():
            sections.append(f"## 프로젝트 규칙 (CLAUDE.md)\n\n{claude_md.read_text()}")
        docs_dir = ROOT / "docs"
        if docs_dir.is_dir():
            for doc in sorted(docs_dir.glob("*.md")):
                sections.append(f"## {doc.stem}\n\n{doc.read_text()}")
        return "\n\n---\n\n".join(sections) if sections else ""

    @staticmethod
    def _build_step_context(index: dict) -> str:
        lines = [
            f"- Step {s['step']} ({s['name']}): {s['summary']}"
            for s in index["steps"]
            if s["status"] == "completed" and s.get("summary")
        ]
        if not lines:
            return ""
        return "## 이전 Step 산출물\n\n" + "\n".join(lines) + "\n\n"

    def _build_preamble(self, guardrails: str, step_context: str,
                        prev_error: Optional[str] = None) -> str:
        retry_section = ""
        if prev_error:
            retry_section = (
                f"\n## ⚠ 이전 시도 실패 — 아래 에러를 반드시 참고하여 수정하라\n\n"
                f"이전 시도의 변경은 커밋되지 않은 채 working tree에 남아 있다. "
                f"`git status`와 `git diff`로 확인하고 이어서 고쳐라.\n\n"
                f"{prev_error}\n\n---\n\n"
            )
        deviation_rule = ""
        if self._record:
            deviation_rule = (
                f"   - completed로 보고할 때는 \"deviation\" 필드도 적는다: 이 step의 지시나 docs와 다르게 만든 점, "
                f"구현하다 발견한 것, 그렇게 한 이유. 다른 것이 없으면 \"없음\"이라고 적는다. "
                f"비어 있으면 실행기가 완료로 확정하지 않는다.\n"
            )
        return (
            f"당신은 {self._project} 프로젝트의 개발자입니다. 아래 step을 수행하세요.\n\n"
            f"{guardrails}\n\n---\n\n"
            f"{step_context}{retry_section}"
            f"## 작업 규칙\n\n"
            f"1. 이전 step에서 작성된 코드를 확인하고 일관성을 유지하라.\n"
            f"2. 이 step에 명시된 작업만 수행하라. 추가 기능이나 파일을 만들지 마라. 테스트 파일은 예외다.\n"
            f"3. 기존 테스트를 깨뜨리지 마라. 통과시키려고 기존 테스트의 기대값을 바꾸거나 테스트를 지우지 마라. "
            f"이 step의 작업 때문에 꼭 바꿔야 하면 summary에 이유를 적어라. 테스트는 동작을 검증하는 수단이다. "
            f"특정 입력에만 맞춘 하드코딩이 아니라 일반적인 로직을 구현하라.\n"
            f"4. AC(Acceptance Criteria) 검증을 직접 실행하라.\n"
            f"5. /phases/{self._phase_dir_name}/index.json의 해당 step status를 업데이트하라:\n"
            f"   - AC 통과 → \"completed\" + \"summary\" 필드에 이 step의 산출물을 한 줄로 요약. "
            f"completed를 기록하면 실행기가 AC로 다시 검증한다.\n"
            f"{deviation_rule}"
            f"   - AC를 통과시키지 못함 → \"error\" + \"error_message\"에 구체적인 원인 기록\n"
            f"   - 사용자 개입이 필요한 경우 (API 키, 인증, 수동 설정 등) → \"blocked\" + \"blocked_reason\" 기록 후 즉시 중단\n"
            f"6. 커밋하지 마라. 실행기가 검증한 뒤 커밋한다.\n"
            f"7. 하네스 파일(.claude/, scripts/execute.py), docs/, CLAUDE.md, step 파일을 수정하지 마라. "
            f"바뀌면 실행기가 이 시도를 실패로 처리한다. 다른 step의 상태도 수정하지 마라.\n\n---\n\n"
        )

    # --- Claude 호출 ---

    def _invoke_claude(self, step: dict, preamble: str) -> dict:
        step_num, step_name = step["step"], step["name"]
        step_file = self._phase_dir / f"step{step_num}.md"

        if not step_file.exists():
            print(f"  ERROR: {step_file} not found")
            sys.exit(1)

        kept = self._read_notes(step_num) if self._record else {}
        prompt = preamble + step_file.read_text()
        result = subprocess.run(
            ["claude", "-p", "--dangerously-skip-permissions", "--output-format", "json", prompt],
            cwd=self._root, capture_output=True, text=True, timeout=1800,
        )

        if result.returncode != 0:
            print(f"\n  WARN: Claude가 비정상 종료됨 (code {result.returncode})")
            if result.stderr:
                print(f"  stderr: {result.stderr[:500]}")

        output = {
            "step": step_num, "name": step_name,
            "exitCode": result.returncode,
            "stdout": result.stdout, "stderr": result.stderr,
        }
        output.update(kept)
        out_path = self._phase_dir / f"step{step_num}-output.json"
        with open(out_path, "w") as f:
            json.dump(output, f, indent=2, ensure_ascii=False)

        return output

    def _read_output(self, step_num: int) -> dict:
        try:
            return self._read_json(self._phase_dir / f"step{step_num}-output.json")
        except (OSError, ValueError):
            return {"step": step_num}

    def _read_notes(self, step_num: int) -> dict:
        """stepN-output.json에서 기록용 키만 꺼낸다."""
        output = self._read_output(step_num)
        return {k: output[k] for k in self.RECORD_KEYS if k in output} if isinstance(output, dict) else {}

    def _crash_note(self, step_num: int) -> str:
        """Claude가 비정상 종료했으면 종료 코드와 오류 출력. 다음 호출이 출력 파일을 덮어쓰기 전에 attempts에 남긴다."""
        output = self._read_output(step_num)
        if not output.get("exitCode"):
            return ""
        return f"\n\nClaude 비정상 종료 (exit {output['exitCode']})\n{(output['stderr'] or output['stdout']).strip()[-3000:]}"

    def _keep_attempt(self, step: dict, err_msg: Optional[str] = None):
        """기록을 켰으면 시도의 실패 메시지와 달라진 점을 stepN-output.json에 쌓는다.
        달라진 점은 index.json에서 뺀다. index.json은 커밋되고 stepN-output.json은 커밋되지 않는다.
        기록을 켠 채 중단하고 끈 뒤 재개하면 달라진 점이 index.json에 남아 있으므로, 꺼져 있어도 옮긴다."""
        deviation = self._deviation(step)
        step.pop("deviation", None)
        if not self._record:
            err_msg = None
        if not err_msg and not deviation:
            return
        output = self._read_output(step["step"])
        for key, text in (("attempts", err_msg), ("deviations", deviation)):
            if text:
                output.setdefault(key, []).append(text)
        self._write_json(self._phase_dir / f"step{step['step']}-output.json", output)

    @staticmethod
    def _deviation(step: dict) -> str:
        """에이전트가 보고한 달라진 점. 문자열이 아니거나 글자가 없으면 빈 문자열이다."""
        text = step.get("deviation")
        return text.strip() if isinstance(text, str) and re.search(r"\w", text) else ""

    # --- AC 계약 ---

    @staticmethod
    def _extract_ac(md: str) -> str:
        """`## Acceptance Criteria` 섹션의 ```bash 블록 하나를 꺼낸다. 계약 위반이면 ValueError."""
        lines = md.splitlines()
        start = next((i for i, line in enumerate(lines) if AC_HEADER.match(line.strip())), None)
        if start is None:
            raise ValueError("'## Acceptance Criteria' 헤더가 없습니다")

        blocks, fence, body = [], None, []
        for line in lines[start + 1:]:
            m = FENCE.match(line)
            if fence is None:
                if SECTION_END.match(line):
                    break
                if m:
                    fence, body = m.groups(), []
            elif m and not m.group(2) and len(m.group(1)) >= len(fence[0]):
                if fence[1] == "bash":
                    blocks.append("\n".join(body).strip("\n"))
                fence = None
            else:
                body.append(line)

        if fence is not None:
            raise ValueError("코드 블록이 닫히지 않았습니다")
        if len(blocks) != 1:
            raise ValueError(f"```bash 블록이 {len(blocks)}개입니다 (정확히 1개여야 함)")
        ac = blocks[0]
        if not any(line.strip() and not line.strip().startswith("#") for line in ac.splitlines()):
            raise ValueError("```bash 블록이 비어 있습니다")
        danger = find_danger(ac)
        if danger:
            raise ValueError(f"위험한 명령이 있습니다 ({danger})")
        return ac

    def _load_acs(self):
        """확정되지 않은 모든 step의 AC를 검사하고 고정한다. 오류는 모아서 한 번에 보고한다."""
        self._acs, errors = {}, []
        for s in self._read_json(self._index_file)["steps"]:
            if self._confirmed(s):
                continue
            step_file = self._phase_dir / f"step{s['step']}.md"
            try:
                self._acs[s["step"]] = self._extract_ac(step_file.read_text(encoding="utf-8"))
            except FileNotFoundError:
                errors.append(f"Step {s['step']} ({s['name']}): {step_file.name} 파일이 없습니다")
            except ValueError as e:
                errors.append(f"Step {s['step']} ({s['name']}): {e}")

        if errors:
            print("\n  ERROR: AC 계약 위반. step 파일을 고친 뒤 다시 실행하세요.")
            for e in errors:
                print(f"    - {e}")
            sys.exit(1)

    # --- 보호 파일 ---

    def _protected_snapshot(self) -> dict:
        """보호 경로 아래 파일의 내용 해시. __pycache__와 .DS_Store는 실행 중에 저절로 생기므로 뺀다."""
        root = Path(self._root)
        roots = [root / p for p in self.PROTECTED] + sorted(self._phase_dir.glob("step*.md"))
        snap = {}
        for r in roots:
            files = [r] if r.is_file() else r.rglob("*")
            for f in files:
                if f.is_file() and "__pycache__" not in f.parts and f.name != ".DS_Store":
                    snap[f.relative_to(root).as_posix()] = hashlib.sha256(f.read_bytes()).hexdigest()
        return snap

    def _freeze_protected(self):
        """실행 시작 때의 보호 파일 상태를 기준으로 기록한다. HEAD가 아니라 이 시점이 기준이다."""
        self._protected = self._protected_snapshot()

    def _check_protected(self) -> Optional[str]:
        """보호 파일이 기준과 달라졌으면 재시도용 메시지, 같으면 None."""
        now = self._protected_snapshot()
        changed = sorted(p for p in self._protected.keys() | now.keys() if self._protected.get(p) != now.get(p))
        if not changed:
            return None
        return (
            f"보호 파일 변경: {', '.join(changed)}\n\n"
            f"이 파일들을 실행 시작 때 상태로 되돌려라. 추적 중인 파일은 `git checkout -- <파일>`로 되돌리고, "
            f"새로 만든 파일은 지운다."
        )

    # --- AC 게이트 ---

    def _run_ac(self, ac: str) -> dict:
        """AC를 bash -e -o pipefail -x로 실행한다. 끝나면 항상 프로세스 그룹 전체를 종료한다."""
        t0 = time.monotonic()
        try:
            proc = subprocess.Popen(
                ["bash", "-e", "-o", "pipefail", "-x", "-c", ac],
                cwd=self._root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", start_new_session=True,
            )
        except OSError as e:
            return {"exitCode": None, "elapsed": 0.0, "timedOut": False, "output": f"AC 실행 불가: {e}"}

        timed_out = False
        try:
            output, _ = proc.communicate(timeout=self.AC_TIMEOUT)
        except subprocess.TimeoutExpired:
            timed_out = True
            self._kill_group(proc)
            output, _ = proc.communicate()
        finally:
            self._kill_group(proc)

        return {
            "exitCode": proc.returncode,
            "elapsed": round(time.monotonic() - t0, 1),
            "timedOut": timed_out,
            "output": output,
        }

    @staticmethod
    def _kill_group(proc: subprocess.Popen):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def _gate(self, step_num: int) -> Optional[str]:
        """고정된 AC를 실행하고 결과를 stepN-output.json의 ac 키에 남긴다. 통과면 None, 실패면 재시도용 메시지."""
        with progress_indicator(f"Step {step_num}: AC 검증"):
            result = self._run_ac(self._acs[step_num])

        output = self._read_output(step_num)
        output["ac"] = result
        self._write_json(self._phase_dir / f"step{step_num}-output.json", output)

        if result["exitCode"] == 0 and not result["timedOut"]:
            return None
        if result["timedOut"]:
            reason = "시간 초과"
        elif result["exitCode"] is None:
            reason = "실행 불가"
        else:
            reason = f"exit {result['exitCode']}"
        return f"AC 실패 ({reason})\n\n{result['output'][-3000:]}"

    def _verify(self, step: dict) -> Optional[str]:
        """completed 보고를 검증한다. 확정해도 되면 None, 아니면 재시도용 메시지."""
        problems = []
        if self._record:
            deviation = self._deviation(step)
            if not deviation or "[확인 필요" in deviation:
                problems.append(
                    "완료 보고의 deviation이 없거나 비어 있거나 다 적지 않았다\n\n"
                    "index.json의 이 step에 계획과 달라진 점, 발견한 것, 그렇게 한 이유를 문자열로 적어라. "
                    "다른 것이 없으면 \"없음\"이라고 적어라."
                )
            problems += self._exposed_outputs([step["step"]])
        return "\n\n".join(filter(None, (*problems, self._gate(step["step"])))) or None

    # --- 헤더 & 검증 ---

    def _check_tools(self):
        missing = [t for t in ("claude", "git") if shutil.which(t) is None]
        if missing:
            print(f"  ERROR: 필요한 명령을 찾을 수 없습니다: {', '.join(missing)}")
            sys.exit(1)

    def _print_header(self):
        print(f"\n{'='*60}")
        print(f"  Harness Step Executor")
        print(f"  Phase: {self._phase_name} | Steps: {self._total}")
        if self._auto_push:
            print(f"  Auto-push: enabled")
        print(f"{'='*60}")

    def _check_blockers(self):
        index = self._read_json(self._index_file)
        for s in reversed(index["steps"]):
            if s["status"] == "error":
                print(f"\n  ✗ Step {s['step']} ({s['name']}) failed.")
                print(f"  Error: {s.get('error_message', 'unknown')}")
                print(f"  Fix and reset status to 'pending' to retry.")
                sys.exit(1)
            if s["status"] == "blocked":
                print(f"\n  ⏸ Step {s['step']} ({s['name']}) blocked.")
                print(f"  Reason: {s.get('blocked_reason', 'unknown')}")
                print(f"  Resolve and reset status to 'pending' to retry.")
                sys.exit(2)
            if s["status"] != "pending":
                break

    def _ensure_created_at(self):
        index = self._read_json(self._index_file)
        if "created_at" not in index:
            index["created_at"] = self._stamp()
            self._write_json(self._index_file, index)

    # --- 실행 루프 ---

    @staticmethod
    def _find_step(index: dict, step_num: int) -> dict:
        return next(s for s in index["steps"] if s["step"] == step_num)

    @staticmethod
    def _confirmed(step: dict) -> bool:
        """완료 확정 = completed이고 실행기가 기록한 completed_at이 있음. pending으로 되돌린 step의 옛 completed_at은 무효다."""
        return step.get("status") == "completed" and bool(step.get("completed_at"))

    def _sync_index(self, snapshot: dict, step_num: int) -> dict:
        """에이전트가 쓴 index에서 현재 step의 허용 필드만 snapshot에 옮겨 다시 쓴다.
        다른 step, completed_at 같은 실행기 필드, 깨진 JSON은 반영되지 않는다."""
        try:
            written = next((s for s in self._read_json(self._index_file)["steps"] if s["step"] == step_num), {})
        except (OSError, ValueError, KeyError, TypeError):
            written = {}
        target = self._find_step(snapshot, step_num)
        for key in self.AGENT_FIELDS + (("deviation",) if self._record else ()):
            if key in written:
                target[key] = written[key]
        self._write_json(self._index_file, snapshot)
        return snapshot

    def _confirm_step(self, index: dict, step: dict):
        """검증을 통과한 step만 확정한다. completed_at은 실행기만 기록한다."""
        self._keep_attempt(step)
        step["completed_at"] = self._stamp()
        self._write_json(self._index_file, index)
        self._commit_step(step["step"], step["name"])

    def _execute_single_step(self, step: dict, guardrails: str, prev_error: Optional[str] = None) -> bool:
        """단일 step 실행 (재시도 포함). AC 게이트를 통과하면 True, 마지막 실패나 차단이면 종료한다."""
        step_num, step_name = step["step"], step["name"]
        done = sum(1 for s in self._read_json(self._index_file)["steps"] if s["status"] == "completed")

        for attempt in range(1, self.MAX_RETRIES + 1):
            snapshot = self._read_json(self._index_file)
            step_context = self._build_step_context(snapshot)
            if prev_error:
                prev_error += self._earlier_deviations(step_num)
            preamble = self._build_preamble(guardrails, step_context, prev_error)

            tag = f"Step {step_num}/{self._total - 1} ({done} done): {step_name}"
            if attempt > 1:
                tag += f" [retry {attempt}/{self.MAX_RETRIES}]"

            head = self._head()
            err_msg, crash = None, ""
            try:
                with progress_indicator(tag) as pi:
                    self._invoke_claude(step, preamble)
                crash = self._crash_note(step_num)
            except subprocess.TimeoutExpired as e:
                err_msg = f"Claude 호출 시간 초과 ({int(e.timeout)}초)"
            finally:
                index = self._sync_index(snapshot, step_num)
                self._undo_agent_commits(head)
            elapsed = int(pi.elapsed)
            s = self._find_step(index, step_num)

            if err_msg is None:
                err_msg = self._check_protected()
            if err_msg is None:
                if s["status"] == "completed":
                    err_msg = self._verify(s)
                    if err_msg is None:
                        self._confirm_step(index, s)
                        print(f"  ✓ Step {step_num}: {step_name} [{elapsed}s]")
                        return True
                elif s["status"] == "blocked":
                    self._keep_attempt(s)
                    s["blocked_at"] = self._stamp()
                    self._write_json(self._index_file, index)
                    print(f"  ⏸ Step {step_num}: {step_name} blocked [{elapsed}s]")
                    print(f"    Reason: {s.get('blocked_reason', '')}")
                    self._update_top_index("blocked")
                    sys.exit(2)
                else:
                    err_msg = str(s.get("error_message") or "Step did not update status")

            self._keep_attempt(s, err_msg + crash)
            s.pop("summary", None)
            if attempt < self.MAX_RETRIES:
                s["status"] = "pending"
                s.pop("error_message", None)
                self._write_json(self._index_file, index)
                prev_error = err_msg
                print(f"  ↻ Step {step_num}: retry {attempt}/{self.MAX_RETRIES} — {err_msg.splitlines()[0]}")
            else:
                s["status"] = "error"
                s["error_message"] = f"[{self.MAX_RETRIES}회 시도 후 실패] {err_msg}"
                s["failed_at"] = self._stamp()
                self._write_json(self._index_file, index)
                print(f"  ✗ Step {step_num}: {step_name} failed after {self.MAX_RETRIES} attempts [{elapsed}s]")
                print(f"    Error: {err_msg}")
                print(f"    실패한 코드는 커밋하지 않고 working tree에 남겨 두었습니다.")
                self._update_top_index("error")
                sys.exit(1)

        return False  # unreachable

    def _execute_all_steps(self, guardrails: str):
        while True:
            index = self._read_json(self._index_file)
            step = next(
                (s for s in index["steps"]
                 if s["status"] == "pending" or (s["status"] == "completed" and not s.get("completed_at"))),
                None,
            )
            if step is None:
                print("\n  All steps completed!")
                return

            # 사용자가 pending으로 되돌리며 남겨 둔 지난 실행의 실패 내용을 첫 시도에 넘긴다
            prev_error = step.pop("error_message", None)
            if step["status"] == "completed":
                # 완료 보고 뒤 확정 전에 중단된 step: 에이전트 없이 검증만 다시 한다
                prev_error = self._verify(step)
                if prev_error is None:
                    self._confirm_step(index, step)
                    print(f"  ✓ Step {step['step']}: {step['name']} (재개 후 AC 통과)")
                    continue
                self._keep_attempt(step, prev_error)
                step["status"] = "pending"
                step.pop("summary", None)
                reason = "AC 실패" if "AC 실패" in prev_error else prev_error.splitlines()[0]
                print(f"  ↻ Step {step['step']}: 재개 후 {reason} — 에이전트로 이어 갑니다")

            self._keep_attempt(step)  # pending으로 되돌린 step에 남은 달라진 점은 새 보고가 아니다
            if self._record:
                step.pop("completed_at", None)  # 옛 완료 시각이 남으면 중단 뒤 재개할 때 검증을 건너뛴다
            step.setdefault("started_at", self._stamp())
            self._write_json(self._index_file, index)
            self._execute_single_step(step, guardrails, prev_error)

    def _finalize(self):
        index = self._read_json(self._index_file)
        unconfirmed = [f"Step {s['step']} ({s.get('status')})" for s in index["steps"] if not self._confirmed(s)]
        if unconfirmed:
            print(f"\n  ERROR: 확정되지 않은 step이 있어 phase를 완료로 기록하지 않습니다: {', '.join(unconfirmed)}")
            sys.exit(1)

        index["completed_at"] = self._stamp()
        self._write_json(self._index_file, index)
        self._update_top_index("completed")

        self._run_git("add", "-A")
        if self._run_git("diff", "--cached", "--quiet").returncode != 0:
            msg = f"chore({self._phase_name}): mark phase completed"
            r = self._run_git("commit", "-m", msg)
            if r.returncode == 0:
                print(f"  ✓ {msg}")

        if self._auto_push:
            branch = f"feat-{self._phase_name}"
            r = self._run_git("push", "-u", "origin", branch)
            if r.returncode != 0:
                print(f"\n  ERROR: git push 실패: {r.stderr.strip()}")
                sys.exit(1)
            print(f"  ✓ Pushed to origin/{branch}")

        print(f"\n{'='*60}")
        print(f"  Phase '{self._phase_name}' completed!")
        print(f"{'='*60}")


def main():
    # 파일로 보내도 진행 줄이 실행 중에 바로 보이게 한다
    sys.stdout.reconfigure(line_buffering=True)
    parser = argparse.ArgumentParser(description="Harness Step Executor")
    parser.add_argument("phase_dir", help="Phase directory name (e.g. 0-mvp)")
    parser.add_argument("--push", action="store_true", help="Push branch after completion")
    args = parser.parse_args()

    StepExecutor(args.phase_dir, auto_push=args.push).run()


if __name__ == "__main__":
    main()
