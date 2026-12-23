"""Exercise real intake, receipt, task, idle and final review boundaries."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone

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
LATENCY = {"metric": "p95_latency", "unit": "ms", "direction": "lower", "limit": 50}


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


def test_nested_catalog_uses_provider_scope_without_following_links(tmp_path, monkeypatch):
    root = tmp_path / "work"
    root.mkdir()
    catalog = tmp_path / "linux" / "marketplace"
    source = catalog / "bauplan" / "skills" / "models" / "SKILL.md"
    write(source, "Declare dependencies remotely.")
    write(tmp_path / "ignored/SKILL.md", "Unrelated plugin")
    try:
        (catalog / "linked").symlink_to(tmp_path / "ignored", target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable")
    monkeypatch.setenv("CT6_PLATFORM_SKILL_ROOTS", str(catalog))
    project(root, with_skill=False)
    inventory = platform.inventory(root)
    assert [s["source"] for s in inventory["skills"]] == [str(source)]
    review = engineering(root)
    assert not schema.validate_engineering_review(review, workspace=root)  # Linux needs no unrelated skill.
    ctx = review["platform"]["contexts"][0]
    ctx.update(platform="Bauplan", skill_status="unavailable")
    assert any("supplied platform skill" in g for g in schema.validate_engineering_review(review, workspace=root))
    for agent in ("backend-test", "reviewer-1"):
        _, receipt = platform.read_skill(root, str(source), agent)
    ctx.update(skill_status="used", skills=[dict(name="models", source=str(source), read_evidence=receipt)])
    assert not schema.validate_engineering_review(review, workspace=root)


def test_skill_pin_cannot_be_satisfied_by_an_unrelated_execution_surface(tmp_path):
    project(tmp_path)
    source = "skills/provider-reference/SKILL.md"
    write(tmp_path / source, "Remote packaging requirements")
    intake(tmp_path, {**OBJECTIVE, "skill_sources": [source]})
    bound = platform.bind(tmp_path, "Additional guide")
    linux = engineering(tmp_path)["platform"]["contexts"][0]
    review = engineering(tmp_path)
    ctx = engineer(tmp_path, review, bound["revision"])
    review["platform"]["contexts"].append(linux)
    assert any("fit_reason" in g for g in schema.validate_engineering_review(review, workspace=tmp_path))
    ctx.update(fit_reason="Declare model dependencies in the remote runtime")
    linux.update(fit_reason="Run the orchestration CLI in the managed service process")
    for agent in ("backend-test", "reviewer-1"):
        _, receipt = platform.read_skill(tmp_path, source, agent)
    linux.update(skill_status="used", skills=[dict(name="provider-reference", source=source, read_evidence=receipt)])
    assert any("context for DATA-1" in g for g in schema.validate_engineering_review(review, workspace=tmp_path))
    ctx["skills"].append(linux["skills"].pop())
    linux.update(skill_status="not-applicable")
    assert not schema.validate_engineering_review(review, workspace=tmp_path)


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
        other = "partitioning.md"  # Some provider skills use sibling guides.
        write(guide.parent.parent / other, "Current partitioning rules")
        platform.read_skill(tmp_path, SOURCE, actor, (other,))
        platform.read_skill(tmp_path, SOURCE, actor)
    ctx["skills"][0]["references"].append(other)
    assert schema.validate_engineering_review(review, workspace=tmp_path) == []
    write(guide, "Changed platform requirements")
    assert any("receipt" in g for g in schema.validate_engineering_review(review, workspace=tmp_path))
    previous = tmp_path / ctx["skills"][0]["read_evidence"]
    original = previous.read_bytes()
    for actor in ("backend-test", "reviewer-1"):
        with pytest.raises(ValueError, match="bind with --reason"):
            platform.read_skill(tmp_path, SOURCE, actor, (ref,))
    assert previous.read_bytes() == original
    del ctx["skills"][0]["references"]
    assert any("receipt" in g for g in schema.validate_engineering_review(review, workspace=tmp_path))
    bound = platform.bind(tmp_path, "Provider changed a required guide")
    assert schema.validate_engineering_review(review, workspace=tmp_path)
    refreshed = engineering(tmp_path)
    updated = engineer(tmp_path, refreshed, bound["revision"])
    updated["skills"][0]["references"] = [ref, other]
    for actor in ("backend-test", "reviewer-1"):
        platform.read_skill(tmp_path, SOURCE, actor, (ref, other))
    assert previous.read_bytes() == original
    assert not schema.validate_engineering_review(refreshed, workspace=tmp_path)
    assert schema.validate_engineering_review(review, workspace=tmp_path)
    command(tmp_path, "read", "--source", SOURCE, "--agent-id", "reviewer-1",
            "--reference", "references/../SKILL.md", expected=2)


@pytest.mark.parametrize("name", ["SKILL.md", ".internal.md", "references/.draft.md", "../other.md",
                                  "tools/docs.md", "guide.py", "references/../notes.md"])
def test_disallow_unsupported_or_out_of_scope_guides(tmp_path, name):
    with pytest.raises(ValueError, match="skill reference"):
        platform._reference(tmp_path, name)


@pytest.mark.parametrize("stamp", ["1990-01-01T00:00:00Z", "2099-01-01T00:00:00Z"])
def test_source_check_must_belong_to_run(tmp_path, stamp):
    project(tmp_path, with_skill=False)
    review = engineering(tmp_path)
    review["platform"]["contexts"][0]["sources"][0]["checked_at"] = stamp
    assert any("during the current run" in g for g in schema.validate_engineering_review(review, workspace=tmp_path))


def test_rebinding_changed_guidance_requires_fresh_source_checks(tmp_path):
    project(tmp_path)
    intake(tmp_path, OBJECTIVE)
    original = platform.bind(tmp_path)
    prior = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    run_continuity.update_marker(tmp_path, started_at=prior)
    fresh = platform.bind(tmp_path, "Reference retired by provider")
    assert original["revision"] != fresh["revision"]
    review = engineering(tmp_path)
    ctx = engineer(tmp_path, review, fresh["revision"])
    ctx["sources"][0]["checked_at"] = prior
    assert any("during the current run" in g for g in schema.validate_engineering_review(review, workspace=tmp_path))
    ctx["sources"][0]["checked_at"] = datetime.now(timezone.utc).isoformat()
    assert not schema.validate_engineering_review(review, workspace=tmp_path)


@pytest.mark.parametrize("criterion", [
    "Demonstrate a 2x speed improvement on the same workload",
    "Optimize execution speed by 2x",
    "Reduce runtime by 2×",
    "Achieve faster query performance",
    "Reduce duration",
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
    ({"metric": "p95_latency_ms", "direction": "higher", "candidate": 210}, False),
    ({"metric": "wall-clock time (ms)", "direction": "higher", "candidate": 210}, False),
    ({"metric": "rows_per_second", "direction": "lower"}, False),
    ({"correctness_check": "TODO"}, False),
    ({"criterion": "Halve runtime", "candidate": 51}, False),
    ({"criterion": "Double throughput", "candidate": 49}, False),
    ({"criterion": "Increase throughput by 2x", "candidate": 49}, False),
    ({"criterion": "Halve latency", "metric": "throughput", "direction": "higher", "candidate": 200}, False),
    ({"criterion": "Reduce runtime by 50%", "candidate": 51}, False),
    ({"criterion": "Reduce runtime by 50%", "candidate": 50}, True),
    ({"criterion": "Increase throughput by 50%", "metric": "throughput",
      "direction": "higher", "unit": "rows/s", "candidate": 149}, False),
    ({"criterion": "Increase throughput by 50%", "metric": "throughput",
      "direction": "higher", "unit": "rows/s", "candidate": 150}, True),
    ({"criterion": "Increase throughput by 14%", "metric": "throughput",
      "direction": "higher", "unit": "rows/s", "candidate": 114}, True),
    ({"criterion": "Optimize throughput by 20%", "metric": "throughput",
      "direction": "higher", "unit": "rows/s", "candidate": 119}, False),
    ({"criterion": "Increase throughput by 50%", "candidate": 50}, False),
    ({"criterion": "Run 50% faster", "candidate": 70}, False),
    ({"performance_target": LATENCY, "metric": "p95_latency", "unit": "ms"}, True),
    ({"performance_target": LATENCY, "metric": "p95_latency", "unit": "ms", "candidate": 51}, False),
    ({"performance_target": LATENCY, "metric": "p95_latency", "unit": "seconds"}, False),
    ({"performance_target": LATENCY, "metric": "p50_latency", "unit": "ms"}, False),
    ({"criterion": "Keep p95 latency under 50ms", "performance_target": LATENCY,
      "metric": "p95_latency", "unit": "ms", "candidate": 50}, False),
    ({"criterion": "Keep p95 latency under 50ms", "performance_target": LATENCY,
      "metric": "p95_latency", "unit": "ms", "candidate": 49.99}, True),
])
def test_comparable_bound_benchmark(tmp_path, change, expected):
    project(tmp_path, with_skill=False)
    change = dict(change)
    objective = {"id": "TIME", "criterion": "Finish the representative job", "min_speedup": 2}
    if "criterion" in change:
        objective = {"id": "TIME", "criterion": change.pop("criterion")}
    if "performance_target" in change:
        objective.pop("min_speedup", None)
        objective["performance_target"] = change.pop("performance_target")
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


@pytest.mark.parametrize("bad", [{"unit": ""}, {"direction": "higher"}, {"limit": True}, {"limit": 0}])
def test_inconsistent_targets_fail_at_intake(tmp_path, bad):
    project(tmp_path, with_skill=False)
    intake(tmp_path, {**OBJECTIVE, "performance_target": {**LATENCY, **bad}})
    with pytest.raises(ValueError, match="performance_target"):
        platform.bind(tmp_path)


@pytest.mark.parametrize("criterion", ["Reduce latency by 20% and increase throughput by 40%",
                                       "Keep p95 latency under 50ms"])
def test_separate_and_bind_performance_budgets_at_intake(tmp_path, criterion):
    project(tmp_path, with_skill=False)
    intake(tmp_path, {**OBJECTIVE, "criterion": criterion})
    with pytest.raises(ValueError, match="performance"):
        platform.bind(tmp_path)


@pytest.mark.parametrize("change", [{"limit": 500}, {"unit": "seconds"}, {"metric": "p50_latency"},
                                    {"metric": "throughput", "direction": "higher", "unit": "rows/s"}])
def test_stated_budget_conflicts_with_structured_target(tmp_path, change):
    project(tmp_path, with_skill=False)
    intake(tmp_path, {**OBJECTIVE, "criterion": "Keep p95 latency under 50ms",
                      "performance_target": {**LATENCY, **change}})
    with pytest.raises(ValueError, match="time budget"):
        platform.bind(tmp_path)


@pytest.mark.parametrize("dimension", ["quality", "platform", "performance"])
def test_bare_verdict_is_not_engineering_evidence(tmp_path, dimension):
    project(tmp_path, with_skill=False)
    review = engineering(tmp_path)
    review[dimension]["evidence"] = ["Pass"]
    assert any(dimension in g for g in schema.validate_engineering_review(review, workspace=tmp_path))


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
    assert any("during the current run" in g for g in schema.validate_engineering_review(review, workspace=tmp_path))
    ctx["sources"][0]["checked_at"] = datetime.now(timezone.utc).isoformat()
    assert not schema.validate_engineering_review(review, workspace=tmp_path)


def test_platform_in_folder_name_is_not_masked_by_generic_skill_name(tmp_path):
    write(tmp_path / SOURCE, "---\nname: optimize-query\n---\nExecute in the model")
    project(tmp_path, with_skill=False)
    review = engineering(tmp_path)
    ctx = review["platform"]["contexts"][0]
    ctx.update(platform="Bauplan", skill_status="unavailable")
    assert any("current read" in g for g in schema.validate_engineering_review(review, workspace=tmp_path))
    for agent in ("backend-test", "reviewer-1"):
        _, receipt = platform.read_skill(tmp_path, SOURCE, agent)
    ctx.update(skill_status="used", skills=[dict(name="optimize-query", source=SOURCE, read_evidence=receipt)])
    assert not schema.validate_engineering_review(review, workspace=tmp_path)


@pytest.mark.parametrize("policy", ["AGENTS.md", "CLAUDE.md"])
def test_missing_project_requirement_cannot_be_treated_as_optional(tmp_path, policy):
    write(tmp_path / policy, f"Always read {SOURCE} for remote model work.")
    project(tmp_path, with_skill=False)
    intake(tmp_path, OBJECTIVE)
    with pytest.raises(ValueError, match="required project skill missing"):
        platform.bind(tmp_path)
    write(tmp_path / policy, f"Optional guide. Read {SOURCE} if installed.")
    assert platform.bind(tmp_path, "Project revised the requirement")["skills"] == []


def test_mandatory_skill_must_be_attached_to_the_native_context(tmp_path):
    alternate = "skills/bauplan-config/SKILL.md"
    write(tmp_path / alternate, "Additional configuration help")
    project(tmp_path)
    intake(tmp_path, OBJECTIVE)
    review = engineering(tmp_path)
    ctx = engineer(tmp_path, review, platform.bind(tmp_path)["revision"])
    linux = engineering(tmp_path)["platform"]["contexts"][0]
    review["platform"]["contexts"].append(linux)
    linux.update(skill_status="used", skills=[ctx["skills"].pop()], fit_reason="Run the local service")
    ctx.update(fit_reason="Run the remote model")
    for actor in ("backend-test", "reviewer-1"):
        _, receipt = platform.read_skill(tmp_path, alternate, actor)
    ctx["skills"].append(dict(name="bauplan-config", source=alternate, read_evidence=receipt))
    assert any("matching platform context" in g for g in schema.validate_engineering_review(review, workspace=tmp_path))
    ctx["skills"].append(linux["skills"].pop())
    linux.update(skill_status="not-applicable")
    assert not schema.validate_engineering_review(review, workspace=tmp_path)


def test_review_requires_a_resolved_reviewer_identity(tmp_path):
    project(tmp_path, with_skill=False)
    review = engineering(tmp_path, reviewer="unknown")
    assert any("independent checker" in g for g in schema.validate_engineering_review(review, workspace=tmp_path))


@pytest.mark.parametrize("field,value", [("reference", "n/a"), ("compatibility", "unverified")])
def test_placeholder_source_is_not_current_guidance(tmp_path, field, value):
    project(tmp_path, with_skill=False)
    review = engineering(tmp_path)
    review["platform"]["contexts"][0]["sources"][0][field] = value
    assert any(field in g for g in schema.validate_engineering_review(review, workspace=tmp_path))
