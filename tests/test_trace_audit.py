"""The history is an independent evidence check, including negative outcomes."""
import json
from datetime import datetime, timezone

import pytest

from hooks import decision_trace as log
from hooks import trace_audit as audit


def emit(root, kind, *, actor="lead", links=(), **kw):
    values = dict(agent_id=actor, run_id="run", decision_id="D1", event_type=kind,
                  summary="Account for workload and runtime", rationale="Required by the throughput objective",
                  evidence_refs=["report.json"], related_event_ids=list(links))
    return log.record(root, **(values | kw))["event_id"]


def complete(root, reviewer="checker", code=0, result_outcome="unknown"):
    emit(root, "assessment")
    q = emit(root, "question.asked", metadata={"tool_use_id": "question"})
    r = emit(root, "user.response", links=[q], content_excerpt="Preserve duplicates")
    emit(root, "decision", links=[r])
    d = emit(root, "agent.dispatch", metadata={"child_agent_id": "worker"}, task_id="T1")
    log.archive(root, all_segments=True)
    a = emit(root, "agent.result", actor="worker", parent_agent_id="lead", links=[d], task_id="T1",
             outcome=result_outcome)
    review = emit(root, "review.result", actor=reviewer, links=[a], task_id="T1", outcome="accepted")
    emit(root, "acceptance", task_id="T1", links=[a, review], outcome="accepted")
    t = emit(root, "test.result", metadata={"tool_use_id": "tests", "check_name": "pytest", "exit_code": code},
             outcome="failed" if code else "passed")
    v = emit(root, "review.result", actor="checker", outcome="accepted")
    emit(root, "acceptance", links=[t, v], outcome="accepted")
    return t, v


def check(root, name="pytest", code=0, **kwargs):
    return emit(root, "test.result", metadata={"check_name": name, "exit_code": code},
                outcome="failed" if code else "passed", **kwargs)


def approve(root, test_id, **kwargs):
    review = emit(root, "review.result", actor="checker", outcome="accepted")
    emit(root, "acceptance", links=[test_id, review], outcome="accepted", **kwargs)
    return audit.reconcile(root, "run")


@pytest.mark.parametrize("kind", ["question.asked", "user.response", "test.result", "agent.dispatch",
                                 "agent.feedback", "agent.result", "acceptance", "question.closed"])
def test_summary_only_is_rejected(kind):
    with pytest.raises(log.TraceError):
        log.make_event(event_type=kind, summary="done")


def test_correlate_archived_run_and_observed_events(tmp_path, capsys):
    for hook, extra in [
        ("PostToolUse", dict(tool_name="AskUserQuestion", tool_use_id="question",
                             tool_response={"answer": "sensitive data"})),
        ("SubagentStart", dict(agent_id="worker")), ("SubagentStop", dict(agent_id="worker")),
        ("PostToolUse", dict(tool_name="Bash", tool_use_id="tests",
                             tool_input={"command": "pytest -q secretfile"},
                             tool_response={"exit_code": 0})),
    ]:
        log.handle_event(dict(run_id="run", hook_event_name=hook, **extra), tmp_path)
    args = ["audit", "--workspace", str(tmp_path), "--run-id", "run"]
    assert log.main(args) == 1
    initial = json.loads(capsys.readouterr().out)
    assert {"unmatched_agent.start", "unmatched_agent.stop", "missing_tool_test.result",
            "missing_tool_question.asked"} <= initial["gap_counts"].keys()
    complete(tmp_path)
    assert log.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["complete"] and report["final_acceptance"]
    assert "sensitive data" not in str(log.read_events(tmp_path))
    assert "secretfile" not in str(log.read_events(tmp_path))
    log.handle_event(dict(run_id="run", hook_event_name="SubagentStop", agent_id="worker"), tmp_path)
    assert "unmatched_agent.stop" in audit.reconcile(tmp_path, "run")["gap_counts"]


def test_bad_evidence_and_wrong_agent(tmp_path):
    log.handle_event(dict(run_id="run", hook_event_name="PostToolUse", tool_name="Bash",
                          tool_input={"command": "python -m pytest"}, tool_response={"exit_code": 1},
                          tool_use_id="tests"), tmp_path)
    complete(tmp_path, reviewer="worker")
    d = emit(tmp_path, "agent.dispatch", task_id="T2", actor="child", parent_agent_id="lead")
    emit(tmp_path, "agent.result", actor="other", task_id="T2", parent_agent_id="lead", links=[d])
    emit(tmp_path, "question.asked")
    emit(tmp_path, "user.response", links=["missing"], content_excerpt="Incomplete answer")
    report = audit.reconcile(tmp_path, "run")
    assert not report["complete"]
    assert {"missing_independent_review", "test_exit_mismatch", "missing_agent_result", "missing_dispatch",
            "missing_parent_disposition", "invalid_link", "missing_question", "missing_response_impact",
            "unanswered_question"} <= report["gap_counts"].keys()


def test_rejection_feedback_and_closure(tmp_path):
    complete(tmp_path)
    q = emit(tmp_path, "question.asked")
    emit(tmp_path, "question.closed", outcome="withdrawn", links=[q])
    review = emit(tmp_path, "review.result", actor="reviewer", outcome="rejected")
    disposition = emit(tmp_path, "acceptance", links=[review], outcome="rejected")
    assert "missing_feedback" in audit.reconcile(tmp_path, "run")["gap_counts"]
    follow = emit(tmp_path, "agent.feedback", links=[disposition])
    assert "missing_followup" in audit.reconcile(tmp_path, "run")["gap_counts"]
    emit(tmp_path, "decision", links=[follow], outcome="cancelled")
    report = audit.reconcile(tmp_path, "run")
    assert report["complete"] and not report["final_acceptance"]
    corrected = emit(tmp_path, "review.result", actor="reviewer", outcome="accepted", links=[follow])
    check = emit(tmp_path, "test.result", outcome="passed", metadata={"check_name": "replay", "exit_code": 0})
    emit(tmp_path, "acceptance", links=[corrected, check], outcome="accepted")
    assert audit.reconcile(tmp_path, "run")["final_acceptance"]


def test_resumed_marker_never_inherits_unrelated_prior_acceptance(tmp_path, monkeypatch):
    complete(tmp_path)
    marker = {"status": "active", "session_id": "current", "run_id": None}
    intake = {"status": "complete", "session_id": "prior", "run_id": "run"}
    for name, data in (("active-run", marker), ("intake-state", intake)):
        (tmp_path / ".architect-team" / (name + ".json")).write_text(json.dumps(data))
    monkeypatch.setenv("CT6_TRACE_REQUIRE_COMPLETE", "1")
    assert "missing_run_id" in audit.final_check(tmp_path, marker, intake)[0]


def test_final_audit_is_separate_from_engineering_approval(tmp_path, monkeypatch):
    marker = {"engineering_review_contract": 1, "run_id": "run", "engineering_intake": [{"id": "R"}]}
    intake = {"run_id": "run", "engineering_objectives": marker["engineering_intake"]}
    assert "missing bound intake" in audit.final_check(tmp_path, marker, {})[0]
    assert "same run ID" in audit.final_check(tmp_path, marker, dict(intake, run_id="different"))[0]
    complete(tmp_path, code=3)
    assert "contradictory_acceptance" in audit.final_check(tmp_path, marker, intake)[0]
    monkeypatch.setenv("CT6_TRACE_DISABLED", "1")
    assert audit.final_check(tmp_path, marker, intake) == []
    monkeypatch.setenv("CT6_TRACE_REQUIRE_COMPLETE", "1")
    assert "disabled" in audit.final_check(tmp_path, marker, intake)[0]


def test_earlier_signoff_cannot_cover_subsequent_failures(tmp_path):
    complete(tmp_path)
    emit(tmp_path, "test.result", metadata={"check_name": "post-review", "exit_code": 1}, outcome="failed")
    report = audit.reconcile(tmp_path, "run")
    assert report["complete"] and not report["final_acceptance"]


def test_bound_intake_reopens_run_review_even_without_a_trace_event(tmp_path):
    prior = complete(tmp_path)
    revision = {"revision": "replacement", "rebound_at": datetime.now(timezone.utc).isoformat()}
    marker = {"run_id": "run", "status": "active", "engineering_review_contract": 1,
              "engineering_inventory": revision, "engineering_intake": [{"id": "R"}]}
    intake = {"run_id": "run", "engineering_objectives": marker["engineering_intake"]}
    for name, data in (("active-run", marker), ("intake-state", intake)):
        (tmp_path / ".architect-team" / (name + ".json")).write_text(json.dumps(data))
    # A rebind changes the effective scope even if explicit decision logging
    # was temporarily disabled. Earlier approvals remain in the archive.
    log.archive(tmp_path, all_segments=True)
    emit(tmp_path, "acceptance", outcome="accepted", links=prior)
    report = audit.reconcile(tmp_path)
    assert report["complete"] and not report["final_acceptance"]
    assert {r["code"] for r in report["approval_blockers"]} == {
        "missing_current_run_test", "missing_current_run_review"}
    assert "missing_current_run_review" in audit.final_check(tmp_path, marker, intake)[0]
    assert approve(tmp_path, check(tmp_path))["final_acceptance"]
    assert audit.final_check(tmp_path, marker, intake) == []


@pytest.mark.parametrize("renamed", [False, True])
def test_task_review_before_retest_does_not_clear_the_failure(tmp_path, renamed):
    complete(tmp_path)
    result = next(r["event_id"] for r in log.read_events(tmp_path) if r["event_type"] == "agent.result")
    failure = check(tmp_path, task_id="T1", code=1)

    def accept_task():
        review = emit(tmp_path, "review.result", actor="checker", task_id="T1", outcome="accepted", links=[result])
        emit(tmp_path, "acceptance", task_id="T1", outcome="accepted", links=[result, review])

    accept_task()
    if renamed:
        check(tmp_path, name="replay", task_id="T1", links=[failure])
    else:
        check(tmp_path, task_id="T1")
    report = approve(tmp_path, check(tmp_path))
    assert report["complete"] and not report["final_acceptance"]
    assert report["approval_blockers"] == [
        {"code": "unresolved_task_review", "event_id": failure, "task_id": "T1"}]
    accept_task()
    assert approve(tmp_path, check(tmp_path))["final_acceptance"]


def test_integrated_review_cannot_predate_the_correction(tmp_path):
    complete(tmp_path)
    check(tmp_path, code=1)
    review = emit(tmp_path, "review.result", actor="checker", outcome="accepted")
    fixed = check(tmp_path)
    decision = emit(tmp_path, "acceptance", outcome="accepted", links=[review, fixed])
    report = audit.reconcile(tmp_path, "run")
    assert report["approval_blockers"] == [{"code": "missing_current_run_review", "event_id": decision}]
    assert approve(tmp_path, fixed)["final_acceptance"]


def test_unidentified_reviewer_cannot_give_approval(tmp_path):
    complete(tmp_path, reviewer="unknown")
    report = audit.reconcile(tmp_path, "run")
    assert not report["final_acceptance"] and "missing_reviewer_identity" in report["gap_counts"]


@pytest.mark.parametrize("change", ["plan.changed", "user.response", "agent.feedback", "review.result"])
def test_cannot_recycle_evidence_after_changed_work(tmp_path, change):
    old_check, old_review = complete(tmp_path)
    if change == "user.response":
        response = emit(tmp_path, change, outcome="volunteered", content_excerpt="Include all rows")
        emit(tmp_path, "decision", links=[response])
    elif change == "agent.feedback":
        feedback = emit(tmp_path, change, links=[old_review])
        emit(tmp_path, "decision", links=[feedback])
    else:
        emit(tmp_path, change, actor="checker", outcome="rejected")
    own = emit(tmp_path, "review.result", actor="LEAD", outcome="accepted")
    emit(tmp_path, "acceptance", outcome="accepted", links=[own, old_review, old_check])
    report = audit.reconcile(tmp_path, "run")
    assert report["complete"] and not report["final_acceptance"]
    assert {r["code"] for r in report["approval_blockers"]} == {
        "missing_current_run_review", "missing_current_run_test"}
    assert approve(tmp_path, check(tmp_path))["final_acceptance"]


@pytest.mark.parametrize("resolution", ["rerun", "replacement", "withdrawal"])
def test_failed_check_needs_its_own_correction(tmp_path, resolution):
    old = complete(tmp_path)
    failure = check(tmp_path, code=1)
    emit(tmp_path, "acceptance", outcome="accepted", links=old)
    assert not audit.reconcile(tmp_path, "run")["final_acceptance"]
    check(tmp_path, task_id="T1", links=[failure])
    emit(tmp_path, "decision", actor="worker", links=[failure], outcome="withdrawn")
    emit(tmp_path, "decision", links=[failure], outcome="cancelled", evidence_refs=[])
    report = approve(tmp_path, check(tmp_path, name="lint"))
    assert report["complete"] and not report["final_acceptance"]
    assert report["approval_blockers"] == [{"code": "unresolved_test_failure", "event_id": failure}]
    marker = {"engineering_review_contract": 1, "run_id": "run", "engineering_intake": [{"id": "R"}]}
    intake = {"run_id": "run", "engineering_objectives": marker["engineering_intake"]}
    assert "unresolved_test_failure" in audit.final_check(tmp_path, marker, intake)[0]
    if resolution == "withdrawal":
        emit(tmp_path, "decision", links=[failure], outcome="withdrawn")
        assert not audit.reconcile(tmp_path, "run")["final_acceptance"]
        current = check(tmp_path, name="lint")
    elif resolution == "replacement":
        current = check(tmp_path, name="integration", links=[failure])
    else:
        current = check(tmp_path)
    assert approve(tmp_path, current)["final_acceptance"]
    assert audit.final_check(tmp_path, marker, intake) == []


def test_integrated_approval_requires_lead_and_run_level_test(tmp_path):
    test, _ = complete(tmp_path)
    report = approve(tmp_path, test, actor="worker")
    assert report["complete"] and not report["final_acceptance"]
    assert report["approval_blockers"][0]["code"] == "wrong_final_lead"
    report = approve(tmp_path, check(tmp_path, task_id="T1"))
    assert report["complete"] and not report["final_acceptance"]
    assert report["approval_blockers"][0]["code"] == "missing_current_run_test"
    assert approve(tmp_path, check(tmp_path))["final_acceptance"]


@pytest.mark.parametrize("outcome", ["failed", "rejected", "unverified"])
def test_failed_return_needs_actual_replacement(tmp_path, outcome):
    complete(tmp_path, result_outcome=outcome)
    report = audit.reconcile(tmp_path, "run")
    assert report["complete"] and not report["final_acceptance"]
    assert report["approval_blockers"][0]["code"] == "unresolved_task_review"
    dispatch = emit(tmp_path, "agent.dispatch", actor="worker", parent_agent_id="lead", task_id="T1")
    fixed = emit(tmp_path, "agent.result", actor="worker", parent_agent_id="lead", task_id="T1",
                 links=[dispatch], outcome="corrected")
    review = emit(tmp_path, "review.result", actor="checker", task_id="T1", outcome="accepted", links=[fixed])
    emit(tmp_path, "acceptance", task_id="T1", outcome="accepted", links=[fixed, review])
    assert approve(tmp_path, check(tmp_path))["final_acceptance"]


def test_integrated_reviewer_independent_of_all_accepted_producers(tmp_path):
    test, _ = complete(tmp_path)
    review = emit(tmp_path, "review.result", actor="WORKER", outcome="accepted")
    emit(tmp_path, "acceptance", outcome="accepted", links=[test, review])
    report = audit.reconcile(tmp_path, "run")
    assert not report["final_acceptance"]
    assert report["approval_blockers"][0]["code"] == "missing_current_run_review"
    assert approve(tmp_path, test)["final_acceptance"]


@pytest.mark.parametrize("new_outcome", ["unavailable", "skipped", "not-applicable", "passed"])
def test_only_latest_check_can_support_acceptance(tmp_path, new_outcome):
    previous = complete(tmp_path)
    if new_outcome == "passed":
        check(tmp_path)
    else:
        emit(tmp_path, "test.result", metadata={"check_name": "pytest"}, outcome=new_outcome)
    emit(tmp_path, "acceptance", outcome="accepted", links=previous)
    report = audit.reconcile(tmp_path, "run")
    assert not report["final_acceptance"]
    assert report["approval_blockers"][0]["code"] == "missing_current_run_test"
    assert approve(tmp_path, check(tmp_path))["final_acceptance"]


def test_parent_and_child_distinct_even_by_case(tmp_path):
    complete(tmp_path, reviewer="WORKER")
    dispatch = emit(tmp_path, "agent.dispatch", actor="LEAD", parent_agent_id="lead", task_id="T2")
    result = emit(tmp_path, "agent.result", actor="LEAD", parent_agent_id="lead", task_id="T2", links=[dispatch])
    review = emit(tmp_path, "review.result", actor="checker", task_id="T2", outcome="accepted", links=[result])
    emit(tmp_path, "acceptance", task_id="T2", outcome="accepted", links=[result, review])
    report = approve(tmp_path, check(tmp_path))
    assert {"non_independent_delegation", "missing_independent_review"} <= report["gap_counts"].keys()
    assert not report["final_acceptance"]


def test_evidence_must_exist_before_it_is_accepted(tmp_path):
    test, review = complete(tmp_path)
    emit(tmp_path, "acceptance", links=[test, review], outcome="accepted", timestamp="2000-01-01T00:00:00Z")
    report = audit.reconcile(tmp_path, "run")
    assert report["gap_counts"]["forward_link"] == 2
    assert not report["final_acceptance"]


def test_task_observation_keeps_scope_and_reviewer_identity(tmp_path):
    complete(tmp_path)
    log.handle_event(dict(run_id="run", hook_event_name="TaskCompleted", task_id="T1", agent_id="CHECKER"), tmp_path)
    log.handle_event(dict(run_id="run", hook_event_name="PostToolUse", task_id="T1", tool_name="Bash",
                          tool_input={"command": "pytest"}, tool_use_id="tests"), tmp_path)
    report = audit.reconcile(tmp_path, "run")
    assert {"missing_task_review", "missing_tool_test.result"} <= report["gap_counts"].keys()
    emit(tmp_path, "review.result", actor="independent", task_id="T1", outcome="accepted")
    emit(tmp_path, "test.result", task_id="T1", outcome="passed",
         metadata={"tool_use_id": "tests", "check_name": "pytest", "exit_code": 0})
    assert approve(tmp_path, check(tmp_path))["final_acceptance"]


def test_wrong_sender_or_task_cannot_close_rejection(tmp_path):
    complete(tmp_path)
    review = emit(tmp_path, "review.result", actor="checker", task_id="T1", outcome="rejected")
    disposition = emit(tmp_path, "acceptance", task_id="T1", links=[review], outcome="rejected")
    for actor, task in [("worker", "T1"), ("lead", "T2")]:
        feedback = emit(tmp_path, "agent.feedback", actor=actor, task_id=task, links=[disposition])
        emit(tmp_path, "decision", links=[feedback])
    assert "missing_feedback" in audit.reconcile(tmp_path, "run")["gap_counts"]
    feedback = emit(tmp_path, "agent.feedback", task_id="T1", links=[disposition])
    emit(tmp_path, "decision", links=[feedback], rationale="")
    assert "missing_followup" in audit.reconcile(tmp_path, "run")["gap_counts"]
    assert not approve(tmp_path, check(tmp_path))["final_acceptance"]
    emit(tmp_path, "decision", links=[feedback], outcome="cancelled", task_id="T1")
    assert approve(tmp_path, check(tmp_path))["final_acceptance"]


@pytest.mark.parametrize("adverse", ["review", "failed_check", "unverified", "rejected"])
def test_integrated_review_cannot_clear_unresolved_task(tmp_path, adverse):
    complete(tmp_path)
    events = log.read_events(tmp_path)
    result = next(r["event_id"] for r in events if r["event_type"] == "agent.result")
    old_review = next(r["event_id"] for r in events if r["event_type"] == "review.result" and r["task_id"])
    if adverse == "failed_check":
        finding = check(tmp_path, code=2, task_id="T1")
        check(tmp_path, task_id="T1")
    else:
        finding = emit(tmp_path, "review.result", actor="checker", outcome="rejected", task_id="T1", links=[result])
        if adverse != "review":
            finding = emit(tmp_path, "acceptance", task_id="T1", outcome=adverse, links=[result, finding])
            feedback = emit(tmp_path, "agent.feedback", task_id="T1", links=[finding])
            emit(tmp_path, "decision", task_id="T1", outcome="rework", links=[feedback])
    emit(tmp_path, "decision", task_id="T2", outcome="withdrawn", links=[finding])
    emit(tmp_path, "acceptance", task_id="T1", links=[old_review, result], outcome="accepted")
    report = approve(tmp_path, check(tmp_path))
    assert report["complete"] and not report["final_acceptance"]
    assert report["approval_blockers"] == [
        {"code": "unresolved_task_review", "task_id": "T1", "event_id": finding}]
    if adverse == "review":
        emit(tmp_path, "decision", task_id="T1", outcome="withdrawn", links=[finding])
    else:
        if adverse == "rejected":
            dispatch = emit(tmp_path, "agent.dispatch", actor="fixer", parent_agent_id="lead", task_id="T1")
            result = emit(tmp_path, "agent.result", actor="fixer", parent_agent_id="lead", task_id="T1",
                          links=[dispatch])
        review = emit(tmp_path, "review.result", actor="checker", outcome="accepted", task_id="T1", links=[result])
        emit(tmp_path, "acceptance", task_id="T1", links=[result, review], outcome="accepted")
    assert approve(tmp_path, check(tmp_path))["final_acceptance"]


def test_supplemental_observations_cannot_grant_or_revoke_approval(tmp_path):
    complete(tmp_path)
    emit(tmp_path, "review.result", actor="observer", outcome="rejected", metadata={"source": "review-gate"})
    assert audit.reconcile(tmp_path, "run")["final_acceptance"]
    review = emit(tmp_path, "review.result", actor="observer", outcome="accepted",
                  metadata={"source": "convergence-reviewer"})
    emit(tmp_path, "acceptance", links=[check(tmp_path), review], outcome="accepted")
    assert "missing_independent_review" in audit.reconcile(tmp_path, "run")["gap_counts"]


def test_standalone_and_legacy_reviews_remain_separate_from_pipeline_intake(tmp_path):
    marker = {"engineering_review_contract": 1, "run_id": "run"}
    assert audit.final_check(tmp_path, marker, {"baseline_sha": "0" * 40}) == []
    assert audit.final_check(tmp_path, {"phase": "8"}, {}) == []
    assert "missing bound intake" in audit.final_check(tmp_path, dict(marker, phase="8"), {})[0]
    assert "missing bound intake" in audit.final_check(tmp_path, marker, {"run_id": "run"})[0]
    (tmp_path / ".architect-team/teammates").mkdir(parents=True)
    (tmp_path / ".architect-team/teammates/worker.json").write_text("{}")
    assert "missing bound intake" in audit.final_check(tmp_path, marker, {})[0]
    marker["engineering_intake"] = [{"id": "R"}]
    assert "same run ID" in audit.final_check(tmp_path, marker, {"engineering_objectives": [{"id": "R"}]})[0]
    assert "changed objectives" in audit.final_check(tmp_path, marker, {"engineering_objectives": [{"id": "X"}]})[0]


def test_reuse_of_previous_review_for_new_return_is_rejected(tmp_path):
    complete(tmp_path)
    review = next(e for e in log.read_events(tmp_path) if e["event_type"] == "review.result")
    dispatch = emit(tmp_path, "agent.dispatch", actor="worker", task_id="T1", parent_agent_id="lead")
    result = emit(tmp_path, "agent.result", actor="worker", task_id="T1", parent_agent_id="lead", links=[dispatch])
    emit(tmp_path, "acceptance", task_id="T1", links=[result, review["event_id"]], outcome="accepted")
    assert "missing_independent_review" in audit.reconcile(tmp_path, "run")["gap_counts"]


def test_no_invalid_evidence_or_silent_identity_loss():
    with pytest.raises(log.TraceError):
        log.make_event(event_type="test.result", summary="Passed", outcome="passed",
                       evidence_refs=["r"], agent_id="lead", metadata={"exit_code": 1, "check_name": "x"})
    with pytest.raises(log.TraceError):
        log.make_event(event_type="agent.dispatch", summary="Delegate", rationale="Separate reviewer",
                       task_id="T1", agent_id="lead", metadata={"child_agent_id": "A" * 160})
    row = log.make_event(event_type="agent.dispatch", summary="Delegate", rationale="B" * 2050,
                         task_id="T1", agent_id="lead", metadata={"child_agent_id": "W"}, max_event_bytes=2048)
    assert row["agent_id"] == "W" and row["parent_agent_id"] == "lead"
    assert len(log._json_bytes(row)) <= 2048
