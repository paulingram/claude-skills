"""Tests for the v3.30.0 CONTINUATION GUARD in hooks/pipeline-completion-audit.py.

The legacy worklist-audit semantics are pinned by test_pipeline_completion_audit.py
(all preserved verbatim for non-engaged sessions). This file pins the new
behaviour: the run-lifecycle check (an ACTIVE active-run.json blocks a Stop even
with a clean worklist), the bounded no-progress persistence for ENGAGED
sessions (stop_hook_active no longer means give-up-after-one-block), the
auto-escalation at the budget, the resume nudge for non-engaged sessions, and
the --check mode's deliberate exclusion of the lifecycle check.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hooks import run_continuity as rc
from tests.helpers.hook_runner import allowed, blocked, hook_text


@pytest.fixture()
def script(plugin_root: Path) -> Path:
    return plugin_root / "hooks" / "pipeline-completion-audit.py"


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    return tmp_path


def _run_stop(script: Path, workspace: Path, payload: dict,
              env_extra: dict | None = None) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    env.pop(rc.DISABLE_ENV, None)
    env.pop(rc.MAX_NO_PROGRESS_ENV, None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(script)],
        input=json.dumps(payload),
        text=True, capture_output=True, cwd=str(workspace), env=env,
    )


def _run_check(script: Path, workspace: Path, *, final: bool = False) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    env.pop(rc.DISABLE_ENV, None)
    return subprocess.run(
        [sys.executable, str(script), "--check", *(["--final"] if final else [])],
        text=True, capture_output=True, cwd=str(workspace), env=env,
    )


def _at(workspace: Path) -> Path:
    d = workspace / ".architect-team"
    d.mkdir(exist_ok=True)
    return d


def _user(text: str, ts: str = "2026-07-03T10:00:00Z") -> dict:
    return {"type": "user", "timestamp": ts,
            "message": {"role": "user", "content": text}}


def _skill_call(skill: str, ts: str = "2026-07-03T10:00:05Z") -> dict:
    return {"type": "assistant", "timestamp": ts,
            "message": {"role": "assistant", "content": [
                {"type": "tool_use", "name": "Skill", "input": {"skill": skill}}]}}


def _engaged_transcript(workspace: Path, extra: list[dict] | None = None) -> Path:
    records = [
        _user("<command-name>/architect-team:architect-team</command-name> build it"),
        _skill_call("architect-team-pipeline"),
    ] + (extra or [])
    p = workspace / "transcript.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return p


def _plain_transcript(workspace: Path) -> Path:
    p = workspace / "plain.jsonl"
    p.write_text(json.dumps(_user("continue")) + "\n", encoding="utf-8")
    return p


# --- run lifecycle: an active marker blocks a clean-worklist stop ------------

def test_active_marker_clean_worklist_blocks_stop(script: Path, workspace: Path) -> None:
    """THE arbitrary-stop gap: mid-run, worklist momentarily clean, model tries
    to end the turn with 'want me to continue?' — the Stop must be blocked."""
    _at(workspace)
    rc.engage_marker(workspace, "architect-team-pipeline")
    rc.update_marker(workspace, slug="my-feature", phase="Phase 3")
    r = _run_stop(script, workspace, {})
    assert blocked(r), f"active run + clean worklist must still block; stderr={hook_text(r)!r}"
    assert "my-feature" in hook_text(r)
    assert "mark-complete" in hook_text(r)


@pytest.mark.parametrize("legacy", [True, False], ids=["legacy", "new-contract"])
def test_completed_marker_respects_review_contract(script: Path, workspace: Path, legacy: bool) -> None:
    _at(workspace)
    marker = rc.engage_marker(workspace, "architect-team-pipeline")
    if legacy:
        marker.pop("engineering_review_contract")
        marker.pop("baseline_sha")
        rc.marker_path(workspace).write_text(json.dumps(marker), encoding="utf-8")
    rc.mark_complete(workspace)
    result = _run_stop(script, workspace, {})
    if legacy:
        assert allowed(result)
    else:
        assert blocked(result), "a completed status cannot replace required new-contract evidence"
        assert "master engineering review" in hook_text(result)


def test_check_mode_ignores_lifecycle(script: Path, workspace: Path) -> None:
    """Phase 8 runs --check BEFORE the auto-commit, while the run is still
    active — the lifecycle check must not apply there."""
    _at(workspace)
    rc.engage_marker(workspace, "architect-team-pipeline")
    assert allowed(_run_check(script, workspace))


def test_kill_switch_restores_legacy(script: Path, workspace: Path) -> None:
    _at(workspace)
    rc.engage_marker(workspace, "architect-team-pipeline")
    r = _run_stop(script, workspace, {}, env_extra={rc.DISABLE_ENV: "1"})
    assert allowed(r)


def test_malformed_marker_cannot_downgrade_review_policy(script: Path, workspace: Path) -> None:
    p = rc.marker_path(workspace)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{broken", encoding="utf-8")
    for result in (_run_stop(script, workspace, {}), _run_check(script, workspace, final=True)):
        assert blocked(result), "unreadable policy cannot be assumed to be a historical run"
        assert "engineering_review_contract: cannot read active-run marker" in hook_text(result)


# --- sanctioned pauses still win ---------------------------------------------

def test_escalation_marker_allows_despite_active_run(script: Path, workspace: Path) -> None:
    at = _at(workspace)
    rc.engage_marker(workspace, "architect-team-pipeline")
    (at / "escalation-pending.md").write_text("waiting on the human", encoding="utf-8")
    assert allowed(_run_stop(script, workspace, {}))


def test_fresh_in_progress_allows_despite_active_run(script: Path, workspace: Path) -> None:
    at = _at(workspace)
    rc.engage_marker(workspace, "architect-team-pipeline")
    (at / "in-progress.md").write_text("waiting on deploy", encoding="utf-8")
    assert allowed(_run_stop(script, workspace, {}))


# --- non-engaged sessions: legacy one-nudge + the resume directive -----------

def test_non_engaged_gets_one_nudge_with_resume_directive(script: Path, workspace: Path) -> None:
    _at(workspace)
    rc.engage_marker(workspace, "bug-fix-pipeline")
    t = _plain_transcript(workspace)
    r = _run_stop(script, workspace, {"transcript_path": str(t)})
    assert blocked(r)
    assert "RUN-CONTINUITY NOTE" in hook_text(r)
    assert 'Skill(skill="bug-fix-pipeline")' in hook_text(r)
    # legacy never-loop semantics preserved for non-engaged sessions
    r2 = _run_stop(script, workspace, {"transcript_path": str(t), "stop_hook_active": True})
    assert allowed(r2)


# --- engaged sessions: bounded persistence -----------------------------------

def test_engaged_blocks_past_stop_hook_active(script: Path, workspace: Path) -> None:
    """The one-block-then-give-up gap: an ENGAGED orchestrator session keeps
    getting blocked on subsequent stops (budget not yet exhausted)."""
    _at(workspace)
    rc.engage_marker(workspace, "architect-team-pipeline")
    t = _engaged_transcript(workspace)
    payload = {"transcript_path": str(t), "stop_hook_active": True}
    r = _run_stop(script, workspace, payload)
    assert blocked(r), f"engaged session must be re-blocked; stderr={hook_text(r)!r}"
    assert "CONTINUE" in hook_text(r)
    assert "want me to continue" in hook_text(r), "the message names the forbidden deferral"


def _quiet_engaged_transcript(workspace: Path) -> Path:
    """Engaged, but carrying NO user directive.

    Engagement is read off the Skill ledger, not the prompt, so a bare
    continuation nudge engages the session while deriving no ask-ledger entry.
    That is what lets the test below isolate the pre-existing budget from the
    v3.56.0 completion lock."""
    records = [_user("continue"), _skill_call("architect-team-pipeline")]
    p = workspace / "quiet.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return p


def test_engaged_no_progress_budget_is_overridden_by_the_lock(
    script: Path, workspace: Path
) -> None:
    """SUPERSEDED BY DECISION, v3.56.0 (turn-boundary-completion-lock), not
    eroded. This case previously asserted that the no-progress budget exhausts
    and the stop is ALLOWED. Acceptance criterion 3 of the completion lock
    removes exactly that escape *while registered work is open*: the budget must
    never hand back a stop the lock is holding, or the reported bug returns via
    the budget. `_engaged_transcript`'s prompt derives an open ask-ledger entry,
    so this run has open work throughout.

    The budget's own behaviour is not dropped - it is pinned by the sibling
    test below, on a run with no open work.

    The open work is an open HARNESS TASK, injected at a tmp task root. It was
    briefly a derived ask-ledger entry instead; that stopped blocking on
    2026-08-12 when the ledger became advisory by default, which is the right
    default but the wrong fixture for this test. The task list is the source
    that blocks in the DEFAULT configuration, so it is the honest one to measure
    the budget override against."""
    at = _at(workspace)
    rc.engage_marker(workspace, "architect-team-pipeline")
    t = _engaged_transcript(workspace)
    session_id = "abcdef1234567890"
    task_dir = workspace / "harness-tasks" / f"session-{session_id[:8]}"
    task_dir.mkdir(parents=True)
    (task_dir / "1.json").write_text(
        json.dumps({"id": "1", "subject": "finish the lane", "status": "pending"}),
        encoding="utf-8")
    payload = {"transcript_path": str(t), "session_id": session_id}
    env = {rc.MAX_NO_PROGRESS_ENV: "1",
           "CT6_TASKS_ROOT": str(workspace / "harness-tasks")}
    for attempt in range(1, 6):
        r = _run_stop(script, workspace, payload, env_extra=env)
        assert blocked(r), (
            f"attempt {attempt} was released while work was open; stderr={hook_text(r)!r}"
        )
    assert not (at / "escalation-pending.md").exists(), (
        "the lock must not auto-escalate: escalation is the budget's exit, and "
        "the budget does not govern open work"
    )


def test_engaged_no_progress_auto_escalates_at_budget_with_no_open_work(
    script: Path, workspace: Path
) -> None:
    """The other half of the v3.56.0 split: with NO open harness task and NO
    ask-ledger entry the completion lock contributes nothing, and the
    pre-existing budget behaves exactly as it did before - exhaust, escalate,
    allow, and sanction the next stop via the marker it wrote."""
    at = _at(workspace)
    rc.engage_marker(workspace, "architect-team-pipeline")
    t = _quiet_engaged_transcript(workspace)
    payload = {"transcript_path": str(t)}
    env = {rc.MAX_NO_PROGRESS_ENV: "1"}
    r1 = _run_stop(script, workspace, payload, env_extra=env)
    assert blocked(r1), hook_text(r1)
    # nothing changed between stops => no progress => budget (1) exhausted
    r2 = _run_stop(script, workspace, payload, env_extra=env)
    assert allowed(r2), hook_text(r2)
    assert "no-progress" in hook_text(r2)
    esc = at / "escalation-pending.md"
    assert esc.exists(), "auto-escalation must leave the sanctioned pause marker"
    assert "no progress" in esc.read_text(encoding="utf-8").lower()
    # and the NEXT stop is sanctioned via that marker
    assert allowed(_run_stop(script, workspace, payload, env_extra=env))


def test_engaged_progress_resets_budget(script: Path, workspace: Path) -> None:
    at = _at(workspace)
    rc.engage_marker(workspace, "architect-team-pipeline")
    t = _engaged_transcript(workspace)
    payload = {"transcript_path": str(t)}
    env = {rc.MAX_NO_PROGRESS_ENV: "1"}
    assert blocked(_run_stop(script, workspace, payload, env_extra=env))
    time.sleep(0.01)
    (at / "reviews").mkdir(exist_ok=True)
    (at / "reviews" / "T1.json").write_text("{}", encoding="utf-8")  # progress
    r = _run_stop(script, workspace, payload, env_extra=env)
    assert blocked(r), "progress => keep pushing (unbounded), not escalate"
    assert not (at / "escalation-pending.md").exists()


def test_engaged_with_violations_lists_worklist(script: Path, workspace: Path) -> None:
    at = _at(workspace)
    rc.engage_marker(workspace, "architect-team-pipeline")
    sr_dir = at / "solution-requirements"
    sr_dir.mkdir()
    (sr_dir / "SR-1.json").write_text(
        json.dumps({"solution_id": "SR-1", "status": "open",
                    "origin": {"kind": "editability-gap"}}), encoding="utf-8")
    t = _engaged_transcript(workspace)
    r = _run_stop(script, workspace, {"transcript_path": str(t)})
    assert blocked(r)
    assert "SR-1" in hook_text(r) and "CONTINUE" in hook_text(r)


def test_engaged_post_compact_block_directs_skill_reload(script: Path, workspace: Path) -> None:
    _at(workspace)
    rc.engage_marker(workspace, "architect-team-pipeline")
    t = _engaged_transcript(workspace, extra=[
        {"type": "system", "subtype": "compact_boundary"},
        _user("keep going", ts="2026-07-03T11:00:00Z"),
    ])
    r = _run_stop(script, workspace, {"transcript_path": str(t)})
    assert blocked(r)
    assert "re-invoke Skill" in hook_text(r), "post-compact the block directs a playbook reload"


# --- v3.30.0 adversarial-review remediations ---------------------------------

def test_stale_marker_does_not_block_non_engaged(script: Path, workspace: Path) -> None:
    """Remediation #3: an abandoned run's marker stops gating after the
    staleness bound — no lifecycle block, no nudge tax on future sessions."""
    _at(workspace)
    rc.engage_marker(workspace, "architect-team-pipeline")
    m = rc.read_marker(workspace)
    m["updated_at"] = "2020-01-01T00:00:00+00:00"
    rc._atomic_write_json(rc.marker_path(workspace), m)
    assert allowed(_run_stop(script, workspace, {}))


def test_session_id_match_counts_as_engaged(script: Path, workspace: Path) -> None:
    """Remediation #4: the session recorded on the marker at engagement time
    is the orchestrator even when its Skill call scrolled past the transcript
    tail cap — the continuation guard applies via the session_id match."""
    _at(workspace)
    rc.engage_marker(workspace, "architect-team-pipeline", "sess-orch")
    t = _plain_transcript(workspace)  # no Skill call visible in the transcript
    r = _run_stop(script, workspace, {
        "transcript_path": str(t),
        "session_id": "sess-orch",
        "stop_hook_active": True,
    })
    assert blocked(r), f"session-id match must engage the guard; stderr={hook_text(r)!r}"
    assert "CONTINUE" in hook_text(r)


def test_engaged_block_touches_marker_freshness(script: Path, workspace: Path) -> None:
    """The continuation guard heartbeats the marker so a live run never goes
    stale — and the touch is fingerprint-excluded (no fake progress)."""
    _at(workspace)
    rc.engage_marker(workspace, "architect-team-pipeline")
    m = rc.read_marker(workspace)
    before = "2026-07-01T00:00:00+00:00"
    m["updated_at"] = before
    rc._atomic_write_json(rc.marker_path(workspace), m)
    t = _engaged_transcript(workspace)
    env = {rc.MAX_NO_PROGRESS_ENV: "3", rc.MARKER_STALE_HOURS_ENV: "999999"}
    assert blocked(_run_stop(script, workspace, {"transcript_path": str(t)}, env_extra=env))
    assert rc.read_marker(workspace)["updated_at"] != before, "the block must heartbeat the marker"
    # A second identical no-progress stop still blocks.
    #
    # v3.56.0 SUPERSEDED ASSERTION: this line used to also require
    # "no-progress continuation attempt 1" in stderr. The completion lock is now
    # evaluated above the guard and fires first here (the engaged transcript's
    # prose derives an ask-ledger entry), so the block is the lock's COMPOSED
    # one: it carries the guard's CONTINUE directive and worklist, but
    # deliberately omits the budget footer because the lock does not call
    # note_continuation_block. That omission is load-bearing, not cosmetic —
    # advancing the counter would burn the guard's auto-escalation budget while
    # a run was in fact progressing. The counter's own behaviour is pinned
    # directly by test_engaged_no_progress_auto_escalates_at_budget_with_no_open_work
    # and by test_no_progress_budget_is_not_consumed_by_the_lock in
    # tests/test_completion_lock.py. What THIS test is for is marker freshness.
    #
    # F-C (independent review): the second citation used to name
    # test_composed_block_does_not_advance_the_no_progress_counter. Mutation
    # showed that one does NOT catch a regression here — it asserts only that
    # the footer string is absent from stderr, and the lock returns above the
    # budget check, so making the lock call note_continuation_block leaves it
    # green. test_no_progress_budget_is_not_consumed_by_the_lock is the test
    # that actually goes red (the guard auto-escalates and releases the stop).
    # The coverage was always there; the citation pointed at the wrong test.
    r = _run_stop(script, workspace, {"transcript_path": str(t)}, env_extra=env)
    assert blocked(r)
    assert "CONTINUE" in hook_text(r), "the composed block must keep the guard's directive"


def test_new_block_messages_are_ascii(script: Path, workspace: Path) -> None:
    """Remediation #6: the new model-facing stderr strings stay ASCII so a
    cp1252 console renders them verbatim."""
    _at(workspace)
    rc.engage_marker(workspace, "architect-team-pipeline")
    rc.update_marker(workspace, slug="my-feature", phase="Phase 3")
    t = _engaged_transcript(workspace)
    r = _run_stop(script, workspace, {"transcript_path": str(t)})
    assert blocked(r)
    for line in hook_text(r).splitlines():
        if line.startswith("pipeline-completion-audit: CONTINUE"):
            assert line == line.encode("ascii", "replace").decode("ascii"), (
                f"non-ASCII in the continuation block header: {line!r}"
            )
    assert "—" not in hook_text(r), "em-dashes are banned from the new stderr strings"
