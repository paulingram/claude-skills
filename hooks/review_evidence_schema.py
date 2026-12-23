#!/usr/bin/env python3
"""Shared review-gate evidence schema for the architect-team hooks.

SINGLE SOURCE OF TRUTH for the evidence-file contract enforced by BOTH
`review-gate-task.py` (PostToolUse / TaskUpdate) and `teammate-idle-check.py`
(SubagentStop). Before v0.9.9 the two hooks each carried their own copy of the
schema and drifted: the idle hook validated 8 fields while the task hook
validated 11. Centralising the schema here makes that drift structurally
impossible — both hooks import this module.

This module is NOT a hook itself; it is never wired in hooks.json. The hook
scripts import it because, when a script is run as `python3 <hooks-dir>/x.py`,
the script's own directory is `sys.path[0]`, so a sibling module resolves.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

# The frontend-impact detector (v3.44.0). Dual-import so this module works both
# as a sibling script (hook run as `python3 <hooks-dir>/x.py`) and as a package
# import (`hooks.review_evidence_schema`).
try:  # package import (tests, orchestrator)
    from hooks import platform_evidence
    from hooks.frontend_impact import changed_files_touch_frontend
except ImportError:  # sibling-script import (hook execution)
    import platform_evidence
    from frontend_impact import changed_files_touch_frontend

# Evidence schema v7 (v2.0.0 added the six required Verified Agent Output
# fields — `oracle_match_review`, `baseline_clean_review`, `no_fake_data_review`,
# `adversarial_review`, plus the existing `visual_fidelity_review` is now
# MANDATORILY backed by a `verify-rendered-parity` tool verdict path, and a new
# `skill_invocation_audit` field cites the Layer-6 `skill_invocation_audit.py`
# verdict path. v6 (v0.9.19) added the required `ui_interaction_review` field —
# a hook-enforced gate confirming every interactive element is genuinely
# UI-tested, every page is the real live page rather than a placeholder, and
# every displayed value is correctly static or dynamically bound — or a
# user-confirmed stub; the same path `visual_fidelity_review` (v0.5.0),
# `test_completeness_review` (v0.9.0) and `integration_testing_review` (v0.9.5)
# each took via a SCHEMA_VERSION bump. v5 (v0.9.13) added the required
# `independent_review` block — the verdict of an independent `task-reviewer`
# agent, so the Phase 3 gate structurally cannot pass on the teammate's
# self-attestation. The v7 fields below are the teammate's OWN self-review and
# remain REQUIRED in every .architect-team/reviews/<task-id>.json evidence file.
#
# v7 BREAKING CHANGE: review-evidence files conforming to v6 are REJECTED
# because the six VAO fields are missing. The migration path is documented in
# CHANGELOG and skills/verified-agent-output/SKILL.md — runs in flight at the
# v2.0.0 upgrade must re-spawn their teammates against v7.
SCHEMA_VERSION = 7

# Additive policy contract, separate from the historical evidence schema.
# New runs are stamped by run_continuity.engage_marker; resumed historical
# active markers stay unversioned. A producer cannot opt a new run out by
# omitting its engineering_review block.
ENGINEERING_REVIEW_CONTRACT = 1


def _record_review_trace(workspace: Path | str, **fields: Any) -> None:
    """Keep lazy trace-adapter failures visible without changing any gate."""
    try:
        try:
            from hooks.decision_trace import best_effort_record
        except ImportError:  # bare hook-script invocation
            from decision_trace import best_effort_record
        best_effort_record(workspace, **fields)
    except Exception:
        # Logging is observational. A missing adapter or a failed export must
        # never relax a review result or hold otherwise valid engineering work.
        print("decision_trace: trace_unavailable; operational review trace was not recorded; engineering gates remain active.",
              file=sys.stderr)


def record_review_outcome(workspace: Path | str, *, accepted: bool, summary: str,
                          task_id: str | None = None, reviewer: str | None = None,
                          evidence_refs: list[str] | None = None,
                          gaps: list[str] | None = None, scope: str = "task",
                          content_excerpt: str = "", source: str = "review-gate") -> None:
    """Record the gate's observed decision; trace failure never changes it."""
    _record_review_trace(
        workspace, event_type="review.result", summary=summary,
        outcome="accepted" if accepted else "rejected", task_id=task_id,
        agent_id=reviewer, evidence_refs=evidence_refs or [],
        rationale="; ".join(gaps or []), content_excerpt=content_excerpt,
        metadata={"source": source, "scope": scope,
                  "verdict": "pass" if accepted else "fail"},
    )


def record_review_observation(workspace: Path | str, *, event_type: str,
                              summary: str, content_excerpt: str,
                              evidence_refs: list[str], scope: str) -> None:
    """Record feedback/results retained in history, without inventing identity."""
    _record_review_trace(
        workspace, event_type=event_type, summary=summary, outcome="observed",
        content_excerpt=content_excerpt, evidence_refs=evidence_refs,
        metadata={"source": "convergence-history", "scope": scope, "agent_identity": "unknown"},
    )


def engineering_contract_status(workspace: Path | str | None) -> tuple[bool, list[str]]:
    """Read the run's policy version without treating a malformed one as legacy.

    Absence is the explicit historical-run compatibility boundary. The files
    are workspace state, not a tamper-proof identity or authorization store.
    """
    if workspace is None:
        return False, []
    path = Path(workspace) / ".architect-team" / "active-run.json"
    if not path.exists():
        return False, []
    try:
        marker = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return False, [f"engineering_review_contract: cannot read active-run marker ({exc})"]
    if not isinstance(marker, dict):
        return False, ["engineering_review_contract: active-run marker must be an object"]
    if "engineering_review_contract" not in marker:
        if "engineering_intake" in marker:
            return False, ["bound engineering intake is missing its engineering_review_contract"]
        return False, []
    version = marker["engineering_review_contract"]
    if type(version) is not int or version != ENGINEERING_REVIEW_CONTRACT:
        return False, [f"engineering_review_contract={version!r} is unsupported; expected 1, never downgrade to legacy"]
    return True, []


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _evidence_list(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(platform_evidence.resolved(item) for item in value)


def _review_artifact_path(value: Any) -> str | None:
    if not _nonempty(value):
        return None
    normalized = value.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        return None
    parts = normalized.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    return normalized


def _validate_artifacts(artifacts: Any, workspace: Path | str | None,
                        required_artifacts: list[str] | None) -> list[str]:
    gaps: list[str] = []
    if not isinstance(artifacts, list) or not artifacts:
        return ["engineering_review.artifacts must bind the reviewed files"]
    bound: set[str] = set()
    try:
        root = Path(workspace).resolve() if workspace is not None else None
    except (OSError, ValueError, RuntimeError) as exc:
        return [f"engineering_review.artifacts cannot resolve workspace ({exc})"]
    for item in artifacts:
        path = _review_artifact_path(item.get("path")) if isinstance(item, dict) else None
        if path is None:
            gaps.append("engineering_review.artifacts requires a workspace-relative file path")
            continue
        if path in bound:
            gaps.append(f"engineering_review.artifacts duplicates {path}")
        bound.add(path)
        deleted = item.get("deleted", False)
        if type(deleted) is not bool:
            gaps.append(f"engineering_review.artifacts {path}: deleted must be boolean")
            continue
        digest = item.get("sha256")
        if not deleted and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            gaps.append(f"engineering_review.artifacts {path}: requires a SHA256 of reviewed bytes")
            continue
        if deleted and digest is not None:
            gaps.append(f"engineering_review.artifacts {path}: deleted entries cannot claim current bytes")
            continue
        if root is None:
            gaps.append(f"engineering_review.artifacts {path}: workspace required to verify current bytes")
            continue
        target = root / path
        mode = item.get("mode", "100644")
        try:
            if not target.resolve().is_relative_to(root):
                gaps.append(f"engineering_review.artifacts {path}: outside workspace")
            elif deleted:
                if target.exists() or target.is_symlink():
                    gaps.append(f"engineering_review.artifacts {path}: claimed deleted but still exists")
            elif target.is_symlink():
                link = os.fsencode(os.readlink(target))
                if mode != "120000" or hashlib.sha256(link).hexdigest() != digest:
                    gaps.append(f"engineering_review.artifacts {path}: stale symlink or missing mode 120000")
            elif not target.is_file():
                gaps.append(f"engineering_review.artifacts {path}: reviewed file is missing")
            elif mode not in ("100644", "100755") or (
                    os.name != "nt" and (mode == "100755") != bool(target.stat().st_mode & 0o100)):
                gaps.append(f"engineering_review.artifacts {path}: reviewed mode differs from current file")
            else:
                checksum = hashlib.sha256()
                with target.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        checksum.update(chunk)
                if checksum.hexdigest() != digest:
                    gaps.append(f"engineering_review.artifacts {path}: stale review; bytes changed since review")
        except (OSError, ValueError, RuntimeError) as exc:
            gaps.append(f"engineering_review.artifacts {path}: cannot verify ({exc})")
    for required in required_artifacts or []:
        path = _review_artifact_path(required)
        if path is None or path not in bound:
            gaps.append(f"engineering_review.artifacts does not cover changed file {required!r}")
    return gaps


def validate_engineering_review(review: Any, *, workspace: Path | str | None = None,
                                expected_producer: str | None = None,
                                expected_reviewer: str | None = None,
                                task_id: str | None = None,
                                required_artifacts: list[str] | None = None) -> list[str]:
    """Validate review evidence and current bytes, not the truth of judgment.

    A human/independent reviewer evaluates platform suitability, source
    authority, objective coverage and code quality. This function ensures that
    every dimension is addressed with evidence, never only a pass count.
    """
    if not isinstance(review, dict):
        return ["engineering_review must be an object with the required review dimensions"]
    gaps: list[str] = []
    if type(review.get("version")) is not int or review["version"] != ENGINEERING_REVIEW_CONTRACT:
        gaps.append("engineering_review.version must be 1")
    reviewer, producers = review.get("reviewer"), review.get("producers")
    if not platform_evidence.resolved(reviewer):
        gaps.append("engineering_review.reviewer must identify the independent checker")
    if not _evidence_list(producers):
        gaps.append("engineering_review.producers must identify every producer, including the lead")
    else:
        normalized = {producer.strip() for producer in producers}
        if _nonempty(reviewer) and reviewer.strip().casefold() in {name.casefold() for name in normalized}:
            gaps.append("engineering_review.reviewer is a producer; independent review required")
        if expected_producer and expected_producer.strip() not in normalized:
            gaps.append(f"engineering_review.producers omits producer {expected_producer!r}")
    if expected_reviewer and reviewer != expected_reviewer:
        gaps.append("engineering_review.reviewer differs from independent_review.reviewer")
    gaps += _validate_artifacts(review.get("artifacts"), workspace, required_artifacts)

    objectives = review.get("objectives")
    if not isinstance(objectives, list) or not objectives:
        gaps.append("engineering_review.objectives must map acceptance criteria to evidence")
    else:
        for objective in objectives:
            if (not isinstance(objective, dict) or not _nonempty(objective.get("criterion"))
                    or objective.get("verdict") != "pass" or not _evidence_list(objective.get("evidence"))):
                gaps.append("engineering_review.objectives requires criterion, pass verdict and inspected/executed evidence")
    for dimension in ("quality", "platform"):
        value = review.get(dimension)
        if (not isinstance(value, dict) or value.get("verdict") != "pass"
                or not _evidence_list(value.get("evidence"))):
            gaps.append(f"engineering_review.{dimension} requires a passing verdict and substantive evidence")

    platform = review.get("platform")
    contexts = platform.get("contexts") if isinstance(platform, dict) else None
    if not isinstance(contexts, list) or not contexts:
        gaps.append("engineering_review.platform.contexts must identify the affected execution surfaces")
    else:
        for context in contexts:
            if not isinstance(context, dict):
                gaps.append("engineering_review.platform.contexts entries must be objects")
                continue
            for field in ("platform", "execution_surface", "skill_note"):
                if not platform_evidence.resolved(context.get(field)):
                    gaps.append(f"engineering_review.platform.contexts requires {field}")
            if not platform_evidence.resolved(context.get("version")):
                gaps.append("engineering_review.platform.version must identify the actual runtime, not an unresolved placeholder")
            # A single surface can use the common platform evidence. For a
            # mixed deployment each placement decision needs its own reason.
            if (len(contexts) > 1 or "fit_reason" in context) and not platform_evidence.resolved(context.get("fit_reason")):
                gaps.append("engineering_review.platform.contexts requires fit_reason for each execution surface")
            if not _evidence_list(context.get("version_evidence")):
                gaps.append("engineering_review.platform.contexts requires version_evidence")
            if not _evidence_list(context.get("constraints")):
                gaps.append("engineering_review.platform.contexts requires constraints")
            status, skills = context.get("skill_status"), context.get("skills")
            if status not in ("used", "unavailable", "not-applicable"):
                gaps.append("engineering_review.platform.contexts has invalid skill_status")
            if not isinstance(skills, list) or (status == "used" and not skills):
                gaps.append("engineering_review.platform.contexts requires skills read when skill_status is used")
            elif isinstance(skills, list):
                if status != "used" and skills:
                    gaps.append("engineering_review.platform.contexts skills conflict with skill_status")
                for skill in skills:
                    for field in ("name", "source", "read_evidence"):
                        if not isinstance(skill, dict) or not _nonempty(skill.get(field)):
                            gaps.append(f"engineering_review.platform.skills requires {field}")
            sources = context.get("sources")
            if not isinstance(sources, list) or not sources:
                gaps.append("engineering_review.platform.contexts requires current official sources/help checks")
            else:
                for source in sources:
                    for field in ("reference", "checked_at", "compatibility"):
                        if not isinstance(source, dict) or not platform_evidence.resolved(source.get(field)):
                            gaps.append(f"engineering_review.platform.sources requires {field}")
                    if isinstance(source, dict) and _nonempty(source.get("checked_at")):
                        try:
                            timestamp = datetime.fromisoformat(source["checked_at"].replace("Z", "+00:00"))
                            if timestamp.tzinfo is None:
                                raise ValueError("timezone required")
                        except ValueError:
                            gaps.append("engineering_review.platform.sources.checked_at requires an ISO timestamp with timezone")
            deviations = context.get("deviations")
            if not isinstance(deviations, list):
                gaps.append("engineering_review.platform.contexts requires deviations (empty when none)")
            else:
                for deviation in deviations:
                    if (not isinstance(deviation, dict) or not platform_evidence.resolved(deviation.get("reason"))
                            or not platform_evidence.resolved(deviation.get("evidence"))):
                        gaps.append("engineering_review.platform.deviations requires reason and evidence")
    performance = review.get("performance")
    if not isinstance(performance, dict):
        gaps.append("engineering_review.performance must state measured, unmeasured or not-applicable")
    else:
        if performance.get("status") not in ("measured", "unmeasured", "not-applicable"):
            gaps.append("engineering_review.performance.status must be measured, unmeasured or not-applicable")
        if not _evidence_list(performance.get("evidence")):
            gaps.append("engineering_review.performance requires evidence or a reason why no speedup is claimed")
        if performance.get("quality_preserved") is not True:
            gaps.append("engineering_review.performance.quality_preserved must be true; speed cannot excuse quality or platform regressions")
    if not gaps and workspace is not None:
        gaps += platform_evidence.validate(Path(workspace), review, task_id)
    return gaps

REQUIRED_EVIDENCE_FIELDS = {
    "task_id",
    "spec_review",
    "quality_review",
    "real_not_stubbed",
    "tests",
    "demo_artifact",
    "files_changed",
    "reuse_compliance",
    "visual_fidelity_review",
    "test_completeness_review",
    "integration_testing_review",
    "ui_interaction_review",
    # v7 — Verified Agent Output (VAO) framework fields. Each MUST be one of
    # 'pass' / 'n/a' / 'fail' for the legacy *_review fields, OR a dict citing
    # a verdict path for the new tool-mediated fields. See
    # `skills/verified-agent-output/SKILL.md` for the full citation contract.
    "oracle_match_review",
    "baseline_clean_review",
    "no_fake_data_review",
    "adversarial_review",
    "skill_invocation_audit",
}

VALID_VISUAL_FIDELITY_VALUES = {"pass", "n/a", "fail"}
VALID_TEST_COMPLETENESS_VALUES = {"pass", "n/a", "fail"}
VALID_INTEGRATION_TESTING_VALUES = {"pass", "n/a", "fail"}
VALID_UI_INTERACTION_VALUES = {"pass", "n/a", "fail"}
# v7 VAO valid-value sets — same `pass | n/a | fail` shape; failures BLOCK at
# the hook layer the same way `visual_fidelity_review='fail'` does.
VALID_ORACLE_MATCH_VALUES = {"pass", "n/a", "fail"}
VALID_BASELINE_CLEAN_VALUES = {"pass", "n/a", "fail"}
VALID_NO_FAKE_DATA_VALUES = {"pass", "n/a", "fail"}
VALID_ADVERSARIAL_REVIEW_VALUES = {"pass", "n/a", "fail"}
VALID_SKILL_INVOCATION_AUDIT_VALUES = {"pass", "n/a", "fail"}

# v2.1.0 — interactions_honored_review is OPTIONAL (NOT in REQUIRED_EVIDENCE_FIELDS).
# Required only when the run's oracle spec carries a non-empty `interactions[]`
# array (i.e., the v2.1.0 interactive-mockup-discovery framework was engaged).
# n/a in all other cases. v2.0.0 evidence files (which lack the field entirely)
# remain valid — the field's optional-ness is the v2.1.0 backwards-compat guarantee.
VALID_INTERACTIONS_HONORED_VALUES = {"pass", "n/a", "fail"}

# v2.2.0 — live_verification_review is OPTIONAL (NOT in REQUIRED_EVIDENCE_FIELDS).
# Required only when the evidence claims "verified live" (the agent's report
# names a deployed-URL verification); n/a in all other cases. The field cites
# the Layer-3 verify-live-verification-claim verdict path. v2.0.0 and v2.1.0
# evidence files (which lack the field entirely) remain valid — the optional-ness
# is the v2.2.0 backwards-compat guarantee.
VALID_LIVE_VERIFICATION_VALUES = {"pass", "n/a", "fail"}

# v3.14.0 — appearance_scope_review is OPTIONAL (NOT in REQUIRED_EVIDENCE_FIELDS).
# Required only when the slice's diff touches frontend presentation surface
# (styling files, components, templates, routes, assets); n/a otherwise. 'pass'
# means every appearance-affecting delta in the diff traces to one of the three
# sanctioned mandate sources (requirement text / spec restoration /
# mandated-capability minimum), an approved appearance proposal, or — in
# innovate mode — a logged `implemented-innovate` proposals entry, per
# `common-pipeline-conventions` `## Appearance-change policy discipline
# (v3.14.0)`. Pre-v3.14.0 evidence files (which lack the field entirely)
# remain valid — the same optional-ness backwards-compat guarantee as v2.1.0
# and v2.2.0.
VALID_APPEARANCE_SCOPE_VALUES = {"pass", "n/a", "fail"}

# v3.47.0 — check_integrity_review is OPTIONAL (NOT in REQUIRED_EVIDENCE_FIELDS).
# It cites the Layer-3 `verify-check-can-fail` verdict: proof that the checks the
# slice leaned on could have failed — no zero-work signature in a cited output
# (`collected 0 items`, `no tests found`, a solution-shaped `tsc --noEmit`), and
# every diff-added test file shown red before it was trusted green. Required when
# the slice cites verification checks or adds test files; `n/a` otherwise.
# Pre-v3.47.0 evidence files (which lack the field entirely) remain valid — the
# same optional-ness backwards-compat guarantee as v2.1.0 / v2.2.0 / v3.14.0.
#
# One addition to the shared shape: a `pass` MUST cite the verdict path, either
# as the dict shape's `verdict_path` or the sibling
# `check_integrity_review_verdict_path`. The whole point of this field is that a
# check is not evidence until shown able to fail; an uncited "the checks were
# fine" is the self-attestation it exists to refuse.
VALID_CHECK_INTEGRITY_VALUES = {"pass", "n/a", "fail"}
CHECK_INTEGRITY_VERDICT_PATH_FIELD = "check_integrity_review_verdict_path"

# v3.44.0 — frontend_impact_e2e_review is CONDITIONALLY REQUIRED: absent/optional
# when the slice's `files_changed` shows NO frontend impact, but REQUIRED and
# must be 'pass' when frontend files were changed (signal (a) of
# hooks/frontend_impact.py — the only signal computable from the evidence's own
# file list; signal (b), a backend contract consumed by a frontend route, is set
# by the orchestrator which has the maps). This is the hard gate that makes
# "done off a unit test" structurally impossible when a change touches the
# frontend: a passing unit test can never satisfy it — only a real-frontend
# end-to-end verdict (or an explicitly-authorized n/a) does. 'fail' BLOCKS.
VALID_FRONTEND_IMPACT_E2E_VALUES = {"pass", "n/a", "fail"}

# v3.59.0 — same pass|n/a|fail shape as its siblings. `n/a` is legitimate for a
# task that made no verification CLAIM (a pure docs edit, a rename); it is NOT a
# way to opt a real claim out of binding.
VALID_CLAIM_BINDING_VALUES = {"pass", "n/a", "fail"}

# principles_review is OPTIONAL (NOT in REQUIRED_EVIDENCE_FIELDS) -- the
# codified-project-principles field, added on exactly the `appearance_scope_review`
# precedent (v3.14.0): validated only when present, so every earlier evidence
# file stays valid; same string / dict shape; `fail` BLOCKS. It cites the
# Layer-3 `verify-principles-respected` verdict (hooks/vao/principles.py): proof
# that every CONFIRMED project principle in `.architect-team/principles.json`
# was considered against the task's design / contract / diff and a verdict
# recorded with a cause. Like `check_integrity_review`, a `pass` MUST cite the
# verdict path (the dict shape's `verdict_path` or the sibling
# `principles_review_verdict_path`) -- "we respected the principles" without
# the verdict is the self-attestation the field exists to refuse. `n/a` (with
# the note) is for a workspace with no confirmed principles or a task that
# presents no design / contract / diff.
VALID_PRINCIPLES_REVIEW_VALUES = {"pass", "n/a", "fail"}
PRINCIPLES_REVIEW_VERDICT_PATH_FIELD = "principles_review_verdict_path"
# v3.62.0 — the evidence-binding field. OPTIONAL and deliberately not
# validated here: `task_subject` binds an evidence file to the TASK it claims
# (task ids are small integers reused across lanes and runs — both mis-keying
# polarities were measured live). The BINDING is enforced where the collision
# exists, in review-gate-task.py's evidence selection; a validator-level
# requirement would instantly red every legacy evidence file in flight (the
# ask-ledger lesson: a new field that ships blocking wedges a session on
# first live use).
TASK_BINDING_FIELD = "task_subject"

OPTIONAL_VAO_FIELDS = (
    "interactions_honored_review",
    "live_verification_review",
    "appearance_scope_review",
    "check_integrity_review",
    # v3.59.0 — the borrowed green. `check_integrity_review` asks whether the
    # check read anything and has ever been shown able to fail; this asks the
    # third question neither answers: could the cited instrument have come out
    # DIFFERENTLY had this specific claim been false? A check can pass both of
    # the older halves and still be blind to the one claim it is cited for.
    #
    # Deliberately OPTIONAL rather than conditionally-required, against the
    # building teammate's recommendation. Its argument was sound — a task whose
    # diff touches tests is exactly where claims are authored, and requiring the
    # field there would reach the most runs. The counter-argument won on this
    # repo's own history: the ask-ledger shipped as a blocking source, wedged an
    # ordinary session on its first live use, and had to be demoted the same
    # day. A new gate whose trigger has never run against real traffic earns
    # `fail`-blocks-only first; promoting it to conditionally-required is a
    # one-line change once there is evidence about its false-positive rate.
    "claim_instrument_binding_review",
    # codified project principles -- optional on the same terms as every
    # sibling above; the `fail`-blocks + pass-must-cite enforcement is the
    # `principles_review` block in `_validate_vao_fields` below.
    "principles_review",
)

# v5 (v0.9.13). The `independent_review` block is written by an independent
# `task-reviewer` agent — NOT the teammate. Its sub-fields below are all
# REQUIRED, and `reviewer` MUST NOT equal the top-level `teammate` field: the
# producer cannot be its own checker.
REQUIRED_INDEPENDENT_REVIEW_FIELDS = {
    "reviewer",
    "verdict",
    "spec_review",
    "quality_review",
    "real_not_stubbed",
    "reuse_compliance",
    "reviewed_at",
}


def _value_ok(value: Any, valid_values: set[str]) -> bool:
    """True iff ``value`` is one of ``valid_values``, safely for ANY input type.

    `value in valid_values` raises ``TypeError: unhashable type`` when value is a
    list / dict / set. That exception escaped ``validate_evidence`` and the hook
    process, which exited 1 — and a hook exit of 1 is a non-blocking error, so a
    single added key with a list value silently SKIPPED the whole review gate.
    Every value comparison in this module goes through here so the crash class
    has one home: a non-string is simply not a valid value.
    """
    return isinstance(value, str) and value in valid_values


def _detect_trigger_mode(payload: dict[str, Any]) -> str:
    """Return `"teams"` or `"subagents"` based on the hook payload's shape.

    The architect-team hooks attach to TWO trigger shapes:

    - Subagents mode (the v0.9.x dispatch shape): the orchestrator is the main
      session, dispatches each role via the `Agent` tool, and the hook receives
      `PostToolUse(TaskUpdate)` or `SubagentStop` payloads.
    - Teams mode (the v1.0.0 agent-teams shape): the Lead session runs a
      long-lived team of named teammates; the hook receives `TaskCompleted` or
      `TeammateIdle` payloads.

    The two shapes carry different field names (`tool_name` + `tool_input.taskId`
    vs. `task.id`; `subagent.name` vs. `teammate.name`), but the enforcement
    contract — same evidence file at `.architect-team/reviews/<task-id>.json`,
    same v7 validation, same exit-2 block-with-feedback semantics — is identical.

    Heuristic (see `openspec/changes/agent-teams-refactor/specs/agent-teams-mode/spec.md`
    REQ-4 + https://code.claude.com/docs/en/hooks for payload references):

    1. If `hook_event_name` is `TaskCompleted` or `TeammateIdle` → `teams`.
    2. If `tool_name` is `TaskUpdate` AND `hook_event_name` is `PostToolUse` (or
       absent — older harness emissions) → `subagents`.
    3. Unknown payload shapes → fall back to `subagents` (the existing v0.9.x
       behavior is preserved; teams mode is opt-in, so any ambiguous payload
       should NOT silently switch contracts).
    """
    event = payload.get("hook_event_name")
    if event in ("TaskCompleted", "TeammateIdle"):
        return "teams"
    # Subagents mode is the default fallback — every other payload shape (the
    # PostToolUse(TaskUpdate) / SubagentStop pair, OR an unknown harness shape)
    # routes through the existing enforcement path.
    return "subagents"


def safe_id(value: str) -> str | None:
    """Return value if safe for use in a filesystem path component, else None.

    Rejects empty strings, values containing '/' or '\\', values starting with
    '.', and the exact string '..'. These cover every path-traversal vector for
    the controlled identifier sets (task IDs like 'T-1', subagent names like
    'backend-auth') that the hooks handle.
    """
    if not value:
        return None
    if "/" in value or "\\" in value:
        return None
    if value.startswith("."):
        return None
    if value == "..":
        return None
    return value


def normalize_task_id(value: Any) -> str | None:
    """The canonical STRING form of a task id, or None when not id-shaped.

    A task id reaches a hook as a string (the harness payload), but a manifest is
    hand-authored JSON and may record the same id as a number — `"3" in [3]` is
    False, so an integer-typed entry silently voided the evidence gate for that
    task. Normalising both sides here gives the comparison one definition.

    `bool` is excluded deliberately: it is an `int` subclass, and `True` is not an
    id. Blank strings are not ids either.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, int):
        return str(value)
    return None


def unusable_evidence_entry_reason(value: Any) -> str | None:
    """Why an `expected_review_evidence` entry can never match a task id — or None.

    A registration that cannot match is worse than no registration: the gate
    simply never fires for that teammate and nothing says so. The three shapes
    seen in the wild are an evidence PATH, an evidence FILE NAME, and a non-id
    type; each is named here so the caller can report it instead of silently
    skipping it.
    """
    normalized = normalize_task_id(value)
    if normalized is None:
        return (
            f"{value!r} is not an id-shaped value — an entry must be a non-empty "
            f"string or an integer task id"
        )
    if safe_id(normalized) is None:
        return (
            f"{normalized!r} can never match a task id — it carries a path "
            f"separator, a leading '.', or is '..'; the entry is the task ID, not "
            f"a path to its evidence"
        )
    if normalized.lower().endswith(".json"):
        return (
            f"{normalized!r} looks like an evidence FILE NAME rather than a task "
            f"id — record the id itself; the hooks append '.json' when resolving "
            f".architect-team/reviews/<task-id>.json"
        )
    return None


def validate_evidence(evidence: dict[str, Any], *, workspace: Path | str | None = None) -> list[str]:
    """Return a list of human-readable gap descriptions for a review-evidence
    dict. An empty list means the evidence is structurally valid.

    This is a STRUCTURAL validator — it confirms the fields are present and
    carry allowed values. It cannot, at hook time, verify the teammate's own
    self-review CLAIMS are true; that is exactly why the v5 schema requires an
    `independent_review` block written by a separate `task-reviewer` agent that
    read the same task's diff — and why this validator enforces
    `independent_review.reviewer != teammate`: the producer cannot be its own
    checker. The deeper end-of-run cross-checks live in
    `pipeline-completion-audit.py`.
    """
    if not isinstance(evidence, dict):
        return ["review evidence must be an object"]
    required, gaps = engineering_contract_status(workspace)
    independent = evidence.get("independent_review")
    engineering = independent.get("engineering_review") if isinstance(independent, dict) else None
    if required or (isinstance(independent, dict) and "engineering_review" in independent):
        gaps += validate_engineering_review(
            engineering, workspace=workspace,
            task_id=evidence.get("task_id"),
            expected_producer=evidence.get("teammate") if _nonempty(evidence.get("teammate")) else None,
            expected_reviewer=independent.get("reviewer") if isinstance(independent, dict) and _nonempty(independent.get("reviewer")) else None,
            required_artifacts=evidence.get("files_changed") if isinstance(evidence.get("files_changed"), list) else None,
        )
    missing = REQUIRED_EVIDENCE_FIELDS - evidence.keys()
    if missing:
        gaps.append(f"missing fields: {sorted(missing)}")
        return gaps

    if evidence.get("spec_review") != "pass":
        gaps.append(f"spec_review={evidence.get('spec_review')!r} (need 'pass')")
    if evidence.get("quality_review") != "pass":
        gaps.append(f"quality_review={evidence.get('quality_review')!r} (need 'pass')")
    if evidence.get("real_not_stubbed") is not True:
        gaps.append("real_not_stubbed must be true")
    if evidence.get("reuse_compliance") != "ok":
        gaps.append(f"reuse_compliance={evidence.get('reuse_compliance')!r} (need 'ok')")

    tests = evidence.get("tests")
    if not isinstance(tests, dict):
        gaps.append("tests must be an object")
    else:
        added = tests.get("added")
        passing = tests.get("passing")
        if not isinstance(added, int) or not isinstance(passing, int):
            gaps.append("tests.added and tests.passing must be integers")
        else:
            if added < 1:
                gaps.append("tests.added must be >= 1")
            if added != passing:
                gaps.append(f"tests.added ({added}) != tests.passing ({passing})")

    demo = evidence.get("demo_artifact")
    if not isinstance(demo, str) or not demo.strip():
        gaps.append("demo_artifact must be a non-empty string")

    files = evidence.get("files_changed")
    if not isinstance(files, list) or not files:
        gaps.append("files_changed must be a non-empty array")

    vfr = evidence.get("visual_fidelity_review")
    # v7 dict-shape: {verdict, verdict_path} citing the verify-rendered-parity
    # verdict file. The cited file is the source of truth for the actual gate
    # decision (pipeline-completion-audit reads it); here we structurally
    # require the verdict_path citation be present.
    if isinstance(vfr, dict):
        v_verdict = vfr.get("verdict")
        if not _value_ok(v_verdict, VALID_VISUAL_FIDELITY_VALUES):
            gaps.append(
                f"visual_fidelity_review.verdict={v_verdict!r} must be one of "
                f"{sorted(VALID_VISUAL_FIDELITY_VALUES)}"
            )
        v_path = vfr.get("verdict_path")
        if not isinstance(v_path, str) or not v_path.strip():
            gaps.append(
                "visual_fidelity_review (dict-shape) requires a non-empty "
                "'verdict_path' citing the verify-rendered-parity verdict JSON"
            )
        if v_verdict == "fail":
            gaps.append(
                "visual_fidelity_review.verdict='fail' — the cited "
                "verify-rendered-parity verdict shows the rendered DOM diverges "
                "from the frozen oracle. Re-engage on the divergences; do not "
                "mark complete."
            )
        vfr = None  # short-circuit the legacy string-shape branch below
    if vfr is None:
        pass
    elif not _value_ok(vfr, VALID_VISUAL_FIDELITY_VALUES):
        gaps.append(
            f"visual_fidelity_review={vfr!r} must be one of "
            f"{sorted(VALID_VISUAL_FIDELITY_VALUES)}"
        )
    elif vfr == "fail":
        gaps.append(
            "visual_fidelity_review='fail' — drift or gaps detected by "
            "visual-fidelity-reconciliation MUST be escalated via handoff to the "
            "architect-team, not marked complete. Re-run reconciliation after the "
            "architect-routed fix lands and only mark complete when verdict is 'pass'."
        )
    elif vfr == "n/a":
        note = evidence.get("visual_fidelity_review_note")
        if not isinstance(note, str) or not note.strip():
            gaps.append(
                "visual_fidelity_review='n/a' requires a non-empty "
                "visual_fidelity_review_note explaining why (no frontend files "
                "touched, OR no DESIGN_MAP.md exists for the codebase)"
            )

    tcr = evidence.get("test_completeness_review")
    if not _value_ok(tcr, VALID_TEST_COMPLETENESS_VALUES):
        gaps.append(
            f"test_completeness_review={tcr!r} must be one of "
            f"{sorted(VALID_TEST_COMPLETENESS_VALUES)}"
        )
    elif tcr == "fail":
        gaps.append(
            "test_completeness_review='fail' — test-kind completeness gaps detected by "
            "the test-completeness-verifier MUST be escalated via the SR auto-spawn "
            "(origin.kind: 'test-completeness-failure'), not marked complete. "
            "The verifier writes the SR automatically; wait for the orchestrator to "
            "re-spawn the fix loop, then re-run the verifier to reach 'pass'."
        )
    elif tcr == "n/a":
        note = evidence.get("test_completeness_review_note")
        if not isinstance(note, str) or not note.strip():
            gaps.append(
                "test_completeness_review='n/a' requires a non-empty "
                "test_completeness_review_note explaining which kind(s) are "
                "inapplicable and why (e.g., backend-only slice with no testable "
                "pure-logic surface for unit tests, OR no frontend touched so "
                "Playwright is n/a)"
            )

    itr = evidence.get("integration_testing_review")
    if not _value_ok(itr, VALID_INTEGRATION_TESTING_VALUES):
        gaps.append(
            f"integration_testing_review={itr!r} must be one of "
            f"{sorted(VALID_INTEGRATION_TESTING_VALUES)}"
        )
    elif itr == "fail":
        gaps.append(
            "integration_testing_review='fail' — this slice's user-flow / "
            "integration tests ran against a MOCKED or FAKE backend (page.route "
            "happy-path stubs, MSW handlers, an in-memory fake API server, or "
            "hardcoded response fixtures) instead of the real running backend. "
            "For any feature spanning both frontend and backend, the tests MUST "
            "exercise the real backend with real data flow front-to-back unless "
            "the requirements explicitly authorize isolated testing. Re-author the "
            "tests against the real backend (or escalate via SR origin.kind "
            "'integration-testing-failure'); do not mark complete."
        )
    elif itr == "n/a":
        note = evidence.get("integration_testing_review_note")
        if not isinstance(note, str) or not note.strip():
            gaps.append(
                "integration_testing_review='n/a' requires a non-empty "
                "integration_testing_review_note giving ONE of the three "
                "legitimate reasons: (1) this slice has no cross-layer surface "
                "(pure static frontend with no backend, OR backend-only slice "
                "with no frontend); (2) Phase 3 per-team gate where the "
                "counterpart layer is not yet integrated and front-to-back "
                "testing is explicitly DEFERRED TO PHASE 5 integration; (3) the "
                "requirements folder explicitly authorizes isolated / mock-backed "
                "testing for this requirement — quote the authorization."
            )

    uir = evidence.get("ui_interaction_review")
    if not _value_ok(uir, VALID_UI_INTERACTION_VALUES):
        gaps.append(
            f"ui_interaction_review={uir!r} must be one of "
            f"{sorted(VALID_UI_INTERACTION_VALUES)}"
        )
    elif uir == "fail":
        gaps.append(
            "ui_interaction_review='fail' — the interaction-completeness review "
            "found an unwired control, an unconfirmed placeholder page, or a "
            "hardcoded value that context shows should be dynamically bound. An "
            "interactive element must be genuinely user-flow-tested or a "
            "user-confirmed stub; a route must reach the real live page, not a "
            "placeholder; a dynamic value must be bound to its data source. Such "
            "a gap MUST be escalated via a solution requirement (origin.kind "
            "'unwired-control' / 'placeholder-page' / 'hardcoded-dynamic-value'), "
            "not marked complete. Re-run the interaction-completeness team after "
            "the routed fix lands and only mark complete when the verdict is 'pass'."
        )
    elif uir == "n/a":
        note = evidence.get("ui_interaction_review_note")
        if not isinstance(note, str) or not note.strip():
            gaps.append(
                "ui_interaction_review='n/a' requires a non-empty "
                "ui_interaction_review_note explaining why (this slice has no "
                "UI/frontend interactive surface — no interactive elements, no "
                "pages / screens / routes — e.g., a backend-only or pure-infra "
                "slice)"
            )

    gaps += _validate_independent_review(evidence)
    gaps += _validate_vao_fields(evidence)
    gaps += _validate_frontend_impact_gate(evidence)

    return gaps


def _validate_frontend_impact_gate(evidence: dict[str, Any]) -> list[str]:
    """v3.44.0 — the hard end-to-end verification gate (v3.55.0 escape-hardened).

    Compute frontend impact from the evidence's own ``files_changed`` (signal (a)
    of hooks/frontend_impact.py — the only signal derivable from the evidence
    alone; signal (b), a changed backend contract consumed by a frontend route,
    is set by the orchestrator, which holds the maps). When frontend files were
    changed, ``frontend_impact_e2e_review`` is REQUIRED and must be ``pass`` —
    a real-frontend end-to-end verdict. A passing unit test can never open this
    gate; that is the whole point. ``fail`` blocks.

    ``n/a`` + a ``frontend_impact_e2e_review_note`` is a PER-TASK escape, and it
    is legitimate ONLY for a change with **no runnable UI surface** — a
    type-only ``.ts``/``.js`` edit OUTSIDE any frontend-dir hint (a ``.ts`` UNDER
    a frontend dir is safely OVER-BLOCKED as frontend by the arm and needs the
    E2E verdict), a comment-only or pure-refactor change in a non-UI file, a
    ``.py``/``.md``/config file that renders no user-facing control. It is NOT a way to self-authorize away testing a change that ships a
    real UI surface. That is why the note is not the last word: the run-level
    ``_audit_frontend_e2e`` arm (hooks/pipeline-completion-audit.py) is the
    BACKSTOP — for any slice whose files touched a real frontend UI file it
    requires the EXECUTED E2E verdict artifact at completion regardless of any
    note, so a producer cannot note its way past a genuine UI change. With no
    frontend impact the field is optional; if present, its shape is still
    validated.
    """
    gaps: list[str] = []
    files = evidence.get("files_changed")
    field_present = "frontend_impact_e2e_review" in evidence

    impacted = False
    if isinstance(files, list):
        try:
            impacted = bool(
                changed_files_touch_frontend([f for f in files if isinstance(f, str)])
            )
        except TypeError:
            impacted = False

    if impacted and not field_present:
        gaps.append(
            "frontend impact detected (frontend files in files_changed) but the "
            "evidence carries no 'frontend_impact_e2e_review' — a change with "
            "frontend impact CANNOT be marked complete on a unit test alone. Record "
            "a real-frontend end-to-end Playwright verdict ('pass'), or an "
            "explicitly-authorized 'n/a' with a 'frontend_impact_e2e_review_note'. "
            "Per the v3.44.0 end-to-end verification gate."
        )
        return gaps

    if not field_present:
        return gaps  # no impact + field absent → nothing to enforce

    gaps += _validate_vao_field(
        evidence,
        "frontend_impact_e2e_review",
        VALID_FRONTEND_IMPACT_E2E_VALUES,
        "the change has frontend impact and the recorded real-frontend end-to-end "
        "verdict is a fail — a passing unit test can never substitute. Re-run the "
        "Playwright flow against the live dev environment; only mark complete on 'pass'.",
        note_field="frontend_impact_e2e_review_note",
    )
    return gaps


def _validate_vao_field(
    evidence: dict[str, Any],
    field: str,
    valid_values: set[str],
    fail_explanation: str,
    note_field: str | None = None,
) -> list[str]:
    """Common shape-check for the v7 VAO `*_review` / `*_audit` fields.

    Each field is either:
      - A simple string in {'pass', 'n/a', 'fail'} — the legacy review-shape.
      - A dict with at minimum a 'verdict' key (the tool-mediated shape) AND
        a 'verdict_path' citing the on-disk verdict JSON the dict's verdict
        derived from. The dict-shape is the canonical v7 form; the string
        shape is the migration-compatible form for review-evidence files
        whose VAO inputs are tool-mediated upstream and surfaced inline.

    Returns gap descriptions if the shape is wrong, the value is invalid, the
    verdict is 'fail', or the `n/a` value lacks a non-empty explanatory note.
    """
    gaps: list[str] = []
    value = evidence.get(field)

    if isinstance(value, dict):
        verdict = value.get("verdict")
        if not _value_ok(verdict, valid_values):
            gaps.append(
                f"{field}.verdict={verdict!r} must be one of {sorted(valid_values)}"
            )
            return gaps
        verdict_path = value.get("verdict_path")
        if not isinstance(verdict_path, str) or not verdict_path.strip():
            gaps.append(
                f"{field} (dict-shape) requires a non-empty 'verdict_path' "
                f"citing the on-disk verdict JSON the dict's verdict derived from"
            )
        if verdict == "fail":
            gaps.append(f"{field}.verdict='fail' — {fail_explanation}")
        return gaps

    if not _value_ok(value, valid_values):
        gaps.append(f"{field}={value!r} must be one of {sorted(valid_values)}")
        return gaps

    if value == "fail":
        gaps.append(f"{field}='fail' — {fail_explanation}")
    elif value == "n/a" and note_field is not None:
        note = evidence.get(note_field)
        if not isinstance(note, str) or not note.strip():
            gaps.append(
                f"{field}='n/a' requires a non-empty '{note_field}' explaining why"
            )

    return gaps


def _validate_vao_fields(evidence: dict[str, Any]) -> list[str]:
    """Validate the five v7 VAO fields (oracle_match_review,
    baseline_clean_review, no_fake_data_review, adversarial_review,
    skill_invocation_audit). Each fires the same shape-check; only the
    fail-explanation strings differ to give a targeted error in the hook
    output that names which VAO layer is in violation.
    """
    gaps: list[str] = []
    gaps += _validate_vao_field(
        evidence,
        "oracle_match_review",
        VALID_ORACLE_MATCH_VALUES,
        "Layer 3 `verify-oracle-match` found structural divergence from the "
        "frozen oracle spec. The teammate's built tree does not match the "
        "Phase 0.5 oracle. Re-engage on the divergences named in the verdict; "
        "do not mark complete on a 'fail' verdict — the variance is the failure.",
        note_field="oracle_match_review_note",
    )
    gaps += _validate_vao_field(
        evidence,
        "baseline_clean_review",
        VALID_BASELINE_CLEAN_VALUES,
        "Layer 3 `verify-baseline-clean` found a forbidden git operation in "
        "the teammate's tool-call log (one of: `git stash`, `git stash pop`, "
        "`git reset --hard`, `git rebase`, `git commit --amend`, "
        "`git checkout <other-branch>`, `git clean -f`). Per v1.6.0 "
        "teammate-git-discipline these clobber concurrent teammates' work; "
        "do not mark complete — the violations named in the verdict must be "
        "remediated.",
        note_field="baseline_clean_review_note",
    )
    gaps += _validate_vao_field(
        evidence,
        "no_fake_data_review",
        VALID_NO_FAKE_DATA_VALUES,
        "Layer 3 `verify-no-fake-data` found design-literal hits in production "
        "code (one of: oracle-listed dynamic values appearing verbatim, MSW "
        "handlers, page.route fulfill stubs, hardcoded JSON payloads outside "
        "test fixtures). Per v1.7.0 frontend-missing-api-discipline, frontend "
        "must surface a missing-API SR rather than fake the data. Re-engage; "
        "do not mark complete.",
        note_field="no_fake_data_review_note",
    )
    gaps += _validate_vao_field(
        evidence,
        "adversarial_review",
        VALID_ADVERSARIAL_REVIEW_VALUES,
        "Layer 2 adversarial-reviewer found the shape-specific anti-pattern "
        "the teammate's task is prone to. The independent_review verdict "
        "covers correctness; the adversarial_review covers the named "
        "failure-mode the task shape forbids. Both MUST pass for the Phase 3 "
        "gate to open.",
        note_field="adversarial_review_note",
    )
    gaps += _validate_vao_field(
        evidence,
        "skill_invocation_audit",
        VALID_SKILL_INVOCATION_AUDIT_VALUES,
        "Layer 6 `skill_invocation_audit.py` detected an explicit user "
        "Skill-invocation request in the session transcript with no matching "
        "`Skill` tool invocation in the tool-call ledger. The orchestrator "
        "applied the methodology by hand rather than invoke the framework. "
        "Re-invoke the requested Skill in this session before marking complete.",
        note_field="skill_invocation_audit_note",
    )

    # v2.1.0 — interactions_honored_review is OPTIONAL. Validate only when the
    # field is present in the evidence dict. An absent field is NOT a gap
    # (v2.0.0 evidence files lack it; they remain valid). When present, it
    # follows the same string/dict-shape contract as the other v7 fields.
    if "interactions_honored_review" in evidence:
        gaps += _validate_vao_field(
            evidence,
            "interactions_honored_review",
            VALID_INTERACTIONS_HONORED_VALUES,
            "v2.1.0 `verify-interactions-honored` found the built work does "
            "NOT honor the resolved-intent of one or more interactions[] "
            "entries in the frozen oracle spec. The mockup's literal behavior "
            "(or the user-confirmed canonical intent for the mockup-lies "
            "case) is not wired in the built code. Re-engage on the gaps "
            "named in the verdict; do not mark complete.",
            note_field="interactions_honored_review_note",
        )

    # v3.14.0 — appearance_scope_review is OPTIONAL. Validate only when the
    # field is present in the evidence dict. An absent field is NOT a gap
    # (pre-v3.14.0 evidence files lack it; they remain valid). When present,
    # it follows the same string/dict-shape contract as the other v7 fields.
    if "appearance_scope_review" in evidence:
        gaps += _validate_vao_field(
            evidence,
            "appearance_scope_review",
            VALID_APPEARANCE_SCOPE_VALUES,
            "v3.14.0 appearance-change policy violated — the diff contains an "
            "appearance-affecting delta (visual styling, a UI-surface "
            "addition/removal/relocation, displayed copy, or an asset swap) "
            "that traces to NO sanctioned mandate: not named in the "
            "requirement text, not a spec restoration (DESIGN_MAP / design "
            "source / intended rendering), not the minimal UI a mandated "
            "capability requires, not an approved appearance proposal, and "
            "not an innovate-mode `implemented-innovate` log entry. Under "
            "`strict` (the default) and `propose`, unsolicited appearance "
            "changes are forbidden — revert the delta or route it as a "
            "proposal per `common-pipeline-conventions` `## Appearance-change "
            "policy discipline (v3.14.0)`; do not mark complete.",
            note_field="appearance_scope_review_note",
        )

    # v2.2.0 — live_verification_review is OPTIONAL. Validate only when the
    # field is present in the evidence dict. An absent field is NOT a gap
    # (v2.0.0 / v2.1.0 evidence files lack it; they remain valid). When present,
    # it follows the same string/dict-shape contract as the other v7 fields.
    if "live_verification_review" in evidence:
        gaps += _validate_vao_field(
            evidence,
            "live_verification_review",
            VALID_LIVE_VERIFICATION_VALUES,
            "v2.2.0 `verify-live-verification-claim` found the agent's 'verified live' "
            "claim is invalid. One of the 6 named severities fired — gesture-substitution "
            "(empty-region click instead of user gesture), self-verification-loop (agent "
            "wrote a test that asserts its own fix), prefill-masking (pre-populated demo "
            "state where the bug can't manifest), missing-screenshot, missing-deployed-url, "
            "or missing-semantic-assertion. Re-run verification against the live deployed "
            "URL with the literal user gesture, an independent test, the bug-exposable "
            "state, a captured screenshot, and a semantic assertion. Do not mark complete.",
            note_field="live_verification_review_note",
        )

    # v3.47.0 — check_integrity_review is OPTIONAL. Validate only when the field
    # is present (pre-v3.47.0 evidence files lack it and remain valid). Same
    # string/dict-shape contract as the other v7 fields, PLUS the pass-citation
    # rule below.
    if "check_integrity_review" in evidence:
        gaps += _validate_vao_field(
            evidence,
            "check_integrity_review",
            VALID_CHECK_INTEGRITY_VALUES,
            "v3.47.0 `verify-check-can-fail` found a check that could not have "
            "failed. One of the three severities fired — vacuous-check (a cited "
            "check's output matches a zero-work signature: pytest `collected 0 "
            "items`, Playwright `no tests found`, jest/vitest `No test files "
            "found`, or a solution-shaped `tsc --noEmit` that examined zero "
            "files), new-guard-never-shown-red (a diff-added test file was never "
            "shown failing), or red-run-not-red (the cited red run's output "
            "carries no failure signature). A green from a check that reads "
            "nothing is not evidence. Re-run the check so it actually examines "
            "the work, capture a real red for every new guard, and cite the "
            "outputs; do not mark complete.",
            note_field="check_integrity_review_note",
        )
        gaps += _validate_check_integrity_citation(evidence)

    # v3.59.0 — claim_instrument_binding_review, the borrowed green. OPTIONAL on
    # the same terms: validated only when present, so every pre-v3.59.0 evidence
    # file stays valid. Registering the name in OPTIONAL_VAO_FIELDS does NOT by
    # itself enforce anything — that list is a vocabulary, not a gate, and a
    # field added there and nowhere else is inert. This block is what makes a
    # `fail` actually block, and it was written after a probe showed the field
    # allowed `fail`, `n/a` and `garbage` alike.
    if "claim_instrument_binding_review" in evidence:
        gaps += _validate_vao_field(
            evidence,
            "claim_instrument_binding_review",
            VALID_CLAIM_BINDING_VALUES,
            "v3.59.0 `verify-claim-instrument-binding` found a claim whose cited "
            "instrument could not have come out differently had the claim been "
            "false — the borrowed green. The check may well have run, read real "
            "output, and be able to fail in general; that is not the question. "
            "The question is whether it would have failed BECAUSE THIS CLAIM IS "
            "FALSE, of the object the claim names: the same tree, the same arm, "
            "the same code path. Name the instrument, state the different result "
            "it would have shown had the claim been false, and for a new guard "
            "execute that counterfactual once with proof the falsification landed "
            "— do not restate the green.",
            note_field="claim_instrument_binding_review_note",
        )

    # principles_review is OPTIONAL. Validate only when the field is present
    # (earlier evidence files lack it and remain valid). Same string/dict-shape
    # contract as the other v7 fields, PLUS the pass-citation rule below (the
    # `check_integrity_review` precedent).
    if "principles_review" in evidence:
        gaps += _validate_vao_field(
            evidence,
            "principles_review",
            VALID_PRINCIPLES_REVIEW_VALUES,
            "`verify-principles-respected` found the task's design / contract / "
            "diff was not held to the project's CONFIRMED principles. One of the "
            "hard gaps fired -- principle-without-verdict (a confirmed principle "
            "was never considered), violated-without-cause (a violation with no "
            "why / where), principle-violated (a knowing violation with no quoted "
            "user instruction overriding it), chosen-option-violates (an "
            "autonomous run picked a violating option while a fitting one "
            "existed), or all-options-violate (the hard stop: every option breaks "
            "a principle -- escalate, never pick silently). Revise the artifact "
            "to respect the principles (or record the user's explicit override) "
            "and re-run the tool; do not mark complete.",
            note_field="principles_review_note",
        )
        gaps += _validate_principles_citation(evidence)

    return gaps


def _validate_principles_citation(evidence: dict[str, Any]) -> list[str]:
    """A passing `principles_review` MUST cite the verdict it derived from.

    The dict shape's `verdict_path` requirement is already enforced by
    `_validate_vao_field`; this closes the string shape exactly as
    `_validate_check_integrity_citation` does: a bare `principles_review: "pass"`
    with no `principles_review_verdict_path` is an attestation, not a verdict.
    """
    value = evidence.get("principles_review")
    if isinstance(value, dict):
        return []  # citation already required by the dict-shape contract
    if value != "pass":
        return []
    cited = evidence.get(PRINCIPLES_REVIEW_VERDICT_PATH_FIELD)
    if isinstance(cited, str) and cited.strip():
        return []
    return [
        "principles_review='pass' requires a citation -- either the dict-shape "
        "{'verdict': 'pass', 'verdict_path': <path>} or a non-empty "
        f"'{PRINCIPLES_REVIEW_VERDICT_PATH_FIELD}' naming the "
        "verify-principles-respected verdict JSON. 'We respected the principles' "
        "without the verdict is the self-attestation this field refuses."
    ]


def _validate_check_integrity_citation(evidence: dict[str, Any]) -> list[str]:
    """A passing `check_integrity_review` MUST cite the verdict it derived from.

    The dict shape's `verdict_path` requirement is already enforced by
    `_validate_vao_field`, so this only closes the string shape: a bare
    `check_integrity_review: "pass"` with no `check_integrity_review_verdict_path`
    is an attestation, not a verdict, and this field exists precisely to refuse
    that substitution.
    """
    value = evidence.get("check_integrity_review")
    if isinstance(value, dict):
        return []  # citation already required by the dict-shape contract
    if value != "pass":
        return []
    cited = evidence.get(CHECK_INTEGRITY_VERDICT_PATH_FIELD)
    if isinstance(cited, str) and cited.strip():
        return []
    return [
        "check_integrity_review='pass' requires a citation — either the "
        "dict-shape {'verdict': 'pass', 'verdict_path': <path>} or a non-empty "
        f"'{CHECK_INTEGRITY_VERDICT_PATH_FIELD}' naming the verify-check-can-fail "
        "verdict JSON. A check is not evidence until a verdict shows it could "
        "have failed; an uncited pass is the self-attestation this field refuses."
    ]


def _validate_independent_review(evidence: dict[str, Any]) -> list[str]:
    """Return gap descriptions for the `independent_review` block.

    The 12 top-level fields are the TEAMMATE's self-review. They are a cheap
    first pass — a teammate can write a perfectly-conformant self-review that
    lies, and shape validation cannot tell. The `independent_review` block is
    the verdict of an independent `task-reviewer` agent that read the same
    task's diff: it is REQUIRED, and its `reviewer` MUST NOT equal the
    top-level `teammate` field, so the Phase 3 gate cannot open on
    self-attestation — the producer cannot be its own checker.
    """
    gaps: list[str] = []
    review = evidence.get("independent_review")
    if review is None:
        gaps.append(
            "missing the required 'independent_review' block — the Phase 3 gate "
            "cannot open on the teammate's self-review alone; an independent "
            "task-reviewer agent must review the task's diff and write this block"
        )
        return gaps
    if not isinstance(review, dict):
        gaps.append("independent_review must be an object")
        return gaps

    missing = REQUIRED_INDEPENDENT_REVIEW_FIELDS - review.keys()
    if missing:
        gaps.append(f"independent_review is missing fields: {sorted(missing)}")
        return gaps

    # The `reviewer != teammate` check below is the headline anti-self-attestation
    # guarantee — but it can only run if the evidence carries a usable `teammate`.
    # `teammate` is NOT in REQUIRED_EVIDENCE_FIELDS, so an evidence file could omit
    # it and silently no-op the check. Because `independent_review` is always
    # required in v5, requiring `teammate` here makes it mandatory by design: the
    # producer-cannot-be-its-own-checker rule has no meaning without it.
    teammate = evidence.get("teammate")
    teammate_ok = isinstance(teammate, str) and bool(teammate.strip())
    if not teammate_ok:
        gaps.append(
            "evidence must carry a non-empty 'teammate' field — the "
            "independent_review.reviewer != teammate check cannot run without it"
        )

    reviewer = review.get("reviewer")
    if not isinstance(reviewer, str) or not reviewer.strip():
        gaps.append("independent_review.reviewer must be a non-empty string")
    elif teammate_ok and reviewer.strip() == teammate.strip():
        gaps.append(
            f"independent_review.reviewer ({reviewer!r}) equals the teammate "
            f"({teammate!r}) — the producer cannot be its own checker; the "
            f"independent review must be written by a different agent"
        )

    if review.get("verdict") != "pass":
        gaps.append(
            f"independent_review.verdict={review.get('verdict')!r} (need 'pass') — "
            f"a non-pass verdict means the task-reviewer found the task incomplete; "
            f"the teammate must re-engage on the reviewer's per-gap notes"
        )

    if review.get("spec_review") != "pass":
        gaps.append(
            f"independent_review.spec_review={review.get('spec_review')!r} (need 'pass')"
        )
    if review.get("quality_review") != "pass":
        gaps.append(
            f"independent_review.quality_review={review.get('quality_review')!r} "
            f"(need 'pass')"
        )
    if review.get("real_not_stubbed") is not True:
        gaps.append("independent_review.real_not_stubbed must be true")
    if review.get("reuse_compliance") != "ok":
        gaps.append(
            f"independent_review.reuse_compliance={review.get('reuse_compliance')!r} "
            f"(need 'ok')"
        )

    reviewed_at = review.get("reviewed_at")
    if not isinstance(reviewed_at, str) or not reviewed_at.strip():
        gaps.append("independent_review.reviewed_at must be a non-empty string")

    return gaps
