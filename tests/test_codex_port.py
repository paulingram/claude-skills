"""Exercise the shipped marketplace, not just the source templates."""

import json
import os
import shutil
import subprocess
import sys

import pytest

from codex import build
from tests.test_review_gate_task import _valid_evidence

ROOT = build.ROOT


@pytest.fixture(scope="module")
def plugin(tmp_path_factory):
    out = tmp_path_factory.mktemp("CT6 with spaces")
    build.build(out)
    return out / "plugins/architect-team"


def invoke(plugin, cwd, *args, event=None, code=0):
    env = {k: v for k, v in os.environ.items() if not k.startswith("CT6_")}
    env.update(CODEX_THREAD_ID="lead", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    script = "bridge.py" if event else "ct6.py"
    data = json.dumps(dict(cwd=str(cwd), session_id="lead", **event)) if event else ""
    result = subprocess.run(
        [sys.executable, str(plugin / script), *args],
        cwd=cwd,
        env=env,
        input=data,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == code, (result.stdout, result.stderr)
    return result.stderr if code else result.stdout


def hook(plugin, cwd, event, code=0, **payload):
    return invoke(plugin, cwd, event=dict(hook_event_name=event, **payload), code=code)


def save(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj) + "\n", encoding="utf-8")


def test_catalog_and_source_parity(plugin):
    data = json.loads((plugin / "catalog.json").read_text())
    manifest = json.loads((plugin / ".codex-plugin/plugin.json").read_text())
    assert (
        manifest["version"] == json.loads((ROOT / ".claude-plugin/plugin.json").read_text())["version"]
    )
    assert set(data["skills"]) == {p.parent.name for p in (ROOT / "skills").glob("*/SKILL.md")}
    assert set(data["commands"]) == {p.stem for p in (ROOT / "commands").glob("*.md")}
    assert set(data["agents"]) == {p.stem for p in (ROOT / "agents").glob("*.md")}
    assert len(data["openspec"]) == 8
    names = data["skills"] + list(data["commands"].values()) + data["openspec"]
    assert sorted(names) == sorted(p.name for p in (plugin / "skills").iterdir())
    for name in names:
        meta, body = build.split(plugin / "skills" / name / "SKILL.md")
        assert meta["name"] == name and json.loads(meta["description"])
        assert "${CLAUDE_PLUGIN_ROOT}" not in body
        if name in data["skills"]:
            source = ROOT / "skills" / name / "SKILL.md"
        elif name in data["commands"].values():
            source = ROOT / "commands" / (name[4:] + ".md")
        elif name.startswith("opsx-"):
            source = ROOT / ".claude/commands/opsx" / (name[5:] + ".md")
        else:
            source = ROOT / ".claude/skills" / name / "SKILL.md"
        assert "$architect-team:opsx-continue" not in body
        expected = build.split(source)[1]
        if name == "ct6-architect-team-setup":
            expected = (ROOT / "codex/setup.md").read_text(encoding="utf-8").strip()
        assert body.endswith(build.adapt(expected))
    for p in (ROOT / "skills").glob("*/references/**/*.md"):
        assert (plugin / p.relative_to(ROOT)).read_text(encoding="utf-8") == build.adapt(
            p.read_text(encoding="utf-8")
        )
    for p in (ROOT / "hooks").rglob("*.py"):
        if p.name != "skill_invocation_audit.py":
            assert p.read_bytes() == (plugin / p.relative_to(ROOT)).read_bytes()
    assert not (plugin / "hooks/hooks.json").exists()
    assert not (plugin / "commands").exists()
    assert (plugin / "workflows/ct6-converge.js").read_bytes() == (
        ROOT / "workflows/ct6-converge.js"
    ).read_bytes()


def test_roles_and_profiles(plugin, tmp_path):
    for _ in range(2):
        assert json.loads(invoke(plugin, tmp_path, "profiles", "."))["agents"] == 39
    core = build.adapt(build.split(ROOT / "skills/ct6-agent-core/SKILL.md")[1])
    for source in (ROOT / "agents").glob("*.md"):
        profile = tmp_path / ".codex/agents" / ("ct6-" + source.stem + ".toml")
        text = profile.read_text(encoding="utf-8")
        if sys.version_info >= (3, 11):
            import tomllib

            fields = tomllib.loads(text)
        else:
            fields = {k: json.loads(v) for k, v in (s.split(" = ", 1) for s in text.splitlines())}
        prompt = fields["developer_instructions"]
        assert fields["name"] == profile.stem
        assert prompt == (plugin / "roles" / source.name).read_text(encoding="utf-8").strip()
        assert core in prompt and build.adapt(build.split(source)[1]) in prompt
    profile.write_text("personal")
    assert "preserving" in invoke(plugin, tmp_path, "profiles", ".", code=1)
    assert profile.read_text() == "personal"


def test_evidence_and_idle(plugin, tmp_path):
    state = tmp_path / ".architect-team"
    save(
        state / "teammates/backend-test.json",
        {"agent_id": "agent-42", "expected_review_evidence": ["T-3"]},
    )
    invoke(plugin, tmp_path, "task", "create", "T-3", "a test")
    invoke(plugin, tmp_path, "task", "update", "T-3", "--status", "in_progress")
    update = ("task", "update", "T-3", "--status", "completed")
    assert "missing review evidence" in invoke(plugin, tmp_path, *update, code=1)
    assert json.loads(invoke(plugin, tmp_path, "task", "list"))[0]["status"] == "in_progress"
    assert "no review evidence" in hook(plugin, tmp_path, "SubagentStop", 2, agent_id="agent-42")
    evidence = _valid_evidence("T-3")
    evidence["task_subject"] = "a test"
    save(state / "reviews/T-3.json", dict(evidence, real_not_stubbed=False))
    assert "real_not_stubbed" in invoke(plugin, tmp_path, *update, code=1)
    save(state / "reviews/T-3.json", evidence)
    assert json.loads(invoke(plugin, tmp_path, *update))["status"] == "completed"
    hook(plugin, tmp_path, "SubagentStop", agent_id="agent-42")
    invoke(plugin, tmp_path, "task", "create", "../bad", "a test", code=1)


def test_packaged_engineering_gate_and_trace(plugin, tmp_path):
    """The installed adapter must reject missing/stale evidence, then accept it."""
    from hooks import decision_trace, run_continuity
    from tests.test_engineering_review_contract import engineering

    run_continuity.engage_marker(tmp_path, "mini-architect-team-pipeline", "lead")
    state = tmp_path / ".architect-team"
    save(state / "teammates/backend-test.json", {
        "agent_id": "agent-42", "expected_review_evidence": ["T-3"],
    })
    invoke(plugin, tmp_path, "task", "create", "T-3", "a test")
    invoke(plugin, tmp_path, "task", "update", "T-3", "--status", "in_progress")
    evidence = _valid_evidence("T-3")
    evidence["task_subject"] = "a test"
    save(state / "reviews/T-3.json", evidence)
    complete = ("task", "update", "T-3", "--status", "completed")
    assert "engineering_review" in invoke(plugin, tmp_path, *complete, code=1)

    reviewer = evidence["independent_review"]["reviewer"]
    evidence["independent_review"]["engineering_review"] = engineering(tmp_path, reviewer=reviewer)
    save(state / "reviews/T-3.json", evidence)
    (tmp_path / "src/x.py").write_text("def value():\n    return -1\n", encoding="utf-8")
    assert "stale" in invoke(plugin, tmp_path, *complete, code=1)
    assert json.loads(invoke(plugin, tmp_path, "task", "list"))[0]["status"] == "in_progress"

    evidence["independent_review"]["engineering_review"] = engineering(tmp_path, reviewer=reviewer)
    save(state / "reviews/T-3.json", evidence)
    assert json.loads(invoke(plugin, tmp_path, *complete))["status"] == "completed"
    events = decision_trace.read_events(tmp_path)
    assert {"task.created", "task.completed", "review.result"} <= {e["event_type"] for e in events}
    verdicts = [e["outcome"] for e in events if e["event_type"] == "review.result"]
    assert "rejected" in verdicts and "accepted" in verdicts


def test_packaged_hook_trace_minimizes_payload_and_preserves_gate_failure(plugin, tmp_path):
    from hooks import decision_trace

    hook(plugin, tmp_path, "PreToolUse", tool_name="Bash", tool_input={"command": "echo RAW_PRIVATE_PAYLOAD"})
    hook(plugin, tmp_path, "PostToolUse", tool_name="Bash",
         tool_input={"command": "echo RAW_PRIVATE_PAYLOAD"}, tool_response="RAW_PRIVATE_RESULT")
    events = decision_trace.read_events(tmp_path)
    assert {"tool.call", "tool.result"} <= {e["event_type"] for e in events}
    assert "RAW_PRIVATE" not in json.dumps(events)

    other = tmp_path / "broken-logging"
    other.mkdir()
    state = other / ".architect-team"
    state.mkdir()
    (state / "traces").write_text("not a directory", encoding="utf-8")
    save(state / "teammates/backend-test.json", {"expected_review_evidence": ["T-3"]})
    invoke(plugin, other, "task", "create", "T-3", "a test")
    assert "missing review evidence" in invoke(
        plugin, other, "task", "update", "T-3", "--status", "completed", code=1,
    )


def test_stop_and_session_start(plugin, tmp_path):
    assert "CT6 plugin root" in hook(plugin, tmp_path, "SessionStart")
    assert not hook(plugin, tmp_path, "Stop")
    invoke(plugin, tmp_path, "task", "create", "42", "pending example")
    hold = json.loads(hook(plugin, tmp_path, "Stop"))
    assert hold["decision"] == "block" and "pending example" in hold["reason"]
    invoke(plugin, tmp_path, "task", "update", "42", "--status", "completed")
    assert not hook(plugin, tmp_path, "Stop")


def test_multi_file_patch_and_shell(plugin, tmp_path):
    def patch(action):
        return hook(
            plugin,
            tmp_path,
            "PreToolUse",
            2,
            tool_name="apply_patch",
            tool_input={
                "command": "*** Begin Patch\n*** Update File: good\n" + action + "\n*** End Patch"
            },
        )

    save(tmp_path / ".architect-team-deploy.json", {})
    assert "deploy" in patch("*** Move to: .architect-team-deploy.json")
    assert "configuration" in patch("*** Add File: .codex/config.toml")
    assert "measurement" in patch("*** Update File: docs/measurements/v4.json")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "only-copy").write_text("unique")
    assert "untracked" in patch("*** Delete File: only-copy")
    assert "untracked" in hook(
        plugin, tmp_path, "PreToolUse", 2, tool_name="Bash", tool_input={"command": "rm only-copy"}
    )
    hook(plugin, tmp_path, "PreToolUse", tool_name="Bash", tool_input={"command": "echo ok"})


def user(text):
    return {
        "type": "event_msg",
        "payload": {
            "type": "item_completed",
            "item": {"type": "UserMessage", "content": [{"type": "text", "text": text}]},
        },
    }


def test_skill_gate_and_ledger(plugin, tmp_path):
    path = tmp_path / "rollout.jsonl"
    save(path, user("$architect-team:ct6-mini test"))
    arg = {"transcript_path": str(path)}
    for name in ("apply_patch", "spawn_agent"):
        assert "Skill first" in hook(
            plugin,
            tmp_path,
            "PreToolUse",
            2,
            tool_name=name,
            tool_input={"command": "*** Add File: hello"},
            **arg,
        )
    skill = "mini-architect-team-pipeline"
    cmd = f'python3 "{plugin}/ct6.py" skill {skill}'
    body = invoke(plugin, tmp_path, "skill", skill)
    state = tmp_path / ".architect-team"
    post = dict(tool_name="Bash", tool_input={"command": cmd}, **arg)
    hook(plugin, tmp_path, "PostToolUse", tool_response="not loaded", **post)
    assert not (state / "active-run.json").exists()
    with path.open("a", encoding="utf-8") as out:
        for item in [
            {"type": "function_call", "name": "exec_command", "arguments": json.dumps({"cmd": cmd})},
            {"type": "function_call_output", "output": body},
        ]:
            print(json.dumps({"type": "response_item", "payload": dict(item, call_id="id")}), file=out)
    hook(plugin, tmp_path, "PostToolUse", tool_response=body, **post)
    marker = json.loads((state / "active-run.json").read_text())
    assert marker["skill"] == skill
    run_id = marker["run_id"]
    assert run_id
    save(state / "intake-state.json", {"run_id": run_id, "status": "in_progress", "phase": 1})
    chapter = "skills/common-pipeline-conventions/references/INDEX.md"
    hook(
        plugin,
        tmp_path,
        "PostToolUse",
        tool_name="Bash",
        tool_input={"command": f'python3 "{plugin}/ct6.py" read {chapter}'},
        tool_response=invoke(plugin, tmp_path, "read", chapter),
        **arg,
    )
    ledger = state / f"run-history/{run_id}-toolcalls.jsonl"
    assert [json.loads(x)["tool"] for x in ledger.read_text().splitlines()] == ["Skill", "Read"]
    hook(
        plugin,
        tmp_path,
        "PreToolUse",
        tool_name="apply_patch",
        tool_input={"command": "*** Add File: hello"},
        **arg,
    )
    invoke(plugin, tmp_path, "task", "create", "T", "test")
    assert "deletion" in invoke(plugin, tmp_path, "task", "update", "T", "--status", "deleted", code=1)
    with path.open("a") as out:
        print(json.dumps({"type": "compacted"}), file=out)
    hook(plugin, tmp_path, "PreToolUse", 2, tool_name="spawn_agent", **arg)


def test_unlock_requires_explicit_user(plugin, tmp_path):
    path = tmp_path / "input"
    for text, code in [
        ("mention $architect-team:ct6-unlock", 2),
        ("<command-name>/architect-team:unlock</command-name>", 2),
        ("$architect-team:ct6-unlock good enough", 0),
    ]:
        save(path, user(text))
        hook(
            plugin,
            tmp_path,
            "PreToolUse",
            code,
            transcript_path=str(path),
            tool_name="Bash",
            tool_input={"command": "python3 completion_unlock.py release"},
        )


@pytest.mark.skipif(not shutil.which("node"), reason="needs Node")
def test_converge_replays_actual_workflow(plugin, tmp_path):
    def replay(rounds, **kwargs):
        result = subprocess.run(
            ["node", str(plugin / "converge.cjs")],
            text=True,
            capture_output=True,
            input=json.dumps({"args": {"reviewers": 2, **kwargs}, "rounds": rounds}),
            check=True,
        )
        return json.loads(result.stdout)

    ok = {"status": "ok", "deficiencies": []}
    assert len(replay([])["pending"]) == 2
    first = {"verdicts": [ok, None]}
    assert replay([first])["pending"][0]["phase"] == "Fix"
    first["fix"] = {"changed": []}
    assert not replay([first], maxRounds=1)["converged"]
    result = replay([first, {"verdicts": [ok, ok]}])
    assert result["converged"] and result["record"]["rounds"] == 2
    from scripts.converge.record import declare, record

    declare(tmp_path, "artifact", "ARTIFACT COMPLETE", 2, [])
    assert record(tmp_path, "artifact", result)["converged"]


def test_bound_worktree(plugin, tmp_path):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "--allow-empty",
        "-m",
        "start",
    )
    run = tmp_path / "lane"
    git("worktree", "add", "--detach", str(run))
    invoke(plugin, tmp_path, "bind", str(plugin), code=1)
    invoke(plugin, tmp_path, "bind", str(run))
    invoke(plugin, run, "task", "create", "1", "worktree check")
    assert "worktree check" in hook(plugin, tmp_path, "Stop")
    invoke(plugin, tmp_path, "bind")
    assert not hook(plugin, tmp_path, "Stop")


def test_model_routing(tmp_path):
    out = tmp_path / "market"
    build.build(out, {"opus": "custom-model"})
    profiles = out / "plugins/architect-team/profiles"
    for source in (ROOT / "agents").glob("*.md"):
        mapped = build.split(source)[0]["model"] == "opus"
        profile = (profiles / ("ct6-" + source.stem + ".toml")).read_text(encoding="utf-8")
        assert ('model = "custom-model"' in profile) == mapped


def test_setup_is_read_only(plugin, tmp_path):
    result = subprocess.run(
        [sys.executable, str(plugin / "ct6.py"), "setup", "--check-only"],
        env={**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)},
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode in {0, 1} and "openspec-propose" in result.stdout, result.stderr
    assert not (tmp_path / ".claude").exists()


def test_default_publish_returns_local_file(plugin, tmp_path):
    page = tmp_path / "report.html"
    page.write_text("<!doctype html><html><body>CT6 local report</body></html>")
    script = plugin / "scripts/publish/publish.py"
    result = subprocess.check_output(
        [sys.executable, str(script), "--home", str(tmp_path), "publish", str(page), "--json"],
        text=True,
        cwd=tmp_path,
    )
    report = json.loads(result)
    assert report["ok"] and report["mode"] == "claude" and report["url"] is None
    assert "local file path" in report["instructions"]
    assert (tmp_path / report["record_path"]).read_bytes() == page.read_bytes()


def test_unknown_hook_requires_adapter_change(tmp_path):
    path = tmp_path / "hooks.json"
    current = json.loads((ROOT / "hooks/hooks.json").read_text(encoding="utf-8"))
    current["hooks"]["NewEvent"] = current["hooks"]["Stop"]
    save(path, current)
    with pytest.raises(ValueError, match="wiring changed"):
        build.check_wiring(path)
