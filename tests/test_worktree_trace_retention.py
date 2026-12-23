"""Cleanup must retain run traces and their evidence before removing a checkout."""
from __future__ import annotations

from contextlib import contextmanager
import json
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from hooks import decision_trace
from tests.test_worktree_lifecycle import (
    main_repo, worktree_lifecycle_module, _branch_exists,
)


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, check=True)


def _record_run(worktree: Path) -> tuple[dict, bytes]:
    state = worktree / ".architect-team"
    (state / "reviews").mkdir(parents=True)
    evidence = b'{"criterion":"requested outcome","verdict":"pass"}\n'
    (state / "reviews/T-1.json").write_bytes(evidence)
    (state / "verification").mkdir()
    (state / "verification/tests.txt").write_text("8 passed\n", encoding="utf-8")
    (state / "active-run.json").write_text(json.dumps({"run_id": "retained-run", "session_id": "lead-1"}), encoding="utf-8")
    event = decision_trace.record(worktree, event_type="review.result", summary="Independent review accepted",
                                  outcome="accepted", evidence_refs=[".architect-team/reviews/T-1.json"])
    assert event is not None
    return event, evidence


def _archives(main: Path) -> list[Path]:
    return sorted((main / ".architect-team/traces/worktree-archives").glob("*.tar.gz"))


def _assert_retained(main: Path, event: dict, evidence: bytes) -> None:
    archives = _archives(main)
    assert len(archives) == 1
    assert archives[0].with_suffix("").with_suffix(".manifest.json").is_file()
    with tarfile.open(archives[0], "r:gz") as bundle:
        assert bundle.extractfile(".architect-team/reviews/T-1.json").read() == evidence
        assert bundle.extractfile(".architect-team/verification/tests.txt").read() == b"8 passed\n"
        assert bundle.extractfile("MANIFEST.json") is not None
        event_bytes = event["event_id"].encode()
        assert any(event_bytes in bundle.extractfile(member).read()
                   for member in bundle.getmembers()
                   if member.isfile() and member.name.startswith(".architect-team/traces/events-"))


@pytest.mark.parametrize("caller", ["main", "peer", "source"])
def test_cleanup_preserves_complete_audit_in_primary_checkout(
    worktree_lifecycle_module, main_repo, monkeypatch, caller,
):
    monkeypatch.chdir(main_repo)
    source = worktree_lifecycle_module.create_run_worktree("retain-audit")
    event, evidence = _record_run(source)
    if caller == "peer":
        peer = worktree_lifecycle_module.create_run_worktree("peer")
        monkeypatch.chdir(peer)
    elif caller == "source":
        monkeypatch.chdir(source)
    try:
        worktree_lifecycle_module.cleanup_run_worktree(source)
    finally:
        monkeypatch.chdir(main_repo)
    assert not source.exists()
    _assert_retained(main_repo, event, evidence)


def test_archive_precedes_normal_force_and_branch_removal(worktree_lifecycle_module, main_repo, monkeypatch):
    monkeypatch.chdir(main_repo)
    source = worktree_lifecycle_module.create_run_worktree("force-with-audit")
    event, evidence = _record_run(source)
    original = worktree_lifecycle_module._git_run
    removals = []

    def observed(cmd, **kwargs):
        if "remove" in cmd or ("branch" in cmd and "-d" in cmd):
            _assert_retained(main_repo, event, evidence)
            removals.append(cmd)
        return original(cmd, **kwargs)

    monkeypatch.setattr(worktree_lifecycle_module, "_git_run", observed)
    worktree_lifecycle_module.cleanup_run_worktree(source, remove_branch=True)
    assert any("--force" in cmd for cmd in removals), "untracked review evidence requires the existing force retry"
    assert any("branch" in cmd and "-d" in cmd for cmd in removals)
    assert not _branch_exists(main_repo, "architect-team/force-with-audit")


def _deny_archive(monkeypatch):
    from hooks import trace_preservation

    @contextmanager
    def unavailable(*args, **kwargs):
        raise RuntimeError("audit preservation unavailable")
        yield  # pragma: no cover - makes this the real context-manager boundary

    monkeypatch.setattr(trace_preservation, "preserve_run_audit_state", unavailable)


def test_archive_failure_never_attempts_removal_or_branch_deletion(worktree_lifecycle_module, main_repo, monkeypatch):
    monkeypatch.chdir(main_repo)
    source = worktree_lifecycle_module.create_run_worktree("keep-source")
    _, evidence = _record_run(source)
    _deny_archive(monkeypatch)
    calls = []
    original = worktree_lifecycle_module._git_run

    def observed(cmd, **kwargs):
        calls.append(cmd)
        return original(cmd, **kwargs)

    monkeypatch.setattr(worktree_lifecycle_module, "_git_run", observed)
    with pytest.raises(RuntimeError, match="preservation unavailable"):
        worktree_lifecycle_module.cleanup_run_worktree(source, remove_branch=True)
    assert not calls
    assert (source / ".architect-team/reviews/T-1.json").read_bytes() == evidence
    assert _branch_exists(main_repo, "architect-team/keep-source")


def test_git_removal_failure_keeps_source_and_its_completed_archive(worktree_lifecycle_module, main_repo, monkeypatch):
    monkeypatch.chdir(main_repo)
    source = worktree_lifecycle_module.create_run_worktree("git-failure")
    event, evidence = _record_run(source)
    original = worktree_lifecycle_module._git_run
    removals = []

    def unavailable(cmd, **kwargs):
        if "worktree" in cmd and "remove" in cmd:
            removals.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, "", "cleanup unavailable")
        assert not ("branch" in cmd and "-d" in cmd)
        return original(cmd, **kwargs)

    monkeypatch.setattr(worktree_lifecycle_module, "_git_run", unavailable)
    with pytest.raises(RuntimeError, match="worktree remove"):
        worktree_lifecycle_module.cleanup_run_worktree(source, remove_branch=True)
    assert len(removals) == 2
    assert (source / ".architect-team/reviews/T-1.json").read_bytes() == evidence
    assert _branch_exists(main_repo, "architect-team/git-failure")
    _assert_retained(main_repo, event, evidence)


@pytest.mark.parametrize("route", ["finalize", "sweep"])
def test_cleanup_callers_report_retained_worktree_on_archive_failure(worktree_lifecycle_module, main_repo, monkeypatch, route):
    monkeypatch.chdir(main_repo)
    source = worktree_lifecycle_module.create_run_worktree("retained-merged")
    _record_run(source)
    _deny_archive(monkeypatch)
    if route == "finalize":
        result = worktree_lifecycle_module.finalize_run_worktree(source, against="main")
        assert result["merged"] is True
        assert result["removed"] is False
        assert "preservation unavailable" in result["warning"]
        assert "git worktree remove" not in result["warning"]
    else:
        assert worktree_lifecycle_module.cleanup_merged_worktrees(against="main") == []
    assert source.is_dir()
    assert _branch_exists(main_repo, "architect-team/retained-merged")


def test_merge_prune_retains_local_and_remote_branch_after_archive_failure(
    worktree_lifecycle_module, main_repo, tmp_path, monkeypatch,
):
    monkeypatch.chdir(main_repo)
    source = worktree_lifecycle_module.create_run_worktree("retained-prune")
    _record_run(source)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    _run(main_repo, "remote", "add", "origin", str(remote))
    _run(main_repo, "push", "origin", "main", "architect-team/retained-prune")
    _deny_archive(monkeypatch)
    result = worktree_lifecycle_module.merge_branch_to_main_and_prune(
        "architect-team/retained-prune", worktree_path=str(source), push=True,
    )
    assert result["merged"] and result["pushed"]
    assert result["reason"] == "cleanup-failed-retained"
    assert not result["worktree_removed"] and not result["branch_deleted"]
    assert source.is_dir()
    assert _branch_exists(main_repo, "architect-team/retained-prune")
    assert _run(main_repo, "ls-remote", "--heads", "origin", "architect-team/retained-prune").stdout.strip()


def test_legacy_worktree_without_traces_keeps_cleanup_behavior(worktree_lifecycle_module, main_repo, monkeypatch):
    monkeypatch.chdir(main_repo)
    source = worktree_lifecycle_module.create_run_worktree("legacy-audit")
    state = source / ".architect-team"
    state.mkdir()
    (state / "reviews.json").write_text("{}", encoding="utf-8")
    worktree_lifecycle_module.cleanup_run_worktree(source, remove_branch=True)
    assert not source.exists()
    assert not _branch_exists(main_repo, "architect-team/legacy-audit")
    assert _archives(main_repo) == []


def test_cleanup_cli_loads_shared_preservation_from_plugin_path(worktree_lifecycle_module, main_repo, monkeypatch, plugin_root):
    monkeypatch.chdir(main_repo)
    source = worktree_lifecycle_module.create_run_worktree("cli-retention")
    event, evidence = _record_run(source)
    result = subprocess.run(
        [sys.executable, str(plugin_root / "scripts/setup/worktree_lifecycle.py"), "cleanup-merged", "--against", "main"],
        cwd=main_repo, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert not source.exists(), result.stdout
    _assert_retained(main_repo, event, evidence)
