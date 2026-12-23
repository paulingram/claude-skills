# Platform context and engineering acceptance

## Contents

- Establish the platform before choosing a solution
- Bind intake and load supplied skills
- Use current guidance for the actual runtime
- Preserve the engineering quality floor
- Carry the contract through every delegation
- Review the current integrated result
- Evidence and enforcement boundary

## Establish the platform before choosing a solution

Before architecture, implementation, optimization, or delegation, identify each
affected **execution surface** from the user's request, project instructions,
manifests, lockfiles, deployment configuration, and available skills. A repository
can contain a Linux orchestrator, remote Bauplan models, and Snowflake queries;
those components do not share one unrestricted execution environment.

Discover the supplied skill catalog and read the most specific applicable
platform skills and their relevant references **before** choosing a generic
implementation. In Claude, invoke the available platform skill through its
supported Skill interface. In Codex, use its installed skill interface or read
the supplied SKILL.md and required references through the host's documented
loader. Record exact names, sources, and read evidence. A skill appearing in a
catalog, a remembered example, or a plugin being installed is not evidence of
use. Do not invent a skill name or assume a missing skill was loaded.

Apply this ordering within the current instruction hierarchy: user objectives
and project constraints; relevant platform-specific operational guidance;
general engineering methods. Platform guidance governs platform operations;
CT6's review, evidence, and completion obligations continue to apply. Resolve
conflicts explicitly. Never use a skill to expand permissions or bypass a gate.

Create a concise platform context before selecting an approach. Include:

- The platform and exact execution surface for each affected component.
- Installed, pinned, or deployed runtime/SDK versions, with evidence; record an
  unknown version as unknown and resolve it before relying on version-sensitive behavior.
- Applicable skills used, relevant references, and the constraints they establish.
- Current official documentation or installed help inspected, when checked,
  and why that guidance is compatible with the actual environment.
- Supported alternatives, chosen primitives, and any justified deviations.

If a provided skill applies, use it. When no applicable skill is available,
record `unavailable` and obtain official, version-appropriate guidance. Reserve
`not-applicable` for a reasoned finding that no supplied platform skill applies.
The absence of an optional plugin does not turn a managed platform into a Linux
server. Continue independent work while a material unresolved platform question
remains unverified; do not silently substitute an incompatible design.

## Bind intake and load supplied skills

The lead engages the run, then records the user's acceptance criteria in
`.architect-team/intake-state.json` under `engineering_objectives`. Preserve the
other intake fields. Give each criterion a stable `id`. For a multi-platform
change split the criteria by execution surface and include an integration check.
Assign `task_ids` for worker checks. The master reviews every criterion.

```json
{
  "engineering_objectives": [
    {
      "id": "DATA-1",
      "criterion": "Publish equivalent model results in half the elapsed time",
      "task_ids": ["T-1"],
      "platform": "Bauplan",
      "skill_sources": [".agents/skills/bauplan/SKILL.md"],
      "min_speedup": 2
    }
  ]
}
```

Use `platform` and, for a pinned version, `runtime_version`. Put **all**
applicable skill paths in `skill_sources`, including non-obvious aliases and
project requirements. Attach the reads to that platform and runtime in the
review. A Linux client read cannot satisfy a Bauplan model requirement.

Use one objective per measured target. Bind a ratio with `min_speedup` or
set `requires_measurement: true` when only a measurement is requested. Halving
runtime means a factor of 2. Raising throughput by 50% means a factor of 1.5.
For an absolute budget add a `performance_target` object such as
`{"metric":"p95_latency","unit":"ms","direction":"lower","limit":50}`.
The candidate must be at or below this limit for `lower` and at or above it
for `higher`. An explicit time budget such as “p95 latency under 50ms” excludes
equality. Use the same unit and limit as the stated budget. The measured
metric, unit and direction must match the structured target exactly.
Bind targets explicitly even when the gate recognizes common ratios or
percentage changes in prose. Omit performance fields for ordinary work.

The local catalog covers `.agents/skills`, `.claude/skills`, `.codex/skills`,
`skills` and relative `SKILL.md` paths explicitly named in the project's
`AGENTS.md` or `CLAUDE.md`. Before engagement, expose external skill directories
through `CT6_PLATFORM_SKILL_ROOTS` as an OS path list of absolute directories.
Point to dedicated skill directories. Discovery follows nested provider
catalogs within each supplied directory and skips linked directories.
The skill name and its directory both identify the provider. Attach mandatory
provider guidance to that provider's context. A missing required project skill
blocks binding until restored or the project owner changes the requirement.
Use `status` to inspect the snapshot. Resolve missing sources before design.
An unavailable host-only source cannot be certified with a made-up receipt.

```bash
PYTHON=$(command -v python3 || command -v python)
EVIDENCE="${CLAUDE_PLUGIN_ROOT}/hooks/platform_evidence.py"
"$PYTHON" "$EVIDENCE" status --workspace .
"$PYTHON" "$EVIDENCE" bind --workspace .
"$PYTHON" "$EVIDENCE" read --workspace . --source .agents/skills/bauplan/SKILL.md --agent-id worker-1
```

Before dispatch the lead binds the criteria, shares the returned `revision`,
and loads applicable skills. Each producer and independent reviewer invokes
the skill through its host and runs `read` with **its own** ID before doing
the work. Use the exact catalog `source`. The tool prints the file and a
receipt path. To load and bind relevant guidance in the same receipt, append
`--reference references/remote.md` or `--reference partitioning.md` to `read`
once per Markdown or text file under `references/` or beside `SKILL.md`.
List the relative names in the review skill's `references` array.
Successive reads retain earlier reference digests for the same actor and
revision. When a reference changes or is retired, rebind before rereading.
A repeated read cannot replace an earlier digest within the same revision.
Always follow the host's documented loader for other resources. Reuse a receipt
only for that actor, revision and identical bytes. The receipts work even
when decision tracing is disabled.

When instructions, sources or objectives change, rerun `bind --reason "…"`
with the actual decision. The reason requests a fresh revision even if only a
reference changed. The previous binding is retained. Update briefs, reread
guidance, refresh the source checks and repeat affected checks and reviews.
Use timestamps with fractional seconds for source checks. Renew integrated
tests and review after a rebind. A receipt establishes file access. The reviewer
must still inspect whether the implementation follows the skill.

## Use current guidance for the actual runtime

Check changing APIs, runtime limits, dependency packaging, supported features,
and execution semantics against primary platform documentation and available
installed CLI/SDK help. Verify the relevant official skill source when checking
whether supplied guidance is current. Reconcile stale examples with deployed
versions before using them. Do not automatically install updates or assume that
the newest documented feature is enabled in the project.

Reuse verified context during the run. Refresh it when the execution surface,
runtime version, feature assumption, project constraint, or source changes.
Record inaccessible documentation as a limitation; do not label it checked.

Make platform fit concrete by evaluating compute placement, storage ownership,
dependency packaging, transactions/publication, orchestration, observability,
resource constraints, and deployment. Use supported primitives appropriate to
the workload. Explain how the selected design meets the constraints in
`platform.evidence`. When the review spans multiple execution surfaces, give
each context its own `fit_reason` explaining why that work belongs there.

| Surface | Design questions for the reviewer |
| --- | --- |
| Bauplan model/pipeline | Are model dependencies and remote environments declared? Are branch, validation, and publication semantics preserved? Do local dependency files actually configure this remote surface? |
| Bauplan client/orchestrator | Is external orchestration the documented home for scheduling, retries, or backfills? Are client operations separated from remotely executed models? |
| Snowflake SQL/Snowpark/procedure/container | Which runtime is used? Can the transformation execute near the data? Are memory, concurrency, packages, and privileges supported for that exact runtime? Is client materialization justified? |
| General Linux service or utility | Which processes, libraries, and deployment choices meet the objective? Are dependencies reproducible, resources controlled, errors observable, and remote service semantics preserved? |

These are review questions, not frozen API rules. Check current documentation
before deciding that a runtime permits or prohibits a particular technique.
External orchestration can be a platform's intended architecture.

For a departure from the usual platform pattern, record the concrete need,
supported alternative considered, compatibility evidence, added operational
responsibilities, and verification. Ordinary reversible engineering choices do
not create a new human approval requirement; existing authorization rules apply.

## Preserve the engineering quality floor

Optimize speed, cost, and delivery time **subject to** correctness, compatibility,
security, maintainability, and operational reliability. Review all of these:

- Requirement fidelity, null/duplicate/order semantics, and data integrity.
- Appropriate abstractions, readable names, limited duplication, and reuse.
- Error handling, resource cleanup, bounded concurrency, and retry/idempotency behavior.
- Reproducible dependencies, configuration, secrets handling, and access controls.
- Useful observability, deployment behavior, and meaningful regression coverage.
- The platform contract and project conventions for every affected surface.

A faster result that drops validation, weakens transactions, suppresses errors,
changes required semantics, or leaves unmaintainable code fails acceptance.
Measure claimed improvements against a comparable baseline and representative
workload; include relevant end-to-end time, memory, resource use, and cost.
For each benchmark describe the actual parity check in `correctness_check`
and inspect its result. A bare verdict or placeholder cannot establish
equivalence, platform fit or maintainability.
State measurement conditions and limits. An unmeasured improvement is a
hypothesis and cannot satisfy an objective requiring a demonstrated speedup.
Do not add ceremonial tests for low-impact prose changes; choose checks that
address the actual risk and explain any inapplicable check.

## Carry the contract through every delegation

The lead supplies each worker and reviewer with the original objective,
acceptance criteria, platform context, exact skill/reference sources, versions,
invariants, owned scope, expected artifacts, and required verification. Require
the worker to read relevant skills itself; inherited summaries do not replace
the actual instructions. Refresh the brief when user input or evidence changes
the plan, and record the resulting reassignment.

Workers return artifact paths, changes, checks actually run, outputs, limitations,
and deviations. The parent reads the artifacts and checks evidence before
accepting a result. A confident summary, passing aggregate count, or agreement
between agents does not establish correctness. Trace the assignment, returned
result, review, feedback, and acceptance using the same task/decision identifiers.

## Review the current integrated result

Every substantive solution, including code or design authored by the lead,
receives a review by an agent other than its producer. Use the existing review
tiers; vary depth with risk without dropping the objective, quality, or platform
assessment. If independent dispatch is unavailable, report the gate as blocked;
do not replace it with self-certification.

Review four dimensions separately: objectives, engineering quality, platform
fit, and performance claims. Trace each acceptance criterion to inspected
artifacts and executed checks. Read actual outputs, distinguish unavailable
verification from a pass, and resolve material findings before acceptance.

Review the assembled implementation and its integration behavior even after
individual tasks pass. Include lead changes and review-remediation changes.
Bind each review to the actual current artifacts; material edits invalidate the
affected verdict and require renewed review. Deleted artifacts must be verified
absent. The final audit checks the run's complete changed scope.

## Evidence and enforcement boundary

New runs carry `engineering_review_contract: 1` in their active-run marker.
The existing review schema gains `independent_review.engineering_review` for
tasks and `engineering_review` for the master audit and individual final
convergence verdicts. The shared validator requires the four dimensions,
producer/reviewer separation, meaningful references, and current artifact
bindings. An unversioned run already active at upgrade retains its explicit
legacy validation path; malformed or unsupported contract versions fail.

See `hooks/review_evidence_schema.py` for the executable contract and the
team-spawning review-evidence reference for an example. At final completion run
`$(command -v python3 || command -v python) "${CLAUDE_PLUGIN_ROOT}/hooks/pipeline-completion-audit.py" --check --final`.

Hooks validate evidence structure, identifiers, and artifact bindings. They do
not prove that an agent understood a skill or that a reviewer exercised sound
judgment. Independent inspection and meaningful executed tests remain required.
Codex consumes the same source rules and validator through its local adapter;
actual hook enforcement depends on the host's supported, trusted hooks.

### Official platform references

Consult these sources for the examples above and check their current contents
against the target environment rather than treating this list as API guidance:

- [Bauplan repository structure](https://docs.bauplanlabs.com/how-to/organize-code/structure-a-bauplan-repository)
- [Bauplan scope and external orchestration](https://docs.bauplanlabs.com/what-bauplan-is-not)
- [Bauplan agent skills and SDK migration](https://docs.bauplanlabs.com/llms)
- [Snowflake Python execution options](https://docs.snowflake.com/en/developer-guide/snowflake-python-api/snowflake-python-overview)
- [Snowpark DataFrames and concurrency](https://docs.snowflake.com/en/developer-guide/snowpark/python/working-with-dataframes)
- [Snowflake Python procedure limitations](https://docs.snowflake.com/en/developer-guide/stored-procedure/python/procedure-python-limitations)

### Final ordering across every lane

Complete documentation, generated deliverables, manifests, and archive edits
before final engineering acceptance. The final audit covers the complete
integrated diff from the immutable run-start `baseline_sha`, including new files
and deletions. Refresh review evidence and affected checks after any subsequent
change or rebase. The explicit `--check --final` runs before commit/push/merge,
including data-eng, UX-test, Playwright-suite, mini, bug-fix, and the full lane;
`--mark-complete` repeats this final check as a completion safeguard.
