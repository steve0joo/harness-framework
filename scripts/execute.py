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
import tempfile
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
HORIZONTAL_RULE = re.compile(r"^[ \t]*([-*_])([ \t]*\1){2,}[ \t]*$", re.M)
# 출처만 적은 줄과 그 항목에 이어지는 더 들여쓴 줄. 칸 이름과 같은 줄에 적은 출처는 들여쓰기를 알 수 없어 그 줄만 본다.
SOURCE_ITEM = re.compile(r"\A[ \t]*\**출처\**[ \t]*(:.*)?$"
                         r"|^([ \t]*)((?:[-*+]|\d+[.)])[ \t]+)?\**출처\**[ \t]*(:.*)?$(?:\s*\n\2[ \t]+\S.*)*", re.M)

# 달라진 점이 없다는 말. 문장마다 통째로 맞아야 한다. 애매하면 맞지 않아 달라진 점으로 센다.
CHANGE_WORD = r"((달라진|다른|바뀐|다르게\s*(만든|구현한|한)|(구현하다\s*)?발견한)\s*(점|것|부분|내용|사항)|변경(\s*사항)?|차이점?)"
NO_CHANGE = re.compile(
    r"(이유\s*:\s*)?("
    rf"((({CHANGE_WORD}|계획|지시|docs|문서)(와|과|나|및|의|\s)*)*{CHANGE_WORD}(은|는|이|가|도)?\s*:?\s*|해당\s*(사항\s*)?)?"
    r"(없음|없었음|없(었)?(다|습니다))"
    r"|((계획|지시|docs|문서)(와|과|나|및|\s)*)+대로\s*((만들었|구현했|작성했|진행했|했)(다|음|습니다)|(구현|작성|진행)?함|구현|만듦)"
    r")|이유\s*:\s*모름"
)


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
    # 검토하지 못한 step의 번호는 사람이 대조한 결과를 이 말 뒤에 적어야 풀린다
    UNREVIEWED = "검토하지 못함"
    COMPARED = "직접 대조한 결과:"
    NO_CONTENT = "내용이 적힌 출력 파일이 없습니다"
    UNREVIEWED_HOWTO = (f"'{UNREVIEWED}'은 그 step의 지시·docs와 커밋을 직접 대조하고 '- <번호>: {COMPARED} "
                        f"<달라진 점과 이유. 없으면 달라진 점 없음> (사용자 확인, YYYY-MM-DD)'로 적습니다")
    # 기록을 켰을 때 index.json이 아니라 보고 파일에 적는 칸
    REASON_FIELDS = ("deviation", "error_message", "blocked_reason")
    # 기록을 켰을 때 index.json의 error_message와 blocked_reason에 이유 대신 남기는 말
    MOVED = "(이유는 커밋되지 않는 step*-record-output.json에 있음)"
    RECHECK_ROUNDS = 3
    REVIEW_TRIES = 2
    REVIEW_TIMEOUT = 600
    REVIEW_DIFF_LIMIT = 200_000
    TZ = timezone(timedelta(hours=9))

    def __init__(self, phase_dir_name: str, *, auto_push: bool = False):
        self._root = str(ROOT)
        self._phases_dir = ROOT / "phases"
        self._phase_dir = self._phases_dir / phase_dir_name
        self._phase_dir_name = phase_dir_name
        self._top_index_file = self._phases_dir / "index.json"
        self._auto_push = auto_push
        self._record: Optional[Path] = None  # 기록을 켰을 때만 _check_record가 채운다
        self._start_copy: Optional[Path] = None  # 기록을 켰을 때만 만드는 보호 파일의 사본
        self._unrestored = False  # AI를 부른 뒤 보호 파일을 아직 확인하고 되돌리지 않았다
        self._kept = []  # 되돌린 보호 파일의 안내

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
        self._put_away_reasons()
        self._check_blockers()
        self._checkout_branch()
        self._check_unrestored()
        self._check_record()
        guardrails = self._load_guardrails()
        self._load_acs()
        self._freeze_protected()
        self._ensure_created_at()
        try:
            self._execute_all_steps(guardrails)
            self._finalize()
        finally:
            if not self._unrestored:  # 되돌리기 전에 멈췄으면 사본을 남겨 다음 실행이 알린다
                self._drop_start_copy()
            self._remind_record()
            if self._record and getattr(sys.exc_info()[1], "code", None) != 3:  # 3이면 기록 검사가 이미 알렸다
                for problem in self._exposed_outputs():
                    print(f"  WARN: 커밋하기 전에 확인하세요. {problem}")

    # --- timestamps ---

    def _stamp(self) -> str:
        return datetime.now(self.TZ).strftime("%Y-%m-%dT%H:%M:%S%z")

    # --- JSON I/O ---

    @staticmethod
    def _read_json(p: Path) -> dict:
        return json.loads(p.read_text(encoding="utf-8"))

    def _write_json(self, p: Path, data: dict):
        if self._record:
            return self._write_whole(p, data)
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

    def _has_reasons(self) -> bool:
        """커밋하면 안 되는 이유가 쌓였는가. 기록을 끈 뒤에도 켰을 때의 파일이 남아 있으면 그렇다.
        한 번도 켜지 않은 프로젝트에서는 언제나 거짓이다."""
        return self._record is not None or any(self._phases_dir.glob("*/step*-record-output.json"))

    def _stage_all(self):
        """모두 올린다. 쌓인 이유가 있으면 실행 출력은 추적을 푼다. ignore의 예외 규칙이 생겼거나 예전에 커밋됐으면 올라간다.
        HEAD로 되돌리면 예전에 커밋된 것이 되살아나 다음 검사에서 다시 막힌다. 풀지 못하면 커밋하지 않고 오류로 끝난다."""
        self._run_git("add", "-A")
        if self._has_reasons():
            self._git_text("rm", "-q", "-f", "--cached", "--ignore-unmatch", "--", ":(glob)phases/**/step*-output.json")

    def _commit_step(self, step_num: int, step_name: str):
        output_rel = f"phases/{self._phase_dir_name}/step{step_num}-output.json"
        index_rel = f"phases/{self._phase_dir_name}/index.json"

        self._stage_all()
        self._run_git("reset", "HEAD", "--", output_rel)
        self._run_git("reset", "HEAD", "--", index_rel)

        if self._run_git("diff", "--cached", "--quiet").returncode != 0:
            msg = self.FEAT_MSG.format(phase=self._phase_name, num=step_num, name=step_name)
            r = self._run_git("commit", "-m", msg)
            if r.returncode == 0:
                print(f"  Commit: {msg}")
            else:
                print(f"  WARN: 코드 커밋 실패: {r.stderr.strip()}")

        self._stage_all()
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

    def _reopen_top_index(self):
        """완료했던 계획을 다시 실행하면 전체 현황의 완료 표시도 지운다."""
        if not self._top_index_file.exists():
            return
        top = self._read_json(self._top_index_file)
        for phase in top.get("phases", []):
            if phase.get("dir") == self._phase_dir_name and phase.get("status") == "completed":
                phase["status"] = "pending"
                phase.pop("completed_at", None)
                self._write_json(self._top_index_file, top)

    # --- 기록 (git config harness.record를 설정한 저장소에서만) ---

    def _check_record(self):
        """기록 파일에 빠진 답이 있으면 모두 보여 주고 멈춘다. 실행하기 전에, 그리고 완료로 기록하기 전에 부른다.
        구현할 step이 남았으면 종료 코드 1, 기록만 남았으면 3이다. 키가 없을 때만 꺼진 것으로 본다. 값이 비었거나 읽지 못하면 막는다.
        설정은 시작할 때 한 번만 읽는다. 실행 중에 없어지거나 바뀌어도 시작할 때의 파일로 검사한다."""
        path, errors = self._record, []
        if path is None:
            r = self._run_git("config", "--local", "--get", "harness.record")
            if r.returncode == 1:
                return
            value = r.stdout.strip()
            path = Path(value)
            if r.returncode != 0:
                errors = [f"git config harness.record를 읽지 못했습니다: {r.stderr.strip()}"]
            elif not path.is_absolute():
                errors = [f"git config harness.record의 값이 절대 경로가 아닙니다: '{value}'"]
        if not errors and self._inside_repo(path):
            errors = [f"기록 파일이 이 저장소 안에 있습니다. 저장소 밖으로 옮기세요: {path}"]
        if not errors:
            errors = self._exposed_outputs()
            try:
                text = self._record_text(path)
                errors += self._record_errors(text)
            except (OSError, ValueError) as e:
                errors.append(f"기록을 읽지 못했습니다: {e}")

        if errors:
            finished = all(self._confirmed(s) for s in self._read_json(self._index_file)["steps"])
            if finished:
                print("\n  ⏸ 구현은 끝났고 기록만 남았습니다. 완료로 기록하거나 push하지 않고 멈춥니다.")
            else:
                print("\n  ERROR: 기록 검사를 통과하지 못해 실행하지 않습니다.")
            for e in errors:
                print(f"    - {e}")
            print("  대화에 없는 답은 사용자에게 묻는다. 지어내지 않는다.")
            if finished:
                print("  기록을 채우고 같은 명령을 다시 실행하면 step을 다시 돌리지 않고 완료합니다. 그사이 코드를 고쳤으면 모든 step의 AC를 먼저 다시 실행합니다.")
            sys.exit(3 if finished else 1)
        self._record = path
        self._settle_changes(text)

    @staticmethod
    def _record_text(path: Path) -> str:
        """기록의 내용. 주석과 구분선은 어느 칸의 답도 아니므로 뺀다."""
        return HORIZONTAL_RULE.sub("", HTML_COMMENT.sub("", path.read_text(encoding="utf-8")))

    def _inside_repo(self, path: Path) -> bool:
        """대소문자만 다른 경로와 심볼릭 링크도 잡도록 문자열이 아니라 samefile로 견준다.
        같은 저장소의 다른 worktree도 저장소 안이다."""
        listed = self._run_git("worktree", "list", "--porcelain").stdout.splitlines()
        roots = [Path(self._root)] + [Path(line[len("worktree "):]) for line in listed if line.startswith("worktree ")]
        parents = {*Path(os.path.normpath(path)).parents, *path.resolve().parents}
        return any(p.samefile(r) for r in roots if r.exists() for p in parents if p.exists())

    def _exclude_outputs(self):
        """실행 출력을 이 저장소의 info/exclude에도 넣는다. .gitignore는 구현하는 AI가 새로 쓸 수 있고 브랜치마다 다르다.
        이유를 적는 보고 파일은 AI가 다른 곳에 만들 수도 있어 어느 폴더에 있든 뺀다."""
        prefix, path = self._git_text("rev-parse", "--show-prefix", "--git-path", "info/exclude").splitlines()
        exclude = Path(self._root, path)
        text = exclude.read_text(encoding="utf-8", errors="replace") if exclude.exists() else ""
        rules = (f"{prefix}phases/**/step*-output.json", f"{prefix}phases/**/index.json.harness-tmp", "step*-deviation-output.json")
        missing = [rule for rule in rules if rule not in text.splitlines()]
        if missing:
            exclude.parent.mkdir(exist_ok=True)
            with exclude.open("a", encoding="utf-8") as f:
                f.write(("\n" if text and not text.endswith("\n") else "") + "\n".join(missing) + "\n")

    def _exposed_outputs(self) -> list:
        """info/exclude에 넣어도 커밋될 수 있는 실행 출력. 이미 추적 중이거나 .gitignore의 예외 규칙에 걸리면 그렇다.
        check-ignore는 ignore 규칙이 있어도 이미 추적 중인 파일이면 무시된 것으로 치지 않는다."""
        paths = {f"phases/{self._phase_dir.name}/step{s['step']}{kind}-output.json"
                 for s in self._read_json(self._index_file)["steps"] for kind in ("", "-record", "-deviation")}
        paths |= {f"phases/{f.parent.name}/{f.name}" for f in self._phases_dir.glob("*/step*-output.json")}
        exposed = [p for p in sorted(paths) if self._run_git("check-ignore", "-q", "--", p).returncode != 0]
        if not exposed:
            return []
        return [f"실행 출력이 커밋될 수 있습니다. 이미 추적 중이면 git rm --cached로 추적을 풀고, "
                f".gitignore에 이 파일들을 다시 넣는 예외 규칙(!)이 있으면 지웁니다. 둘 다 아니면 .gitignore에 'phases/**/step*-output.json'을 넣습니다: {', '.join(exposed)}"]

    def _record_errors(self, text: str) -> list:
        """1~4절의 시작 전 사실, 5-2절의 우선순위, 5-3절의 새 계획, ADR마다 5-1절의 같은 번호와 제목의 칸,
        달라진 점마다 5-4절의 같은 번호 줄을 검사한다."""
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

        entries = re.findall(r"^### 5-1\. 방법을 고른 일:[ \t]*ADR-(\d+)(.*?)(?=^#{1,3} |\Z)", text, re.M | re.S)
        value, last = self._last_adr_before_record(text)
        titles = self._adr_titles()
        unused = max([n for n, _ in titles] + [int(n) for n, _ in entries], default=0) + 1
        missing = []
        for num in self._new_adrs(text):
            bodies = [body for n, body in entries if int(n) == num]
            problems = [p for body in bodies for p in self._decision_problems(body)]
            if bodies:
                recorded = [body.partition("\n")[0] for body in bodies]
                problems += self._title_problem([t for n, t in titles if n == num], recorded, unused)
            if not bodies and last is None:
                missing.append(f"ADR-{num:03d}")
            elif not bodies:
                problems = [f"기록이 없습니다. 5-1절에 '### 5-1. 방법을 고른 일: ADR-{num:03d} <제목>'으로 적습니다"]
            errors += [f"ADR-{num:03d} {p}" for p in problems]
        if last is None:
            errors.append(f"5절 '기록을 켜기 전 마지막 ADR': '{value}'를 알아볼 수 없습니다. ADR-003처럼 번호 하나만 적고(다른 숫자는 괄호 안에), 없었으면 없음이라고 적습니다"
                          + (f". 5-1절에 없는 ADR이 켜기 전의 것인지 알 수 없습니다: {', '.join(missing)}" if missing else ""))

        changes = [c for phase_dir in self._plan_dirs() for c in self._open_changes(text, phase_dir)]
        opened = [f"5-4절 {no} {problem}: {what}" for no, what, problem in changes]
        if opened:
            opened.append("달라진 점은 5-4절에 번호마다 '- <번호>: <새 ADR 번호>' 또는 "
                          "'- <번호>: <내용> (사용자 확인, YYYY-MM-DD)'로 적습니다")
        if any(self._unreviewed(what, problem) for _, what, problem in changes):
            opened.append(self.UNREVIEWED_HOWTO)
        return errors + opened

    def _last_adr_before_record(self, text: str) -> tuple:
        """5절 `기록을 켜기 전 마지막 ADR`에 적힌 값과 그 번호. 줄이 없거나 `없음`이면 0, 알아볼 수 없으면 None이다.
        `2026.12.18` 같은 날짜를 번호로 읽으면 모든 ADR을 검사하지 않게 된다."""
        section = re.search(r"^## 5\.[^\n]*\n(.*?)(?=^#{1,2} |\Z)", text, re.M | re.S)
        line = re.search(r"^- [★◇ ]*기록을 켜기 전 마지막 ADR:(.*)$", section.group(1) if section else "", re.M)
        value = line.group(1).strip() if line else "없음"
        number = re.fullmatch(r"(?:ADR[- ]?)?(\d{1,3})(?![\w-])\D*", self._without_sources(value).strip(), re.I)
        if "[확인 필요" in value or not (number or re.match(r"(해당 )?없음", value)):
            return value, None
        return value, int(number.group(1)) if number else 0

    def _new_adrs(self, text: str) -> list:
        """기록을 켠 뒤의 ADR 번호. 5절에 적은 `기록을 켜기 전 마지막 ADR`까지는 검사하지 않는다."""
        before = self._last_adr_before_record(text)[1] or 0
        return [n for n in self._adr_numbers() if n > before]

    def _plan_dirs(self) -> list:
        """계획의 폴더. 병합하지 않은 계획의 index.json은 그 브랜치에만 있지만, 커밋되지 않는 실행 출력은 작업 폴더에 남아 있다."""
        return sorted({f.parent for name in ("index.json", "step*-output.json") for f in self._phases_dir.glob(f"*/{name}")})

    def _plan_index(self, phase_dir: Path) -> dict:
        """계획의 index.json. 없거나 실행하기 전의 것이면 기록용 출력 파일에만 있는 step을 더한다."""
        path = phase_dir / "index.json"
        index = self._read_json(path) if path.exists() else {}
        steps = {s["step"]: s for s in index.get("steps", [])}
        for f in sorted(phase_dir.glob("step*-record-output.json")):
            num = re.fullmatch(r"step(\d+)-record-output\.json", f.name)
            if num:
                steps.setdefault(int(num.group(1)), {"step": int(num.group(1))})
        return {**index, "steps": list(steps.values())}

    @staticmethod
    def _change_results(text: str) -> list:
        """5-4절에 적은 (번호, 처리 결과)의 목록."""
        blocks = re.findall(r"^### 5-4\.(.*?)(?=^#{1,3} |\Z)", text, re.M | re.S)
        return [(label.strip(), value) for block in blocks for label, value in RECORD_FIELD.findall(block)]

    @staticmethod
    def _change_no(phase_dir: Path, step: dict, k: int) -> str:
        return f"{phase_dir.name} step {step['step']}-{k}"

    @staticmethod
    def _adrs_before(step: dict, notes: dict) -> list:
        """이 step에서 확정된 달라진 점마다 그보다 먼저 있던 마지막 ADR 번호. k번째가 번호 N-k의 것이다.
        커밋되는 index.json과 기록용 출력 파일에 같이 적고 긴 쪽을 쓴다. 둘을 쓰는 사이에 중단되거나 한쪽이 없어져도 번호가 남는다."""
        return list(max(step.get("changes", []), notes.get("changes", []), key=len))

    def _open_changes(self, text: str, phase_dir: Path) -> list:
        """한 계획에서 확정된 달라진 점 가운데 5-4절에 처리 결과가 없는 것. (번호, 내용, 문제)의 목록."""
        results, found = self._change_results(text), []
        for s in self._plan_index(phase_dir)["steps"]:
            notes = self._read_notes(s["step"], phase_dir)
            for k, last_adr in enumerate(self._adrs_before(s, notes), 1):
                no = self._change_no(phase_dir, s, k)
                what = notes.get("numbered", {}).get(no, self.NO_CONTENT)
                settled = notes.get("settled", {}).get(no, [])
                values = [value for label, value in results if label == no] or [""]
                compare = what.startswith(self.UNREVIEWED) or k in s.get("unreviewed", [])
                problems = (self._result_problem(v, text, compare or (what == self.NO_CONTENT and self.UNREVIEWED in v), last_adr, settled)
                            for v in values)
                problem = next(filter(None, problems), None)
                if problem:
                    found.append((no, what, problem))
        return found

    @classmethod
    def _unreviewed(cls, *texts: str) -> bool:
        return any(cls.UNREVIEWED in t or cls.COMPARED in t for t in texts)

    @classmethod
    def _result_adr(cls, value: str) -> Optional[int]:
        """처리 결과로 ADR 번호만 적었으면 그 번호."""
        m = re.fullmatch(r"\s*ADR-(\d+)\s*", cls._without_sources(value.split(cls.COMPARED)[-1]))
        return int(m.group(1)) if m and "[확인 필요" not in value else None

    def _result_problem(self, value: str, text: str, compare: bool, last_adr: int, settled: list) -> Optional[str]:
        """처리 결과로 칠 수 있으면 None. 큰 변경이면 새 ADR 번호만, 나머지면 내용과 사용자 확인 표시를 적는다.
        compare면 검토하지 못한 번호라 직접 대조한 결과가 있어야 한다. last_adr은 변경보다 먼저 있던 마지막 ADR, settled는 이미 검사를 통과한 ADR이다."""
        if compare:
            value = value.partition(self.COMPARED)[2]
            if self._answer_problem(value) or self.UNREVIEWED in value:
                return f"'{self.COMPARED}' 뒤에 적은 결과가 없습니다"
        adr = self._result_adr(value)
        if adr is None:
            unconfirmed = self._answer_problem(value) or not self._has_source(value, "확인")
            return "처리 결과가 없습니다" if unconfirmed else None
        if adr in settled:
            return None
        if adr not in self._new_adrs(text):
            return (f"ADR-{adr:03d}이 docs/ADR.md에 없거나 기록을 켜기 전의 ADR입니다. 마무리하지 않은 앞 계획의 브랜치에만 있으면, "
                    f"그 브랜치로 돌아가 그 계획을 다시 실행해 먼저 마무리합니다")
        return f"ADR-{adr:03d}은 이 변경보다 먼저 있던 ADR입니다" if adr <= last_adr else None

    def _settle_changes(self, text: str):
        """검사를 통과한 번호를 어느 ADR로 처리했는지 적어 둔다. 나중에 그 ADR을 대체해도 다시 막지 않는다."""
        results = [(no, self._result_adr(value)) for no, value in self._change_results(text)]
        for phase_dir in self._plan_dirs():
            for s in self._plan_index(phase_dir)["steps"]:
                notes = self._read_notes(s["step"], phase_dir)
                settled = {}
                for k in range(1, len(self._adrs_before(s, notes)) + 1):
                    no = self._change_no(phase_dir, s, k)
                    adrs = [adr for label, adr in results if label == no and adr is not None]
                    if adrs:
                        settled[no] = adrs
                if settled != notes.get("settled", {}):
                    self._save_notes(s["step"], {**notes, "settled": settled}, phase_dir)

    def _next_plan_problems(self, text: str) -> list:
        """앞서 실행한 계획이 있으면 새 계획의 첫 실행 전에 5-3절의 답을 본다.
        계획 하나는 phases/ 아래 폴더 하나이고, 한 번이라도 실행했으면 index.json에 created_at이 있거나 실행 출력이 있다."""
        ran = [d for d in self._plan_dirs() if "created_at" in self._plan_index(d) or any(d.glob("step*-output.json"))]
        if not ran or self._phase_dir in ran:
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
        return sorted({num for num, _ in self._adr_titles()})

    def _adr_titles(self) -> list:
        """docs/ADR.md의 ADR (번호, 제목). 주석 안의 것과 제목을 채우지 않은 템플릿 예시는 뺀다."""
        adr_md = Path(self._root) / "docs" / "ADR.md"
        if not adr_md.exists():
            return []
        text = HTML_COMMENT.sub("", adr_md.read_text(encoding="utf-8"))
        headings = re.findall(r"^ {0,3}#+[ \t]+ADR-(\d+)[: \t]*(.*)$", text, re.M)
        return [(int(n), title) for n, title in headings if not title.startswith(("[결정 제목]", "{결정 사항"))]

    @staticmethod
    def _title_problem(ours: list, recorded: list, unused: int) -> list:
        """같은 번호의 docs/ADR.md 제목(ours)과 5-1절 제목이 다르면 그 문제. 병합하지 않은 두 계획이 같은 번호를 쓰면 다른 결정의 기록으로 통과한다.
        공백과 5-1절 제목 끝에 붙인 날짜 하나는 견주지 않는다. `ADR-002로 대체됨`만 남은 ADR은 원래 제목이 없으므로 견주지 않는다."""
        date = r"\(?\s*\d{4}\s*[-./년]\s*\d{1,2}\s*[-./월]?\s*(\d{1,2}\s*[.일]?)?\s*\)?\s*$"
        ours, recorded = [[title.strip(" \t.:,—–-") for title in titles] for titles in (ours, recorded)]
        names = {"".join(title.split()) for title in ours}
        same = [names & {"".join(t.split()).rstrip(".:,—–-") for t in (title, re.sub(date, "", title))} for title in recorded]
        if (all(same) and names == set().union(*same)) or any(re.search(r"ADR-\d+\s*(으)?로\s*대체", title) for title in ours):
            return []
        shown = [", ".join(f"'{title}'" for title in titles) for titles in (ours, recorded)]
        return [f"제목이 다릅니다. docs/ADR.md: {shown[0]}, 기록 5-1절: {shown[1]}. 같은 결정이면 기록의 제목을 맞추고, "
                f"다른 결정이면 새 결정에 새 번호(ADR-{unused:03d})를 붙입니다"]

    def _decision_problems(self, body: str) -> list:
        """결정 한 건의 빠진 답. 큰 결정은 네 칸 모두에 사용자의 말이 있어야 한다.
        나머지는 결정한 사람을 뺀 세 칸에 답이 있고 사용자가 확인했다는 표시가 하나 있으면 된다."""
        big = self._record_field(body, "큰 결정")
        words = re.findall(r"\w+", self._without_sources(big))
        if "[확인 필요" in big or words[:1] not in (["예"], ["아니요"]) or {"예", "아니요"} <= set(words):
            return ["'큰 결정': 예 또는 아니요로 적지 않았습니다"]
        small = words[0] == "아니요"
        problems, fields = [], RECORD_FIELD.findall(body)
        if small and not self._has_source(big, "확인"):
            problems.append("'큰 결정': (사용자 확인, YYYY-MM-DD) 표시가 없습니다")
        for name in self.RECORD_DECISION[:3] if small else self.RECORD_DECISION:
            # 후보마다 한 줄씩 적으면 같은 이름으로 시작하는 칸이 여럿이다. 모두 본다
            same = [(label.strip(), value) for label, value in fields if label.startswith(name)] or [(name, "")]
            for i, (label, value) in enumerate(same):
                problem = self._answer_problem(value)
                if problem is None and not small and not self._has_source(value, "말"):
                    problem = "(사용자 말, YYYY-MM-DD) 출처가 없습니다"
                if problem:
                    problems.append(f"'{label if i else name}': {problem}")
                else:
                    problems += [f"'{item}': 답이 없습니다" for item in self._blank_items(value)]
        # 들여쓰지 않은 `- 후보: …` 줄은 앞 칸의 내용이 아니라 다른 칸으로 읽히므로 따로 본다
        known = (*self.RECORD_DECISION, "고른 것", "나중에 보니 맞았나")
        problems += [f"'{name}': {self._answer_problem(value)}" for name, value in fields
                     if "[확인 필요" in value and not name.startswith(known)]
        return problems

    @classmethod
    def _blank_items(cls, value: str) -> list:
        """여러 줄 답에서 내용 없이 이름만 적은 `  - 이름:`의 이름. 다음 글머리표 전까지와 더 들여쓴 글머리표는 그 항목의 내용이다.
        출처와 그 아래 항목은 답이 아니므로 빼고 본다."""
        bullet, blank, lines = r"([ \t]*)(?:[-*+]|\d+[.)])[ \t]+", [], SOURCE_ITEM.sub("", value.expandtabs(4)).splitlines()
        for i, line in enumerate(lines):
            item = re.match(bullet + r"([^:]+):(.*)", line)
            if not item:
                continue
            content = [item.group(3)]
            for after in lines[i + 1:]:
                m = re.match(bullet, after)
                if m and len(m.group(1)) <= len(item.group(1)):
                    break
                content.append(after)
            if cls._answer_problem("\n".join(content)):
                blank.append(item.group(2).strip())
        return blank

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
        """괄호 안의 출처와 `출처: …` 항목을 뺀 내용. `(docs/ADR.md#대안(1))`처럼 겹친 괄호도 안쪽부터 지운다."""
        found = 1
        while found:
            value, found = re.subn(r"\([^()]*\)", "", value)
        return SOURCE_ITEM.sub("", value)

    @classmethod
    def _answer_problem(cls, value: str) -> Optional[str]:
        """답이면 None. 출처는 내용으로 세지 않는다."""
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
        print(f"    - 6절 막힌 일: 재시도·실패·blocked의 이유. phases/{self._phase_dir_name}/step*-record-output.json의 attempts")
        print(f"    - 8절 실험과 측정")
        print(f"    - 9절 AI를 쓴 일")
        print(f"    - 14절 결과")
        print(f"    - 15절 배운 점")
        for note in self._kept:
            print(f"    - {note}")
        deviations = self._deviation_lines()
        if deviations:
            print(f"    - 계획과 달라진 점. AI가 적은 판단이며 사용자가 정한 것이 아니다. 번호가 있으면 5-4절에 처리 결과를 적는다")
            for line in deviations:
                print(f"        {line}")
            if self._unreviewed(*deviations):
                print(f"        {self.UNREVIEWED_HOWTO}")
        print(f"  다시 실행하기 전에 적는다. 파일과 대화에 없는 것만 사용자에게 묻고, 이유를 지어내지 않는다.")

    def _deviation_lines(self) -> list:
        """아직 처리하지 않은 달라진 점을 step별로 모은다. 번호가 없는 것은 확정되지 않은 앞선 시도의 것이다."""
        try:
            text = self._record_text(self._record)
        except (OSError, ValueError):
            text = ""
        opened = {no for no, _, _ in self._open_changes(text, self._phase_dir)}
        lines = []
        for s in self._read_json(self._index_file)["steps"]:
            label, numbered = f"Step {s['step']} ({s['name']})", self._read_notes(s["step"]).get("numbered", {})
            lines += [f"[{no}] {label}: {what}" for no, what in numbered.items() if no in opened]
            lines += [f"{label}, 앞선 시도: {what}" for what in self._earlier_changes(s["step"])]
        return lines

    @staticmethod
    def _says_no_change(what: str) -> bool:
        """`없음`, `달라진 점 없음. 지시대로 만들었다`처럼 달라진 점이 없다는 문장뿐인가. 다른 말이 하나라도 섞이면 아니다.
        무엇의 이유인지 모르는 `이유: 모름`만 있어도 아니다."""
        parts = [part.strip() for part in re.split(r"[.,!()—]", re.sub(r"[\"'`*]", "", what)) if re.search(r"\w", part)]
        return all(map(NO_CHANGE.fullmatch, parts)) and not all(part.startswith("이유") for part in parts)

    @classmethod
    def _split_changes(cls, report: str) -> list:
        """보고에서 달라진 점을 한 줄에 하나씩 꺼낸다. 글머리표는 떼고, 다음 줄에 따로 쓴 `이유: …`는 앞 항목에 붙인다."""
        changes = []
        for line in report.splitlines():
            line = re.sub(r"^([-*]|\d+\.)\s+", "", line.strip())
            if changes and re.match(r"이유\s*:", line):
                changes[-1] += f" — {line}"
            elif re.search(r"\w", line):
                changes.append(line)
        return [what for what in changes if not cls._says_no_change(what)]

    def _earlier_changes(self, step_num: int) -> list:
        """확정되지 않은 앞선 시도가 적은 달라진 점. 번호가 붙은 것은 이미 확정된 것이라 뺀다."""
        notes = self._read_notes(step_num)
        changes = [what for report in notes.get("deviations", []) for what in self._split_changes(report)]
        return [what for what in dict.fromkeys(changes) if what not in notes.get("numbered", {}).values()]

    def _earlier_deviations(self, step_num: int) -> str:
        """앞선 시도가 적은 달라진 점을 다음 시도의 프롬프트에 넘긴다. 새 세션은 그 이유를 모른다."""
        changed = self._earlier_changes(step_num) if self._record else []
        if not changed:
            return ""
        return ("\n\n이전 시도가 적은 달라진 점이다. 지금 코드에도 해당하면 이번 deviation에 합쳐 적어라.\n"
                + "\n".join(f"- {what}" for what in changed))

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
                        prev_error: Optional[str] = None, step_num: int = 0) -> str:
        retry_section = ""
        if prev_error:
            retry_section = (
                f"\n## ⚠ 이전 시도 실패 — 아래 에러를 반드시 참고하여 수정하라\n\n"
                f"이전 시도의 변경은 커밋되지 않은 채 working tree에 남아 있다. "
                f"`git status`와 `git diff`로 확인하고 이어서 고쳐라.\n\n"
                f"{prev_error}\n\n---\n\n"
            )
        deviation_rule, reason_place, index_rule = "", "summary", ""
        error_rule, blocked_rule = " + \"error_message\"에 구체적인 원인 기록", " + \"blocked_reason\" 기록 후 즉시 중단"
        if self._record:
            reason_place = f"/phases/{self._phase_dir_name}/{self._report_file(step_num).name}"
            error_rule = f". 구체적인 원인은 {reason_place}에 {{\"error_message\": \"...\"}} 형식으로 적는다"
            blocked_rule = f". 사유는 {reason_place}에 {{\"blocked_reason\": \"...\"}} 형식으로 적고 즉시 중단"
            index_rule = ("   - index.json에는 이유를 적지 마라. 커밋되는 파일이다. "
                          "step 파일의 \"검증 절차\"가 index.json에 적으라고 해도 위의 파일에 적는다.\n")
            deviation_rule = (
                f"   - completed로 보고할 때는 {reason_place}도 쓴다. "
                f"형식은 {{\"deviation\": \"...\"}}이고, 이 step의 지시나 docs와 다르게 만든 점, 구현하다 발견한 것, "
                f"그렇게 한 이유를 적는다. 여러 개면 한 줄에 하나씩, 이유까지 그 줄에 적는다. 다른 것이 없으면 \"없음\"이라고 적는다. "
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
            f"이 step의 작업 때문에 꼭 바꿔야 하면 {reason_place}에 이유를 적어라. 테스트는 동작을 검증하는 수단이다. "
            f"특정 입력에만 맞춘 하드코딩이 아니라 일반적인 로직을 구현하라.\n"
            f"4. AC(Acceptance Criteria) 검증을 직접 실행하라.\n"
            f"5. /phases/{self._phase_dir_name}/index.json의 해당 step status를 업데이트하라:\n"
            f"   - AC 통과 → \"completed\" + \"summary\" 필드에 이 step의 산출물을 한 줄로 요약. "
            f"completed를 기록하면 실행기가 AC로 다시 검증한다.\n"
            f"{deviation_rule}"
            f"   - AC를 통과시키지 못함 → \"error\"{error_rule}\n"
            f"   - 사용자 개입이 필요한 경우 (API 키, 인증, 수동 설정 등) → \"blocked\"{blocked_rule}\n"
            f"{index_rule}"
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
        out_path = self._phase_dir / f"step{step_num}-output.json"
        if self._record:
            self._write_whole(out_path, output)
            return output
        with open(out_path, "w") as f:
            json.dump(output, f, indent=2, ensure_ascii=False)

        return output

    def _read_output(self, step_num: int) -> dict:
        try:
            return self._read_json(self._phase_dir / f"step{step_num}-output.json")
        except (OSError, ValueError):
            return {"step": step_num}

    # 기록을 켰을 때만 쓰는 파일. 이름이 stepN-output.json과 같은 ignore 규칙에 걸리고, 기록을 끈 실행은 건드리지 않는다.

    def _report_file(self, step_num: int, phase_dir: Optional[Path] = None) -> Path:
        """step의 AI가 달라진 점이나 실패·blocked 이유를 적는 파일. 칸은 REASON_FIELDS다."""
        return (phase_dir or self._phase_dir) / f"step{step_num}-deviation-output.json"

    def _read_notes(self, step_num: int, phase_dir: Optional[Path] = None) -> dict:
        """실행기가 쌓는 시도와 달라진 점. phase_dir을 주면 다른 계획의 것을 읽는다.
        읽지 못한 것을 빈 것으로 보면 다음에 쓸 때 쌓은 이유가 사라지므로 멈춘다."""
        path = (phase_dir or self._phase_dir) / f"step{step_num}-record-output.json"
        try:
            notes = self._read_json(path)
            if not isinstance(notes, dict):
                raise ValueError("JSON 객체가 아닙니다")
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            print(f"\n  ERROR: 실패 이유와 달라진 점이 쌓인 파일을 읽지 못해 멈춥니다. 덮어쓰지 않았습니다: {path}")
            print(f"    - {e}")
            print(f"  그대로 다시 실행해 보고, 또 멈추면 파일을 고치거나 step{step_num}-broken-output.json 같은 다른 이름으로 옮기고 다시 실행하세요.")
            sys.exit(1)
        return notes

    def _save_notes(self, step_num: int, notes: dict, phase_dir: Optional[Path] = None):
        self._write_whole((phase_dir or self._phase_dir) / f"step{step_num}-record-output.json", notes)

    def _write_whole(self, path: Path, data: dict):
        """다 쓴 파일로 한 번에 바꿔 놓는다. 쓰는 중에 중단돼도 앞서 쌓은 내용이 남는다.
        index.json의 임시 파일은 남아도 step의 출력으로 읽히지 않게 이름을 다르게 짓는다. harness는 사용자가 만든 파일을 덮어쓰지 않으려고 넣는다."""
        tmp = path.with_name("index.json.harness-tmp" if path.name == "index.json" else path.name.replace("-output", "-harness-tmp-output"))
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)

    def _reason(self, step: dict, key: str, default: Optional[str] = None) -> Optional[str]:
        """step의 실패·blocked 이유. 기록용 출력 파일로 옮긴 것이면 마지막 시도에서 읽는다."""
        if step.get(key) != self.MOVED:
            return step.get(key, default)
        attempts = self._read_notes(step["step"]).get("attempts")
        return attempts[-1].removeprefix("blocked: ") if attempts else default

    def _move_reasons(self, step: dict, phase_dir: Path):
        """index.json에 적힌 이유를 보고 파일로 옮긴다. 구현한 AI가 지시와 달리 적었거나 기록을 켜기 전의 것이다."""
        found = {key: step.pop(key) for key in self.REASON_FIELDS if step.get(key, self.MOVED) != self.MOVED}
        if any(found.values()):
            report = self._report(step["step"], phase_dir)
            for key, text in found.items():
                if text:
                    report[key] = "\n".join(dict.fromkeys(filter(None, (report.get(key), str(text)))))
            self._write_whole(self._report_file(step["step"], phase_dir), report)

    def _unstage_index(self, phase_dir: Path):
        """AI가 올린 index.json을 staging에서 내린다. 이유가 적힌 채 올라가 있으면 사용자가 다른 파일만 커밋해도 들어간다."""
        self._run_git("reset", "-q", "--", f"phases/{phase_dir.name}/index.json")

    def _put_away_reasons(self):
        """지난 실행이 남긴 실패·blocked 이유를 attempts로 옮기고 index.json에는 옮겼다는 말만 남긴다. 강제로 종료됐으면 보고 파일에 남아 있다.
        기록을 켰거나 켠 적이 있을 때만 한다. 어디서 멈추든 이유가 커밋되지 않게 맨 먼저 부른다.
        이미 커밋된 그대로인 다른 계획의 index.json은 옮겨도 이력에 남고, 고치면 브랜치를 바꾸지 못할 수 있어 그대로 둔다."""
        if self._run_git("config", "--local", "--get", "harness.record").returncode == 0:
            self._exclude_outputs()
        elif not self._has_reasons():
            return
        for index_file in self._phases_dir.glob("*/index.json"):
            if index_file != self._index_file and not self._run_git("status", "--porcelain", "--", str(index_file)).stdout:
                continue
            phase_dir, index = index_file.parent, self._read_json(index_file)
            for s in index.get("steps", []):
                notes = self._read_notes(s["step"], phase_dir)
                if "failed" in notes:
                    notes.setdefault("attempts", []).append(notes.pop("failed"))
                    self._save_notes(s["step"], notes, phase_dir)
                if self._confirmed(s):
                    continue
                self._move_reasons(s, phase_dir)
                report = self._report(s["step"], phase_dir)
                said = self._said(report)
                if said:
                    self._save_notes(s["step"], {**notes, "attempts": notes.get("attempts", []) + [said]}, phase_dir)
                    self._write_whole(self._report_file(s["step"], phase_dir), {k: v for k, v in report.items() if k == "deviation"})
                    s.update({key: self.MOVED for key in report if key != "deviation"})
            if index != self._read_json(index_file):
                self._write_whole(index_file, index)
                self._unstage_index(phase_dir)

    def _crash_note(self, step_num: int) -> str:
        """Claude가 비정상 종료했으면 종료 코드와 오류 출력. 다음 호출이 출력 파일을 덮어쓰기 전에 attempts에 남긴다."""
        output = self._read_output(step_num)
        if not output.get("exitCode"):
            return ""
        return f"\n\nClaude 비정상 종료 (exit {output['exitCode']})\n{(output['stderr'] or output['stdout']).strip()[-3000:]}"

    def _open_attempt(self, step_num: int):
        """이제부터 생기는 달라진 점보다 먼저 있던 ADR을 가려낼 수 있게 지금의 마지막 ADR 번호를 적어 둔다."""
        self._save_notes(step_num, {**self._read_notes(step_num), "last_adr": max(self._adr_numbers(), default=0)})

    def _number_changes(self, step: dict, found: list):
        """확정할 달라진 점마다 바뀌지 않는 번호를 붙인다. 내용은 커밋되지 않는 파일에만 남는다."""
        notes = self._read_notes(step["step"])
        before, numbered = self._adrs_before(step, notes), notes.get("numbered", {})
        # 번호를 붙인 뒤 확정하기 전에 중단됐던 것은 다시 붙이지 않는다
        kept = {numbered.get(self._change_no(self._phase_dir, step, k))
                for k in range(len(step.get("changes", [])) + 1, len(before) + 1)}
        for what in self._split_changes(self._report(step["step"]).get("deviation", "")) + found:
            if what not in kept:
                before.append(notes.get("last_adr", max(self._adr_numbers(), default=0)))
                numbered[self._change_no(self._phase_dir, step, len(before))] = what
        if before:
            step["changes"] = before
            # 출력 파일이 없어져도 직접 대조해야 하는 번호를 알 수 있게 커밋되는 index.json에도 남긴다. 이유는 남기지 않는다
            unreviewed = {k for k in range(1, len(before) + 1)
                          if numbered.get(self._change_no(self._phase_dir, step, k), "").startswith(self.UNREVIEWED)}
            if unreviewed:
                step["unreviewed"] = sorted(unreviewed.union(step.get("unreviewed", [])))
            self._save_notes(step["step"], {**notes, "numbered": numbered, "changes": before})

    def _keep_attempt(self, step_num: int, err_msg: Optional[str] = None):
        """기록을 켰으면 끝난 시도의 실패 메시지와 보고를 쌓고, 다음 시도의 보고로 읽히지 않게 보고 파일을 지운다."""
        report = self._report(step_num) if self._record else {}
        if not self._record or not (err_msg or report):
            return
        said = self._said(report)
        if said not in (err_msg or ""):
            err_msg = "\n\n".join(filter(None, (err_msg, said)))
        notes = self._read_notes(step_num)
        notes.pop("failed", None)  # err_msg에 들어 있다
        for key, text in (("attempts", err_msg), ("deviations", report.get("deviation"))):
            if text:
                notes.setdefault(key, []).append(text)
        self._save_notes(step_num, notes)
        if report:
            self._report_file(step_num).unlink()

    def _report(self, step_num: int, phase_dir: Optional[Path] = None) -> dict:
        """step의 AI가 보고 파일에 적은 칸. 문자열이 아니거나 글자가 없는 것은 뺀다.
        손으로 쓴 JSON이라 깨지기 쉽다. 깨졌으면 적은 이유를 잃지 않게 통째로 실패 이유로 본다."""
        try:
            text = self._report_file(step_num, phase_dir).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return {}
        try:
            data = json.loads(text)
        except ValueError:
            data = {"error_message": text}
        fields = data if isinstance(data, dict) else {}
        return {key: text.strip() for key in self.REASON_FIELDS if isinstance(text := fields.get(key), str) and re.search(r"\w", text)}

    @staticmethod
    def _said(report: dict) -> str:
        """보고 파일에 적은 실패·blocked 이유."""
        return "\n\n".join(text for key, text in report.items() if key != "deviation")

    # --- 검토 (기록을 켰을 때만) ---

    def _review(self, step: dict) -> Optional[str]:
        """구현한 AI와 다른 새 세션이 지시·docs와 실제 변경을 대조해 보고에서 빠진 달라진 점을 찾고, 모두 번호를 붙인다.
        찾은 것이 있어도 구현을 다시 시키지 않는다. 검토하지 못했으면 없음으로 넘기지 않고 그 사실을 항목으로 남긴다.
        검토하는 AI는 읽기만 하므로 그사이 바뀐 파일은 사용자가 고친 것이다. 그대로 두고 AC와 검토를 다시 한다.
        바뀐 내용이 AC를 통과하지 못하면 재시도용 메시지를 돌려준다."""
        num, head = step["step"], self._head()
        for _ in range(self.REVIEW_TRIES):
            seen, found, problem = None, [], ""
            try:
                seen = self._review_target(head)
                with progress_indicator(f"Step {num}: 검토"):
                    found = self._parse_review(self._ask_reviewer(self._build_review_prompt(step, head, seen[1])))
            except subprocess.TimeoutExpired as e:
                problem = f"시간 초과 ({int(e.timeout)}초)"
            except (OSError, ValueError) as e:
                problem = " ".join(str(e).split())[:300]
            if seen and self._changed_since(head, seen):
                problem = "검토하는 동안 파일이 바뀌었다"
                protected = self._check_protected()
                if protected:
                    print(f"  WARN: {protected.splitlines()[0]}. 검토하는 동안 사용자가 고친 것으로 보고 그대로 둡니다.")
                    self._freeze_protected()
                err_msg = self._gate(num)
                if err_msg:
                    return err_msg
            if not problem:
                break
            print(f"  WARN: Step {num} 검토 실패: {problem}")

        if problem:
            found = [f"{self.UNREVIEWED}: {problem}. 보고에서 빠진 달라진 점이 있는지 모른다"]
        elif found:
            print(f"  검토: Step {num}의 보고에 없던 달라진 점 {len(found)}개")
            found = [f"검토에서 발견: {change}" for change in found]
        self._number_changes(step, found)
        return None

    def _review_target(self, head: str) -> tuple:
        """검토하는 AI에게 보이는 것: docs와 step 지시를 포함한 보호 파일, 실제 변경."""
        return self._protected_snapshot(), self._step_diff(head)

    def _changed_since(self, head: str, seen: tuple) -> bool:
        """검토를 시작한 뒤 파일이 바뀌었는가. 확인할 수 없으면 바뀐 것으로 본다."""
        try:
            return self._review_target(head) != seen
        except (OSError, ValueError):
            return True

    def _ask_reviewer(self, prompt: str) -> str:
        """읽기 도구만 준 claude의 답. 변경 내용이 커서 프롬프트는 인자가 아니라 stdin으로 넘긴다."""
        r = subprocess.run(
            ["claude", "-p", "--tools", "Read,Grep,Glob", "--strict-mcp-config"],
            input=prompt, cwd=self._root, capture_output=True, timeout=self.REVIEW_TIMEOUT,
            text=True, encoding="utf-8", errors="replace",
        )
        if r.returncode != 0:
            raise ValueError(f"exit {r.returncode} {r.stderr or r.stdout}")
        return r.stdout

    @classmethod
    def _parse_review(cls, answer: str) -> list:
        """답의 끝에 있는 JSON 배열에서 달라진 점과 이유를 꺼낸다. 형식이 다르면 ValueError."""
        m = re.search(r"^\s*(\[.*\])\s*(```)?\s*\Z", answer, re.M | re.S)
        if not m:
            raise ValueError(f"답을 읽을 수 없다: {answer[-200:]}")
        changes = []
        for item in json.loads(m.group(1)):
            what, why = (item.get("what"), item.get("why")) if isinstance(item, dict) else (None, None)
            if not isinstance(what, str) or not re.search(r"\w", what):
                raise ValueError(f"답의 항목을 읽을 수 없다: {item}")
            why = why if isinstance(why, str) and why.strip() else "모름"
            changes.append(" ".join(f"{what} — 이유: {why}".split()))
        return [change for change in changes if not cls._says_no_change(change)]

    def _build_review_prompt(self, step: dict, head: str, diff: str) -> str:
        if len(diff) > self.REVIEW_DIFF_LIMIT:
            diff = (f"{diff[:self.REVIEW_DIFF_LIMIT]}\n\n(여기서 잘렸다. 바뀐 파일은 모두 아래와 같다. 잘린 파일은 직접 열어 확인하라)\n"
                    f"{self._step_diff(head, '--name-status')}")
        step_md = (self._phase_dir / f"step{step['step']}.md").read_text(encoding="utf-8")
        earlier = "\n".join(self._earlier_changes(step["step"])) or "없음"
        numbered = "\n".join(self._read_notes(step["step"]).get("numbered", {}).values())
        confirmed = f"## 앞선 실행에서 확정된 점\n\n{numbered}\n\n---\n\n" if numbered else ""
        still_there = (
            " 앞선 실행에서 확정된 점은 사용자가 그 뒤에 빼기로 했을 수 있다. 지금 지시나 docs가 만들지 말라고 하는데 코드에 남아 있으면 다시 적어라. "
            "이미 커밋돼 실제 변경에 안 보일 수 있으니 파일을 열어 확인하라. 그 밖에는 다시 적지 마라." if numbered else "")
        return (
            f"당신은 {self._project} 프로젝트의 검토자입니다. 다른 AI가 아래 step을 구현했고 AC를 통과했습니다. "
            f"지시·docs와 실제 변경을 대조해, 다르게 만들고도 보고하지 않은 점을 찾으세요.\n\n"
            f"{self._load_guardrails()}\n\n---\n\n"
            f"## step 지시\n\n{step_md}\n\n---\n\n"
            f"## 이미 보고된 점\n\n{self._report(step['step']).get('deviation')}\n\n---\n\n"
            f"{confirmed}"
            f"## 실패한 앞선 시도의 보고\n\n{earlier}\n\n---\n\n"
            f"## 실제 변경\n\n{diff or '(바뀐 파일 없음)'}\n\n---\n\n"
            f"## 검토 규칙\n\n"
            f"1. 파일을 고치지 마라. 필요하면 파일을 열어 확인하라.\n"
            f"2. 지시나 docs가 정한 것과 실제 변경이 다른 점만 찾아라: 다른 방법으로 만든 것, 빠뜨린 것, 시키지 않았는데 더한 것. "
            f"테스트 파일을 더한 것, 지시가 정하지 않은 세부를 고른 것, 코드 품질 의견은 적지 마라.\n"
            f"3. 이미 보고된 점은 다시 적지 마라. 실패한 앞선 시도의 보고에만 있고 지금 코드에 남아 있는 점은 적어라.{still_there}\n"
            f"4. 이유는 보고나 코드에 근거가 있을 때만 적어라. 없으면 \"모름\"이라고 적어라. 지어내지 마라.\n"
            f"5. 답의 마지막에 JSON 배열 하나를 적어라: [{{\"what\": \"달라진 점\", \"why\": \"이유\"}}]. 없으면 []를 적어라.\n"
        )

    def _step_diff(self, head: str, *options) -> str:
        """head와 지금 파일의 차이."""
        return self._git_on_files("diff", "--cached", "--no-color", "--no-ext-diff", *options, head)

    def _code_files(self) -> dict:
        """지금 코드의 파일마다 내용 해시. 커밋했는지와 상관없이 파일 내용이 같으면 같다.
        _git_on_files가 빼는 hook, 설정, 실행기도 AC의 결과를 바꾸므로 넣는다. docs와 CLAUDE.md는 넣지 않는다."""
        listed = [line.split("\t", 1) for line in self._git_on_files("ls-files", "-s", "-z").split("\0") if line]
        harness = {p: h for p, h in self._protected_snapshot().items() if p.startswith((".claude/", "scripts/"))}
        return {**{path: entry for entry, path in listed}, **harness}

    def _git_on_files(self, *command) -> str:
        """지금 파일을 모두 올린 상태에서 본 git의 출력. 커밋될 때처럼 새 파일도 넣되, 사용자가 올려 둔 것을 건드리지 않게 index 사본에서 한다.
        docs와 step 파일은 구현한 AI가 바꿀 수 없으므로, 거기에 있는 차이는 사용자가 커밋하지 않은 변경이라 뺀다."""
        paths = ["--", ":/", ":(exclude)phases", *(f":(exclude){p}" for p in self.PROTECTED)]
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp, "index"))}
            index = Path(self._root, self._git_text("rev-parse", "--git-path", "index").strip())
            if index.exists():
                shutil.copy2(index, env["GIT_INDEX_FILE"])  # git은 index의 수정 시각으로 바뀐 파일을 가려낸다
            self._git_text("add", "-A", env=env)
            return self._git_text(*command, *paths, env=env)

    def _git_text(self, *args, env: Optional[dict] = None) -> str:
        """git의 출력. 실패하면 변경이 없는 것으로 읽히지 않게 ValueError를 낸다. UTF-8이 아닌 파일이 있어도 멈추지 않는다."""
        r = subprocess.run(["git", *args], cwd=self._root, env=env,
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode != 0:
            raise ValueError(f"git {args[0]} 실패 (exit {r.returncode}) {r.stderr}")
        return r.stdout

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
        """실행 시작 때의 보호 파일 상태를 기준으로 기록한다. HEAD가 아니라 이 시점이 기준이다.
        기록을 켰으면 되돌릴 수 있게 사본도 만든다."""
        self._protected = self._protected_snapshot()
        if self._record:
            self._drop_start_copy()
            self._start_copy = self._copy_protected("start", self._protected)

    def _changed_protected(self, start: dict) -> list:
        now = self._protected_snapshot()
        return sorted(p for p in start.keys() | now.keys() if start.get(p) != now.get(p))

    def _check_protected(self) -> Optional[str]:
        """보호 파일이 기준과 달라졌으면 재시도용 메시지, 같으면 None."""
        changed = self._changed_protected(self._protected)
        if not changed:
            return None
        return (
            f"보호 파일 변경: {', '.join(changed)}\n\n"
            f"이 파일들을 실행 시작 때 상태로 되돌려라. 추적 중인 파일은 `git checkout -- <파일>`로 되돌리고, "
            f"새로 만든 파일은 지운다."
        )

    # 아래는 기록을 켰을 때만 쓴다. 커밋하지 않은 ADR과 사용자의 편집은 git checkout으로 되돌리면 사라지므로 실행기가 사본으로 되돌린다.

    def _copies_dir(self) -> Path:
        """사본을 두는 곳. 커밋되지 않고 git clean에도 지워지지 않게 .git 안에 둔다."""
        return Path(self._root, self._git_text("rev-parse", "--git-path", "harness-protected").strip())

    def _copy_protected(self, kind: str, paths) -> Path:
        folder = self._copies_dir() / f"{kind}-{datetime.now(self.TZ):%Y%m%d-%H%M%S-%f}"
        folder.mkdir(parents=True)
        try:
            for p in paths:
                src, dst = Path(self._root, p), folder / p
                if src.is_file():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
        except OSError:
            shutil.rmtree(folder, ignore_errors=True)  # 다 만들지 못한 사본으로 되돌리면 내용을 잃는다
            raise
        return folder

    def _drop_start_copy(self):
        if self._start_copy:
            shutil.rmtree(self._start_copy)
            self._start_copy = None

    def _restore_protected(self) -> Optional[str]:
        """구현하는 동안 바뀐 보호 파일을 시작할 때의 내용으로 되돌리고 재시도용 메시지를 돌려준다. 바뀌지 않았으면 None.
        사용자가 고친 것일 수도 있으므로 되돌리기 직전의 내용을 남기고 어디 있는지 알린다."""
        changed = self._changed_protected(self._protected)
        if not changed:
            return None
        names = ", ".join(changed)
        self._kept.append(f"보호 파일을 실행 시작 때 내용으로 되돌렸습니다: {names}. 되돌리기 직전의 내용: {self._copy_protected('changed', changed)}")
        print(f"  WARN: {self._kept[-1]}")
        for p in sorted(changed, key=lambda p: p in self._protected):  # 새로 생긴 파일부터 지운다
            path = Path(self._root, p)
            if not path.is_symlink() or p not in self._protected:
                path.unlink(missing_ok=True)
            if p in self._protected:
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(self._start_copy / p, path)
        return f"보호 파일 변경: {names}\n\n실행기가 이 파일들을 실행 시작 때 상태로 되돌렸다. 다시 바꾸지 마라."

    def _check_unrestored(self):
        """지난 실행이 강제로 종료되거나 오류로 끝나 보호 파일을 되돌리지 못했을 수 있으면 한 번 멈추고 시작할 때의 사본이 어디 있는지 알린다.
        사용자가 그 뒤에 고친 것인지는 알 수 없으므로 대신 되돌리지 않는다. 다음 실행은 지금 내용으로 시작한다.
        사라진 ADR을 기록이 틀린 것으로 알리지 않게 기록 검사보다 먼저 본다."""
        if self._run_git("config", "--local", "--get", "harness.record").returncode != 0:
            return
        found = []
        for copy in sorted(self._copies_dir().glob("start-*")):
            start = {f.relative_to(copy).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest() for f in copy.rglob("*") if f.is_file()}
            changed = self._changed_protected(start)
            if changed:
                kept = copy.rename(copy.with_name(copy.name.replace("start", "interrupted", 1)))
                found.append(f"{', '.join(changed)}. 시작할 때의 내용: {kept}")
            else:
                shutil.rmtree(copy)
        if found:
            print("\n  ERROR: 지난 실행이 보호 파일을 되돌리지 못한 채 강제로 종료되거나 오류로 끝났고, 보호 파일이 그 실행을 시작할 때와 달라 실행하지 않습니다.")
            for line in found:
                print(f"    - {line}")
            print("  구현하는 AI가 바꾼 것이면 위의 내용으로 되돌리고 다시 실행하세요. 직접 고친 것이면 그대로 다시 실행하면 됩니다.")
            sys.exit(1)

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

        reason = "시간 초과" if result["timedOut"] else "실행 불가" if result["exitCode"] is None else f"exit {result['exitCode']}"
        err_msg = None if reason == "exit 0" else f"AC 실패 ({reason})\n\n{result['output'][-3000:]}"
        if self._record and err_msg:
            # _keep_attempt가 attempts에 쌓기 전에 강제로 종료되면 다음 실행이 _put_away_reasons에서 쌓는다
            self._save_notes(step_num, {**self._read_notes(step_num), "failed": err_msg})

        output = self._read_output(step_num)
        output["ac"] = result
        self._write_json(self._phase_dir / f"step{step_num}-output.json", output)
        return err_msg

    def _verify(self, step: dict) -> Optional[str]:
        """completed 보고를 검증한다. 확정해도 되면 None, 아니면 재시도용 메시지."""
        missing = None
        if self._record:
            report = self._report(step["step"]).get("deviation")
            if not report or "[확인 필요" in report:
                missing = (
                    f"완료 보고의 deviation이 없거나 비어 있거나 다 적지 않았다\n\n"
                    f"phases/{self._phase_dir_name}/{self._report_file(step['step']).name}에 {{\"deviation\": \"...\"}} 형식으로 "
                    f"계획과 달라진 점, 발견한 것, 그렇게 한 이유를 문자열로 적어라. 다른 것이 없으면 \"없음\"이라고 적어라."
                )
        err_msg = "\n\n".join(filter(None, (missing, self._gate(step["step"])))) or None
        return self._review(step) if self._record and err_msg is None else err_msg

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
                print(f"  Error: {self._reason(s, 'error_message', 'unknown')}")
                print(f"  Fix and reset status to 'pending' to retry.")
                sys.exit(1)
            if s["status"] == "blocked":
                print(f"\n  ⏸ Step {s['step']} ({s['name']}) blocked.")
                print(f"  Reason: {self._reason(s, 'blocked_reason', 'unknown')}")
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
        if self._record:
            self._move_reasons(written, self._phase_dir)
            self._unstage_index(self._phase_dir)
        target = self._find_step(snapshot, step_num)
        for key in self.AGENT_FIELDS:
            if key in written:
                target[key] = written[key]
        self._write_json(self._index_file, snapshot)
        return snapshot

    def _confirm_step(self, index: dict, step: dict):
        """검증을 통과한 step만 확정한다. completed_at은 실행기만 기록한다."""
        step["completed_at"] = self._stamp()
        if step.get("blocked_reason") == self.MOVED:
            del step["blocked_reason"]
        self._write_json(self._index_file, index)
        self._keep_attempt(step["step"])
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
            preamble = self._build_preamble(guardrails, step_context, prev_error, step_num)
            if self._record:
                self._open_attempt(step_num)

            tag = f"Step {step_num}/{self._total - 1} ({done} done): {step_name}"
            if attempt > 1:
                tag += f" [retry {attempt}/{self.MAX_RETRIES}]"

            head = self._head()
            err_msg, crash = None, ""
            self._unrestored = True
            try:
                with progress_indicator(tag) as pi:
                    self._invoke_claude(step, preamble)
                if self._record:
                    crash = self._crash_note(step_num)
            except subprocess.TimeoutExpired as e:
                err_msg = f"Claude 호출 시간 초과 ({int(e.timeout)}초)"
            finally:
                self._undo_agent_commits(head)  # 커밋에 든 index.json을 staging에서 내릴 수 있게 먼저 되돌린다
                index = self._sync_index(snapshot, step_num)
                restored = self._restore_protected() if self._record else None
                self._unrestored = False
            elapsed = int(pi.elapsed)
            s = self._find_step(index, step_num)

            # 기록을 켰으면 AI가 적은 실패·blocked 이유는 index.json이 아니라 보고 파일에 있다
            said = self._said(self._report(step_num)) if self._record else ""
            if self._record and (err_msg or restored):
                err_msg = "\n\n".join(filter(None, (err_msg, said, restored)))
            if restored:
                crash += f"\n\n{self._kept[-1]}"
            elif err_msg is None and not self._record:
                err_msg = self._check_protected()
            if err_msg is None:
                if s["status"] == "completed":
                    err_msg = self._verify(s)
                    if err_msg is None:
                        self._confirm_step(index, s)
                        print(f"  ✓ Step {step_num}: {step_name} [{elapsed}s]")
                        return True
                elif s["status"] == "blocked":
                    reason = said or s.get("blocked_reason", "")
                    self._keep_attempt(step_num, f"blocked: {reason}")
                    if self._record:
                        s["blocked_reason"] = self.MOVED
                    s["blocked_at"] = self._stamp()
                    self._write_json(self._index_file, index)
                    print(f"  ⏸ Step {step_num}: {step_name} blocked [{elapsed}s]")
                    print(f"    Reason: {reason}")
                    self._update_top_index("blocked")
                    sys.exit(2)
                else:
                    err_msg = str(said or s.get("error_message") or "Step did not update status")

            self._keep_attempt(step_num, err_msg + crash)
            s.pop("summary", None)
            if attempt < self.MAX_RETRIES:
                s["status"] = "pending"
                s.pop("error_message", None)
                self._write_json(self._index_file, index)
                prev_error = err_msg
                print(f"  ↻ Step {step_num}: retry {attempt}/{self.MAX_RETRIES} — {err_msg.splitlines()[0]}")
            else:
                s["status"] = "error"
                s["error_message"] = self.MOVED if self._record else f"[{self.MAX_RETRIES}회 시도 후 실패] {err_msg}"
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
            prev_error = self._reason(step, "error_message")
            step.pop("error_message", None)
            if step["status"] == "completed":
                # 완료 보고 뒤 확정 전에 중단된 step: 에이전트 없이 검증만 다시 한다
                prev_error = self._verify(step)
                if prev_error is None:
                    self._confirm_step(index, step)
                    print(f"  ✓ Step {step['step']}: {step['name']} (재개 후 AC 통과)")
                    continue
                self._keep_attempt(step["step"], prev_error)
                step["status"] = "pending"
                step.pop("summary", None)
                reason = "AC 실패" if "AC 실패" in prev_error else prev_error.splitlines()[0]
                print(f"  ↻ Step {step['step']}: 재개 후 {reason} — 에이전트로 이어 갑니다")

            if self._record:
                self._keep_attempt(step["step"])  # pending으로 되돌린 step에 남은 보고는 새 보고가 아니다
                before = self._adrs_before(step, self._read_notes(step["step"]))
                if before:
                    step["changes"] = before
                # 옛 완료 시각이 남으면 중단 뒤 재개할 때 검증을 건너뛰고, 기록이 남은 계획이 완료로 보인다
                step.pop("completed_at", None)
                index.pop("completed_at", None)
                self._reopen_top_index()
            step.setdefault("started_at", self._stamp())
            self._write_json(self._index_file, index)
            self._execute_single_step(step, guardrails, prev_error)

    def _recheck_acs(self):
        """기록만 남기고 멈춘 뒤 코드가 바뀌었으면 완료로 기록하기 전에 모든 step의 AC를 다시 실행한다. 실패하면 종료 코드 1.
        확인한 코드의 해시를 마지막 step의 기록용 파일에 적어 두고 견준다. 견줄 수 없으면 바뀐 것으로 본다."""
        index = self._read_json(self._index_file)
        last = index["steps"][-1]["step"]
        checked = self._read_notes(last)
        # 해시가 없으면 이번에 확정한 step이 있거나 이미 완료한 계획이면 멈춘 적이 없는 것이다
        stopped = "code" in checked or not (self._acs or "completed_at" in index)
        files = self._read_code_files()
        if stopped and (not files or self._code_id(files) != checked.get("code")):
            print("\n  지난번에 멈춘 뒤 코드가 바뀌었거나 그대로인지 알 수 없어, 완료하기 전에 모든 step의 AC를 다시 실행합니다.")
            rounds = []  # 한 바퀴 도는 동안 바뀐 파일
            while len(rounds) < self.RECHECK_ROUNDS and (not rounds or rounds[-1]):
                if rounds:
                    print(f"  AC를 실행하는 동안 파일이 바뀌어 다시 실행합니다: {', '.join(sorted(rounds[-1]))}")
                self._run_all_acs(index)
                before, files = files, self._read_code_files()
                rounds.append({p for p in before.keys() | files.keys() if before.get(p) != files.get(p)})
            # 돌 때마다 바뀐 파일은 AC가 다시 쓰는 생성물이다. 막으면 풀 방법이 없으므로 넘어간다
            unchecked = sorted(rounds[-1] - set.intersection(*rounds))
            if unchecked:
                print(f"\n  ERROR: AC를 실행하는 동안 파일이 계속 바뀌어 완료로 기록하지 않습니다: {', '.join(unchecked)}")
                print("  고치는 중이면 다 고친 뒤 다시 실행하세요. AC가 돌 때마다 새로 만드는 파일이면 .gitignore에 넣고 다시 실행하세요.")
                sys.exit(1)
            if rounds[-1]:
                print(f"  AC가 돌 때마다 다시 쓰는 파일로 보고 넘어갑니다: {', '.join(sorted(rounds[-1]))}")
        self._save_notes(last, {**self._read_notes(last), "code": self._code_id(files)})

    def _run_all_acs(self, index: dict):
        """모든 step의 AC를 실행한다. 하나라도 실패하면 모두 보여 주고 종료 코드 1로 멈춘다."""
        failed = []
        for s in index["steps"]:
            num = s["step"]
            try:
                if num not in self._acs:
                    self._acs[num] = self._extract_ac((self._phase_dir / f"step{num}.md").read_text(encoding="utf-8"))
                err_msg = self._gate(num)
            except (OSError, ValueError) as e:
                err_msg = f"AC를 읽을 수 없음: {e}"
            if err_msg:
                self._keep_attempt(num, err_msg)
                failed.append(f"Step {num} ({s['name']}): {err_msg.splitlines()[0]}")
        if failed:
            print("\n  ERROR: AC를 통과하지 못해 완료로 기록하지 않습니다. 코드를 고치고 다시 실행하거나, 다시 만들 step의 status를 'pending'으로 되돌리세요.")
            for line in failed:
                print(f"    - {line}")
            print(f"  AC의 출력: phases/{self._phase_dir_name}/step*-output.json의 ac")
            sys.exit(1)

    def _read_code_files(self) -> dict:
        """지금 코드의 파일. 읽을 수 없으면 비어 있다."""
        try:
            return self._code_files()
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _code_id(files: dict) -> Optional[str]:
        return hashlib.sha256(json.dumps(sorted(files.items())).encode("utf-8")).hexdigest() if files else None

    def _finalize(self):
        index = self._read_json(self._index_file)
        unconfirmed = [f"Step {s['step']} ({s.get('status')})" for s in index["steps"] if not self._confirmed(s)]
        if unconfirmed:
            print(f"\n  ERROR: 확정되지 않은 step이 있어 phase를 완료로 기록하지 않습니다: {', '.join(unconfirmed)}")
            sys.exit(1)
        if self._record:
            self._recheck_acs()
            self._check_record()
            # 완료한 뒤에 바뀐 코드는 다른 계획의 것일 수 있으므로 견주지 않는다
            last = index["steps"][-1]["step"]
            self._save_notes(last, {k: v for k, v in self._read_notes(last).items() if k != "code"})

        index["completed_at"] = self._stamp()
        self._write_json(self._index_file, index)
        self._update_top_index("completed")

        self._stage_all()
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
