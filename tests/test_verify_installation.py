"""CT6 marketplace checks with real builds, isolated listings and hook records."""
import json
import shutil
import subprocess
import sys
from unittest.mock import Mock

import pytest

from codex import build
from hooks import decision_trace as journal
from scripts.evals import verify_installation as check


@pytest.fixture(scope="module", params=("claude", "codex"))
def package(request, tmp_path_factory):
    host = request.param
    market = tmp_path_factory.mktemp(host + " market")
    (build.build_claude if host == "claude" else build.build)(market)
    return host, market


@pytest.fixture
def installed(package, monkeypatch, tmp_path):
    host, market = package
    src, version, hooks = check._package(host, market)
    dest = tmp_path / "installed"
    shutil.copytree(src, dest)
    row = dict(version=version, enabled=True)
    if host == "claude":
        row.update(id=check.IDS[host], scope="user", readFromFolder=str(src), installPath=str(dest))
        listing = [row]
    else:
        row.update(pluginId=check.IDS[host], installed=True, source=dict(source="local", path=str(src)),
                   marketplaceSource={"sourceType": "local", "source": str(market)})
        listing = {"installed": [row]}
        skills = [dict(name="architect-team:" + p.name, enabled=True, path=str(p / "SKILL.md"))
                  for p in (dest / "skills").iterdir()]
        discovery = [dict(eventName=e, sourcePath=str(dest / "codex-hooks.json"),
                          trusted=True, enabled=True, trustStatus="trusted") for e in hooks]
        monkeypatch.setattr(check, "inspect_plugin", Mock(return_value=(skills, discovery)))
    writes = []

    def command(project, *args):
        assert project.is_dir()
        if args[2] == "list":
            return json.dumps(listing)
        writes.append(args)
        row["version"] = version
        return "{}"

    monkeypatch.setattr(check, "_command", command)
    return dest, row, writes


def test_release_contents(package):
    host, market = package
    root, version, wiring = check._package(host, market)
    assert not (root / "CLAUDE.md").exists()
    assert not (root / ".architect-team").exists()
    assert len(wiring) == (7 if host == "codex" else 10)
    assert (root / "skills/common-pipeline-conventions/references/decision-trace.md").is_file()
    assert (root / "skills/ct6-agent-core/SKILL.md").is_file()
    assert (root / "codex/README.md").is_file()
    runtime = "codex/CODEX.md" if host == "claude" else "CODEX.md"
    assert (root / runtime).is_file()
    assert version == check._json(build.ROOT / ".claude-plugin/plugin.json")["version"]
    if host == "claude":
        for directory, pattern in (("agents", "*.md"), ("commands", "*.md"), ("skills", "*/SKILL.md")):
            for file in (build.ROOT / directory).glob(pattern):
                assert file.read_bytes() == (root / file.relative_to(build.ROOT)).read_bytes()


def test_read_only_and_explicit_upgrade(package, installed):
    dest, row, calls = installed
    row["version"] = "4.3.0"
    assert check.verify(*package)["status"] == "version_mismatch"
    assert not calls
    report = check.verify(*package, upgrade=True)
    assert report["status"] == "installed" and report["updated"] and report["package_verified"]
    assert len(calls) == 1 and calls[0][2] == ("add" if package[0] == "codex" else "update")
    assert not check.verify(*package, upgrade=True)["updated"]
    assert len(calls) == 1 and not report["tool_pair_observed"]


@pytest.mark.parametrize("condition", ["wrong_source", "disabled", "newer", "missing", "truthy", "ambiguous"])
def test_refuse_unintended_change(package, installed, condition):
    _, row, calls = installed
    row["version"] = "4.3.0"
    if condition == "wrong_source":
        row.update(readFromFolder=".", marketplaceSource={"sourceType": "local", "source": "."})
    elif condition == "disabled":
        row["enabled"] = False
    elif condition == "newer":
        row["version"] = "99.0.0"
    elif condition == "missing":
        row.update(id="other", pluginId="other")
    result = check.verify(*package, upgrade="false" if condition == "truthy" else True,
                          session="s" if condition == "ambiguous" else None)
    assert not calls and not result["package_verified"]


@pytest.mark.parametrize("damage", ["changed", "missing", "extra"])
def test_cache_drift(package, installed, damage):
    root, _, calls = installed
    path = root / "hooks/trace_audit.py"
    if damage == "changed":
        path.write_text("different", encoding="utf-8")
    elif damage == "missing":
        path.unlink()
    else:
        (root / "skills/stale.md").touch()
    assert check.verify(*package, upgrade=True)["status"] == "content_mismatch"
    assert not calls


def test_codex_requires_trust_and_enabled_hooks(package, installed):
    if package[0] == "claude":
        assert check.verify(*package)["hook_policy"] == "host_managed"
        return
    _, hooks = check.inspect_plugin.return_value
    hooks[0]["trustStatus"] = "untrusted"
    result = check.verify(*package)
    assert result["package_verified"] and result["status"] == "review_required"
    hooks[0]["enabled"] = False
    assert check.verify(*package)["status"] == "disabled"
    hooks.pop()
    assert check.verify(*package)["status"] == "unverified"


def test_observed_pair_must_match_host_release_session_and_tool(package, installed, tmp_path, monkeypatch):
    host, market = package
    dest, row, _ = installed
    monkeypatch.delenv("CT6_TRACE_DISABLED", raising=False)
    project = tmp_path / "project"
    project.mkdir()

    def send(event, tool_id="abc", session="s", version=None, run="test", name="Read", scope="plugin"):
        version = version or row["version"]
        monkeypatch.setattr(journal, "_host_identity", lambda: dict(version=version, platform=host, scope=scope))
        journal.handle_event(dict(hook_event_name=event, session_id=session, tool_name=name, run_id=run,
                                  tool_use_id=tool_id), project)

    def status():
        return check.verify(host, market, project=project, session="s")["status"]

    send("PreToolUse")
    send("PostToolUse", tool_id="xyz")
    send("PostToolUse", session="other")
    send("PostToolUse", version="4.3.0")
    send("PostToolUse", run="unrelated")
    send("PostToolUse", scope="standalone")
    send("PreToolUse", tool_id="missing", name=None)
    send("PostToolUse", tool_id="missing", name=None)
    assert status() == "unobserved"
    journal.archive(project, all_segments=True)
    send("PostToolUse")
    assert status() == "observed"


def test_real_package_stamps_come_from_local_manifest(package, tmp_path):
    host, market = package
    folder, version, _ = check._package(host, market)
    result = subprocess.check_output(
        [sys.executable, "-B", "-c", "from hooks.decision_trace import _host_identity; "
         "import json; print(json.dumps(_host_identity()))"], cwd=folder, text=True)
    assert json.loads(result) == dict(platform=host, version=version, scope="standalone")


def test_cli_reports_sanitized_errors(package, installed, monkeypatch, capsys):
    host, market = package
    monkeypatch.setattr(check, "_command", Mock(side_effect=subprocess.TimeoutExpired("private", 5)))
    assert check.main(["--host", host, "--marketplace", str(market)]) == 1
    output = capsys.readouterr()
    assert json.loads(output.out)["status"] == "unverified"
    assert "private" not in output.out + output.err


def test_neither_builder_ships_forced_private_state(monkeypatch):
    listing = subprocess.check_output(["git", "ls-files", "-z"], cwd=build.ROOT)
    monkeypatch.setattr(build.subprocess, "check_output", lambda *args, **kwargs:
                        listing + b"docs/.architect-team/trace.jsonl\0")
    with pytest.raises(ValueError, match="private factory state"):
        list(build.tracked_sources())


def test_incomplete_wiring_fails_before_upgrade(package, installed, tmp_path):
    host, market = package
    _, row, calls = installed
    row["version"] = "4.3.0"
    broken = tmp_path / "broken"
    shutil.copytree(market, broken)
    root = broken if host == "claude" else broken / "plugins/architect-team"
    wiring = root / ("hooks/hooks.json" if host == "claude" else "codex-hooks.json")
    data = check._json(wiring)
    data["hooks"]["PreToolUse"] = []
    wiring.write_text(json.dumps(data), encoding="utf-8")
    assert check.verify(host, broken, upgrade=True)["status"] == "unverified"
    assert not calls


def test_ambiguous_marketplace_flag(monkeypatch):
    monkeypatch.setattr(check, "verify", lambda *a, **kw: pytest.fail("unexpected upgrade"))
    with pytest.raises(SystemExit):
        check.main(["--host", "claude", "--marketplace", "x", "--marketplace", "y", "--upgrade"])
