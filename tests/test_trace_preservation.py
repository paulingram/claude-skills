"""Private evidence survives traced worktree cleanup or cleanup is refused."""
from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from hooks import decision_trace as trace
from hooks import trace_preservation as preservation


def git(workspace, *args):
    result = subprocess.run(["git", "-C", str(workspace), *args], capture_output=True,
                            text=True, encoding="utf-8", timeout=10)
    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest.fixture
def worktrees(tmp_path, monkeypatch):
    for name in ("CT6_TRACE_DISABLED", "CT6_TRACE_AGENT_ID", "CT6_TRACE_PARENT_AGENT_ID",
                 "CT6_TRACE_TASK_ID", "CT6_TRACE_RUN_ID", "CT6_TRACE_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    main = tmp_path / "main checkout"
    main.mkdir()
    git(main, "init")
    (main / "project.txt").write_text("Project source must not enter the audit archive.\n", encoding="utf-8")
    git(main, "add", "project.txt")
    git(main, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "Fixture")
    run = tmp_path / "run checkout"
    git(main, "worktree", "add", "-b", "architect-team/sample", str(run))
    return main, run


def record(workspace, **fields):
    return trace.record(workspace, event_type="review.result", summary="Independent review accepted",
                        evidence_refs=[".architect-team/reviews/task report.json"], **fields)


def archive_members(path):
    with tarfile.open(path, "r:gz") as archive:
        return {item.name: archive.extractfile(item).read() for item in archive if item.isfile()}


def test_complete_runtime_bytes_manifest_permissions_and_git_exclusion(worktrees):
    main, run = worktrees
    event = record(run)
    state = run / ".architect-team"
    reviews = state / "reviews" / "nested"
    reviews.mkdir(parents=True)
    (reviews / "task report.json").write_bytes(b'{"accepted":true,"private_local_detail":"keep exact bytes"}\n')
    (reviews / "binary.dat").write_bytes(bytes(range(256)))
    (state / "decisions.jsonl").write_bytes(b'{"choice":"native platform"}\n')
    expected = {".architect-team/" + str(path.relative_to(state)).replace(os.sep, "/"): path.read_bytes()
                for path in state.rglob("*") if path.is_file()}
    with preservation.preserve_run_audit_state(run) as archived:
        assert archived is not None and archived.is_file()
        assert archived.parent == main / trace.TRACE_RELATIVE_PATH / "worktree-archives"
        members = archive_members(archived)
        assert all(members[name] == content for name, content in expected.items())
        assert not any("project.txt" in name for name in members)
        manifest = json.loads(members["MANIFEST.json"])
        assert manifest["schema"] == preservation.SCHEMA
        assert manifest["original_workspace"] == str(run.resolve())
        assert manifest["main_workspace"] == str(main.resolve())
        assert manifest["source_head"] == git(run, "rev-parse", "HEAD").strip()
        assert manifest["local_only"] is True and manifest["symlinks_followed"] is False
        companion = archived.with_name(archived.name.removesuffix(".tar.gz") + ".manifest.json")
        receipt = json.loads(companion.read_text(encoding="utf-8"))
        assert receipt["archive_sha256"] == hashlib.sha256(archived.read_bytes()).hexdigest()
        assert event["event_id"].encode() in b"".join(members.values())
        if os.name != "nt":
            assert stat.S_IMODE(archived.stat().st_mode) == 0o600
            assert stat.S_IMODE(companion.stat().st_mode) == 0o600
            assert stat.S_IMODE(archived.parent.stat().st_mode) == 0o700
        assert git(main, "status", "--short", "--untracked-files=all") == ""
        assert not (main / ".gitignore").exists()
        git(main, "worktree", "remove", "--force", str(run))
    assert not run.exists()
    assert archive_members(archived) == members


def test_no_trace_state_is_noop_without_git_probing(tmp_path, monkeypatch):
    state = tmp_path / ".architect-team" / "reviews"
    state.mkdir(parents=True)
    (state / "legacy.json").write_text("legacy", encoding="utf-8")
    monkeypatch.setattr(trace, "_git", lambda *args, **kwargs: pytest.fail("legacy cleanup probed Git"))
    with preservation.preserve_run_audit_state(tmp_path) as archived:
        assert archived is None
    with preservation.preserve_run_audit_state(tmp_path / "removed") as archived:
        assert archived is None
    assert (state / "legacy.json").read_text(encoding="utf-8") == "legacy"


def test_destination_is_primary_even_from_another_cwd_and_wrong_override_refuses(worktrees, monkeypatch):
    main, run = worktrees
    peer = main.parent / "peer"
    git(main, "worktree", "add", "-b", "peer", str(peer))
    record(run)
    monkeypatch.chdir(peer)
    with preservation.preserve_run_audit_state(run) as archived:
        assert archived.is_relative_to(main)
    with pytest.raises(preservation.PreservationError, match="not the primary"):
        with preservation.preserve_run_audit_state(run, peer):
            pytest.fail("wrong checkout entered cleanup")
    assert not (peer / ".architect-team").exists()


def test_primary_cannot_archive_itself(worktrees):
    main, _ = worktrees
    record(main)
    with pytest.raises(preservation.PreservationError, match="itself"):
        with preservation.preserve_run_audit_state(main):
            pytest.fail("primary cleanup was permitted")
    assert not (main / trace.TRACE_RELATIVE_PATH / "worktree-archives").exists()


@pytest.mark.parametrize("relative", [".architect-team", ".architect-team/traces"])
def test_source_root_links_refuse_without_reading_target(worktrees, tmp_path, relative):
    main, run = worktrees
    external = tmp_path / "external"
    external.mkdir()
    (external / "private.txt").write_text("not runtime evidence", encoding="utf-8")
    link = run / relative
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(external, target_is_directory=True)
    except OSError:
        pytest.skip("symlink privilege unavailable")
    with pytest.raises(preservation.PreservationError):
        with preservation.preserve_run_audit_state(run):
            pytest.fail("source root link entered cleanup")
    assert not (main / ".architect-team").exists()
    assert (external / "private.txt").read_text(encoding="utf-8") == "not runtime evidence"


@pytest.mark.parametrize("relative", [".architect-team", ".architect-team/traces", ".architect-team/traces/worktree-archives"])
def test_destination_links_refuse_and_leave_source_and_external_untouched(worktrees, tmp_path, relative):
    main, run = worktrees
    event = record(run)
    external = tmp_path / "external"
    external.mkdir()
    link = main / relative
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(external, target_is_directory=True)
    except OSError:
        pytest.skip("symlink privilege unavailable")
    with pytest.raises(preservation.PreservationError):
        with preservation.preserve_run_audit_state(run):
            pytest.fail("linked destination entered cleanup")
    assert list(external.iterdir()) == []
    assert trace.read_events(run)[0]["event_id"] == event["event_id"]


def test_nested_links_are_metadata_and_never_read_targets(worktrees, tmp_path):
    main, run = worktrees
    record(run)
    external = tmp_path / "private"
    external.mkdir()
    content = b"external-sensitive-content-must-not-enter-the-snapshot"
    (external / "secret").write_bytes(content)
    state = run / ".architect-team"
    try:
        (state / "outside").symlink_to(external, target_is_directory=True)
        (state / "missing").symlink_to(tmp_path / "does-not-exist")
    except OSError:
        pytest.skip("symlink privilege unavailable")
    with preservation.preserve_run_audit_state(run) as archived:
        with tarfile.open(archived, "r:gz") as archive:
            names = archive.getnames()
            assert archive.getmember(".architect-team/outside").issym()
            assert archive.getmember(".architect-team/outside").linkname == str(external)
            assert archive.getmember(".architect-team/missing").issym()
            assert ".architect-team/outside/secret" not in names
        assert content not in b"".join(archive_members(archived).values())


@pytest.mark.parametrize("kind", ["hardlink", "fifo"])
def test_unsupported_runtime_files_refuse_before_cleanup(worktrees, kind):
    _, run = worktrees
    record(run)
    path = run / ".architect-team" / "unsupported"
    if kind == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("FIFO unavailable")
        os.mkfifo(path)
    else:
        os.link(run / "project.txt", path)
    with pytest.raises(preservation.PreservationError, match="special or hard-linked"):
        with preservation.preserve_run_audit_state(run):
            pytest.fail("unsupported evidence was silently omitted")
    assert path.exists()


@pytest.mark.parametrize("lock_name", [".trace.lock", ".export.lock"])
def test_busy_source_mutex_refuses_cleanup(worktrees, monkeypatch, lock_name):
    main, run = worktrees
    record(run)
    monkeypatch.setattr(trace, "LOCK_TIMEOUT_SECONDS", 0.05)
    with trace._store(run) as (_, traces), trace._mutex(traces, lock_name):
        with pytest.raises(preservation.PreservationError):
            with preservation.preserve_run_audit_state(run):
                pytest.fail("busy writer or exporter entered cleanup")
    assert run.exists()
    assert not (main / ".architect-team").exists()


def test_source_mutex_is_held_through_cleanup_and_main_is_available(worktrees, monkeypatch):
    main, run = worktrees
    record(run)
    monkeypatch.setattr(trace, "LOCK_TIMEOUT_SECONDS", 0.05)
    with preservation.preserve_run_audit_state(run) as archived:
        with pytest.raises(trace.TraceBusy):
            record(run)
        with trace._store(run) as (_, traces):
            with pytest.raises(trace.TraceBusy):
                with trace._mutex(traces, ".export.lock"):
                    pytest.fail("export lock released before deletion")
        assert record(main)["event_type"] == "review.result"
    assert record(run)["event_type"] == "review.result"
    assert archived.is_file()


def test_subprocess_writer_is_not_accepted_during_preservation(worktrees):
    _, run = worktrees
    event = record(run)
    script = ("from hooks import decision_trace as t; import sys; "
              "t.LOCK_TIMEOUT_SECONDS=0.05; "
              "r=t.best_effort_record(sys.argv[1],event_type='decision',summary='late writer'); "
              "print(r)")
    with preservation.preserve_run_audit_state(run) as archived:
        result = subprocess.run([sys.executable, "-c", script, str(run)],
                                cwd=Path(__file__).resolve().parents[1], capture_output=True,
                                text=True, encoding="utf-8", timeout=10)
        assert result.returncode == 0
        assert "lock_timeout" in result.stdout and "'status': 'error'" in result.stdout
    assert [row["event_id"] for row in trace.read_events(run)] == [event["event_id"]]
    assert event["event_id"].encode() in b"".join(archive_members(archived).values())


def test_main_trace_writes_work_during_compression(worktrees, monkeypatch):
    main, run = worktrees
    record(run)
    original = preservation._verify_archive
    def inspect(*args, **kwargs):
        assert record(main)["summary"] == "Independent review accepted"
        return original(*args, **kwargs)
    monkeypatch.setattr(preservation, "_verify_archive", inspect)
    with preservation.preserve_run_audit_state(run) as archived:
        assert archived.is_file()


def test_snapshot_change_refuses_then_retry_keeps_all_bytes(worktrees, monkeypatch):
    main, run = worktrees
    record(run)
    original = preservation._verify_archive
    def mutate(*args, **kwargs):
        result = original(*args, **kwargs)
        (run / ".architect-team" / "late-review.json").write_bytes(b'{"accepted":false}\n')
        return result
    monkeypatch.setattr(preservation, "_verify_archive", mutate)
    with pytest.raises(preservation.PreservationError, match="changed during snapshot"):
        with preservation.preserve_run_audit_state(run):
            pytest.fail("incomplete snapshot entered cleanup")
    assert run.exists()
    assert list((main / trace.TRACE_RELATIVE_PATH / "worktree-archives").iterdir()) == []
    monkeypatch.setattr(preservation, "_verify_archive", original)
    with preservation.preserve_run_audit_state(run) as archived:
        assert archive_members(archived)[".architect-team/late-review.json"] == b'{"accepted":false}\n'


@pytest.mark.parametrize("failure", ["write", "verify", "receipt"])
def test_archive_failure_never_enters_cleanup_and_retry_is_safe(worktrees, monkeypatch, failure):
    main, run = worktrees
    event = record(run)
    original_open, original_verify, original_atomic = trace._Directory.open, preservation._verify_archive, trace._Directory.atomic
    def fail_open(directory, name, flags, *args, **kwargs):
        if name.endswith(".tar.gz.tmp") and flags & os.O_WRONLY:
            raise OSError("simulated full disk")
        return original_open(directory, name, flags, *args, **kwargs)
    def fail_verify(*args, **kwargs):
        raise preservation.PreservationError("simulated corrupt archive")
    def fail_atomic(directory, name, data):
        if name.endswith(".manifest.json"):
            raise OSError("simulated receipt failure")
        return original_atomic(directory, name, data)
    with monkeypatch.context() as patch:
        if failure == "write":
            patch.setattr(trace._Directory, "open", fail_open)
        elif failure == "verify":
            patch.setattr(preservation, "_verify_archive", fail_verify)
        else:
            patch.setattr(trace._Directory, "atomic", fail_atomic)
        with pytest.raises(preservation.PreservationError):
            with preservation.preserve_run_audit_state(run):
                pytest.fail("failed archive entered cleanup")
    assert trace.read_events(run)[0]["event_id"] == event["event_id"]
    with preservation.preserve_run_audit_state(run) as archived:
        assert archived.is_file()
    assert not list(archived.parent.glob("*.tmp"))


def test_existing_archive_receipts_are_never_overwritten(worktrees):
    _, run = worktrees
    record(run)
    with preservation.preserve_run_audit_state(run) as first:
        first_bytes = first.read_bytes()
    record(run, outcome="accepted")
    with preservation.preserve_run_audit_state(run) as second:
        assert first != second
    assert first.read_bytes() == first_bytes
    assert len(list(first.parent.glob("*.tar.gz"))) == 2


def test_tracked_destination_and_unverifiable_git_refuse(worktrees, monkeypatch):
    main, run = worktrees
    record(run)
    destination = main / trace.TRACE_RELATIVE_PATH
    destination.mkdir(parents=True)
    (destination / "tracked.json").write_text("tracked", encoding="utf-8")
    git(main, "add", "-f", str(destination / "tracked.json"))
    with pytest.raises(preservation.PreservationError):
        with preservation.preserve_run_audit_state(run):
            pytest.fail("tracked private destination entered cleanup")
    git(main, "reset", "--", str(destination / "tracked.json"))
    original = trace._git
    def fail_probe(workspace, *args, **kwargs):
        if args == ("rev-parse", "--git-common-dir"):
            return subprocess.CompletedProcess([], 128, "", "inspection failed")
        return original(workspace, *args, **kwargs)
    monkeypatch.setattr(trace, "_git", fail_probe)
    with pytest.raises(preservation.PreservationError, match="Git worktree ownership"):
        with preservation.preserve_run_audit_state(run):
            pytest.fail("unverified primary entered cleanup")
    assert run.is_dir()


def test_stale_unrelated_worktree_registration_does_not_block_preservation(worktrees):
    main, run = worktrees
    peer = main.parent / "stale-peer"
    git(main, "worktree", "add", "-b", "stale-peer", str(peer))
    peer.rename(main.parent / "moved-peer")
    record(run)
    with preservation.preserve_run_audit_state(run) as archived:
        assert archived.is_relative_to(main)


def test_replaced_state_root_is_not_treated_as_the_captured_directory(worktrees, monkeypatch):
    _, run = worktrees
    record(run)
    original = preservation._verify_archive
    state = run / ".architect-team"
    def replace(*args, **kwargs):
        result = original(*args, **kwargs)
        state.rename(run / ".retained-original-state")
        state.mkdir()
        (state / "new-review.json").write_bytes(b'{"fresh":true}')
        return result
    monkeypatch.setattr(preservation, "_verify_archive", replace)
    with pytest.raises(preservation.PreservationError, match="replaced"):
        with preservation.preserve_run_audit_state(run):
            pytest.fail("unpreserved replacement state entered cleanup")
    assert (state / "new-review.json").read_bytes() == b'{"fresh":true}'
