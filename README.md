# frugal-multi-cli-agents

A [Claude Code](https://claude.com/claude-code) skill (`/orchestrate`) that drives issues, plans and
PRDs through implementation with a team of models spread across several CLIs, while spending as
few expensive tokens as possible.

Your Claude Code session becomes the **orchestrator**: it routes work, talks to you, and keeps a
journal. It doesn't write the code. Each role runs headless on whichever CLI and model you pick:

| Role | Typical pick | Job |
|---|---|---|
| tester | mid-tier (Sonnet) | scouts the code, writes failing acceptance tests first, which are then locked |
| coder | cheapest model that codes well | implements against the locked tests, fixes review findings |
| selfcheck | the coder's model, fresh session | catches cheap mistakes before the expensive review |
| reviewer | strong model, **different vendor** | cross-vendor code review |
| integrator | mid-tier | module-level integration review on large changes |
| researcher | a model with web search | literature, docs, prior art |
| architect | strongest reasoning model | design calls, re-planning, interpreting results |
| principal | a top model other than the architect's | cross-checks the consequential calls |

## Why it is cheap

- **Work goes to cheap models.** Expensive subagents running the work on one model was about 75% of
  token spend; here the coder and self-check run on the cheapest capable model.
- **Sessions are resumed, not rebuilt.** Every (role, scope) pair keeps one CLI session, so a
  model keeps what it already read. Sessions rotate through a short handoff note when they grow.
- **The orchestrator's context stays small.** It reads verdict lines and footers, not diffs.
  `agentctl` reports its context size on every call and tells it when to hand itself off.
- **Strong models only where they pay.** The architect and principal run on decisions, not code.
- **Usage ledger.** `agentctl.py status` shows each session's context and spend per model.

## Supported CLIs

- `claude` ([Claude Code](https://claude.com/claude-code))
- `omp`
- `copilot` (GitHub Copilot CLI)

Any role can run on any of them. You need at least `claude`, which the orchestrator itself runs in.

## Install

```bash
git clone https://github.com/sysofwan/frugal-multi-cli-agents ~/.claude/skills/orchestrate
```

Requires Python 3.10+, git, and `gh` for issue integration. The skill must live at
`~/.claude/skills/orchestrate`, because the skill text calls `agentctl.py` from there.

## Configure

No role has a model out of the box. The first time you run `/orchestrate`, the agent reads
which CLIs you have installed and proposes a setup for you to approve. Then it saves your choices
and sends each model a one-line test prompt. You can also configure by hand from any git
repository:

```bash
AC=~/.claude/skills/orchestrate/agentctl.py
python3 $AC config                                   # each role's settings, CLIs on PATH, what's missing
python3 $AC config set coder,selfcheck --cli omp --model deepseek/deepseek-flash --effort high
python3 $AC config set reviewer --cli copilot --model gpt-6.1-sol --effort high
python3 $AC config set tester,integrator,researcher --cli claude --model sonnet --effort high
python3 $AC config set architect --cli claude --model opus --effort high
python3 $AC config set principal --cli claude --model claude-fable-5-1 --effort high
python3 $AC config check                             # one short prompt per distinct CLI and model
```

Settings go to `config.json` next to the skill. It is gitignored, so `git pull` keeps them.

## Use

In a repository, ask Claude Code to orchestrate an issue, a plan or a PRD (`/orchestrate`, or
"orchestrate issue 42"). See [`SKILL.md`](SKILL.md) for the full flow: task tiers, tests-first,
review rounds, decisions, research, long-running jobs and handoffs. Task state lives in `.orch/`
in the target repo, which is excluded from git automatically.

## Files

- `SKILL.md`: the orchestrator's instructions
- `agentctl.py`: the CLI that runs roles, keeps sessions, verifies tasks, and manages config
- `roles.json`: role definitions (prompts, scopes, rotation limits)
- `roles/*.md`: each role's system prompt
- `brief-template.md`, `journal-template.md`: task brief and orchestrator journal templates

## License

MIT
