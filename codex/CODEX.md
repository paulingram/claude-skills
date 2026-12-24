# CT6 runtime for local Codex

Apply these translations throughout the CT6 instructions, including role briefs, tool feedback and referenced chapters. Preserve their order, acceptance criteria, flags, evidence requirements and independent review. Respect the user's authority, project instructions, sandbox and host permissions throughout. Never treat a workflow default as permission for an external or destructive action.

## Resolve the installation

The plugin root is two directories above this skill's directory, the directory containing this file. Use the absolute path from the loaded skill or the CT6 SessionStart message. In **each** shell call substitute this root for `${CT6_ROOT}` in examples or set it in that shell. Paths starting with `hooks/`, `skills/`, `scripts/`, `roles/` and `workflows/` refer to plugin files. Keep the target checkout as the working directory. Project files, task data, evidence and deliverables belong in the checkout. Use Python 3.10+ (`python3` or `python`). For example, in a POSIX shell set these for the current call, using the **lead's** id even in a worker.

```bash
export CT6_ROOT="/absolute/plugin/root"
export CT6_SESSION_ID="lead-session-id"
export CT6_TASKS_ROOT="$PWD/.architect-team/codex/tasks"
```

If there's no SessionStart context, verify hook trust with the user before claiming enforcement. The lead's `CODEX_THREAD_ID` is its session id. The agent never changes hook trust. The setup command is `$architect-team:ct6-architect-team-setup`. Claude's settings, login, model routing and gateway repair steps do not apply. Use the configured Codex model. Use AGENTS.md for Codex project guidance and preserve existing CLAUDE.md for Claude. For optional methodology plugins use their installed Codex equivalents or CT6's native fallback.

## Explore a pipeline locally

For a walkthrough, offer `docs/CT6-Pipeline-Explorer.html` for interactive
outcomes or `docs/CT6-Process-Map.html` for the skill and phase index. Both
files live under the plugin root and work offline. For a browser link run
`python3 "$CT6_ROOT/scripts/docs_tooling/serve_pipelines.py"`, verify the
printed URLs and keep the server running while the user explores. These
examples run independently of the target project and never start CT6.

## Execute the command

Before design, implementation, optimization, or delegation, use `ct6.py read`
to load `skills/common-pipeline-conventions/references/platform-engineering-discipline.md`
and `skills/common-pipeline-conventions/references/decision-trace.md`. Discover
and load supplied platform-specific Codex skills through their actual interface,
before generic methods; do not guess a translation of an unavailable Claude
plugin name. Verify current official guidance against pinned/deployed versions.
Carry that context into every worker and reviewer brief. The shared engineering
review applies to lead and worker output, with current-artifact evidence; use
the shared completion audit's `--check --final` form at final completion.
Stage only reviewed paths. In all six lanes use
`python3 "$CT6_ROOT/hooks/git_identity.py" --cwd "<workspace>" git -- commit -m "<message>"`
and the same wrapper with `git -- push -u origin "<current-branch>"` for an
authorized push. It checks the isolated index and committed tree. On drift,
repeat the affected tests and independent review before publishing.

Use `python3 "$CT6_ROOT/hooks/decision_trace.py"` for semantic logging and local
review. Supply `--agent-id`/`--parent-agent-id` or `CT6_TRACE_AGENT_ID` when the
host omits identity. Record assessments, questions/reasons, relevant user
answers/impact, assignments, results, feedback, acceptance, reviews, and tests.
Hooks also record lifecycle metadata. Logs/configuration stay local and excluded
from Git; cloud export requires explicit configuration. Cloud-orchestrated
ChatGPT Work does not execute this local adapter automatically.

Before delegation the lead binds `engineering_objectives` from intake using
`python3 "$CT6_ROOT/hooks/platform_evidence.py" bind --workspace .`. Each producer and reviewer reads
applicable supplied skills via `python3 "$CT6_ROOT/hooks/platform_evidence.py" read --workspace . --source <catalog-path> --agent-id <actor>`.
Keep one run ID from engagement. Link each return to its assignment, each
disposition to review evidence, and each observed question or test to its
semantic record. Before final shipment the lead checks
`python3 "$CT6_ROOT/hooks/decision_trace.py" audit --workspace . --run-id <id>` and final acceptance.

Use the shared CT6 worktree lifecycle helper for cleanup. It preserves a traced
run's `.architect-team/` evidence under the main checkout's
`.architect-team/traces/worktree-archives/` before removal, and retains the run
checkout and branch if preservation fails. Do not replace that helper with a
direct removal command that discards the local audit trail.

- `$ARGUMENTS` means the user's remaining text, including flags. Parse it as data. Pass arguments individually and quote paths, never evaluate user text as shell code. Run inline command blocks at their specified point. An interactive question uses the available question tool or plain conversation. Offer manual `/compact` where the host lacks programmatic compaction.
- Every instruction to invoke a CT6 **Skill** means run `python3 "$CT6_ROOT/ct6.py" skill NAME` as a standalone command, substituting the bare skill name from `catalog.json`. Read and follow its full output. This is also the resume procedure after compaction. Use `python3 "$CT6_ROOT/ct6.py" read skills/NAME/references/INDEX.md` and the same **read** command for each required chapter. Increase the shell output limit or read the remainder in chunks if truncated. The post-tool hook records these calls. For a new explicit user invocation, load the requested playbook again. Only the user may invoke `$architect-team:ct6-unlock`, explicitly at the start of a prompt with their reason.
- Use shell reads, searches and globs for Read, Grep, Glob and LS. Use apply_patch for Edit, Write and notebook source changes. Use the appropriate browser, MCP and search tools for live checks. Report missing capabilities as unverified. Never invent a pass or a review.
- When entering an auto-created run worktree, run `python3 "$CT6_ROOT/ct6.py" bind --session "$CT6_SESSION_ID" "/absolute/run/worktree"` **from the original Codex directory**. Use the run checkout as workdir for every subsequent operation, including tasks. Recompute CT6_TASKS_ROOT there. The binding routes lifecycle hooks to that checkout. Remove it from the original directory with the same bind command without a path after closeout. No binding is needed in single-checkout mode.

## Dispatch and tasks

Always select CT6's subagents branch and persist `dispatch_mode: subagents`. Use Codex spawn, wait, follow-up and close tools as available and permitted. For each `architect-team:ROLE`, use the installed `ct6-ROLE` profile or supply the entire `roles/ROLE.md` to a fresh worker. Both carry ct6-agent-core. Include CT6-TEAMMATE on the first line, root, lead session id, task ids, workspace, ownership and required brief. Use separate workers for independent checks. SendMessage means follow up with the worker or return the report to the lead. If dispatch isn't available, report the blocked review gate. Never self-certify.

Use the original teammate manifest and include the Codex `agent_id` as soon as spawn returns so SubagentStop can match named instances. Without it the hook looks up the bare role. Use this board for every CT6 task, including worker tasks. Substitute the lead session id. A Codex plan is not a task board.

```bash
python3 "$CT6_ROOT/ct6.py" task --session "$CT6_SESSION_ID" create T-1 "Subject" --owner backend --description "Acceptance criteria"
python3 "$CT6_ROOT/ct6.py" task --session "$CT6_SESSION_ID" list
python3 "$CT6_ROOT/ct6.py" task --session "$CT6_SESSION_ID" get T-1
python3 "$CT6_ROOT/ct6.py" task --session "$CT6_SESSION_ID" update T-1 --status in_progress
python3 "$CT6_ROOT/ct6.py" task --session "$CT6_SESSION_ID" update T-1 --status completed
```

TaskCreate, TaskList, TaskGet and TaskUpdate correspond to those commands. Use a unique id per task. Update also accepts `--owner`, `pending` and `deleted`. Never edit board files directly. Write the required evidence and obtain the independent verdict before completion. Repair any reported gaps and retry. Keep the task environment above for open_work.py and completion_unlock.py.

## Workflow calls

For `ct6-converge`, declare the gate with the original `scripts/converge/record.py declare` command before dispatch. Save a JSON file in project state containing the original workflow arguments under `args` and an empty `rounds` array. Run `node "$CT6_ROOT/converge.cjs" < input.json` from the project.

1. For a pending Review, dispatch every returned brief independently, in parallel where permitted, using its agentType, prompt and schema. Append one object to rounds with `verdicts` in brief order, using null for a missing response. Repeat the command.
2. For a pending Fix, give the returned brief to the fixer and put the actual result under `fix` in the last round, or null for no response. Repeat. Never set maxRounds without a human request.
3. Only a terminal result goes to `scripts/converge/record.py record` as the workflow result. Check its verdict. A pending request, a missing result or a human ceiling never satisfies a gate.

## OpenSpec helpers

For existing-change continuation, use `openspec status --change "<name>" --json`. Follow the artifact-building steps in `skills/openspec-propose/SKILL.md` from the status step onward, starting with the next ready missing artifact. Use the existing change directory. For TodoWrite use the Codex plan tool for the artifact checklist. Keep the CT6 board for pipeline tasks.

The vendored archive instructions refer to an optional `openspec-sync-specs` skill. When absent and the user selects sync, apply the delta to the matching main spec, preserving unrelated requirements and scenarios. Honor ADDED, MODIFIED, REMOVED and RENAMED sections, verify the diff against the requested change and validate the resulting spec before archiving. If any merge is ambiguous, report the conflict and keep the change open. Never silently skip a requested sync.
