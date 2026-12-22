# Decision and evidence trace

## Contents

- Record the work across the entire agent tree
- Event contract and commands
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

## Local storage and review

Logs live beneath `<workspace>/.architect-team/traces/`; configuration lives at
`<workspace>/.architect-team/trace-config.json`. Both are local runtime state.
The logger checks Git exclusion, adding local exclusion rules when needed. Do
not stage logs/configuration or copy them into project deliveries by default.
Already-tracked files cannot be hidden by an ignore rule: report that conflict.
A user may explicitly request a reviewed, sanitized export; that does not
authorize uploading the entire history.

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

These archives remain local and excluded from Git. They contain full runtime
evidence, so they are not automatically sent to cloud logging. `tail` and
`export` operate on a workspace's live trace spool; they do not scan retained
worktree archives. To review an archived spool with those commands, extract a
copy into a separate review directory and pass that directory as `--workspace`.
Inspect the manifest first and use extraction settings that reject paths or
links outside that directory. Symlink records preserve the link itself; their
targets were never copied and must not be treated as archived evidence.
Keep logs and delivery checkpoints together, use the latest retained snapshot,
and never overwrite an active run's state. Cloud export of restored events is
an explicit operation with the same destination and retry rules below.

### Bounds for long-running projects

Recent-event review scans newest segments and stops at the requested limit.
Status scans at most 1,000 recent records and reports `event_count_is_exact` and
`scan_complete`; a partial scan is not the total history count. Review/status
scans use a 32 MiB budget between segments, so one configured segment can exceed
that budget (the default segment is 5 MiB). Parsing occurs outside the append
lock so inspection does not hold up ordinary writers.

One export invocation retains at most 1,000 pending records per destination and
reports `more_pending`. Repeat export through the existing scheduler or phase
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
local appends free of network calls; configuration alone starts no daemon.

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
