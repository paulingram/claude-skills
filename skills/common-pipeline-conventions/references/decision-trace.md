# Decision and evidence trace

## Contents

- Record the work across the entire agent tree
- Event contract and commands
- Reconcile the run before acceptance
- Local storage and review
- Cloud export
- Failure and completeness boundaries

## Record the work across the entire agent tree

Use `hooks/decision_trace.py` for the lead and every worker, reviewer, fixer,
and synthesizer. Carry run, session, task, agent, parent-agent, decision, and
correlation identifiers into their briefs. Keep the same decision identifier
through assessment, clarification, evaluation, feedback, and resolution. Use
`related_event_ids` to connect records without rewriting earlier events.

Record each consequential operational decision when made. Write a concise
outward rationale: observed facts, alternatives, decision, constraints, and
effect on the work. Do not attempt to record hidden internal reasoning. Do not
copy full model transcripts, unrelated user messages, credentials, or raw tool
arguments into the trace. Record task-relevant questions and responses in
redacted form and link the evidence needed to review the decision.

| Event | Required substance |
| --- | --- |
| `assessment` | Objective, known facts, uncertainty, available evidence, and what needs evaluation. |
| `decision` | Options considered, selected option, concise reason, rejected alternatives, and expected impact. |
| `question.asked` | The question, why the answer is necessary, the decision it affects, and what remains blocked. |
| `question.closed` | Explicit disposition and reason when a question no longer needs an answer. |
| `user.response` | The relevant redacted answer, linked question, interpretation, and remaining ambiguity. |
| `plan.changed` | Evaluation of new information and its concrete effect on scope, requirements, approach, or assignments. |
| `agent.dispatch` | Parent/child identifiers, role, objective, owned scope, platform context, required evidence, and brief reference. |
| `agent.result` | Returned result, artifact references, claimed status, checks, and limitations. A claim is not acceptance. |
| `agent.feedback` | What was sent back, findings to address, changed constraints, and requested next action. |
| `acceptance` | What was accepted, rejected, or left unverified; why; who decided; and supporting review evidence. |
| `review.result` | Reviewer/producer identities, reviewed artifacts, review dimensions, findings, verdict, and follow-up. |
| `test.result` | Check/command, environment and revision, actual result, exit status, output references, and impact. Include failures, skips, and unavailable checks. |

Log the actual assignment and actual returned result. After a failed review,
record feedback, corrective work, re-tests, and the new acceptance event. Never
overwrite a rejection with a pass or present a worker's claim as an independent
finding. Preserve full test/review artifacts locally and cite them instead of
putting a large output dump into each record. When the user answers, link the
answer to the question and record its effect; if it changes nothing, say why.
Do not log hypothetical questions as asked or inferred answers as user quotes.

## Event contract and commands

Each JSONL event carries `schema`, a unique `event_id`, UTC `timestamp`, event
type, summary, outcome, and available run/session/task/agent relationships.
Semantic events can add `rationale`, `evidence_refs`, a redacted task-relevant
`content_excerpt`, `decision_id`, `correlation_id`, and `related_event_ids`.
Truncation is explicit. Keep references to full evidence when a bounded summary
cannot represent the result adequately.

Use the `record` CLI or `best_effort_record` API. Pass text as individually
quoted arguments or structured Python fields; never evaluate a question, answer,
or agent result as shell source. For example:

```bash
$(command -v python3 || command -v python) "${CLAUDE_PLUGIN_ROOT}/hooks/decision_trace.py" record --workspace . --event-type decision --summary "Use the platform transformation engine" --rationale "The supplied skill places this operation beside the data" --outcome selected --decision-id D-12 --task-id T-4 --agent-id lead --ref .architect-team/platform-context.json
```

Additional linking flags are `--run-id`, `--session-id`, `--parent-agent-id`,
`--correlation-id`, `--related-event-id` (repeatable), and `--ref` (repeatable).
Use `--content-excerpt` for the relevant redacted question/answer/result text.
When the host omits identifiers, set `CT6_TRACE_RUN_ID`,
`CT6_TRACE_SESSION_ID`, `CT6_TRACE_AGENT_ID`, `CT6_TRACE_PARENT_AGENT_ID`, and
`CT6_TRACE_TASK_ID` as appropriate. Explicit fields take precedence; the active
run marker can supply run/session context. Unknown identities stay unknown.
The command returns the normalized event and its identifier for later links.

Automatic hooks record metadata about sessions, tools, tasks, and agent
lifecycle events. They do not infer the meaning of arbitrary tool output.
Explicit semantic records remain mandatory for decisions, clarification,
reviews, and tests. Existing decisions-ledger entries also feed this trace while
preserving the homepage's current decision display.

## Reconcile the run before acceptance

Read the active run ID with
`python3 "${CLAUDE_PLUGIN_ROOT}/hooks/run_continuity.py" --root . --status`.
Set `RUN_ID` and pass it through intake, briefs and child `CT6_TRACE_RUN_ID`.
Engage before deciding. Retain the ID on resume.

1. The lead starts with a run-level `assessment` without task or parent ID.
   Include actor, decision ID and rationale throughout. Link earlier events only.
   For `question.asked`, include the actual question and why. Link
   `user.response` with the relevant redacted `--content-excerpt` and link a
   reasoned `decision` or `plan.changed` back to the answer. Use the same
   decision ID throughout. An unsolicited instruction can use outcome
   `volunteered`. For a withdrawn, cancelled or superseded question record a
   linked `question.closed` with that outcome and reason. Silence is never consent.
2. Use child as `--agent-id`, sender as `--parent-agent-id` and give the
   task ID, brief and reason on dispatch. Alternatively specify sender as agent
   and pass `--child-agent-id` on dispatch. Each return links its dispatch and
   evidence with the same child, parent and task. Match observed start/stop IDs.
   Use distinct identities ignoring case.
   Record the actual independent reviewer, artifact references, findings and
   verdict as `review.result` linking that exact return. The parent records an `acceptance` for that task
   with evidence and rationale linking the return and review. For rejected or
   unverified work the deciding parent links `agent.feedback` to that disposition.
   Keep that task ID on the feedback. Link the next dispatch, result or reasoned
   decision to the feedback. Record reruns separately.
   Replace failed or unverified returns. Rerun failed task checks before
   independent review of the latest return and renewed parent acceptance. To retire
   a task the lead links a same-task `decision` to the finding or feedback with
   evidence, reason and outcome `withdrawn` or `cancelled`.
3. For every `test.result`, include actor, `--check-name`, `--ref` to the result
   and actual `--exit-code` (zero for `passed`, nonzero for `failed`). Use a
   reason without an exit for `skipped`, `unavailable` or `not-applicable`.
   Match each observed question tool or recognized test command by
   `--tool-use-id` or its post-tool event ID. Match the observed actor and task when supplied.
   Record other tests explicitly, including those run outside the host.
   Rerun failures under the same task and check name. Link renamed passing
   replacements to the failure in that task. If a check leaves scope, the lead
   links a same-task `decision` with outcome `withdrawn` or `cancelled`, reason
   and evidence. Required engineering checks still apply.
4. After handoffs, returns, feedback, plan changes, answers, adverse reviews,
   failures, withdrawals or an intake rebind, repeat integrated verification and
   independent review. Complete any corrective rerun before renewing that review.
   The original lead records `acceptance` without task or parent ID.
   Repeat `--related-event-id` to link explicit independent `review.result`
   and latest named `test.result` (`passed` or justified `not-applicable`),
   both run-level. Use a reviewer distinct from the lead and accepted producers.
   Renew acceptance after additional checks. Gate observations are supplemental.
   Engineering, scope and Git checks remain separate.

Run `python3 "${CLAUDE_PLUGIN_ROOT}/hooks/decision_trace.py" audit --workspace . --run-id "$RUN_ID"`.
Exit 1 reports incomplete coverage. Check both `complete` and `final_acceptance`.
Inspect `issues` for missing links and `approval_blockers` for failures or stale
signoff. New pipeline runs require matching bound objectives and run ID.
Standalone reviews can use a baseline alone. Project opt-out disables history.
`CT6_TRACE_REQUIRE_COMPLETE=1` requires it even for legacy runs and refuses a
disabled trace. Recover missing evidence from actual artifacts or report the
gap. The audit covers recorded events and recognized host observations. It
cannot attest to unseen actions, the truth of arbitrary text or model cognition.

## Local storage and review

Logs live beneath `<workspace>/.architect-team/traces/`; configuration lives at
`<workspace>/.architect-team/trace-config.json`. Both are local runtime state.
The logger checks Git exclusion, adding local exclusion rules when needed. Do
not stage logs/configuration or copy them into project deliveries by default.
Already-tracked files cannot be hidden by an ignore rule: report that conflict.
A user may explicitly request a reviewed, sanitized export; that does not
authorize uploading the entire history.

Linked Git worktrees read the primary checkout's local configuration on each
operation. The logger verifies the worktree registration, common Git directory
and untracked settings before using that policy. Setting `enabled` to false
in the primary checkout stops writes and export in every linked checkout.
A child can set a partial override such as `{"retention_days": 7}` or
`{"cloud": {"enabled": false}}`. It cannot re-enable a disabled destination,
change accounts or redirect logs. Unspecified fields follow primary settings.
An old full child configuration counts as an explicit override. Replace it
with `{}` in the child to inherit the whole project policy again.

Defaults are local logging enabled, 5 MiB file rollover, a 16 KiB event bound,
daily rotation, and archival after 30 days. Age-based rotation occurs on the
next append; an idle process does not run a midnight scheduler. Archives stay
local and unsent evidence is never silently deleted. Concurrent writers share
an operating-system lock; file permissions are restricted where supported.

| Command | Purpose |
| --- | --- |
| `config --workspace .` | Show or initialize local configuration as specified by `--help`. |
| `status --workspace .` | Inspect local log/archive state and configuration. |
| `tail --workspace . --limit 25` | Review recent events; filter by `--run-id`, `--agent-id`, or `--event-type`. |
| `archive --workspace .` | Compress prior-day segments; `--all` also includes today's segments. The next append opens a new sequence. |
| `export --workspace . --destination ID` | Send pending events to one explicitly configured cloud destination. |

Run these verbs through `hooks/decision_trace.py`. Keep the target project as
the working directory. `CT6_TRACE_DISABLED=1` disables logging explicitly;
report a disabled trace when discussing completeness.

### Retention after worktree cleanup

Before CT6 removes a run worktree that has a trace directory, it preserves the
complete `.architect-team/` runtime evidence in a private archive beneath the
main checkout's `.architect-team/traces/worktree-archives/`. This keeps the
trace together with the local review, test, and handoff artifacts it references.
The archive identifies the original workspace and Git revision so those
references can be interpreted after removal. Project source files remain in Git and are not
copied into the runtime-evidence archive. Symlink targets are never followed.

Preservation finishes before removal or branch pruning. A preservation failure
leaves the run worktree and branch available for recovery. Historical worktrees
without trace state keep their existing cleanup behavior. Manual deletion
outside CT6's lifecycle helper does not provide this guarantee.

The full archive stays local and excluded from Git. `tail` reads the active
workspace, including its rotated segments. To review a removed worktree,
inspect the manifest and extract a separate copy using settings that reject
links and paths outside that directory. Pass that copy to `tail --workspace`.
Never overwrite an active run or export a restored copy. The original snapshot
predates subsequent delivery receipts, so replaying it can duplicate events.

If cloud delivery is authorized at cleanup, CT6 publishes a private ticket in
the primary checkout's `.architect-team/traces/worktree-delivery/`. It binds
the verified archive checksum, approved destinations and existing delivery
checkpoints. No network call occurs during cleanup. A failed Git removal leaves
the original checkout in charge. A retry refreshes the same ticket or cancels
it if cloud export was disabled. Local-only archives never acquire a ticket
later just because someone enables cloud delivery.

An explicit `export` in the primary checkout processes eligible tickets before
the primary journal. Only checksum-verified, regular trace segments are read
from snapshots. Only sanitized events go to the configured log destination.
Configuration, review files, source artifacts and whole archives stay local.
The current project policy must still authorize the original destination.
`status` reports `worktree_delivery_tickets`. A completed ticket becomes a
local `.receipt` file alongside any remaining tickets. Keep these receipts
with the archive for review and recovery.

### Bounds for long-running projects

Recent-event review scans newest segments and stops at the requested limit.
Status scans at most 1,000 recent records and reports `event_count_is_exact` and
`scan_complete`; a partial scan is not the total history count. Review/status
scans use a 32 MiB budget between segments, so one configured segment can exceed
that budget (the default segment is 5 MiB). Parsing occurs outside the append
lock so inspection does not hold up ordinary writers.

One export invocation sends at most 1,000 pending records per destination,
including up to 500 from removed worktrees. It reserves the remaining capacity
for current work and reports `more_pending`. Repeat export through the existing scheduler or phase
workflow as needed; inspect failed/unknown receipts before retrying. Export
still scans historical segments to skip confirmed IDs. The receipt checkpoint
has a 16 MiB capacity: at capacity the exporter refuses an uncheckpointed send
and preserves logs and receipts for operator review. Keep this local spool's
scale boundary visible; it is not an unlimited-volume collector. Never delete a
checkpoint to clear the limit, since doing so loses delivery history and can
re-send the entire archive. High-volume retention/export needs a separately
reviewed migration to segment receipts or an external collection agent.

## Cloud export

Cloud configuration defaults to `enabled: false`, no destinations, a ten-second
request timeout, and batches of 100 events. Enable and name each destination
explicitly. Credentials or an installed CLI alone do not authorize uploads. Use
existing authorized connections and keep credentials out of trace configuration
and command arguments. Do not create logging resources implicitly.

| Provider | Connection and destination |
| --- | --- |
| AWS CloudWatch Logs | Existing AWS CLI credential chain/profile; configured region, log group, and log stream. |
| Azure Monitor Logs Ingestion | Existing Azure CLI login; configured ingestion endpoint, immutable data-collection rule ID, and declared stream. |
| GCP Cloud Logging | Existing gcloud authentication; configured project and log name. |

The exporter sends bounded batches of already-redacted events and maintains
per-destination acknowledgements. Only confirmed deliveries are marked sent.
Known failures remain locally pending for explicit `--retry-failed`, after the
cause is corrected; skipping them on ordinary export keeps an old rejection
from starving newer records. Ambiguous network outcomes remain uncertain and
require explicit `--retry-unknown`; an uncertain retry can duplicate an event. Stable event IDs support correlation, not an exactly-once promise.
Outstanding `failed_event_count` and `unknown_event_count` remain visible even
when a newer batch succeeds. Cloud failures never erase the local record or
change a review verdict. Once
cloud export is configured, invoke it at phase boundaries and close-out, or
schedule the same command through the project's existing scheduler. Hooks keep
local appends free of network calls. Configuration alone starts no daemon.

Run the scheduler against the primary checkout to include removed worktrees.
Each archived delivery row identifies its archive. Exit code 1 means a backlog,
malformed record, unavailable destination, outstanding failure or uncertain
delivery needs attention. Inspect `invalid_local_records`, `more_pending`,
`invalid_worktree_tickets`, `unavailable_worktree_destinations` and destination
receipts. Unknown event fields and unrecognized metadata count as invalid.
An unreadable ticket or a snapshot with a failed integrity check stays on
disk for repair. The command still handles healthy journals and exits 1.
An explicitly requested disabled destination also exits 1. Exit code 2
signals an execution error. A globally disabled, untargeted export is an idle
no-op. Preserve damaged segments for review. Fix settings or restore a verified
copy before retrying.

Delivery checkpoints bind to the configured destination. Azure subscription and
GCP account/quota-project changes retain receipts because endpoint/project fields
identify the target. An AWS profile can select a different account with identical
log group/stream names, so profile changes select a different checkpoint and may
replay history. Prefer an explicit stable AWS profile; preserve the intended
authenticated account when using the default credential chain.

Destination resources, access, schemas, and retention must already exist. The
adapters follow the official interfaces:

- [AWS PutLogEvents](https://docs.aws.amazon.com/AmazonCloudWatchLogs/latest/APIReference/API_PutLogEvents.html)
- [Azure Logs Ingestion API](https://learn.microsoft.com/en-us/rest/api/ingestion/upload/upload?view=rest-ingestion-2023-01-01)
- [GCP entries.write](https://docs.cloud.google.com/logging/docs/reference/v2/rest/v2/entries/write)

## Failure and completeness boundaries

Tracing is separate from engineering approval. A logger failure emits a
sanitized warning and never converts a failed gate into a pass. Other host hooks
continue to run. An explicit logging command exits unsuccessfully on failure so
callers can detect it. Report gaps instead of claiming uninterrupted coverage.

Redaction is defense in depth. Minimize content at the caller and inspect a
requested export; arbitrary business data is not automatically safe to share.
Raw prompts/tool output are not captured automatically. Record relevant user
answers and result summaries intentionally with evidence links.

Local Claude/Codex hooks observe only the events their hosts provide. If the
host does not execute those hooks, the instructions and explicit logger remain
usable but automatic lifecycle coverage is unavailable. State that boundary.
