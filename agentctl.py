#!/usr/bin/env python3
"""agentctl: run orchestration roles on external CLIs with persistent, resumable sessions.

Each (role, scope) pair owns one CLI session that is resumed on every call, so a model
keeps what it already read instead of re-exploring the repo. When a session grows past
its role's limit it writes a handoff note and a fresh session starts from that note.
The caller sees one header line plus the model's capped final message; raw output,
full replies and a usage ledger live under .orch/ in the main checkout. Every header also
reports the calling orchestrator's own context size, so it knows when to hand off.

Roles and prompt templates are defined in roles.json next to this file. Which CLI, model and
effort each role runs on is the owner's choice, kept in config.json beside it (see `config`);
roles.json ships with none, and a role runs only once it is configured.
Pass `-` as TASK for work that belongs to no task (research, decisions, discussions);
its notes go to .orch/topics/<scope>/ and read-only roles check out the default branch.

Usage:
  agentctl.py new TASK [--base main] [--issue N]
  agentctl.py run TASK|- ROLE [--do TEMPLATE] [-m TEXT | -f FILE] [--scope S] [--ref REF]
                  [--findings PATH] [--memo PATH] [--fresh] [--max-chars N]
  agentctl.py attach TASK|- ROLE [--scope S]
  agentctl.py stop TASK|- ROLE [--scope S]
  agentctl.py verify TASK [--full]
  agentctl.py status [TASK]
  agentctl.py journal
  agentctl.py clean TASK
  agentctl.py config [show]
  agentctl.py config set ROLE[,ROLE...] [--cli CLI] [--model M] [--effort E] [--tools T] [--trailer T]
  agentctl.py config reset ROLE|all
  agentctl.py config check [ROLE]
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent
# The owner's per-role CLI, model and effort; untracked, so updating the skill keeps it.
CONFIG_PATH = SKILL_DIR / "config.json"
SUPPORTED_CLIS = ("claude", "omp", "copilot")
ROLE_SETTINGS = ("cli", "model", "effort", "tools", "trailer")
READ_TOOLS = "Read,Grep,Glob,Bash"
WRITE_TOOLS = READ_TOOLS + ",Edit,Write"
CHECK_PROMPT = "Reply with exactly: OK"
CHECK_TIMEOUT_SECONDS = 300

HANDOFF_PROMPT = (
    "Your session is being rotated to keep context small. Write a handoff note to {path} "
    "(at most 60 lines) for a fresh session of yourself: what you learned about the code "
    "relevant to this task (files, line ranges, invariants), decisions made and why, what "
    "is done, what is open. No pleasantries. Reply only with: HANDOFF WRITTEN."
)
BRIEF_CHANGED_NOTE = (
    "NOTE: the brief changed since your last turn. Re-read {brief}; its Changelog says what "
    "changed and why. Drop any plan or assumption that conflicts with it."
)
# Where a checkout keeps its own agent skills; roles.json `repo_skills` globs match directory names here.
REPO_SKILL_DIRS = (".claude/skills", ".agents/skills", ".github/skills")
RETRY_DELAY_SECONDS = 20
COPILOT_DOLLARS_PER_CREDIT = 0.01
VERIFY_TAIL_LINES = 25
# Every orchestrator turn re-sends its whole context, so its size drives Claude plan usage.
# Past orchestrator sessions ran at a median of 400k+ tokens; these limits keep turns ~3x cheaper.
ORCHESTRATOR_HANDOFF_SOFT_TOKENS = 150_000
ORCHESTRATOR_HANDOFF_HARD_TOKENS = 250_000
TRANSCRIPT_TAIL_BYTES = 1_000_000
NO_TASK = "-"


def git(*args: str, cwd: Path | None = None) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def find_main_checkout() -> Path:
    try:
        return Path(git("rev-parse", "--path-format=absolute", "--git-common-dir")).parent
    except subprocess.CalledProcessError:
        sys.exit("agentctl must run inside a git repository")


REPO = find_main_checkout()
ORCH = REPO / ".orch"
WT_ROOT = REPO.parent / f"{REPO.name}-wt"


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def load_roles() -> dict:
    """roles.json with the owner's settings from config.json laid over each role, field by field."""
    roles = read_json(SKILL_DIR / "roles.json")
    for name, override in read_json(CONFIG_PATH).items():
        if name not in roles:
            sys.exit(f"{CONFIG_PATH}: unknown role {name!r}; roles: {', '.join(roles)}")
        roles[name] = {**roles[name], **override}
    return roles


ROLES = load_roles()


def require_role(name: str | None) -> dict:
    if not name:
        sys.exit(f"pass a role; roles: {', '.join(ROLES)}")
    return ROLES.get(name) or sys.exit(f"unknown role {name!r}; roles: {', '.join(ROLES)}")


def is_configured(role: dict) -> bool:
    return bool(role.get("cli") and role.get("model"))


def require_configured(name: str) -> dict:
    role = require_role(name)
    if not is_configured(role):
        sys.exit(f"role {name} has no CLI and model yet; set them with: "
                 f"agentctl.py config set {name} --cli <{'|'.join(SUPPORTED_CLIS)}> --model <id>")
    return role


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def task_dir(task: str) -> Path:
    return ORCH / "tasks" / task


def default_branch() -> str:
    try:
        return git("symbolic-ref", "--short", "refs/remotes/origin/HEAD", cwd=REPO).removeprefix("origin/")
    except subprocess.CalledProcessError:
        return git("rev-parse", "--abbrev-ref", "HEAD", cwd=REPO)


def load_task(task: str) -> dict:
    meta = read_json(task_dir(task) / "task.json")
    if not meta:
        sys.exit(f"unknown task {task!r}; create it with: agentctl.py new {task}")
    return meta


def resolve_context(task_arg: str, role: dict, scope: str | None) -> tuple[dict, Path, str]:
    """Return (task meta, notes dir, session scope key) for a task id or for `-` (no task)."""
    if task_arg != NO_TASK:
        task = load_task(task_arg)
        if role["scope"] == "task":
            return task, task_dir(task_arg), task_arg
        if not scope:
            sys.exit(f"role scope is '{role['scope']}': pass --scope <name>")
        return task, task_dir(task_arg), scope
    if role["scope"] == "task":
        sys.exit("this role works on a task; pass a task id instead of '-'")
    if not scope:
        sys.exit("work without a task needs --scope <topic>")
    base = default_branch()
    notes = ORCH / "topics" / scope
    notes.mkdir(parents=True, exist_ok=True)
    return {"task": f"{NO_TASK}{scope}", "branch": base, "base": base, "worktree": None}, notes, scope


def branch_exists(branch: str) -> bool:
    probe = ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"]
    return subprocess.run(probe, cwd=REPO, capture_output=True).returncode == 0


def exclude_orch_dir() -> None:
    """Keep .orch/ untracked through the clone-local exclude file, so no repo needs a .gitignore entry."""
    exclude = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir")) / "info" / "exclude"
    lines = exclude.read_text(encoding="utf-8").splitlines() if exclude.exists() else []
    if "/.orch/" not in lines:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text("\n".join([*lines, "/.orch/"]) + "\n", encoding="utf-8")


def issue_section(number: str) -> str:
    """Fetch an issue's title and body with gh so its text lands in the brief without passing through the caller."""
    view = subprocess.run(["gh", "issue", "view", number, "--json", "title,body,url"], cwd=REPO,
                          capture_output=True, text=True)
    if view.returncode != 0:
        sys.exit(f"gh issue view {number} failed: {view.stderr.strip()}")
    issue = json.loads(view.stdout)
    return f"\n## Issue text (#{number}, {issue['url']})\n\n### {issue['title']}\n\n{issue['body'].strip()}\n"


def cmd_new(args: argparse.Namespace) -> None:
    exclude_orch_dir()
    tdir = task_dir(args.task)
    branch = f"agent/{args.task}"
    worktree = WT_ROOT / args.task
    if not worktree.exists():
        if branch_exists(branch):
            git("worktree", "add", str(worktree), branch, cwd=REPO)
        else:
            git("worktree", "add", "-b", branch, str(worktree), args.base, cwd=REPO)
    write_json(tdir / "task.json", {
        "task": args.task, "branch": branch, "base": args.base, "worktree": str(worktree),
        "issue": args.issue,
    })
    brief = tdir / "brief.md"
    if not brief.exists():
        text = (SKILL_DIR / "brief-template.md").read_text(encoding="utf-8").replace("{task}", args.task)
        if args.issue:
            text = text.replace("Issue: #<n>", f"Issue: #{args.issue}") + issue_section(args.issue)
        brief.write_text(text, encoding="utf-8")
    print(f"task {args.task}: worktree {worktree} on {branch} (base {args.base})\nbrief: {brief}")


def prepare_workdir(role_name: str, role: dict, key: str, ref: str, task: dict) -> Path:
    """Return the role's working directory, checking a read-only role's private worktree out at ref."""
    if role["worktree"] == "task":
        return Path(task["worktree"])
    workdir = WT_ROOT / f"_ro-{role_name}-{key}"
    if workdir.exists():
        git("checkout", "--detach", "--force", ref, cwd=workdir)
    else:
        git("worktree", "add", "--detach", str(workdir), ref, cwd=REPO)
    return workdir


def latest(tdir: Path, pattern: str) -> str:
    matches = sorted(tdir.glob(pattern), key=lambda p: p.stat().st_mtime)
    return str(matches[-1]) if matches else "(none yet)"


def fill(template: str, values: dict[str, str]) -> str:
    for key, value in values.items():
        template = template.replace("{" + key + "}", value)
    return template


def file_hash(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16] if path.exists() else None


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def orchestrator_context() -> int | None:
    """Context size of the Claude Code session that called us, read from its transcript's last turn."""
    session_id = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not session_id:
        return None
    transcripts = list((Path.home() / ".claude" / "projects").glob(f"*/{session_id}.jsonl"))
    if not transcripts:
        return None
    with transcripts[0].open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        handle.seek(max(0, handle.tell() - TRANSCRIPT_TAIL_BYTES))
        tail = handle.read().decode("utf-8", "ignore").splitlines()
    for line in reversed(tail):
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        usage = entry.get("message", {}).get("usage") if entry.get("type") == "assistant" else None
        if usage:
            return (usage.get("input_tokens", 0) + usage.get("cache_read_input_tokens", 0)
                    + usage.get("cache_creation_input_tokens", 0))
    return None


def orchestrator_gauge() -> tuple[str, str]:
    """Return (header suffix, advice line) about the orchestrator's own context size."""
    context = orchestrator_context()
    if context is None:
        return "", ""
    suffix = f" · orchestrator {context // 1000}k"
    if context >= ORCHESTRATOR_HANDOFF_HARD_TOKENS:
        return suffix, (f"HANDOFF NOW: orchestrator context {context // 1000}k ≥ "
                        f"{ORCHESTRATOR_HANDOFF_HARD_TOKENS // 1000}k. Finish this step, then hand off.")
    if context >= ORCHESTRATOR_HANDOFF_SOFT_TOKENS:
        return suffix, (f"HANDOFF SOON: orchestrator context {context // 1000}k ≥ "
                        f"{ORCHESTRATOR_HANDOFF_SOFT_TOKENS // 1000}k. Hand off at the next checkpoint.")
    return suffix, ""


def preamble_text(role: dict) -> str:
    """The role's preamble, naming the models configured for the other roles and this role's commit trailer."""
    values = {f"{name}_model": other.get("model") or "another model" for name, other in ROLES.items()}
    values["trailer"] = role.get("trailer") or f"Co-authored-by: {role['model']} ({role['cli']})"
    return fill((SKILL_DIR / role["preamble"]).read_text(encoding="utf-8"), values)


def effort_flag(flag: str, role: dict) -> list[str]:
    """The CLI's reasoning-effort flag, or nothing so the CLI uses its own default."""
    return [flag, role["effort"]] if role.get("effort") else []


def build_command(role: dict, session_id: str, resuming: bool, prompt: str, workdir: Path, usage_file: Path):
    """Return (argv, stdin) for one headless turn of the role's CLI."""
    preamble = preamble_text(role)
    if role["cli"] == "omp":
        argv = ["omp", "-p", "--mode", "json", "--model", role["model"], *effort_flag("--thinking", role),
                "--no-title", "--auto-approve", "--max-time", role.get("max_time", "2h"),
                "--append-system-prompt", preamble, "--cwd", str(workdir)]
        if resuming:
            argv += ["--resume", session_id]
        return argv + [prompt], None
    if role["cli"] == "copilot":
        argv = ["copilot", "--model", role["model"], *effort_flag("--reasoning-effort", role), "-s",
                "--allow-all-tools", "--allow-all-paths", "--disable-builtin-mcps", "-C", str(workdir),
                "--usage-output-file", str(usage_file),
                "--resume" if resuming else "--session-id", session_id]
        return argv + ["-p", prompt], None
    if role["cli"] == "claude":
        # Restricting tools and MCP cuts a fresh session's baseline prompt from ~19k to ~7k tokens.
        argv = ["claude", "-p", "--model", role["model"], *effort_flag("--effort", role),
                "--output-format", "json", "--strict-mcp-config", "--disable-slash-commands",
                "--tools", role.get("tools") or (WRITE_TOOLS if role["worktree"] == "task" else READ_TOOLS),
                "--exclude-dynamic-system-prompt-sections", "--dangerously-skip-permissions",
                "--append-system-prompt", preamble,
                "--resume" if resuming else "--session-id", session_id]
        return argv, prompt
    sys.exit(f"unsupported cli {role['cli']!r}")


def attach_command(record: dict) -> str:
    """The interactive command that reopens a role's session for the owner to talk to directly."""
    workdir, session_id, model = record["workdir"], record["session_id"], record["model"]
    if record["cli"] == "claude":
        return f"cd {workdir} && claude --resume {session_id} --model {model}"
    if record["cli"] == "copilot":
        return f"copilot --resume {session_id} --model {model} -C {workdir}"
    return f"cd {workdir} && omp --resume {session_id} --model {model}"


def parse_output(cli: str, stdout: str, session_id: str, usage_file: Path) -> dict:
    """Extract final text, session id, current context size and cost from a CLI's output."""
    if cli == "omp":
        events = [json.loads(line) for line in stdout.splitlines() if line.startswith("{")]
        session_id = next((e["id"] for e in events if e.get("type") == "session"), session_id)
        turns = [e["message"] for e in events if e.get("type") == "turn_end"]
        texts = [c["text"] for c in turns[-1]["content"] if c.get("type") == "text"] if turns else []
        usage = turns[-1].get("usage", {}) if turns else {}
        context = usage.get("input", 0) + usage.get("cacheRead", 0) + usage.get("cacheWrite", 0)
        cost = sum(t.get("usage", {}).get("cost", {}).get("total", 0) for t in turns)
        return {"text": "\n".join(texts), "session_id": session_id, "context": context, "cost": cost}
    if cli == "claude":
        data = json.loads(stdout)
        return {"text": data.get("result", ""), "session_id": data.get("session_id", session_id),
                "context": None, "cost": data.get("total_cost_usd")}
    usage = read_json(usage_file)
    credits = usage.get("totalNanoAiu", 0) / 1e9
    return {"text": stdout.strip(), "session_id": session_id, "context": usage.get("lastCallInputTokens"),
            "cost": credits * COPILOT_DOLLARS_PER_CREDIT if usage else None}


def run_child(argv: list[str], stdin: str | None, workdir: Path, on_start) -> subprocess.CompletedProcess:
    """Run the CLI, forwarding SIGTERM/SIGINT/SIGHUP to it so stopping agentctl never orphans a model run."""
    # An inherited open stdin makes `omp -p` wait for piped input forever, so close it.
    proc = subprocess.Popen(argv, cwd=workdir, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL)
    on_start(proc.pid)

    def forward(signum, _frame):
        proc.terminate()
        sys.exit(128 + signum)

    previous = {sig: signal.signal(sig, forward) for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    try:
        stdout, stderr = proc.communicate(stdin)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


def invoke(role: dict, record: dict, prompt: str, workdir: Path, log_path: Path, on_start) -> dict:
    """Run one turn, resuming the record's session if it has one; retry once on failure."""
    resuming = bool(record.get("session_id"))
    session_id = record.get("session_id") or str(uuid.uuid4())
    usage_file = log_path.with_suffix(".usage.json")
    argv, stdin = build_command(role, session_id, resuming, prompt, workdir, usage_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    for attempt in (1, 2):
        proc = run_child(argv, stdin, workdir, on_start)
        with log_path.open("a", encoding="utf-8") as log:
            log.write(f"### attempt {attempt} exit {proc.returncode}\n{proc.stdout}\n--- stderr\n{proc.stderr}\n")
        if proc.returncode == 0:
            break
        if attempt == 1:
            time.sleep(RETRY_DELAY_SECONDS)
    if proc.returncode != 0:
        sys.exit(f"{role['cli']} failed twice (exit {proc.returncode}); see {log_path}")
    result = parse_output(role["cli"], proc.stdout, session_id, usage_file)
    result["seconds"] = round(time.monotonic() - started)
    result["resumed"] = resuming
    return result


def needs_rotation(role: dict, record: dict) -> bool:
    if not record.get("session_id"):
        return False
    over_tokens = role.get("rotate_tokens") and (record.get("context") or 0) > role["rotate_tokens"]
    over_rounds = role.get("rotate_rounds") and record.get("rounds", 0) >= role["rotate_rounds"]
    return bool(over_tokens or over_rounds)


def repo_skills(role: dict, workdir: Path) -> list[Path]:
    """The checkout's own skills whose names match the role's `repo_skills` globs, such as its code-quality bar."""
    found: dict[str, Path] = {}
    for pattern in role.get("repo_skills", []):
        for base in REPO_SKILL_DIRS:
            for skill in sorted((workdir / base).glob(f"{pattern}/SKILL.md")):
                found.setdefault(skill.parent.name, skill)
    return list(found.values())


def compose_prompt(role: dict, record: dict, brief: Path, body: str, handoff: str | None,
                   skills: list[Path]) -> str:
    """Prefix a fresh session's first prompt with the repo's skills for the role, the brief and any handoff;
    resumed sessions get the body, plus a notice when the brief changed since their last turn."""
    if record.get("session_id"):
        if role.get("inline_brief") and record.get("brief_hash") not in (None, file_hash(brief)):
            return BRIEF_CHANGED_NOTE.replace("{brief}", str(brief)) + "\n\n" + body
        return body
    parts = []
    if role["cli"] == "copilot":  # Copilot has no system-prompt flag, so the role rides in turn one.
        parts.append(preamble_text(role))
    for skill in skills:
        parts.append(f"# Repo skill: {skill.parent.name}. This repo's bar for your role; apply it on every "
                     f"turn of this session.\n\n{skill.read_text(encoding='utf-8')}")
    if role.get("inline_brief") and brief.exists():
        parts.append(f"# Task brief ({brief}). Reference only; this turn's instruction is at the end.\n\n"
                     f"{brief.read_text(encoding='utf-8')}")
    if handoff:
        parts.append(f"# Handoff from your previous session\n\n{handoff}")
    parts.append(f"# Instruction for this turn\n\n{body}")
    return "\n\n".join(parts)


def lock_tests(task: dict, before: str, workdir: Path) -> None:
    """Record the files a tests-first turn committed, so later turns that edit them get flagged."""
    after = git("rev-parse", "--short", "HEAD", cwd=workdir)
    committed = git("diff", "--name-only", before, after, cwd=workdir).split()
    if not committed:
        return
    task["locked_tests"] = sorted(set(task.get("locked_tests", [])) | set(committed))
    task["tests_sha"] = after
    write_json(task_dir(task["task"]) / "task.json", task)


def locked_test_warning(task: dict, workdir: Path) -> str:
    if not task.get("locked_tests"):
        return ""
    touched = git("diff", "--name-only", task["tests_sha"], "HEAD", "--", *task["locked_tests"], cwd=workdir)
    if not touched:
        return ""
    files = ", ".join(touched.split())
    return (f"WARNING: locked acceptance tests changed since {task['tests_sha']}: {files}. "
            f"Inspect `git -C {workdir} diff {task['tests_sha']} HEAD -- {files.split(', ')[0]}` before accepting.")


def append_usage(entry: dict) -> None:
    ORCH.mkdir(parents=True, exist_ok=True)
    with (ORCH / "usage.jsonl").open("a", encoding="utf-8") as ledger:
        ledger.write(json.dumps(entry, ensure_ascii=False) + "\n")


def record_path_for(role_name: str, key: str) -> Path:
    return ORCH / "sessions" / f"{role_name}__{key}.json"


def cmd_run(args: argparse.Namespace) -> None:
    role = require_configured(args.role)
    task, tdir, key = resolve_context(args.task, role, args.scope)
    record_path = record_path_for(args.role, key)
    record = read_json(record_path)
    running = record.get("running", {})
    if pid_alive(running.get("pid")):
        sys.exit(f"{args.role}/{key} is already running (pid {running['pid']} since {running['since']}); "
                 f"wait for it, or stop it with: agentctl.py stop {args.task} {args.role}"
                 + (f" --scope {key}" if role["scope"] != "task" else ""))
    ref = args.ref or task["branch"]
    workdir = prepare_workdir(args.role, role, key, ref, task)
    head = git("rev-parse", "--short", "HEAD", cwd=workdir)
    round_no = record.get("round_total", 0) + 1
    tag = f"{args.role}-r{round_no}"
    brief = tdir / "brief.md"

    def mark_running(child_pid: int) -> None:
        record["running"] = {"pid": os.getpid(), "child": child_pid, "since": now_iso()}
        write_json(record_path, record)

    # A session can't move to another CLI or model, so a role whose config changed starts over.
    reconfigured = (bool(record.get("session_id"))
                    and (record.get("cli"), record.get("model")) != (role["cli"], role["model"]))
    try:
        if args.fresh or role.get("fresh_each_call") or reconfigured:
            record.update(session_id=None, rounds=0, context=None)
        handoff = None
        handoff_cost = 0.0
        if needs_rotation(role, record):
            handoff_path = tdir / f"handoff-{args.role}-{key}.md"
            handoff_cost = invoke(role, record, HANDOFF_PROMPT.replace("{path}", str(handoff_path)), workdir,
                                  tdir / "logs" / f"{tag}-handoff.log", mark_running)["cost"] or 0.0
            handoff = handoff_path.read_text(encoding="utf-8") if handoff_path.exists() else None
            record.update(session_id=None, rounds=0, context=None)

        values = {
            "task": args.task, "taskdir": str(tdir), "branch": task["branch"], "base": task["base"],
            "scope": key, "ref": ref, "head": head, "round": str(round_no),
            "prev_sha": record.get("last_head", task["base"]),
            "findings_out": str(tdir / f"{tag}-findings.md"),
            "report_out": str(tdir / f"{tag}-report.md"),
            "findings": args.findings or latest(tdir, "*-findings.md"),
            "coder_reply": latest(tdir / "out", "coder-r*.md"),
            "architect_report": latest(tdir, "architect-r*-report.md"),
            "memo": args.memo or str(tdir / "decision.md"),
            "journal": str(ORCH / "journal.md"),
        }
        pieces = []
        if args.do:
            template = role["prompts"].get(args.do) or sys.exit(
                f"role {args.role} has no prompt {args.do!r}; prompts: {', '.join(role['prompts'])}")
            pieces.append(template)
        if args.message:
            pieces.append(args.message)
        if args.file:
            pieces.append(Path(args.file).read_text(encoding="utf-8"))
        if not pieces:
            sys.exit("nothing to send: pass --do, -m or -f")
        body = fill("\n\n".join(pieces), values)

        skills = [] if record.get("session_id") else repo_skills(role, workdir)
        prompt = compose_prompt(role, record, brief, body, handoff, skills)
        result = invoke(role, record, prompt, workdir, tdir / "logs" / f"{tag}.log", mark_running)
        if result["cost"] is not None:
            result["cost"] += handoff_cost

        warning = ""
        if role["worktree"] == "task":
            if args.do == "tests":
                lock_tests(task, head, workdir)
            warning = locked_test_warning(task, workdir)

        out_path = tdir / "out" / f"{tag}.md"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(result["text"] + "\n", encoding="utf-8")
        record.update(
            role=args.role, scope=key, cli=role["cli"], model=role["model"], workdir=str(workdir),
            session_id=result["session_id"], rounds=record.get("rounds", 0) + 1, round_total=round_no,
            context=result["context"], last_head=head, last_task=args.task, last_run=now_iso(),
            brief_hash=file_hash(brief),
        )
    finally:
        record.pop("running", None)
        write_json(record_path, record)
    append_usage({"ts": record["last_run"], "task": task["task"], "role": args.role, "cli": role["cli"],
                  "model": role["model"], "cost": result["cost"], "context": result["context"],
                  "seconds": result["seconds"], "rotated": handoff is not None})

    context = f" · ctx {result['context'] // 1000}k" if result["context"] else ""
    cost = f" · ${result['cost']:.3f}" if result["cost"] is not None else ""
    state = "resumed" if result["resumed"] else ("rotated" if handoff else "new")
    if reconfigured:
        state += " (config changed)"
    loaded = f" · skills {','.join(s.parent.name for s in skills)}" if skills else ""
    gauge, advice = orchestrator_gauge()
    print(f"[{tag} · {role['model']} · {state} session{loaded}{context}{cost} · {result['seconds']}s{gauge}] "
          f"full: {out_path}")
    for line in (warning, advice):
        if line:
            print(line)
    text = result["text"]
    print(text if len(text) <= args.max_chars else text[:args.max_chars] + f"\n… truncated; read {out_path}")


def session_record(args: argparse.Namespace) -> tuple[Path, dict]:
    role = require_role(args.role)
    _, _, key = resolve_context(args.task, role, args.scope)
    path = record_path_for(args.role, key)
    record = read_json(path)
    if not record.get("session_id"):
        sys.exit(f"no session yet for {args.role}/{key}")
    return path, record


def cmd_attach(args: argparse.Namespace) -> None:
    """Print the command that opens a role's session interactively, for the owner to talk to it directly."""
    _, record = session_record(args)
    print(attach_command(record))
    print("Don't send agentctl turns to this session while it is open interactively.")


def cmd_stop(args: argparse.Namespace) -> None:
    """Stop a role's in-flight turn: agentctl forwards the signal to the model CLI it launched."""
    path, record = session_record(args)
    running = record.get("running", {})
    for pid in (running.get("pid"), running.get("child")):
        if pid_alive(pid):
            os.kill(pid, signal.SIGTERM)
    record.pop("running", None)
    write_json(path, record)
    print(f"stopped {args.role}/{record['scope']}" if running else f"{args.role}/{record['scope']} was not running")


def brief_test_command(task: str, heading: str) -> str:
    brief = (task_dir(task) / "brief.md").read_text(encoding="utf-8")
    if f"## {heading}" not in brief:
        sys.exit(f"no '## {heading}' section in {task_dir(task) / 'brief.md'}")
    section = brief.split(f"## {heading}", 1)[1]
    match = re.search(r"```[a-z]*\n(.*?)```", section, re.S)
    if not match or match.group(1).strip().startswith("<"):
        sys.exit(f"no test command in {task_dir(task) / 'brief.md'} under '## {heading}'")
    return match.group(1).strip()


def cmd_verify(args: argparse.Namespace) -> None:
    """Run the brief's test command (or, with --full, its full test command) in the task worktree;
    print the exit code and only the output's tail."""
    task = load_task(args.task)
    command = brief_test_command(args.task, "Full test command" if args.full else "Test command")
    started = time.monotonic()
    proc = subprocess.run(command, shell=True, cwd=task["worktree"], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL)
    log_path = task_dir(args.task) / "logs" / ("verify-full.log" if args.full else "verify.log")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(proc.stdout + "\n--- stderr\n" + proc.stderr, encoding="utf-8")
    tail = (proc.stdout + proc.stderr).strip().splitlines()[-VERIFY_TAIL_LINES:]
    status = "PASS" if proc.returncode == 0 else f"FAIL (exit {proc.returncode})"
    print(f"[verify{' --full' if args.full else ''} {args.task} · {status} · {round(time.monotonic() - started)}s] full: {log_path}")
    print("\n".join(tail))
    warning = locked_test_warning(task, Path(task["worktree"]))
    if warning:
        print(warning)


def ensure_journal() -> Path:
    journal = ORCH / "journal.md"
    if not journal.exists():
        exclude_orch_dir()
        journal.parent.mkdir(parents=True, exist_ok=True)
        template = (SKILL_DIR / "journal-template.md").read_text(encoding="utf-8")
        journal.write_text(template.replace("{repo}", REPO.name), encoding="utf-8")
    return journal


def cmd_journal(_args: argparse.Namespace) -> None:
    journal = ensure_journal()
    gauge, advice = orchestrator_gauge()
    print(f"journal: {journal} ({len(journal.read_text(encoding='utf-8').splitlines())} lines){gauge}")
    if advice:
        print(advice)


def cmd_status(args: argparse.Namespace) -> None:
    gauge, advice = orchestrator_gauge()
    journal = ORCH / "journal.md"
    print(f"repo {REPO.name}{gauge} · journal {journal if journal.exists() else '(none; run: agentctl.py journal)'}")
    if advice:
        print(advice)
    for path in sorted((ORCH / "sessions").glob("*.json")):
        rec = read_json(path)
        if not rec.get("role"):
            continue
        if args.task and rec.get("last_task") != args.task and rec.get("scope") != args.task:
            continue
        context = f"{rec['context'] // 1000}k" if rec.get("context") else "-"
        running = rec.get("running", {})
        state = f"RUNNING since {running['since']}" if pid_alive(running.get("pid")) else f"idle since {rec['last_run']}"
        print(f"{rec['role']:<10} {rec['scope']:<24} {rec['model']:<28} rounds {rec['rounds']:>2} "
              f"(total {rec['round_total']:>2})  ctx {context:>5}  {state}")
    totals: dict[str, list] = {}
    ledger = ORCH / "usage.jsonl"
    for line in ledger.read_text(encoding="utf-8").splitlines() if ledger.exists() else []:
        entry = json.loads(line)
        if args.task and entry["task"] != args.task:
            continue
        calls_cost = totals.setdefault(entry["model"], [0, None])
        calls_cost[0] += 1
        if entry["cost"] is not None:
            calls_cost[1] = (calls_cost[1] or 0.0) + entry["cost"]
    for model, (calls, cost) in sorted(totals.items()):
        spend = f"${cost:.2f}" if cost is not None else "n/a"
        print(f"usage {model:<28} {calls:>4} calls  {spend}")


def cmd_clean(args: argparse.Namespace) -> None:
    """Remove a finished task's worktrees and task-scoped sessions; keeps its branch and .orch notes."""
    task = load_task(args.task)
    for workdir in [Path(task["worktree"]), *WT_ROOT.glob(f"_ro-*-{args.task}")]:
        if not workdir.exists():
            continue
        removal = subprocess.run(["git", "worktree", "remove", str(workdir)], cwd=REPO, capture_output=True, text=True)
        if removal.returncode != 0:  # git refuses dirty worktrees; leave them for a human to inspect
            print(f"kept {workdir}: {removal.stderr.strip()}")
    for path in (ORCH / "sessions").glob(f"*__{args.task}.json"):
        path.unlink()
    print(f"cleaned {args.task}")


def config_show() -> None:
    """Each role's settings, the CLIs on PATH, and what still needs configuring."""
    settings = read_json(CONFIG_PATH)
    print(f"config: {CONFIG_PATH if settings else 'none yet (no ' + CONFIG_PATH.name + ')'}")
    for name, role in ROLES.items():
        cli, model, effort = (role.get(key) or "-" for key in ("cli", "model", "effort"))
        note = " (optional)" if role.get("optional") else ""
        print(f"{name:<14} {cli:<9} {model:<28} {effort}{note}")
    installed = [cli for cli in SUPPORTED_CLIS if shutil.which(cli)]
    print(f"CLIs on PATH: {', '.join(installed) or 'none'} (supported: {', '.join(SUPPORTED_CLIS)})")
    for cli in sorted({role["cli"] for role in ROLES.values() if role.get("cli")} - set(installed)):
        users = ", ".join(name for name, role in ROLES.items() if role.get("cli") == cli)
        print(f"MISSING: {cli} is not on PATH (configured for {users})")
    unset = [name for name, role in ROLES.items() if not is_configured(role) and not role.get("optional")]
    if unset:
        print(f"UNCONFIGURED: {', '.join(unset)}. These roles won't run until configured; see SKILL.md, Configure roles.")


def config_set(args: argparse.Namespace) -> None:
    changes = {key: getattr(args, key) for key in ROLE_SETTINGS if getattr(args, key) is not None}
    if not changes:
        sys.exit(f"nothing to set: pass any of {', '.join('--' + key for key in ROLE_SETTINGS)}")
    names = (args.role or "").split(",")
    roles = {name: require_role(name) for name in names}
    settings = read_json(CONFIG_PATH)
    for name, role in roles.items():
        mine = {**changes}
        switching = any(key in mine and mine[key] != role.get(key) for key in ("cli", "model"))
        if switching and role.get("trailer") and "trailer" not in mine:
            mine["trailer"] = None  # a trailer set for the old model would credit the wrong one
        merged = {**role, **mine}
        if merged.get("cli") not in SUPPORTED_CLIS:
            sys.exit(f"{name}: --cli must be one of {', '.join(SUPPORTED_CLIS)}")
        if not merged.get("model"):
            sys.exit(f"{name}: pass --model as well")
        settings.setdefault(name, {}).update(mine)
        print(f"{name}: {merged['cli']} {merged['model']} effort {merged.get('effort') or '(CLI default)'}")
    write_json(CONFIG_PATH, settings)
    print(f"saved to {CONFIG_PATH}. A role whose CLI or model changed starts a fresh session on its next turn. "
          f"Prove the model ids with: agentctl.py config check")


def config_reset(args: argparse.Namespace) -> None:
    settings = read_json(CONFIG_PATH)
    if args.role == "all":
        settings = {}
    else:
        require_role(args.role)
        settings.pop(args.role, None)
    if settings:
        write_json(CONFIG_PATH, settings)
    else:
        CONFIG_PATH.unlink(missing_ok=True)
    print(f"cleared {args.role}; unconfigured roles won't run until set again")


def check_model(role: dict, scratch: Path) -> str:
    """Send a one-line prompt through the role's CLI and model; return OK or the reason it failed."""
    if not shutil.which(role["cli"]):
        return f"FAIL {role['cli']} is not on PATH"
    usage_file = scratch / f"{uuid.uuid4()}.usage.json"
    argv, stdin = build_command(role, str(uuid.uuid4()), False, CHECK_PROMPT, scratch, usage_file)
    feed = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
    started = time.monotonic()
    try:
        proc = subprocess.run(argv, cwd=scratch, capture_output=True, text=True, timeout=CHECK_TIMEOUT_SECONDS, **feed)
    except subprocess.TimeoutExpired:
        return f"FAIL no reply in {CHECK_TIMEOUT_SECONDS}s"
    seconds = round(time.monotonic() - started)
    try:
        text = parse_output(role["cli"], proc.stdout, "", usage_file)["text"]
    except (json.JSONDecodeError, KeyError, IndexError, TypeError):
        text = ""
    if proc.returncode == 0 and "OK" in text:
        return f"OK ({seconds}s)"
    reason = (proc.stderr.strip() or proc.stdout.strip() or "empty reply").splitlines()[-1][:200]
    return f"FAIL exit {proc.returncode}: {reason}"


def config_check(args: argparse.Namespace) -> None:
    """Prove each distinct CLI, model and effort in use answers; roles sharing one are checked once."""
    names = (args.role or "").split(",") if args.role else [name for name, role in ROLES.items() if is_configured(role)]
    if not names:
        sys.exit("no role is configured yet; see SKILL.md, Configure roles")
    combos: dict[tuple, list[str]] = {}
    for name in names:
        role = require_configured(name)
        combos.setdefault((role["cli"], role["model"], role.get("effort")), []).append(name)
    with tempfile.TemporaryDirectory() as scratch:
        for (cli, model, _effort), users in combos.items():
            verdict = check_model(ROLES[users[0]], Path(scratch))
            print(f"{cli:<9} {model:<28} {verdict}  [{', '.join(users)}]")


CONFIG_ACTIONS = {"show": lambda _args: config_show(), "set": config_set, "reset": config_reset,
                  "check": config_check}


def cmd_config(args: argparse.Namespace) -> None:
    CONFIG_ACTIONS[args.action](args)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    new = sub.add_parser("new", help="create a task worktree, branch and brief")
    new.add_argument("task")
    new.add_argument("--base", default="main")
    new.add_argument("--issue", help="issue number whose title and body are copied into the brief")
    new.set_defaults(func=cmd_new)

    run = sub.add_parser("run", help="send one turn to a role's persistent session")
    run.add_argument("task", help="task id, or '-' for work outside any task")
    run.add_argument("role")
    run.add_argument("--do", help="named prompt template from roles.json")
    run.add_argument("-m", "--message", help="extra prompt text (appended after --do)")
    run.add_argument("-f", "--file", help="read extra prompt text from a file")
    run.add_argument("--scope", help="session scope for module/epic/topic roles")
    run.add_argument("--ref", help="ref a read-only role checks out (default: the task branch)")
    run.add_argument("--findings", help="findings file for coder --do fix (default: newest)")
    run.add_argument("--memo", help="decision memo (default: TASKDIR/decision.md)")
    run.add_argument("--fresh", action="store_true", help="start a new session without a handoff")
    run.add_argument("--max-chars", type=int, default=2500, help="cap on printed reply")
    run.set_defaults(func=cmd_run)

    for name, func, help_text in (("attach", cmd_attach, "print the command to open a role's session yourself"),
                                  ("stop", cmd_stop, "stop a role's in-flight turn")):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("task")
        command.add_argument("role")
        command.add_argument("--scope")
        command.set_defaults(func=func)

    verify = sub.add_parser("verify", help="run the brief's test command in the task worktree")
    verify.add_argument("task")
    verify.add_argument("--full", action="store_true",
                        help="run the brief's 'Full test command' instead, when the reviewer asked for it")
    verify.set_defaults(func=cmd_verify)

    status = sub.add_parser("status", help="orchestrator gauge, sessions and usage")
    status.add_argument("task", nargs="?")
    status.set_defaults(func=cmd_status)

    journal = sub.add_parser("journal", help="create the orchestrator journal if missing and print its path")
    journal.set_defaults(func=cmd_journal)

    clean = sub.add_parser("clean", help="remove a finished task's worktrees and sessions")
    clean.add_argument("task")
    clean.set_defaults(func=cmd_clean)

    config = sub.add_parser("config", help="show, set, reset or check each role's CLI, model and effort")
    config.add_argument("action", nargs="?", default="show", choices=tuple(CONFIG_ACTIONS))
    config.add_argument("role", nargs="?", help="role, or comma-separated roles for set and check; 'all' for reset")
    config.add_argument("--cli", help=f"one of {', '.join(SUPPORTED_CLIS)}")
    config.add_argument("--model", help="the model id as the CLI takes it")
    config.add_argument("--effort", help="reasoning effort the CLI accepts, e.g. low, medium, high; '' for the CLI's default")
    config.add_argument("--tools", help="claude only: comma-separated tool list")
    config.add_argument("--trailer", help="commit trailer for roles that commit ('' for one naming the model)")
    config.set_defaults(func=cmd_config)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
