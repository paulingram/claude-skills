"""Exercise real intake, receipt, task, idle and final review boundaries."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys

import pytest

from hooks import platform_evidence as platform
from hooks import review_evidence_schema as schema
from hooks import run_continuity
from tests.helpers.hook_runner import allowed, blocked, run_hook
from tests.helpers.module_loader import load_module
from tests.test_engineering_review_contract import (
    ROOT, _fresh_git_run, _task_evidence, _write_task, engineering,
)

SOURCE = ".agents/skills/bauplan/SKILL.md"
OBJECTIVE = {"id": "DATA-1", "criterion": "Publish a valid model", "platform": "Bauplan",
             "runtime_version": "SDK 1.0.0", "task_ids": ["T-1"]}


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")


def intake(root, *items):
    write(root / ".architect-team/intake-state.json",
          {"status": "active", "engineering_objectives": list(items)})


def command(root, verb, *args, expected=0):
    result = subprocess.run([sys.executable, str(ROOT / "hooks/platform_evidence.py"),
                             verb, "--workspace", str(root), *args], cwd=root, text=True,
                            capture_output=True, timeout=10)
    assert result.returncode == expected, result.stdout + result.stderr
    return result.stdout


def project(root, with_skill=True):
    if with_skill:
        write(root / SOURCE, "---\nname: bauplan\n---\nDeclare dependencies for remote execution.\n")
        write(root / "AGENTS.md", f"For Bauplan model work read {SOURCE} before design.")
        write(root / "bauplan_project.yml", "project: fixture")
    _fresh_git_run(root)


def engineer(root, review, revision, source=SOURCE):
    review["intake_revision"] = revision
    review["objectives"][0].update(id="DATA-1", criterion=OBJECTIVE["criterion"])
    context = review["platform"]["contexts"][0]
    context.update(platform="Bauplan", execution_surface="Remote model", version="SDK 1.0.0",
                   skill_status="used", skill_note="Project mandates this catalog entry")
    context["sources"][0].update(reference="bauplan --help", compatibility="Installed SDK")
    for actor in review["producers"] + [review["reviewer"]]:
        content, receipt = platform.read_skill(root, source, actor)
        assert "Declare dependencies" in content
    context["skills"] = [{"name": "bauplan", "source": source, "read_evidence": receipt}]
    return context


def test_receipts_bind_agent_skill_bytes_and_real_hook_decisions(tmp_path):
    project(tmp_path)
    intake(tmp_path, OBJECTIVE)
    bound = json.loads(command(tmp_path, "bind"))
    assert bound["skills"][0]["required"]
    assert json.loads(command(tmp_path, "status")) == bound
    evidence = _task_evidence(tmp_path)
    review = evidence["independent_review"]["engineering_review"]
    review["intake_revision"] = bound["revision"]
    review["objectives"][0].update(id="DATA-1", criterion=OBJECTIVE["criterion"])
    context = review["platform"]["contexts"][0]
    context.update(platform="Bauplan", version="SDK 1.0.0", skill_status="unavailable")
    payloads = [("review-gate-task.py", {"tool_name": "TaskUpdate",
                                         "tool_input": {"taskId": "T-1", "status": "completed"}}),
                ("teammate-idle-check.py", {"subagent_name": "backend-test"})]
    _write_task(tmp_path, evidence)
    for script, payload in payloads:
        assert blocked(run_hook(ROOT / "hooks" / script, tmp_path, payload))
    text = command(tmp_path, "read", "--source", SOURCE, "--agent-id", review["reviewer"])
    assert "Declare dependencies" in text
    receipt = json.loads(text.splitlines()[-1])["read_evidence"]
    context.update(skill_status="used", skills=[{"name": "bauplan", "source": SOURCE,
                                               "read_evidence": receipt}])
    # A reviewer's read cannot stand in for the producer's read.
    assert any("backend-test" in g for g in schema.validate_evidence(evidence, workspace=tmp_path))
    command(tmp_path, "read", "--source", SOURCE, "--agent-id", "backend-test")
    _write_task(tmp_path, evidence)
    for script, payload in payloads:
        assert allowed(run_hook(ROOT / "hooks" / script, tmp_path, payload))
    write(tmp_path / SOURCE, "Updated SKILL.md with changed dependency rules")
    assert any("skill changed" in g for g in schema.validate_evidence(evidence, workspace=tmp_path))
    command(tmp_path, "bind", expected=2)
    fresh = json.loads(command(tmp_path, "bind", "--reason", "User supplied revised runtime rules"))
    assert fresh["revision"] != bound["revision"]
    assert any("intake_revision" in g for g in schema.validate_evidence(evidence, workspace=tmp_path))
    review["intake_revision"] = fresh["revision"]
    assert any("receipt" in g for g in schema.validate_evidence(evidence, workspace=tmp_path))


def test_external_catalog_and_integrated_objective_coverage(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    src = tmp_path / "external" / "bauplan" / "SKILL.md"
    write(src, "Declare dependencies remotely.")
    monkeypatch.setenv("CT6_PLATFORM_SKILL_ROOTS", str(src.parent.parent))
    project(root, with_skill=False)
    other = {"id": "TWO", "criterion": "Check unrelated Linux service", "task_ids": ["T-2"]}
    intake(root, {**OBJECTIVE, "skill_sources": [str(src)]}, other)
    evidence = _task_evidence(root)
    assert any("bind" in g for g in schema.validate_evidence(evidence, workspace=root))
    bound = platform.bind(root)
    review = evidence["independent_review"]["engineering_review"]
    ctx = engineer(root, review, bound["revision"], str(src))
    assert schema.validate_evidence(evidence, workspace=root) == []
    assert any("TWO" in g for g in schema.validate_engineering_review(review, workspace=root))
    review["objectives"].append({"id": "TWO", "criterion": other["criterion"],
                                  "verdict": "pass", "evidence": ["Linux integration output"]})
    assert schema.validate_engineering_review(review, workspace=root) == []
    ctx["version"] = "SDK 0.9.0"
    assert any("version differs" in g for g in schema.validate_engineering_review(review, workspace=root))
    ctx["version"] = "SDK 1.0.0"
    intake(root, OBJECTIVE)
    assert any("intake has changed" in g for g in schema.validate_engineering_review(review, workspace=root))


def test_native_references_require_current_reads_by_both_actors(tmp_path, monkeypatch):
    monkeypatch.setenv("CT6_TRACE_DISABLED", "1")
    project(tmp_path)
    intake(tmp_path, OBJECTIVE)
    review = engineering(tmp_path)
    ctx = engineer(tmp_path, review, platform.bind(tmp_path)["revision"])
    ref = "references/remote.md"
    guide = (tmp_path / SOURCE).parent / ref
    write(guide, "Declare dependencies on the model.")
    ctx["skills"][0]["references"] = [ref]
    for actor in ("backend-test", "reviewer-1"):
        assert any("receipt" in g for g in schema.validate_engineering_review(review, workspace=tmp_path))
        out = command(tmp_path, "read", "--source", SOURCE, "--agent-id", actor, "--reference", ref)
        assert "Declare dependencies on the model" in out
    assert schema.validate_engineering_review(review, workspace=tmp_path) == []
    write(guide, "Changed platform requirements")
    del ctx["skills"][0]["references"]
    assert any("receipt" in g for g in schema.validate_engineering_review(review, workspace=tmp_path))
    command(tmp_path, "read", "--source", SOURCE, "--agent-id", "reviewer-1",
            "--reference", "references/../SKILL.md", expected=2)


@pytest.mark.parametrize("stamp", ["1990-01-01T00:00:00Z", "2099-01-01T00:00:00Z"])
def test_source_check_must_belong_to_run(tmp_path, stamp):
    project(tmp_path, with_skill=False)
    review = engineering(tmp_path)
    review["platform"]["contexts"][0]["sources"][0]["checked_at"] = stamp
    assert any("during the current run" in g for g in schema.validate_engineering_review(review, workspace=tmp_path))


@pytest.mark.parametrize("criterion", [
    "Demonstrate a 2x speed improvement on the same workload",
    "Optimize execution speed by 2x",
    "Reduce runtime by 2×",
    "Achieve faster query performance",
])
def test_declared_performance_goal_cannot_pass_unmeasured_even_without_intake(tmp_path, criterion):
    project(tmp_path, with_skill=False)
    review = engineering(tmp_path)
    review["objectives"][0]["criterion"] = criterion
    review["performance"].update(status="unmeasured", evidence=["No measurements were made"])
    assert any("measured evidence" in g for g in schema.validate_engineering_review(review, workspace=tmp_path))


@pytest.mark.parametrize("change,expected", [
    ({}, True),
    ({"candidate": 51}, False),
    ({"direction": "higher"}, False),
    ({"candidate": -1}, False),
    ({"baseline": True}, False),
    ({"exit_code": 1}, False),
    ({"correctness_passed": False}, False),
    ({"artifacts": []}, False),
    ({"baseline_sha": "0" * 40}, False),
    ({"workload": ""}, False),
    ({"revision": "old"}, False),
    ({"criterion": "Achieve faster query performance", "candidate": 200}, False),
    ({"criterion": "Achieve faster query performance", "candidate": 100}, False),
    ({"criterion": "Reduce runtime by 2x", "candidate": 51}, False),
    ({"criterion": "Optimize execution speed by 2x", "candidate": 51}, False),
    ({"direction": "higher", "candidate": 210}, False),
    ({"direction": "higher", "metric": "throughput", "candidate": 210}, True),
])
def test_comparable_bound_benchmark(tmp_path, change, expected):
    project(tmp_path, with_skill=False)
    change = dict(change)
    objective = {"id": "TIME", "criterion": "Finish the representative job", "min_speedup": 2}
    if "criterion" in change:
        objective = {"id": "TIME", "criterion": change.pop("criterion")}
    intake(tmp_path, objective)
    bound = platform.bind(tmp_path)
    evidence = _task_evidence(tmp_path)
    review = evidence["independent_review"]["engineering_review"]
    review["producers"].append("lead-1")
    review["intake_revision"] = bound["revision"]
    review["objectives"][0].update(id="TIME", criterion=objective["criterion"])
    assert any("measured evidence" in g for g in schema.validate_engineering_review(review, workspace=tmp_path))
    path = ".architect-team/benchmarks/sample.json"
    artifact = tmp_path / path
    write(artifact, {
        "revision": bound["revision"], "baseline_sha": run_continuity.read_marker(tmp_path)["baseline_sha"],
        "artifacts": review["artifacts"], "objective_id": "TIME", "metric": "elapsed",
        "unit": "seconds", "workload": "same 5M event fixture", "environment": "same worker",
        "command": "python compare.py", "correctness_check": "row/duplicate and null parity",
        "correctness_passed": True, "exit_code": 0, "direction": "lower",
        "baseline": 100, "candidate": 50, **change,
    })
    link = {"path": path, "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest()}
    review["performance"].update(status="measured", benchmarks=[link], evidence=[path])
    audit = load_module(ROOT / "hooks/pipeline-completion-audit.py", "measured_engineering_master")
    state = tmp_path / ".architect-team"
    write(state / "master-review/audit-1.json", {"overall": "pass", "engineering_review": review})
    assert (not schema.validate_evidence(evidence, workspace=tmp_path)) == expected
    assert (not audit._audit_master_review(state, final=True)) == expected
    if expected:
        (state / "intake-state.json").unlink()
        assert any("bound intake-state.json" in g for g in audit._audit_master_review(state, final=True))
        assert any("bound intake-state.json" in g for g in schema.validate_evidence(evidence, workspace=tmp_path))
        intake(tmp_path, objective)
        write(artifact, {"candidate": 5})
        assert any("benchmark bytes" in g for g in schema.validate_engineering_review(review, workspace=tmp_path))


def test_runtime_version_check_needs_no_benchmark(tmp_path):
    project(tmp_path, with_skill=False)
    review = engineering(tmp_path)
    review["objectives"][0]["criterion"] = "Verify the runtime version and retain all rows"
    assert schema.validate_engineering_review(review, workspace=tmp_path) == []


def test_case_variation_cannot_turn_a_producer_into_a_reviewer(tmp_path):
    project(tmp_path, with_skill=False)
    review = engineering(tmp_path, reviewer=" BACKEND-test ")
    assert any("producer" in g for g in schema.validate_engineering_review(review, workspace=tmp_path))


@pytest.mark.parametrize("field", ["engineering_inventory", "engineering_review_contract"])
def test_bound_run_cannot_lose_its_platform_contract(tmp_path, field):
    project(tmp_path)
    intake(tmp_path, OBJECTIVE)
    evidence = _task_evidence(tmp_path)
    review = evidence["independent_review"]["engineering_review"]
    engineer(tmp_path, review, platform.bind(tmp_path)["revision"])
    marker = run_continuity.read_marker(tmp_path)
    del marker[field]
    write(tmp_path / ".architect-team/active-run.json", marker)
    assert any("bound engineering" in g for g in schema.validate_evidence(evidence, workspace=tmp_path))


def test_newly_supplied_project_skill_invalidates_unavailable_claim(tmp_path):
    project(tmp_path, with_skill=False)
    intake(tmp_path, OBJECTIVE)
    review = engineering(tmp_path)
    review["objectives"][0].update(id=OBJECTIVE["id"], criterion=OBJECTIVE["criterion"])
    review["intake_revision"] = platform.bind(tmp_path)["revision"]
    ctx = review["platform"]["contexts"][0]
    ctx.update(platform="Bauplan", version="SDK 1.0.0", skill_status="unavailable")
    assert not schema.validate_engineering_review(review, workspace=tmp_path)
    source = "project-tools/platform-guide/SKILL.md"
    write(tmp_path / "CLAUDE.md", f"Use {source} for remote model changes.")
    write(tmp_path / source, "---\nname: 'bauplan'\n---\nDeclare dependencies remotely.")
    assert any("bind again" in g for g in schema.validate_engineering_review(review, workspace=tmp_path))
    new = platform.bind(tmp_path, "User supplied platform guide")
    assert new["skills"][0]["required"] and new["skills"][0]["name"] == "bauplan"
    engineer(tmp_path, review, new["revision"], source)
    assert not schema.validate_engineering_review(review, workspace=tmp_path)


@pytest.mark.parametrize("field,value", [("reference", "n/a"), ("compatibility", "unverified")])
def test_placeholder_source_is_not_current_guidance(tmp_path, field, value):
    project(tmp_path, with_skill=False)
    review = engineering(tmp_path)
    review["platform"]["contexts"][0]["sources"][0][field] = value
    assert any(field in g for g in schema.validate_engineering_review(review, workspace=tmp_path))
