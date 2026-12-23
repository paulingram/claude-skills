"""Offline smoke tests for both CT6 distributions, run from a Git checkout.

Each case exercises real Python hooks in its own disposable Git repository.
Platform skills, benchmark numbers and agents are fixtures. No provider calls.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = "skills/common-pipeline-conventions/references/platform-engineering-discipline.md"
HOOKS = (
    "run_continuity", "review_evidence_schema", "platform_evidence", "review-gate-task",
    "teammate-idle-check", "pipeline-completion-audit", "trace_audit", "shipping", "decision_trace",
)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = value if isinstance(value, str) else json.dumps(value)
    path.write_text(text, encoding="utf-8")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def now():
    return datetime.now(timezone.utc).isoformat()


def task_evidence(review):
    """Minimal v7 task envelope for one backend function."""
    passed = dict(spec_review="pass", quality_review="pass", real_not_stubbed=True, reuse_compliance="ok")
    result = dict(
        **passed, schema_version=7, task_id="T-1", teammate="backend-test",
        completed_at=now(), task_subject="Fixture check", files_changed=["src/x.py"],
        demo_artifact="src/x.py", tests=dict(added=1, passing=1, unit=["value"], integration=[], e2e=[]),
        independent_review=dict(**passed, reviewer="reviewer", verdict="pass",
                                reviewed_at=now(), engineering_review=review),
    )
    for field in (
        "visual_fidelity_review", "test_completeness_review", "integration_testing_review",
        "ui_interaction_review", "oracle_match_review", "baseline_clean_review",
        "no_fake_data_review", "adversarial_review", "skill_invocation_audit",
    ):
        result[field] = "n/a"
        result[field + "_note"] = "Single offline function with no UI, deployment or interactive session."
    return result


def record_history(script, run_id):
    """Tie the fixture agent, test and review to the allocated run across rotation."""
    def emit(kind, *args, actor="lead", links=()):
        related = [part for event in links for part in ("--related-event-id", event)]
        raw = script(
            "hooks/decision_trace.py", "record", "--event-type", kind, "--summary", "Fixture " + kind,
            "--run-id", run_id, "--decision-id", "D1", "--agent-id", actor,
            "--ref", ".architect-team/reviews/T-1.json", "--rationale", "Verify offline acceptance",
            *args, *related,
        )
        return json.loads(raw)["event_id"]

    emit("assessment")
    emit("decision")
    task = ("--task-id", "T-1")
    accepted = ("--outcome", "accepted")
    dispatch = emit("agent.dispatch", *task, "--child-agent-id", "backend-test")
    result = emit("agent.result", *task, "--parent-agent-id", "lead", actor="backend-test", links=[dispatch])
    review = emit("review.result", *task, *accepted, actor="reviewer", links=[result])
    emit("acceptance", *task, *accepted, links=[result, review])
    script("hooks/decision_trace.py", "archive", "--all")
    test = emit("test.result", "--check-name", "assert value() == 42", "--exit-code", "0", "--outcome", "passed")
    final = emit("review.result", *accepted, "--ref", ".architect-team/master-review/audit-1.json", actor="reviewer")
    emit("acceptance", *accepted, links=[test, final])
    report = json.loads(script("hooks/decision_trace.py", "audit", "--run-id", run_id))
    assert report["complete"] and report["final_acceptance"], report


def exercise(plugin, target, directory):
    codex = (plugin / ".codex-plugin/plugin.json").is_file()
    name = ("Codex" if codex else "Claude") + " " + target
    work = directory / name
    state = work / ".architect-team"
    home = directory / (name + " home")
    home.mkdir()
    work.mkdir()
    allowed = {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP"}
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    env.update(HOME=str(home), USERPROFILE=str(home), PYTHONDONTWRITEBYTECODE="1",
               PYTHONUTF8="1", GIT_CONFIG_NOSYSTEM="1")
    root_key = "CT6_ROOT" if codex else "CLAUDE_PLUGIN_ROOT"
    env[root_key] = str(plugin)
    if codex:
        env.update(CODEX_THREAD_ID="lead", CT6_SESSION_ID="lead")
    else:
        env["CLAUDE_CODE_SESSION_ID"] = "lead"

    def run(*args, payload=None, reject="", blocked=2):
        process = subprocess.run(
            args, cwd=work, env=env, text=True, encoding="utf-8", capture_output=True,
            timeout=45, input=json.dumps(payload) if payload else "",
        )
        expected = blocked if reject else 0
        output = process.stderr + process.stdout
        if process.returncode != expected or reject not in output:
            raise AssertionError(
                f"{name} {args!r} expected exit {expected} containing {reject!r}, "
                f"got {process.returncode}\n{output[:1500]}"
            )
        return process.stdout

    def script(relative, *args, **kwargs):
        return run(sys.executable, plugin / relative, *args, **kwargs)

    def platform(verb, *args, **kwargs):
        return script("hooks/platform_evidence.py", verb, "--workspace", ".", *args, **kwargs)

    chapter = script("ct6.py", "read", CHAPTER) if codex else (plugin / CHAPTER).read_text(encoding="utf-8")
    assert 'EVIDENCE="$' + "{" + root_key + '}/hooks/platform_evidence.py"' in chapter, name
    managed = target != "Linux"
    if managed:
        catalog = directory / (name + " external skills")
        source = catalog / "fixture/SKILL.md"
        ref = source.parent / "references/limits.md"
        write(source, f"---\nname: {target.lower()}-provider\n---\nSynthetic {target} guidance.\n")
        write(ref, target + " remote runtime test rules.\n")
        env["CT6_PLATFORM_SKILL_ROOTS"] = str(catalog)

    run("git", "init", "-q")
    run("git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--allow-empty", "-qm", "Empty test baseline")
    marker = json.loads(script("hooks/run_continuity.py", "--engage", "architect-team-pipeline",
                               "--session-id", "lead"))
    run_id = marker["run_id"]
    assert run_id, f"{name} failed to allocate a run ID"
    version = "fixture 1.0" if managed else sys.version.split()[0]
    objective = dict(id="R1", criterion="Return intact values", task_ids=["T-1"],
                     platform=target, runtime_version=version)
    if managed:
        objective["skill_sources"] = [str(source)]
    if target == "Bauplan":
        objective["min_speedup"] = 2
    intake = dict(run_id=run_id, engineering_objectives=[objective])
    write(state / "intake-state.json", intake)
    binding = json.loads(platform("bind"))
    assert binding == json.loads(platform("status")), name
    write(state / "teammates/backend-test.json", dict(
        teammate="backend-test", agent_id="backend-test", expected_review_evidence=["T-1"],
    ))
    if codex:
        script("ct6.py", "task", "create", "T-1", "Fixture check")
        script("ct6.py", "task", "update", "T-1", "--status", "in_progress")
    write(work / "src/x.py", "def value():\n    return 42\n")
    run(sys.executable, "-c", "from src.x import value; assert value() == 42")
    assets = [dict(path="src/x.py", sha256=digest(work / "src/x.py"))]
    context = dict(
        platform=target, execution_surface=target + " fixture", version=version,
        version_evidence=["Fixture version " + version], skills=[],
        skill_status="unavailable" if managed else "not-applicable",
        skill_note="Supplied skill control" if managed else "No Linux platform skill supplied",
        sources=[dict(reference="references/limits.md" if managed else "python --help",
                      checked_at=now(), compatibility="Matches fixture version " + version)],
        constraints=["Preserve all values"], deviations=[],
    )
    perf = dict(status="not-applicable", evidence=["No measured target"], quality_preserved=True)
    review = dict(
        version=1, reviewer="reviewer", producers=["backend-test"], intake_revision=binding["revision"],
        artifacts=assets, objectives=[dict(id="R1", criterion=objective["criterion"],
                                         verdict="pass", evidence=["src/x.py"])],
        quality=dict(verdict="pass", evidence=["Checked deterministic return and execution"]),
        platform=dict(verdict="pass", contexts=[context], evidence=["Isolated platform test"]),
        performance=perf,
    )

    def gate(reject="", *, idle=False):
        write(state / "reviews/T-1.json", task_evidence(review))
        if idle and codex and not reject:
            script("bridge.py", payload=dict(session_id="lead", cwd=str(work),
                                             hook_event_name="SubagentStop", agent_id="backend-test"))
        elif idle:
            script("hooks/teammate-idle-check.py", reject=reject,
                   payload=dict(session_id="lead", subagent_name="backend-test"))
        elif codex:
            script("ct6.py", "task", "update", "T-1", "--status", "completed", reject=reject, blocked=1)
        else:
            script("hooks/review-gate-task.py", reject=reject, payload=dict(
                session_id="lead", hook_event_name="PostToolUse", tool_name="TaskUpdate",
                tool_input=dict(taskId="T-1", status="completed"),
            ))

    if managed:
        assert binding["skills"][0]["source"] == str(source), name
        gate("supplied platform skill")
        for actor in ("reviewer", "backend-test", "lead"):
            text = platform("read", "--source", str(source), "--agent-id", actor,
                            "--reference", "references/limits.md")
            assert f"Synthetic {target} guidance" in text and target + " remote runtime" in text, name
            receipt = json.loads(text.splitlines()[-1])["read_evidence"]
            record = json.loads((work / receipt).read_text(encoding="utf-8"))
            assert record["revision"] == binding["revision"] and record["agent_id"] == actor, name
            assert record["sha256"] == digest(source), name
            assert record["references"]["references/limits.md"] == digest(ref), name
            if actor == "reviewer":
                context.update(skill_status="used", skills=[dict(
                    name=target.lower() + "-provider", source=str(source), read_evidence=receipt,
                    references=["references/limits.md"],
                )])
                gate("receipt for backend-test")
        original = ref.read_text(encoding="utf-8")
        write(ref, original + "Updated.\n")
        gate("receipt", idle=True)
        write(ref, original)
    else:
        assert not binding["skills"], name
        platform("read", "--source", "skills/absent/SKILL.md", "--agent-id", "backend-test", reject="catalog")
        run(sys.executable, "--help")
    if target == "Bauplan":
        gate("needs measured evidence")
        path = state / "benchmarks/fixture.json"
        pair = dict(
            revision=binding["revision"], baseline_sha=marker["baseline_sha"], artifacts=assets,
            objective_id="R1", metric="elapsed", unit="seconds", workload="synthetic test",
            environment="same offline machine", command="synthetic control", correctness_check="row parity",
            correctness_passed=True, exit_code=0, direction="lower", baseline=100, candidate=51,
        )
        write(path, pair)
        link = dict(path=path.relative_to(work).as_posix(), sha256=digest(path))
        perf.update(status="measured", benchmarks=[link], evidence=[link["path"]])
        gate("misses required speedup")
        write(path, {**pair, "candidate": 50})
        link["sha256"] = digest(path)

    for item, field, bad, reason in (
        (context["sources"][0], "checked_at", "1990-01-01T00:00:00Z", "during the current run"),
        (context, "version", "wrong", "version differs"),
        (review["objectives"][0], "criterion", "Different target", "criterion must match"),
    ):
        original = item[field]
        item[field] = bad
        gate(reason)
        item[field] = original
    gate()
    gate(idle=True)
    review["producers"].append("lead")
    write(state / "master-review/audit-1.json", dict(overall="pass", engineering_review=review))
    run("git", "add", "src/x.py")

    def final(reject=""):
        script("hooks/pipeline-completion-audit.py", "--check", "--final", reject=reject)

    final("Decision audit")
    record_history(script, run_id)
    final()
    (state / "intake-state.json").unlink()
    final("bound intake-state.json")
    write(state / "intake-state.json", intake)
    final()
    return name, run_id


def main():
    builder = ROOT / "codex/build.py"
    if not builder.is_file():
        raise SystemExit("Run verify_hosts.py from the source checkout containing codex/build.py")
    with tempfile.TemporaryDirectory(prefix="CT6 hosts ") as temp:
        directory = Path(temp).resolve()
        claude = directory / "Claude marketplace"
        subprocess.run([sys.executable, "-B", builder, "--host", "claude", claude],
                       cwd=ROOT, check=True, timeout=120)
        market = directory / "Codex marketplace"
        subprocess.run([sys.executable, "-B", builder, market], cwd=ROOT, check=True, timeout=120)
        codex = market / "plugins/architect-team"
        for hook in HOOKS:
            path = f"hooks/{hook}.py"
            assert digest(claude / path) == digest(codex / path) == digest(ROOT / path), (
                f"Packaged hook differs: {path}"
            )
        for folder in ("skills", "roles"):
            for path in (codex / folder).rglob("*.md"):
                assert "$" + "{CLAUDE_PLUGIN_ROOT}" not in path.read_text(encoding="utf-8"), path
        with ThreadPoolExecutor(max_workers=3) as pool:
            jobs = [pool.submit(exercise, plugin, target, directory)
                    for plugin in (claude, codex) for target in ("Bauplan", "Snowflake", "Linux")]
            runs = dict(job.result() for job in jobs)
        assert len(set(runs.values())) == 6, "Run IDs must be unique across hosts and workspaces"
        for name in runs:
            print(f"PASS {name}")


if __name__ == "__main__":
    main()
