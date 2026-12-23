#!/usr/bin/env python3
"""Review-gate hook for the architect-team plugin.

Blocks task completion when the review-gate evidence file at
`.architect-team/reviews/<task-id>.json` is missing or invalid.

This hook serves TWO trigger shapes (one source of enforcement, two
dispatch points):

- **Subagents mode** (the v0.9.x dispatch shape): wired to `PostToolUse` on
  `TaskUpdate`. The payload carries `tool_name: "TaskUpdate"` and
  `tool_input: {taskId, status}`. The hook fires when a teammate calls
  `TaskUpdate(taskId=..., status="completed")`.
- **Teams mode** (the v1.0.0 agent-teams shape): wired to `TaskCompleted`.
  The payload carries `hook_event_name: "TaskCompleted"` and a task
  identifier under `task.id` (per https://code.claude.com/docs/en/hooks).
  The hook fires when a teammate marks a shared-task-list item complete.

In BOTH modes the enforcement is identical: read
`.architect-team/reviews/<task-id>.json`, validate the v7 schema, exit 2
with the same structured feedback if anything is wrong.

The evidence schema + validation logic live in `review_evidence_schema.py`
(a sibling module) so this hook and `teammate-idle-check.py` cannot drift.

Exit codes:
- 0: allow
- 2: block (writes a structured error to stderr describing the gap)

Reads the hook payload from stdin (JSON).
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from review_evidence_schema import (
    _detect_trigger_mode,
    normalize_task_id,
    safe_id,
    unusable_evidence_entry_reason,
    validate_evidence,
    record_review_outcome,
)

# v3.47.0 — the run-continuity substrate backs the completion-status gate below
# (active-run marker + the shared session basis). MODULE-object import with the
# house dual-form fallback; unavailable => the gate is inert and this hook
# behaves exactly as pre-v3.47.0 (fail open).
try:  # pragma: no cover - exercised by both import paths
    from hooks import run_continuity as _rc
except ImportError:  # pragma: no cover - bare-module fallback
    try:
        import run_continuity as _rc  # type: ignore[no-redef]
    except ImportError:  # pragma: no cover - substrate unavailable
        _rc = None  # type: ignore[assignment]

# The kill-switch for the unmanifested-task gate. This hook fires for EVERY
# TaskUpdate in every workflow, so the one enforcement arm that can block a task
# no manifest claims ships with an off switch a human can set without touching
# the plugin.
TASK_GATE_DISABLE_ENV = "CT6_TASK_GATE_DISABLED"

# v3.62.0 — the completion-lock substrate supplies the harness task root so the
# gate can resolve the COMPLETING task's own subject (the binding the evidence
# key was missing). Same optional-import posture as run_continuity above:
# unavailable => subject resolution returns None => legacy behaviour.
try:  # pragma: no cover - exercised by both import paths
    from hooks import open_work as _ow
except ImportError:  # pragma: no cover - bare-module fallback
    try:
        import open_work as _ow  # type: ignore[no-redef]
    except ImportError:  # pragma: no cover - substrate unavailable
        _ow = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# v3.62.0 — evidence binding: `reviews/<id>.json` is not a unique key.
#
# Measured live in BOTH directions on one run (2026-08-16): harness task ids
# are small integers reused across lanes and runs, and this gate keyed
# evidence by the bare id. Pointing a manifest at "17" rode another lane's
# CLEAN review to exit 0 (false pass — unsound), and minutes later a task 20
# was blocked by a different lane's FAILING review under the same id (false
# block — unusable). One keying defect, two polarities.
#
# The binding: evidence carries `task_subject`; the gate resolves the
# completing task's own subject from the harness store and selects among
# `reviews/<id>.json` + `reviews/<id>.*.json` the file BOUND TO THIS TASK.
# Mismatched evidence is invisible — it neither passes nor blocks — and a
# manifested completion with only foreign evidence is refused with the
# variant path to write. Unbound (legacy) evidence keeps pre-v3.62.0
# behaviour exactly: the migration boundary, pinned in
# tests/test_review_evidence_binding.py. A payload without a session id
# cannot resolve a subject and also falls back to legacy — real harness
# events always carry one; inventing a NEW block on degraded infrastructure
# would be the F9 wedge shape.


def _normalize_subject(value: Any) -> str | None:
    """Casefolded, whitespace-collapsed subject — one definition of 'same'."""
    if not isinstance(value, str):
        return None
    collapsed = " ".join(value.split())
    return collapsed.casefold() or None


def _subject_slug(subject: str) -> str:
    """A filesystem-safe slug of a subject for the variant-file suggestion."""
    out = []
    for ch in subject.casefold():
        out.append(ch if ch.isalnum() else "-")
    slug = "-".join(part for part in "".join(out).split("-") if part)
    return slug[:40] or "task"


def _completing_task_subject(payload: dict[str, Any], task_id: str) -> str | None:
    """The COMPLETING task's own subject, read from the harness store, or None.

    Resolution: payload session_id -> `<tasks-root>/<full session id>/<id>.json`
    (or the legacy `session-<sid8>/` dir; `open_work.session_task_dir` resolves
    both) -> its `subject`. Every failure (no substrate, no session, no file, no
    subject field) returns None, which the caller treats as LEGACY behaviour
    — fail-open on infrastructure, never a new block."""
    if _ow is None:
        return None
    try:
        session_id = str(payload.get("session_id") or "").strip()
        if not session_id:
            return None
        root = _ow.tasks_root(None)
        # v4.0.0 -- the harness writes <root>/<full session id>/ today and
        # <root>/session-<sid8>/ in older builds; open_work resolves both.
        session_dir_fn = getattr(_ow, "session_task_dir", None)
        if callable(session_dir_fn):
            task_file = session_dir_fn(root, session_id) / f"{task_id}.json"
        else:  # pragma: no cover - older open_work without the resolver
            task_file = root / f"session-{session_id[:8]}" / f"{task_id}.json"
        data = json.loads(task_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        subject = data.get("subject")
        return subject if isinstance(subject, str) and subject.strip() else None
    except Exception:
        return None


def _select_evidence_path(
    cwd: Path, task_id: str, subject: str | None
) -> tuple[Path | None, str | None]:
    """Choose the evidence file BOUND to this task; `(path, collision_block)`.

    Returns exactly one of three shapes:
      (path, None)  — govern with this file (bound-and-matching, or legacy
                      unbound / unverifiable, preserving pre-v3.62.0
                      behaviour and its exact fail-closed messages);
      (None, msg)   — only FOREIGN-bound evidence exists for this id and the
                      subject is known: refuse with the actionable collision
                      message (the false-pass polarity's fix);
      (None, None)  — nothing usable exists: the caller emits the existing
                      missing-evidence block.
    """
    reviews = cwd / ".architect-team" / "reviews"
    plain = reviews / f"{task_id}.json"
    variants = sorted(p for p in reviews.glob(f"{task_id}.*.json") if p != plain)
    candidates = ([plain] if plain.exists() else []) + [v for v in variants if v.exists()]
    if not candidates:
        return None, None

    norm_task = _normalize_subject(subject)
    if norm_task is None:
        # Subject unresolvable: bound files cannot be verified either way.
        # Legacy semantics = the plain file governs when present; variant
        # files are a v3.62.0 construct and mean nothing to a legacy reader.
        return (plain, None) if plain.exists() else (None, None)

    mismatches: list[tuple[Path, str]] = []
    legacy: Path | None = None
    for cand in candidates:
        try:
            data = json.loads(cand.read_text(encoding="utf-8"))
        except Exception:
            # An unreadable PLAIN file must keep flowing into the main read
            # path so the existing fail-closed messages (not-valid-JSON /
            # could-not-be-read) fire unchanged; an unreadable variant is
            # simply not a candidate.
            if cand == plain:
                legacy = plain
            continue
        bound = _normalize_subject(data.get("task_subject")) if isinstance(data, dict) else None
        if bound is None:
            if cand == plain:
                legacy = plain  # unbound legacy evidence governs as before
            continue
        if bound == norm_task:
            return cand, None
        raw = data.get("task_subject") if isinstance(data, dict) else ""
        mismatches.append((cand, str(raw)))

    if legacy is not None:
        return legacy, None
    if mismatches:
        shown = "; ".join(
            f"{p.name} is bound to {s!r}" for p, s in mismatches[:3]
        )
        variant = f".architect-team/reviews/{task_id}.{_subject_slug(subject)}.json"
        return None, (
            f"review-gate-task: blocking task completion (task_id={task_id}): "
            f"the review evidence under this id is bound to a DIFFERENT task "
            f"({shown}), and task ids are small integers REUSED across lanes "
            f"and runs — another lane's evidence neither passes nor fails you. "
            f"This task's subject is {subject!r}. Write THIS task's own "
            f"evidence, carrying \"task_subject\": {subject!r}, at\n"
            f"    {variant}\n"
            f"and complete again. The foreign file stays untouched."
        )
    return None, None


def _read_stdin_utf8() -> str:
    """Read the hook payload from stdin as UTF-8 (A8 review-remediation).

    Decodes the raw stdin bytes as `utf-8` with `errors="replace"` instead of
    the locale codec so a UTF-8 payload (e.g. an emoji in a task title) cannot
    raise `UnicodeDecodeError` under cp1252 and silently no-op the gate. Falls
    back to the text stream when `sys.stdin.buffer` is unavailable."""
    buffer = getattr(sys.stdin, "buffer", None)
    if buffer is not None:
        return buffer.read().decode("utf-8", "replace")
    return sys.stdin.read()


def _is_teammate_task(task_id: str, cwd: Path) -> bool:
    """Return True if task_id appears in any teammate manifest's expected_review_evidence.

    This scopes the hook: it only enforces the review gate on tasks that an
    architect-team orchestrator has explicitly assigned to a teammate via a
    manifest at .architect-team/teammates/<name>.json. Orchestrator-internal
    and user task tracking (TaskCreate/TaskUpdate outside the architect-team
    pipeline) is left alone.
    """
    teammates_dir = cwd / ".architect-team" / "teammates"
    if not teammates_dir.is_dir():
        return False
    wanted = normalize_task_id(task_id)
    owned = False
    for manifest_path in teammates_dir.glob("*.json"):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            # A corrupt manifest cannot be used to recognise ownership; surface
            # it so the orchestrator notices, but keep scanning the others.
            print(
                f"review-gate-task: warning: manifest {manifest_path} is unreadable/"
                f"invalid JSON and was skipped while resolving task ownership.",
                file=sys.stderr,
            )
            continue
        if not isinstance(manifest, dict):
            # A manifest that parses to a list / string / number used to crash
            # this scan with AttributeError. A crash exits the hook 1, which the
            # harness treats as a NON-blocking error — so one malformed file
            # disarmed the gate for every task. Skip it loudly instead.
            print(
                f"review-gate-task: warning: manifest {manifest_path} is a JSON "
                f"{type(manifest).__name__}, not an object, and was skipped while "
                f"resolving task ownership.",
                file=sys.stderr,
            )
            continue
        expected = manifest.get("expected_review_evidence") or []
        if not isinstance(expected, list):
            continue
        who = manifest.get("teammate") or manifest_path.stem
        for entry in expected:
            reason = unusable_evidence_entry_reason(entry)
            if reason is not None:
                # A registration that can never match enforces nothing, silently.
                print(
                    f"review-gate-task: warning: teammate {who!r} "
                    f"({manifest_path.name}) has an expected_review_evidence entry "
                    f"that can never match a task id — {reason}. That registration "
                    f"gates NOTHING; the review gate will never fire for it.",
                    file=sys.stderr,
                )
                continue
            # Compare on the normalized form so a manifest recording the id as a
            # JSON number still owns the task the harness reports as a string.
            if wanted is not None and normalize_task_id(entry) == wanted:
                owned = True
    return owned


def _is_registered_task(task_id: str, cwd: Path) -> bool:
    """True if ANY teammate manifest mentions ``task_id`` in any of its id fields.

    Deliberately WIDER than `_is_teammate_task`, and used for a different
    question. `_is_teammate_task` asks "does this task owe an evidence file?" and
    reads only `expected_review_evidence`. This asks "has the run registered this
    task to somebody at all?" and also reads `shared_task_id` (the Agent-Teams
    board id) and `task_ids` (the tasks.md ids) — the two fields a CT6 manifest
    uses to record the SAME work under different id spaces.

    Only the completion-status gate consults it, and only to stand down: the
    postmortem hole is an arbitrary board item flipped to `completed` that no
    manifest mentions anywhere, not a teammate closing the board task its own
    manifest names. Widening here cannot weaken the evidence gate, which is
    still scoped by `_is_teammate_task` alone.
    """
    teammates_dir = cwd / ".architect-team" / "teammates"
    if not teammates_dir.is_dir():
        return False
    for manifest_path in teammates_dir.glob("*.json"):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue  # already surfaced by _is_teammate_task's warning
        if not isinstance(manifest, dict):
            continue
        wanted = normalize_task_id(task_id)
        if wanted is None:
            return False
        for field in ("expected_review_evidence", "task_ids"):
            values = manifest.get(field)
            if isinstance(values, list) and any(
                normalize_task_id(v) == wanted for v in values
            ):
                return True
        if normalize_task_id(manifest.get("shared_task_id")) == wanted:
            return True
    return False


def _task_gate_disabled() -> bool:
    """True when CT6_TASK_GATE_DISABLED is set truthy (same truthiness rule as
    the run-continuity kill-switch: anything but unset / 0 / false / no)."""
    v = os.environ.get(TASK_GATE_DISABLE_ENV, "").strip().lower()
    return v not in ("", "0", "false", "no")


def _unmanifested_task_block(task_id: str, cwd: Path, payload: dict[str, Any]) -> str | None:
    """The block message for an orchestrator completing an UNMANIFESTED task
    during an active run — or None to allow.

    v3.47.0 (postmortem rule R3 — never accept a completion status from the
    producer). `_is_teammate_task` scopes the evidence gate to tasks a manifest
    claims; everything else was allowed, so an orchestrator could flip its own
    board items to `completed` mid-run with no evidence anywhere and then relay
    those statuses to the user as fact. This arm closes that, and ONLY that:

      (a) an ACTIVE, non-stale run marker exists (`.architect-team/active-run.json`),
      (b) the completing session is not DEMONSTRABLY a different one — the same
          `run_continuity.is_orchestrator_session` basis the Stop audit uses,
          but read correctly (F7): a marker that records NO session means
          ownership is undeterminable, not that this is somebody else's task,
          so the gate applies. Only a marker that names a session OTHER than
          this one stands the gate down,
      (c) NO teammate manifest registers the task id in any of its id fields
          (`expected_review_evidence` / `shared_task_id` / `task_ids`),
      (d) neither kill-switch (`CT6_TASK_GATE_DISABLED`,
          `CT6_RUN_CONTINUITY_DISABLED`) is set.

    Every other direction fails OPEN — no marker, an inactive or stale marker,
    an unreadable marker, a missing substrate, or a payload with no session
    against a marker that DOES name one. Foreign workflows and plain user task
    tracking are left exactly as they were, and that is held by the MARKER
    check rather than by the session check — which is why narrowing the session
    check in F7 cannot reach them.

    A null MARKER session no longer fails open; see the F7 note at the session
    test below for the measured escape it produced and why the cost is bounded.

    ON `Path.cwd()`. The sibling `hooks/pretool_skill_gate.py` deliberately
    refuses to fall back to the hook process's own cwd, because ambient state
    must not gate an unrelated payload. This hook resolves state from cwd
    because that is how it has always scoped itself — `_is_teammate_task` reads
    the same directory — and because the session test narrows the blast radius
    to the run's own actors: a completion from any other session is allowed
    regardless of what state happens to sit in cwd. Consistent within this hook,
    deliberately different from its sibling (adversarial-review observation).

    WHY (c) EXISTS. The requirement was written expecting condition (b) to
    separate the orchestrator from its teammates. In CT6's DEFAULT dispatch mode
    (Agent Teams) it does not: the Lead and every teammate run under ONE
    `CLAUDE_CODE_SESSION_ID` and one transcript, so (b) is true for all of them.
    Verified in a live run — the marker's recorded session equalled the session
    of a teammate completing its own board task, and the gate blocked it. On (b)
    alone every teammate's completion is blocked and the run wedges at the exact
    moment each group finishes. (c) restores the intended target: what still
    blocks is a task NO manifest mentions anywhere — the arbitrary board item
    flipped to `completed`, which is what the postmortem actually described.
    """
    if _rc is None:
        return None
    try:
        if _task_gate_disabled() or _rc.continuity_disabled():
            return None
        if _is_registered_task(task_id, cwd):
            return None  # the run assigned this task to somebody; not the hole
        marker = _rc.read_marker(cwd)
        if not isinstance(marker, dict) or marker.get("status") != "active":
            return None
        if _rc.marker_is_stale(marker):
            return None  # an abandoned run must not tax the workspace forever
        # F7 — UNKNOWN OWNERSHIP IS NOT SOMEBODY ELSE'S.
        #
        # This used to be a bare `if not is_orchestrator_session(...): return
        # None`, and that reading of a False answer was the hole. The predicate
        # returns False for TWO different situations and only one of them is a
        # reason to stand down:
        #
        #   * the marker records a session and it is a DIFFERENT one — this
        #     completion is demonstrably not the run owner's, so stand down;
        #   * the marker records NO session — ownership is UNDETERMINABLE, and
        #     treating that as "not the orchestrator" opened the gate completely.
        #
        # Measured before the fix, against this hook: a marker recording the
        # session blocked at exit 2, a null-session marker allowed at exit 0 —
        # and with the v3.57.0 unregistered-run arm that composed into a full
        # bypass (register one throwaway task, complete it freely, Stop exits
        # 0). One junk task, no Bash, no marker deletion, no kill-switch.
        #
        # The SHARED predicate is deliberately not changed: its null fail-open
        # is documented and `pipeline-completion-audit.py` relies on it. What is
        # narrowed is only this consumer's reading, which is the one that was
        # wrong. Unknown is not "no" — the same asymmetry as
        # `open_work.open_task_items` counting an unknown status as OPEN, and as
        # the completion lock treating an unreadable source as unknown state
        # rather than an empty one.
        #
        # WHY THE COST IS BOUNDED. The population this newly gates is only: a
        # session in a workspace with an ACTIVE, NON-STALE marker whose owner
        # cannot be determined, completing a task NO manifest mentions anywhere.
        # Foreign workflows and plain user task tracking are held out by the
        # MARKER check above, never by this one, so they are untouched. The
        # genuine pre-upgrade case — a marker written before v3.47.0 recorded
        # sessions — heals itself two ways: the marker goes stale at the
        # staleness bound, and `engage_marker` re-records a session the moment
        # the current build runs. And re-engagement never CREATES this state,
        # because it overwrites `session_id` only when the resolved value is
        # truthy, so a resumed run preserves the owner it already had.
        session_id = payload.get("session_id") or payload.get("sessionId")
        session_id = session_id if isinstance(session_id, str) else None
        recorded = marker.get("session_id")
        recorded = recorded.strip() if isinstance(recorded, str) else ""
        owner_known = bool(recorded)
        if owner_known and not _rc.is_orchestrator_session(marker, session_id):
            return None
    except Exception:
        return None  # a gate bug must never wedge an unrelated workflow

    slug = marker.get("slug") or marker.get("run_id") or "(unnamed)"
    # The claim has to match what was actually established. Asserting "this
    # completion comes from the run's own session" on a marker that records no
    # session states as fact the one thing the gate could not determine, and a
    # block whose first sentence overclaims is a block the reader stops
    # believing. Same class as the completion lock's conditional headline.
    provenance = (
        "this completion comes from the run's own session"
        if owner_known else
        "the owning session cannot be determined (the marker records none, so "
        "whether this completion is the run owner's is undeterminable and is "
        "not assumed to be somebody else's)"
    )
    return (
        f"review-gate-task: blocking task completion (task_id={task_id}): the "
        f"architect-team run '{slug}' is ACTIVE, {provenance}, and NO teammate "
        f"manifest mentions {task_id!r} "
        f"anywhere — not in expected_review_evidence, not as a shared_task_id, "
        f"not in task_ids. A completion status inside a run is a claim until "
        f"evidence backs it — the producer's own 'done' is an input to "
        f"verification, not a substitute for it.\n"
        f"Resolve it one of three ways:\n"
        f"  1. Register the task to the teammate who owns the work: add "
        f"{task_id!r} to that manifest's expected_review_evidence "
        f"(.architect-team/teammates/<name>.json) and complete it through the "
        f"evidence flow (.architect-team/reviews/{task_id}.json) — or, if the "
        f"work is already tracked under another id, record it as that "
        f"manifest's shared_task_id / task_ids entry.\n"
        f"  2. If this id is a stray board item that duplicates work tracked "
        f"elsewhere, delete it rather than marking it done — an unregistered "
        f"'completed' is exactly the status the run cannot verify.\n"
        f"  3. If this task is genuinely outside the run's evidence contract, "
        f"set {TASK_GATE_DISABLE_ENV}=1 for the workflow that needs it (the "
        f"documented kill-switch) — a deliberate, visible opt-out rather than a "
        f"silent one."
    )


def _extract_task_id_and_status(
    payload: dict[str, Any], mode: str
) -> tuple[str | None, str | None]:
    """Return (task_id, status) from a hook payload, branching by trigger mode.

    Subagents mode (PostToolUse + TaskUpdate): `tool_input.taskId` + `tool_input.status`.
    Only fires when `tool_name == "TaskUpdate"`.

    Teams mode (TaskCompleted): the task identifier lives at `task.id` per the
    agent-teams hook docs; the event firing IS the "completed" signal — there is
    no separate status field — so we synthesize `status="completed"` to route
    through the same enforcement code path. Some harness emissions may put the
    id at `taskId` directly on the payload; we accept that too.
    """
    if mode == "teams":
        # TaskCompleted payload — by definition the task just transitioned to
        # completed; the event firing IS the status signal.
        task_obj = payload.get("task")
        task_id: Any = None
        if isinstance(task_obj, dict):
            task_id = task_obj.get("id") or task_obj.get("taskId")
        if not task_id:
            # Tolerate flatter payload shapes some harnesses may emit.
            task_id = payload.get("task_id") or payload.get("taskId")
        return (str(task_id) if task_id else None, "completed")

    # subagents mode — PostToolUse(TaskUpdate) shape.
    if payload.get("tool_name") != "TaskUpdate":
        return (None, None)
    tool_input = payload.get("tool_input") or {}
    return (tool_input.get("taskId"), tool_input.get("status"))


def main() -> int:
    try:
        raw = _read_stdin_utf8()
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError as e:
        print(f"review-gate-task: malformed hook payload: {e}", file=sys.stderr)
        return 0  # don't block on hook-side decode errors

    mode = _detect_trigger_mode(payload)
    task_id, status = _extract_task_id_and_status(payload, mode)

    # Subagents mode: a PostToolUse hook fires on every TaskUpdate of every
    # tool; ignore anything that isn't a TaskUpdate-with-completed-status.
    # Teams mode: TaskCompleted fires only on completion, so status is always
    # synthesized "completed" — but we still skip if we couldn't find a task_id.
    if status != "completed":
        return 0
    if not task_id:
        # No task_id on a completed event — can't look up a manifest, so we
        # cannot tell whether this is a teammate task. Default to allow rather
        # than block: false positives would break every other plugin / workflow
        # that uses the trigger without architect-team semantics.
        return 0

    if safe_id(str(task_id)) is None:
        record_review_outcome(Path.cwd(), accepted=False, summary="Rejected an invalid task identity", task_id=str(task_id))
        print(
            f"review-gate-task: blocking task completion: task_id {task_id!r} contains "
            f"path-traversal characters and was rejected.",
            file=sys.stderr,
        )
        return 2

    # Scope: only enforce on tasks an architect-team orchestrator has assigned.
    if not _is_teammate_task(str(task_id), Path.cwd()):
        # v3.47.0 — except when the run's own orchestrator is completing it
        # mid-run, which is the unmanifested-task hole (see the helper's
        # docstring for the three preconditions and the fail-open directions).
        block = _unmanifested_task_block(str(task_id), Path.cwd(), payload)
        if block:
            record_review_outcome(Path.cwd(), accepted=False, summary="Task completion lacks registered review evidence", task_id=str(task_id), gaps=[block])
            print(block, file=sys.stderr)
            return 2
        return 0

    # v3.62.0 — select the evidence BOUND to this task rather than trusting
    # the reused integer id (both mis-keying polarities were measured live).
    subject = _completing_task_subject(payload, str(task_id))
    evidence_path, collision_block = _select_evidence_path(
        Path.cwd(), str(task_id), subject
    )
    if collision_block:
        record_review_outcome(Path.cwd(), accepted=False, summary="Task review evidence belongs to another task", task_id=str(task_id), gaps=[collision_block])
        print(collision_block, file=sys.stderr)
        return 2
    if evidence_path is None:
        missing = Path.cwd() / ".architect-team" / "reviews" / f"{task_id}.json"
        record_review_outcome(Path.cwd(), accepted=False, summary="Task review evidence is missing", task_id=str(task_id), evidence_refs=[str(missing)])
        print(
            f"review-gate-task: blocking task completion (task_id={task_id}): "
            f"missing review evidence at {missing}. "
            f"Write the evidence file before marking complete (bind it with a "
            f"\"task_subject\" field — ids are reused across lanes, and the "
            f"subject is what makes the evidence yours).",
            file=sys.stderr,
        )
        return 2

    try:
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        record_review_outcome(Path.cwd(), accepted=False, summary="Task review evidence is invalid JSON", task_id=str(task_id), evidence_refs=[str(evidence_path)])
        print(
            f"review-gate-task: blocking task {task_id}: evidence at {evidence_path} is not valid JSON: {e}",
            file=sys.stderr,
        )
        return 2
    except OSError as e:
        record_review_outcome(Path.cwd(), accepted=False, summary="Task review evidence could not be read", task_id=str(task_id), evidence_refs=[str(evidence_path)])
        # (A9 review-remediation) A Windows sharing-violation (the evidence file
        # open in another process) raises OSError on read_text. Previously this
        # propagated -> exit 1 -> the gate was silently skipped. A gate that
        # cannot READ its evidence must FAIL CLOSED — treat it identically to
        # the missing-file branch (blocking gap, exit 2), never skip.
        print(
            f"review-gate-task: blocking task {task_id}: evidence at {evidence_path} "
            f"could not be read ({e}). A gate that cannot read its evidence fails closed.",
            file=sys.stderr,
        )
        return 2

    if not isinstance(evidence, dict):
        record_review_outcome(Path.cwd(), accepted=False, summary="Task review evidence has an invalid shape", task_id=str(task_id), evidence_refs=[str(evidence_path)])
        # Valid JSON, wrong shape (a top-level array / string / number). The
        # validator assumes a mapping; without this the shape error surfaced as
        # an AttributeError below.
        print(
            f"review-gate-task: blocking task {task_id}: evidence at {evidence_path} "
            f"is a JSON {type(evidence).__name__}, not an object. The review-evidence "
            f"contract is a single JSON object; a gate that cannot evaluate its "
            f"evidence fails closed.",
            file=sys.stderr,
        )
        return 2

    try:
        gaps = validate_evidence(evidence, workspace=Path.cwd())
    except Exception as e:
        record_review_outcome(Path.cwd(), accepted=False, summary="Task review validation could not complete", task_id=str(task_id), evidence_refs=[str(evidence_path)], gaps=[type(e).__name__])
        # (B1, v3.47.0 adversarial remediation) The A9 promise above covers a
        # gate that cannot READ its evidence; this extends it to one that cannot
        # EVALUATE it. An exception used to escape main(), exit the hook 1, and
        # Claude Code treats exit 1 as a non-blocking error — so one malformed
        # field silently skipped the gate entirely. Fail CLOSED instead: an
        # evidence file that breaks the validator is not evidence.
        print(
            f"review-gate-task: blocking task {task_id}: validating the evidence at "
            f"{evidence_path} raised {type(e).__name__}: {e}. A gate that cannot "
            f"evaluate its evidence fails closed — repair the evidence file (this "
            f"is a bug worth reporting if the file looks well-formed).",
            file=sys.stderr,
        )
        return 2

    reviewer = evidence.get("independent_review")
    record_review_outcome(
        Path.cwd(), accepted=not gaps, summary="Task review evidence evaluated",
        task_id=str(task_id), evidence_refs=[str(evidence_path)], gaps=gaps,
        reviewer=reviewer.get("reviewer") if isinstance(reviewer, dict) else None,
    )
    if gaps:
        print(
            f"review-gate-task: blocking task {task_id}: review evidence has gaps: "
            + "; ".join(gaps),
            file=sys.stderr,
        )
        return 2

    return 0


if __name__ == "__main__":
    sys.exit(main())
