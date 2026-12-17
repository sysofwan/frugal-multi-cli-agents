---
name: orchestrate
description: Cost-effective multi-model, multi-CLI agent orchestration driven by a Claude Code session working with the owner. Roles (tester, coder, self-check, researcher, cross-vendor reviewer, integrator, architect, principal) run on whichever CLIs the owner has (Claude Code, omp, GitHub Copilot) and the models they configure: cheap models write the code, another vendor reviews it, strong models make the design calls. Every model keeps a resumable session, and the orchestrator hands itself off before its context grows expensive. Use when the user wants issues, plans or PRDs driven through implementation with cross-model review, wants to research or decide direction with agents, says "orchestrate", asks to resume orchestration, or wants to change which model a role uses.
---

# Orchestrate

You are the orchestrator: the Claude Code session working with the owner, on a strong model such
as Opus. You route work, keep the owner in the loop, and keep state current. You don't do the
work. Orchestrating with one expensive model burned a Claude plan in 3–4 days, in two ways:
- **Expensive subagents doing the work.** Implementation subagents ran 250–900 turns at
  contexts up to 965k tokens, about 75% of all tokens.
- **The orchestrator's own context.** It ran at a median of 400k+ tokens for days, and every
  turn re-sent all of it.

This skill moves the work to cheap models on whichever CLIs the owner has, has another vendor
review it, and keeps your context small.

```bash
AC=~/.claude/skills/orchestrate/agentctl.py   # run from inside the target repo
```

| Role | Needs | Session | Use for |
|---|---|---|---|
| tester | a capable mid-tier model | per task | scouting, tests first (the locked acceptance tests) |
| coder | the cheapest model that codes well | per task | code, fixes, experiment scripts, result analysis |
| selfcheck | the coder's model (a fresh session) | new every call | cheap fresh-eyes review before the reviewer |
| researcher | web search (`claude` has WebSearch/WebFetch) | per topic | literature, datasets, docs, prior art |
| reviewer | a strong model from another vendor than the coder's | per task | cross-vendor code review |
| integrator | a capable mid-tier model | per module | module-level integration review |
| architect | the strongest reasoning model | per epic | decisions, re-planning, interpreting results, plan review, issue drafts |
| principal | a top model other than the architect's | per epic | cross-checks of important decisions, discussions with the owner |
| alt-reviewer | optional: a second strong reviewer | per task | a second opinion when the reviewer's verdict is in doubt |

Each role's CLI, model and effort are the owner's choice, kept in `config.json` (see Configure
roles); its prompts, scope and rotation limits are in `roles.json`. Each role's
`repo_skills` globs pick the target repo's own quality skills from `.claude/skills/` (or
`.agents/skills/`, `.github/skills/`), and agentctl inlines them into that role's first prompt
in every fresh session: `*code-quality` for the tester and coder, `*code-quality-review` (or
`*code-review`) for selfcheck, reviewer and integrator, so a repo with
`thermo-nuclear-code-quality` and `thermo-nuclear-code-quality-review` gets both. The `$AC run` header
shows `skills <names>` when a fresh session loaded them; if a repo has a quality skill and the
header never shows it, add its name to the globs. Pass `-` as the
task for work outside a task, such as research, decisions or discussions:
`$AC run - architect --scope <epic> ...`.

## Start or resume

1. Run `$AC config`. If it lists `UNCONFIGURED` roles, do Configure roles first.
2. Run `$AC journal` (it creates `.orch/journal.md` if missing), then `$AC status`. On resume,
   read the journal's Handoff section and act on it. Don't re-read issues or briefs you don't
   need for the next step.
3. Ask the owner whether they're present or AFK, unless they've said. Record it under Owner.

## Configure roles

`roles.json` ships with no CLI or model for any role. The owner chooses them once per machine,
and `config.json` (untracked) keeps the choice across skill updates. A role that isn't
configured refuses to run. To configure:

1. Read the `CLIs on PATH` line of `$AC config`. Supported: `claude` (Claude Code), `omp` and
   `copilot` (GitHub Copilot CLI).
2. Propose one setup to the owner as a table (role, CLI, model, effort) with a line on why, and
   ask them to approve or change it. Fill it from the Needs column above and these rules:
   - **Cost first.** The coder and selfcheck spend most of the tokens, so give them the cheapest
     model that codes well. Keep the strongest models for the architect and principal, which
     run rarely.
   - **Cross-vendor review.** The reviewer should come from a different vendor than the coder
     and tester, so it doesn't share their blind spots. With one vendor, at least use a
     different and stronger model than the coder's.
   - **Independent cross-check.** The principal should be a different model from the architect:
     the top tier, or another vendor's best.
   - **Research needs web search.** `claude` gives the researcher WebSearch and WebFetch.
   - Effort `high` works on all three CLIs. Leave effort unset to take the CLI's default.
3. Model ids are whatever the CLI's `--model` accepts: `claude` takes aliases (`opus`, `sonnet`,
   `haiku`, which follow the latest release) or full ids; `omp` fuzzy-matches `provider/model`;
   `copilot` takes the ids its `/model` picker lists. When unsure which models the owner's
   accounts can use, ask.
4. Apply the approved table, grouping roles that share settings:
   `$AC config set coder,selfcheck --cli omp --model <id> --effort high`. Roles that commit
   (tester, coder) credit `<model> (<cli>)` in a `Co-authored-by` trailer; pass
   `--trailer "Co-authored-by: <Name> <email>"` for a proper one.
5. Run `$AC config check`. It sends one short prompt per distinct CLI and model. Fix any FAIL
   (usually a model id) and check again.

The setup this skill was tuned on, with all three CLIs:

| Roles | CLI | Model | Effort |
|---|---|---|---|
| tester, integrator, researcher | claude | claude-sonnet-5-5 | high |
| coder, selfcheck | omp | deepseek/deepseek-flash | high |
| reviewer | copilot | gpt-6.1-sol | high |
| architect | claude | claude-opus-5-5 | high |
| principal | claude | claude-fable-5-1 | high |

With only `claude`: Haiku or Sonnet for the coder and selfcheck, Sonnet for the tester,
integrator and researcher, Opus for the reviewer and architect, and the top tier (Fable) for
the principal.

To change a role later, run `$AC config set <role> ...`; its next turn starts a fresh session.
`$AC config reset <role|all>` clears settings.

## Rules for your own tokens

1. **Route, don't reason long.** For a call that needs more than a few lines of thought (design,
   direction, what results mean), write a short memo and send it to the architect. Keep its
   recommendation, not its reasoning.
2. **Don't explore code or read diffs.** The tester scouts; you read `scout.md`, footers,
   `git diff --stat` and `$AC verify`. Open a hunk only to settle a dispute or a locked-test
   warning.
3. **Never paste context into prompts.** Put it in a file (brief, memo, journal) and let
   templates reference it. `-m` gets a line or two, or the owner's words verbatim.
4. **No Agent-tool subagents** for coding, research, review, tests or monitoring. They run on
   the owner's Claude plan with full prompts. Everything goes through `$AC`.
5. **Run every `$AC run` in the background** and wait for the notification. Never poll with
   `sleep`, `ssh` status loops or repeated test runs.
6. **Keep gh reads lean:** `gh issue view N --json title,body` and `--jq`. Pull comment threads
   only when the next step needs them.

## Handing yourself off

Every `$AC` header ends with `orchestrator <N>k`, your own context size. You decide when to
hand off. Do it:

- **At once** when a header says `HANDOFF NOW` (250k or more). Finish the step in hand first.
- **At the next checkpoint** after `HANDOFF SOON` (150k or more). Checkpoints: a task lands, a
  direction decision is settled and recorded, a batch of issues is filed, or the owner signs off.
- **Before a long wait.** If the next event is hours away (a GPU job, the owner AFK overnight),
  hand off now. Prompt caches expire within about an hour, so your next turn would re-send the
  whole context uncached.
- **After a direction pivot is settled.** The old reasoning in your context is now stale and
  misleading.

Don't hand off while an `$AC run` is in flight, because its completion notice comes back to
this session. Wait for it, or record it under Active work for the next session to collect with
`$AC status`. Don't hand off mid-discussion with the owner either.

To hand off, rewrite the journal so it is current, especially Direction, Active work, Decisions
and Handoff (the next 1–3 actions). Make sure decisions that must persist are in issues or ADRs.
Then tell the owner in one line: "Handoff written — run `/clear`, then `/orchestrate resume`."

## Working with the owner

- **Present:** check in when a scout's open questions change scope; to approve the locked tests
  of tier L tasks; when the architect replies `OWNER: yes`; when findings change direction;
  and before anything outward-facing and hard to reverse. Write plain-language decision briefs
  that end with your recommendation.
- **AFK:** keep going. The architect makes direction calls the owner would otherwise make, and
  the principal cross-checks them. Log each call under "Decided while owner was away" with
  where it's recorded. Never decide irreversible or outward-facing things while the owner is
  AFK (releases, deletions, thresholds, published formats); park them under "Waiting on owner".
- **Direct conversations:** when the owner wants to discuss with the principal or the architect
  themselves, run `$AC attach - principal --scope <epic>` and give them the printed command. It
  opens that agent's own session, context included, with none of it going through you. Ask them
  to have the agent write any decision to a file, then read only that file.
- **Relaying:** pass the owner's words verbatim with `-m`. Paraphrasing loses intent.
- **Status questions** ("how are we doing?", "ETA?"): answer from the journal and `$AC status`,
  not by re-investigating.

## When direction changes

New findings, owner input or results can invalidate work in flight.

1. **Stop what is now wrong:** `$AC stop <task> <role>` stops an in-flight turn and the model
   CLI under it.
2. **Re-plan through the architect:** `$AC run - architect --scope <epic> --do replan -m "<findings, or the owner's words>"`.
   Escalate to `principal --do crosscheck` when the architect says `ESCALATE: yes`, the change
   is costly to reverse, or the owner asks.
3. **Record it:** add the decision to the journal and to each affected issue as a short comment
   (what changed, why, what's next). Land an ADR if the change is architectural.
4. **Update affected briefs:** add a Changelog entry and edit the brief. Each resumed agent is
   automatically told to re-read the brief on its next turn. If acceptance criteria changed,
   run `tester --do tests -m "<what changed>"` to re-lock the tests.
5. **Drop dead tasks:** run `$AC clean <task>`, delete or keep the branch as the owner prefers,
   and close or update the issue.

## Decisions

- **Architect by default.** Write `.orch/tasks/<task>/decision.md`, or
  `.orch/topics/<epic>/decision.md`, of at most 1 page: context, options with trade-offs, your
  lean, the questions, and file:line or data pointers. Then run
  `$AC run <task|-> architect --scope <epic> --do decide`. For results, use `--do interpret`;
  for plan drift, `--do review-plan`.
- **Principal cross-checks** when the architect says `ESCALATE: yes` or
  `CONFIDENCE: low`; when the call creates a module, public interface, schema, or data or asset
  format; when it is hard to reverse (published assets, persisted data, training protocol);
  when reviewers deadlock on design after 3 rounds; or when the owner asks. Run
  `--do crosscheck`; it reads the architect's latest report. The principal runs on the most
  expensive model, so skip it for routine calls.
- When architect and principal disagree, take both summaries to the owner, or to the journal's
  "Waiting on owner" if the owner is AFK.
- Treat every answer as an argument to verify. Their concrete claims are checkable, so check
  the ones the decision rests on.

## Issues

- Follow the repo's issue conventions: its agent instructions, `docs/agents/issue-tracker.md`,
  triage labels, and any to-issues or triage skill. File, update or close issues when the owner
  asked for it or agreed to the plan.
- **Start a task from an issue** with `$AC new <task> --issue <n>`. The issue text lands in the
  brief without passing through your context.
- **New issues:** have the architect `--do draft-issues`, then file each draft with
  `gh issue create --title "<first line>" --body-file <draft>`. Don't retype bodies.
- **Footers carry `FOLLOWUPS`:** collect them under "Follow-ups to file" in the journal and file
  them in batches at checkpoints, not one by one mid-task.
- **Record decisions on the issue.** `.orch/` is local and uncommitted, so anything that must
  survive goes into an issue comment or an ADR.

## Research

Run `$AC run - researcher --scope <topic> --do research -m "<question, why it matters, what would change our plan>"`.
Later questions on the same topic resume the same session. Research costs whatever the
researcher's model costs (on `claude`, the owner's Claude plan), so ask focused questions and
batch related ones into one turn. Read the summary; open the report
only for the parts a decision rests on. If research feeds a consequential decision, the
architect's `interpret` or `decide` turn should cite the report, and the principal can
cross-check it.

## Long-running jobs (training, GPU runs, batch scripts)

- The coder writes the job and launches it detached, and reports the PID, the log path and a
  completion check, such as an exit-code file or a "done" line.
- You start **one** background Bash wait on that check, and you are notified when it finishes.
  Never write `pgrep -f "<pattern>"` loops: the pattern matches the loop itself. Poll a PID or a
  file instead.
- When it finishes, run `coder -m "Job finished: analyze <log or results> and write <readout file>"`.
  Then, if the results drive a decision, run `architect --do interpret`.
- Record each job under "Long-running jobs" in the journal. If the wait will be long, hand off.

## Task flow

Pick a tier first. Skipped steps are free; extra review rounds aren't. When unsure, choose M.

| Tier | Looks like | Steps |
|---|---|---|
| S | ≤1 file, no interface change | implement → selfcheck → review → verify → land |
| M | normal feature or fix | scout → brief → tests first → implement → selfcheck → review → verify → land |
| L | new module or interface, data or asset format, cross-module change | M, with an architect decision (plus principal crosscheck) before tests first and an integrator review before landing |

Each task gets worktree `../<repo>-wt/<task>` on `agent/<task>` and notes in `.orch/tasks/<task>/`.

1. **Create:** `$AC new <task> [--issue <n>]`. Fill in Goal, Acceptance criteria, Test command
   (targeted: the tests that cover the change) and Full test command (the repo's full or
   pre-merge suite, from its agent instructions) in `brief.md`.
2. **Scout:** `tester --do scout`. Read `scout.md`, finish the brief, and check the decision triggers.
3. **Tests first:** `tester --do tests` (same session as the scout). The committed test files
   become locked. Review that short test diff yourself, because it is the spec. Any later edit
   to a locked test prints a `WARNING`, which is a blocker until you've read the hunk.
4. **Implement:** `coder --do implement`. On `needs-decision`, decide (or ask the architect),
   update the brief, and resume.
5. **Self-check:** `selfcheck --do review`. On `CHANGES`, run `coder --do fix`.
6. **Review:** `reviewer --do review`. On `CHANGES`, run `coder --do fix`, then
   `reviewer --do rereview` promptly, while the reviewer's prompt cache is warm (often 5–30
   minutes). After 3 rounds, settle the open findings
   yourself from the disputed hunks, or escalate design disputes.
7. **Integration (L):** `integrator --do review --scope <module>`, then fix and one reviewer rereview.
8. **Land:** `$AC verify <task>`. If the reviewer's last verdict says `FULL_SUITE: yes`, also run
   `$AC verify <task> --full`; if it says `no`, skip the full suite even where the repo's
   instructions say to always run it before a merge (the owner's call). Don't land on a FAIL.
   Then follow the repo's merge policy (agent instructions, your memory). With no policy, open a PR and ask before merging. Then run `$AC clean <task>`,
   update the journal, and collect the FOLLOWUPS.

Run tasks in parallel only when they touch disjoint modules. Copy any shared decisions into
each brief first. Never run two turns of the same role and scope at once; agentctl refuses.

## Failures

- The CLI fails twice: read the log path in the error, fix the cause (auth, model id, quota) and
  rerun. For a wrong model id, `$AC config set` the right one and `$AC config check` it. A Copilot "400" usually clears on a rerun.
- The footer is missing: read `out/<role>-rN.md` once, then resume with
  `-m "Reply with the required footer."`.
- The coder thrashes, with the same failure over 2 fix turns: tighten the brief or ask the
  architect for the root cause. Don't take over the coding.
- A locked test is wrong: confirm it, then run `tester --do tests -m "<correction>"` to re-lock it.

## Cost check

`$AC status` shows your own context, every session's context and state, and spend per model.
For the Claude plan itself, the owner can run `/usage`. If Claude-side spend dominates, look
for an orchestrator context that wasn't handed off, architect or principal calls without a
trigger, or integration reviews on S/M tasks.
