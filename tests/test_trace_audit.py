"""The history is an independent evidence check, including negative outcomes."""
import json

import pytest

from hooks import decision_trace as log
from hooks import trace_audit as audit


def emit(root, kind, *, actor="lead", links=(), **kw):
    values = dict(agent_id=actor, run_id="run", decision_id="D1", event_type=kind,
                  summary="Account for workload and runtime", rationale="Required by the throughput objective",
                  evidence_refs=["report.json"], related_event_ids=list(links))
    return log.record(root, **(values | kw))["event_id"]


def complete(root, reviewer="checker", code=0):
    emit(root, "assessment")
    q = emit(root, "question.asked", metadata={"tool_use_id": "question"})
    r = emit(root, "user.response", links=[q], content_excerpt="Preserve duplicates")
    emit(root, "decision", links=[r])
    d = emit(root, "agent.dispatch", metadata={"child_agent_id": "worker"}, task_id="T1")
    log.archive(root, all_segments=True)
    a = emit(root, "agent.result", actor="worker", parent_agent_id="lead", links=[d], task_id="T1")
    review = emit(root, "review.result", actor=reviewer, links=[a], task_id="T1", outcome="accepted")
    emit(root, "acceptance", task_id="T1", links=[a, review], outcome="accepted")
    t = emit(root, "test.result", metadata={"tool_use_id": "tests", "check_name": "pytest", "exit_code": code},
             outcome="failed" if code else "passed")
    v = emit(root, "review.result", actor="checker", outcome="accepted")
    emit(root, "acceptance", links=[t, v], outcome="accepted")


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
