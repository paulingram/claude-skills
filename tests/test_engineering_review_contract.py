"""Platform/engineering review contract: current artifacts, independent verdicts.

The checks exercise evidence semantics and the real hook/board boundaries;
legacy fixtures deliberately keep an unversioned active-run marker.
"""
from __future__ import annotations

import copy
import hashlib
import json
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from hooks import review_evidence_schema as schema
from hooks import run_continuity as continuity
from tests.helpers.module_loader import load_module
from tests.helpers.hook_runner import run_hook, blocked, allowed, hook_text
from tests.test_review_gate_task import _valid_evidence


ROOT = Path(__file__).resolve().parents[1]


def _artifact(root: Path, name: str = "src/x.py") -> dict:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("def value():\n    return 42\n", encoding="utf-8")
    return {"path": name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def engineering(root: Path, reviewer: str = "reviewer-1", producer: str = "backend-test") -> dict:
    return {
        "version": 1,
        "reviewer": reviewer,
        "producers": [producer],
        "artifacts": [_artifact(root)],
        "objectives": [{"criterion": "Return the requested integer", "verdict": "pass", "evidence": ["src/x.py:1-2", "checks/task.txt"]}],
        "quality": {"verdict": "pass", "evidence": ["No hidden writes; errors propagate; checks/task.txt"]},
        "platform": {
            "verdict": "pass",
            "evidence": ["Uses documented Python return semantics in the configured runtime"],
            "contexts": [{
                "platform": "Linux",
                "execution_surface": "Python CLI process",
                "version": "Python 3.11",
                "version_evidence": ["python --version: Python 3.11.9"],
                "skill_status": "not-applicable",
                "skills": [],
                "skill_note": "Inspected the supplied skill catalog; no platform-specific Python skill is available",
                "sources": [{"reference": "https://docs.python.org/3.11/reference/simple_stmts.html", "checked_at": datetime.now(timezone.utc).isoformat(), "compatibility": "The configured Python 3.11 runtime supports return"}],
                "constraints": ["Must run in the installed Python environment"],
                "deviations": [],
            }],
        },
        "performance": {"status": "not-applicable", "evidence": ["No speedup is requested or claimed"], "quality_preserved": True},
    }


def _fresh(root: Path) -> dict:
    return continuity.engage_marker(root, "architect-team-pipeline", "lead-1")


def _fresh_git_run(root: Path) -> dict:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "--allow-empty", "-qm", "baseline"], cwd=root, check=True)
    return _fresh(root)


def _task_evidence(root: Path) -> dict:
    evidence = _valid_evidence("T-1")
    evidence["independent_review"]["reviewer"] = "reviewer-1"
    evidence["independent_review"]["engineering_review"] = engineering(root)
    return evidence


def _write_task(root: Path, evidence: dict) -> None:
    state = root / ".architect-team"
    (state / "reviews").mkdir(parents=True, exist_ok=True)
    (state / "teammates").mkdir(parents=True, exist_ok=True)
    (state / "reviews/T-1.json").write_text(json.dumps(evidence), encoding="utf-8")
    (state / "teammates/backend-test.json").write_text(json.dumps({"teammate": "backend-test", "expected_review_evidence": ["T-1"]}), encoding="utf-8")


def test_fresh_contract_and_legacy_resume(tmp_path):
    assert _fresh(tmp_path)["engineering_review_contract"] == 1
    marker = continuity.read_marker(tmp_path)
    marker.pop("engineering_review_contract")
    continuity.marker_path(tmp_path).write_text(json.dumps(marker), encoding="utf-8")
    assert "engineering_review_contract" not in _fresh(tmp_path)
    continuity.mark_complete(tmp_path)
    assert _fresh(tmp_path)["engineering_review_contract"] == 1


def test_new_run_requires_engineering_evidence_legacy_does_not(tmp_path):
    evidence = _valid_evidence("T-1")
    assert schema.validate_evidence(evidence, workspace=tmp_path) == []
    _fresh(tmp_path)
    assert any("engineering_review" in gap for gap in schema.validate_evidence(evidence, workspace=tmp_path))
    assert schema.validate_evidence(_task_evidence(tmp_path), workspace=tmp_path) == []


@pytest.mark.parametrize("version", [None, True, 0, 2, "1", [], {}])
def test_invalid_contract_never_downgrades(tmp_path, version):
    _fresh(tmp_path)
    continuity.update_marker(tmp_path, engineering_review_contract=version)
    gaps = schema.validate_evidence(_task_evidence(tmp_path), workspace=tmp_path)
    assert any("engineering_review_contract" in gap for gap in gaps)


@pytest.mark.parametrize("mutation, fragment", [
    (lambda r: r.pop("platform"), "platform"),
    (lambda r: r["platform"].update(contexts=[]), "contexts"),
    (lambda r: r["platform"].update(verdict="n/a"), "platform"),
    (lambda r: r["quality"].update(verdict="unknown"), "quality"),
    (lambda r: r["quality"].update(evidence=[]), "quality"),
    (lambda r: r.update(objectives=[]), "objectives"),
    (lambda r: r["objectives"][0].update(verdict="fail"), "objectives"),
    (lambda r: r["performance"].update(quality_preserved=False), "quality_preserved"),
    (lambda r: r["performance"].update(status="pass"), "performance"),
    (lambda r: r["platform"]["contexts"][0].update(version_evidence=[]), "version_evidence"),
    (lambda r: r["platform"]["contexts"][0].update(sources=[]), "sources"),
    (lambda r: r["platform"]["contexts"][0]["sources"][0].update(compatibility=""), "compatibility"),
    (lambda r: r["platform"]["contexts"][0].update(skill_status="used"), "skills"),
    (lambda r: r["platform"]["contexts"][0].update(skill_note=""), "skill_note"),
    (lambda r: r.update(producers=["reviewer-1"]), "producer"),
    (lambda r: r.update(reviewer="backend-test"), "reviewer"),
    (lambda r: r.update(version=True), "version"),
    (lambda r: r.update(platform=[]), "platform"),
])
def test_invalid_dimensions_are_rejected_even_without_marker(tmp_path, mutation, fragment):
    evidence = _task_evidence(tmp_path)
    mutation(evidence["independent_review"]["engineering_review"])
    assert any(fragment in gap for gap in schema.validate_evidence(evidence, workspace=tmp_path))


def test_used_skill_requires_read_evidence(tmp_path):
    evidence = _task_evidence(tmp_path)
    context = evidence["independent_review"]["engineering_review"]["platform"]["contexts"][0]
    context.update(skill_status="used", skills=[{"name": "bauplan-data-pipeline", "source": "provided skill", "read_evidence": "tool-call 12"}])
    assert schema.validate_evidence(evidence, workspace=tmp_path) == []
    context["skills"][0]["read_evidence"] = ""
    assert any("read_evidence" in gap for gap in schema.validate_evidence(evidence, workspace=tmp_path))


def test_binding_is_current_and_covers_all_changed_files(tmp_path):
    evidence = _task_evidence(tmp_path)
    (tmp_path / "src/x.py").write_text("return 'changed'\n", encoding="utf-8")
    assert any("stale" in gap for gap in schema.validate_evidence(evidence, workspace=tmp_path))
    evidence = _task_evidence(tmp_path)
    evidence["files_changed"].append("src/lead_change.py")
    assert any("src/lead_change.py" in gap for gap in schema.validate_evidence(evidence, workspace=tmp_path))


def test_deleted_artifact_binding(tmp_path):
    evidence = _task_evidence(tmp_path)
    evidence["files_changed"].append("src/removed.py")
    evidence["independent_review"]["engineering_review"]["artifacts"].append({"path": "src/removed.py", "deleted": True})
    assert schema.validate_evidence(evidence, workspace=tmp_path) == []
    (tmp_path / "src/removed.py").write_text("still here", encoding="utf-8")
    assert any("deleted" in gap for gap in schema.validate_evidence(evidence, workspace=tmp_path))


@pytest.mark.parametrize("script,payload", [
    ("review-gate-task.py", {"tool_name": "TaskUpdate", "tool_input": {"taskId": "T-1", "status": "completed"}}),
    ("teammate-idle-check.py", {"subagent_name": "backend-test"}),
])
def test_real_task_and_idle_hooks_enforce_the_same_contract(tmp_path, script, payload):
    _fresh(tmp_path)
    _write_task(tmp_path, _valid_evidence("T-1"))
    result = run_hook(ROOT / "hooks" / script, tmp_path, payload)
    assert blocked(result), hook_text(result)
    _write_task(tmp_path, _task_evidence(tmp_path))
    result = run_hook(ROOT / "hooks" / script, tmp_path, payload)
    assert allowed(result), hook_text(result)


def test_master_final_requires_evidence_but_early_phase_does_not(tmp_path):
    audit = load_module(ROOT / "hooks/pipeline-completion-audit.py", "engineering_audit")
    _fresh(tmp_path)
    assert audit._audit_master_review(tmp_path / ".architect-team") == []
    assert audit._audit_master_review(tmp_path / ".architect-team", final=True)


@pytest.mark.parametrize("phase", ["Phase 7", "Phase B8", "Phase M7", "Phase D8", "Phase U9", "Phase P9"])
def test_all_pipeline_final_phases_require_master_evidence(tmp_path, phase):
    audit = load_module(ROOT / "hooks/pipeline-completion-audit.py", "engineering_final_phases")
    _fresh(tmp_path)
    continuity.update_marker(tmp_path, phase=phase)
    assert audit._audit_master_review(tmp_path / ".architect-team")


def test_master_reviews_lead_changes_from_actual_baseline(tmp_path):
    audit = load_module(ROOT / "hooks/pipeline-completion-audit.py", "engineering_master")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    _artifact(tmp_path)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "baseline"], cwd=tmp_path, check=True)
    baseline = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    _fresh(tmp_path)
    state = tmp_path / ".architect-team"
    (state / "intake-state.json").write_text(json.dumps({"baseline_sha": baseline}), encoding="utf-8")
    review = engineering(tmp_path, producer="lead-1")
    (tmp_path / "src/x.py").write_text("def value():\n    return 43\n", encoding="utf-8")
    review["artifacts"][0]["sha256"] = hashlib.sha256((tmp_path / "src/x.py").read_bytes()).hexdigest()
    (state / "master-review").mkdir()
    target = state / "master-review/audit-1.json"
    target.write_text(json.dumps({"overall": "pass", "engineering_review": review}), encoding="utf-8")
    assert audit._audit_master_review(state, final=True) == []
    (tmp_path / "src/lead_change.py").write_text("value = 99\n", encoding="utf-8")
    assert any("src/lead_change.py" in gap for gap in audit._audit_master_review(state, final=True))


def _result(root, count=3):
    verdicts = [{"status": "ok", "deficiencies": [], "engineering_review": engineering(root, reviewer=f"reviewer-{i}", producer="lead-1")} for i in range(count)]
    history = [{"round": 1, "reviewers_returned": count, "ok": count, "deficiencies": 0}]
    return {"converged": True, "history": history, "verdicts": verdicts, "record": {"reviewers": count, "history": history, "converged": True, "verdicts": verdicts}}


def test_master_convergence_requires_individual_current_reviews(tmp_path):
    recorder = load_module(ROOT / "scripts/converge/record.py", "engineering_converge")
    _fresh_git_run(tmp_path)
    recorder.declare(tmp_path, "master-review", "MASTER REVIEW COMPLETE", 3)
    result = _result(tmp_path)
    missing = copy.deepcopy(result)
    missing.pop("verdicts")
    missing["record"].pop("verdicts")
    assert not recorder.record(tmp_path, "master-review", missing)["satisfied"]
    assert recorder.record(tmp_path, "master-review", result)["satisfied"]
    duplicate = copy.deepcopy(result)
    duplicate["verdicts"][1] = duplicate["verdicts"][0]
    assert not recorder.record(tmp_path, "master-review", duplicate)["satisfied"]
    assert not recorder.status(tmp_path)[0]["satisfied"], "failed re-review must invalidate the prior green"


def test_completed_run_cannot_claim_an_early_phase_to_skip_master(tmp_path):
    _fresh(tmp_path)
    continuity.update_marker(tmp_path, phase="Phase 1")
    result = subprocess.run([sys.executable, str(ROOT / "hooks/run_continuity.py"), "--mark-complete"],
                            cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode != 0
    assert continuity.read_marker(tmp_path)["status"] == "active"


def test_legacy_master_convergence_remains_valid(tmp_path):
    recorder = load_module(ROOT / "scripts/converge/record.py", "engineering_legacy_converge")
    recorder.declare(tmp_path, "master-review", "MASTER REVIEW COMPLETE", 3)
    result = {"converged": True, "history": [{"reviewers_returned": 3, "ok": 3}], "record": {"reviewers": 3}}
    assert recorder.record(tmp_path, "master-review", result)["satisfied"]


def test_stop_rechecks_recorded_artifacts_and_individual_verdicts(tmp_path):
    recorder = load_module(ROOT / "scripts/converge/record.py", "engineering_stop_converge")
    audit = load_module(ROOT / "hooks/pipeline-completion-audit.py", "engineering_stop_audit")
    _fresh_git_run(tmp_path)
    recorder.declare(tmp_path, "master-review", "MASTER REVIEW COMPLETE", 3)
    assert recorder.record(tmp_path, "master-review", _result(tmp_path))["satisfied"]
    assert audit._audit_declared_gates(tmp_path / ".architect-team") == []
    (tmp_path / "src/x.py").write_text("later_change = True\n", encoding="utf-8")
    assert any("stale review" in gap for gap in audit._audit_declared_gates(tmp_path / ".architect-team"))


@pytest.mark.parametrize("bad", [None, True, [], "pass", 7])
def test_malformed_engineering_review_fails_closed(tmp_path, bad):
    evidence = _task_evidence(tmp_path)
    evidence["independent_review"]["engineering_review"] = bad
    assert schema.validate_evidence(evidence, workspace=tmp_path)


def test_artifact_cannot_escape_workspace(tmp_path):
    evidence = _task_evidence(tmp_path)
    evidence["independent_review"]["engineering_review"]["artifacts"][0]["path"] = "../outside.py"
    assert any("workspace-relative" in gap for gap in schema.validate_evidence(evidence, workspace=tmp_path))


def test_unknown_platform_version_is_not_a_verified_context(tmp_path):
    evidence = _task_evidence(tmp_path)
    evidence["independent_review"]["engineering_review"]["platform"]["contexts"][0]["version"] = "unknown"
    assert any("actual runtime" in gap for gap in schema.validate_evidence(evidence, workspace=tmp_path))


def test_review_gate_traces_both_rejected_and_accepted_results(tmp_path):
    from hooks.decision_trace import read_events

    _fresh(tmp_path)
    _write_task(tmp_path, _valid_evidence("T-1"))
    payload = {"tool_name": "TaskUpdate", "tool_input": {"taskId": "T-1", "status": "completed"}}
    assert blocked(run_hook(ROOT / "hooks/review-gate-task.py", tmp_path, payload))
    _write_task(tmp_path, _task_evidence(tmp_path))
    assert allowed(run_hook(ROOT / "hooks/review-gate-task.py", tmp_path, payload))
    reviews = [event for event in read_events(tmp_path) if event["event_type"] == "review.result"]
    assert [event["outcome"] for event in reviews] == ["rejected", "accepted"]
    assert "engineering_review" in reviews[0]["rationale"]
    assert reviews[-1]["agent_id"] == "reviewer-1"


def test_trace_failure_cannot_change_master_review_decision(tmp_path, monkeypatch, capsys):
    from hooks import decision_trace

    def unavailable(*args, **kwargs):
        raise OSError("trace storage unavailable")

    monkeypatch.setattr(decision_trace, "best_effort_record", unavailable)
    audit = load_module(ROOT / "hooks/pipeline-completion-audit.py", "engineering_trace_failure")
    _fresh(tmp_path)
    assert audit._audit_master_review(tmp_path / ".architect-team", final=True)
    schema.record_review_outcome(tmp_path, accepted=True, summary="Accepted before tracing")
    warning = capsys.readouterr().err
    assert "trace_unavailable" in warning
    assert "trace storage unavailable" not in warning


def _workflow_result(tmp_path, arguments, replies):
    if not shutil.which("node"):
        pytest.skip("needs Node to execute the shared convergence workflow")
    runner = tmp_path / "workflow-runner.cjs"
    runner.write_text(
        "const fs = require('node:fs');\n"
        "const input = JSON.parse(fs.readFileSync(0, 'utf8'));\n"
        "const source = fs.readFileSync(process.argv[2], 'utf8').replace('export const meta =', 'const meta =');\n"
        "const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;\n"
        "let next = 0;\n"
        "new AsyncFunction('args', 'agent', 'parallel', 'log', source)(\n"
        "  input.args, async () => input.replies[next++],\n"
        "  async tasks => Promise.all(tasks.map(task => task())), () => {}\n"
        ").then(result => process.stdout.write(JSON.stringify(result)))\n"
        ".catch(error => { console.error(error); process.exit(1); });\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        ["node", str(runner), str(ROOT / "workflows/ct6-converge.js")],
        input=json.dumps({"args": arguments, "replies": replies}),
        text=True, capture_output=True, check=True,
    )
    return json.loads(result.stdout)


def test_workflow_and_trace_preserve_rejected_and_accepted_review_rounds(tmp_path):
    from hooks.decision_trace import read_events

    rejected = {"status": "deficient", "deficiencies": [{"where": "src/x.py", "what": "Handle missing input", "evidence": "case 3 failed"}]}
    fixed = {"changed": ["src/x.py"], "notes": "Added input validation"}
    accepted = {"status": "ok", "deficiencies": []}
    result = _workflow_result(tmp_path, {"reviewers": 1, "maxRounds": 2}, [rejected, fixed, accepted])
    assert result["converged"] is True
    assert result["history"][0]["verdicts"] == [rejected]
    assert result["history"][0]["feedback"] == rejected["deficiencies"]
    assert result["history"][0]["fix_result"] == fixed
    assert result["history"][1]["verdicts"] == [accepted]
    recorder = load_module(ROOT / "scripts/converge/record.py", "engineering_trace_rounds")
    recorder.declare(tmp_path, "codebase-map", "MAP COMPLETE", 1)
    assert recorder.record(tmp_path, "codebase-map", result)["satisfied"]
    all_events = read_events(tmp_path)
    assert [event["event_type"] for event in all_events] == [
        "review.result", "agent.feedback", "agent.result", "review.result", "agent.feedback", "review.result",
    ]
    events = [event for event in all_events if event["event_type"] == "review.result"]
    assert [event["outcome"] for event in events] == ["rejected", "accepted", "accepted"]
    assert "Handle missing input" in events[0]["content_excerpt"]
    assert all(event["evidence_refs"] for event in events)
    observations = [event for event in all_events if event["event_type"] in {"agent.feedback", "agent.result"}]
    assert [event["event_type"] for event in observations] == ["agent.feedback", "agent.result", "agent.feedback"]
    assert "Handle missing input" in observations[0]["content_excerpt"]
    assert "Added input validation" in observations[1]["content_excerpt"]
    assert all(event["outcome"] == "observed" and event["evidence_refs"] for event in observations)
    assert all(event["metadata"]["source"] == "convergence-history" for event in observations)
    assert all(event["metadata"]["agent_identity"] == "unknown" for event in observations)


@pytest.mark.parametrize("failure", ["missing", "self-review", "duplicate"])
def test_workflow_cannot_converge_on_missing_or_nonindependent_dimensions(tmp_path, failure):
    review = engineering(tmp_path, producer="lead-1")
    if failure == "self-review":
        review["reviewer"] = "lead-1"
    verdict = {"status": "ok", "deficiencies": [], "engineering_review": review}
    if failure == "missing":
        verdict.pop("engineering_review")
    count = 2 if failure == "duplicate" else 1
    result = _workflow_result(tmp_path, {"reviewers": count, "maxRounds": 1, "engineeringReviewContract": 1},
                              [verdict for _ in range(count)] + [{"changed": []}])
    assert result["converged"] is False
    assert result["history"][0]["feedback"]


def test_master_convergence_requires_complete_integrated_scope(tmp_path):
    recorder = load_module(ROOT / "scripts/converge/record.py", "engineering_full_scope")
    audit = load_module(ROOT / "hooks/pipeline-completion-audit.py", "engineering_full_scope_audit")
    _fresh_git_run(tmp_path)
    recorder.declare(tmp_path, "master-review", "MASTER REVIEW COMPLETE", 3)
    result = _result(tmp_path)
    assert recorder.record(tmp_path, "master-review", result)["satisfied"]
    added = _artifact(tmp_path, "src/lead_added.py")
    assert any("src/lead_added.py" in gap for gap in audit._audit_declared_gates(tmp_path / ".architect-team"))
    summary = recorder.record(tmp_path, "master-review", result)
    assert not summary["satisfied"]
    assert any("src/lead_added.py" in gap for gap in summary["reasons"])
    for verdict in result["verdicts"]:
        verdict["engineering_review"]["artifacts"].append(added)
    assert recorder.record(tmp_path, "master-review", result)["satisfied"]
    assert audit._audit_declared_gates(tmp_path / ".architect-team") == []


def test_master_convergence_cannot_invent_a_missing_baseline(tmp_path):
    recorder = load_module(ROOT / "scripts/converge/record.py", "engineering_missing_baseline")
    _fresh(tmp_path)
    recorder.declare(tmp_path, "master-review", "MASTER REVIEW COMPLETE", 3)
    summary = recorder.record(tmp_path, "master-review", _result(tmp_path))
    assert not summary["satisfied"]
    assert any("baseline" in gap for gap in summary["reasons"])


def test_generic_optional_review_has_same_record_and_stop_rules(tmp_path):
    recorder = load_module(ROOT / "scripts/converge/record.py", "engineering_generic_record")
    audit = load_module(ROOT / "hooks/pipeline-completion-audit.py", "engineering_generic_audit")
    recorder.declare(tmp_path, "codebase-map", "MAP COMPLETE", 3)
    assert recorder.record(tmp_path, "codebase-map", _result(tmp_path))["satisfied"]
    assert audit._audit_declared_gates(tmp_path / ".architect-team") == []


@pytest.mark.parametrize("content", ["not JSON", "[]", '{"schema":"unexpected"}', '{"schema":"ct6-converge/v1","kind":"codebase-map","converged":true}'])
def test_required_master_record_must_remain_readable_and_match_gate(tmp_path, content):
    recorder = load_module(ROOT / "scripts/converge/record.py", "engineering_corrupt_record")
    audit = load_module(ROOT / "hooks/pipeline-completion-audit.py", "engineering_corrupt_audit")
    _fresh_git_run(tmp_path)
    recorder.declare(tmp_path, "master-review", "MASTER REVIEW COMPLETE", 3)
    summary = recorder.record(tmp_path, "master-review", _result(tmp_path))
    assert summary["satisfied"]
    Path(summary["record_path"]).write_text(content, encoding="utf-8")
    assert audit._audit_declared_gates(tmp_path / ".architect-team")


def test_master_cannot_substitute_generic_evidence_file(tmp_path):
    recorder = load_module(ROOT / "scripts/converge/record.py", "engineering_wrong_evidence")
    audit = load_module(ROOT / "hooks/pipeline-completion-audit.py", "engineering_wrong_evidence_audit")
    _fresh_git_run(tmp_path)
    recorder.declare(tmp_path, "master-review", "MASTER REVIEW COMPLETE", 3)
    assert recorder.record(tmp_path, "master-review", _result(tmp_path))["satisfied"]
    proof = tmp_path / "proof.txt"
    proof.write_text("assertion without review", encoding="utf-8")
    registry = tmp_path / ".architect-team/declared-gates.json"
    entries = json.loads(registry.read_text(encoding="utf-8"))
    entries[0]["evidence_path"] = str(proof)
    registry.write_text(json.dumps(entries), encoding="utf-8")
    assert audit._audit_declared_gates(tmp_path / ".architect-team")


def test_fresh_baseline_is_captured_once_before_later_commits(tmp_path):
    first = _fresh_git_run(tmp_path)
    baseline = first["baseline_sha"]
    assert baseline == subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    _artifact(tmp_path)
    subprocess.run(["git", "add", "src/x.py"], cwd=tmp_path, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-qm", "later work"], cwd=tmp_path, check=True)
    assert _fresh(tmp_path)["baseline_sha"] == baseline
    audit = load_module(ROOT / "hooks/pipeline-completion-audit.py", "engineering_baseline")
    (tmp_path / ".architect-team/intake-state.json").write_text(json.dumps({"baseline_sha": "f" * 40}), encoding="utf-8")
    assert audit._run_baseline_sha(tmp_path / ".architect-team") == baseline


def test_explicit_missing_baseline_does_not_use_later_intake_capture(tmp_path):
    assert _fresh(tmp_path)["baseline_sha"] is None
    (tmp_path / ".architect-team/intake-state.json").write_text(json.dumps({"baseline_sha": "f" * 40}), encoding="utf-8")
    audit = load_module(ROOT / "hooks/pipeline-completion-audit.py", "engineering_no_baseline_fallback")
    assert audit._run_baseline_sha(tmp_path / ".architect-team") is None


@pytest.mark.parametrize("field", ["baseline_sha", "engineering_review_contract"])
def test_cli_set_cannot_replace_engagement_policy_or_baseline(tmp_path, field):
    marker = _fresh_git_run(tmp_path)
    result = subprocess.run([sys.executable, str(ROOT / "hooks/run_continuity.py"), "--set", f"{field}=replacement"],
                            cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 1
    assert continuity.read_marker(tmp_path)[field] == marker[field]


def test_unresolvable_artifact_is_a_gap_not_a_successful_final_audit(tmp_path):
    _fresh_git_run(tmp_path)
    review = engineering(tmp_path, producer="lead-1")
    loop = tmp_path / "src/loop.py"
    try:
        loop.symlink_to("loop.py")
    except OSError:
        pytest.skip("symlink creation unavailable")
    review["artifacts"].append({"path": "src/loop.py", "sha256": "0" * 64})
    verdict_path = tmp_path / ".architect-team/master-review/audit-1.json"
    verdict_path.parent.mkdir(parents=True)
    verdict_path.write_text(json.dumps({"overall": "pass", "engineering_review": review}), encoding="utf-8")
    result = subprocess.run([sys.executable, str(ROOT / "hooks/pipeline-completion-audit.py"), "--check", "--final"],
                            cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 2
    assert "cannot verify" in result.stderr or "cannot resolve" in result.stderr


def test_final_audit_exception_never_reports_success(tmp_path, monkeypatch):
    _fresh(tmp_path)
    audit = load_module(ROOT / "hooks/pipeline-completion-audit.py", "engineering_final_exception")
    def unavailable(*args, **kwargs):
        raise RuntimeError("unreadable review state")
    monkeypatch.setattr(audit, "audit", unavailable)
    monkeypatch.chdir(tmp_path)
    assert audit.main(["--check", "--final"]) == 2


def test_completion_audit_failure_blocks_only_new_contract(tmp_path, monkeypatch):
    _fresh(tmp_path)
    def unavailable(*args, **kwargs):
        raise OSError("audit process unavailable")
    monkeypatch.setattr(continuity.subprocess, "run", unavailable)
    assert continuity._worklist_blocks_completion(tmp_path)
    marker = continuity.read_marker(tmp_path)
    marker.pop("engineering_review_contract")
    continuity.marker_path(tmp_path).write_text(json.dumps(marker), encoding="utf-8")
    assert not continuity._worklist_blocks_completion(tmp_path)
