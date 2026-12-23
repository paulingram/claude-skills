"""Real Git regressions at engagement, independent review, commit and publication."""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hooks import git_identity, run_continuity
from hooks.pretool_skill_gate import check_payload
from tests.helpers.module_loader import load_module
from tests.test_engineering_review_contract import _fresh, _fresh_git_run, _result, engineering

ROOT = Path(__file__).resolve().parents[1]
AUDIT = ROOT / "hooks/pipeline-completion-audit.py"


def _git(root, *args):
    return subprocess.check_output(["git", *args], cwd=root, encoding="utf-8").strip()


def _wrapper(root, *args):
    return subprocess.run(
        [sys.executable, str(ROOT / "hooks/git_identity.py"), "--cwd", str(root), "git", "--", *args],
        cwd=root, capture_output=True, encoding="utf-8",
    )


def _audit(root):
    return subprocess.run([sys.executable, str(AUDIT), "--check", "--final"],
                          cwd=root, capture_output=True, encoding="utf-8")


def _review(root):
    review = engineering(root, producer="lead-1")
    verdict = root / ".architect-team/master-review/audit-1.json"
    verdict.parent.mkdir(exist_ok=True)
    verdict.write_text(json.dumps({"overall": "pass", "engineering_review": review}), encoding="utf-8")
    return verdict


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "work"
    _fresh_git_run(root)
    git_identity.record(root, "Fixture", "fixture@example.invalid")
    _git(root, "init", "-q", "--bare", str(tmp_path / "remote"))
    _git(root, "remote", "add", "origin", str(tmp_path / "remote"))
    return root


@pytest.mark.parametrize("change", ["old", "staged-only", "mixed", "mode", "runtime"])
def test_precommit_detects_changes_omitted_by_a_plain_working_diff(repo, change):
    _review(repo)
    target = repo / "src/x.py"
    _git(repo, "add", "src/x.py")
    assert _audit(repo).returncode == 0
    extra = repo / "src/old copy.py"
    if change == "old":
        extra.write_text("unreviewed", encoding="utf-8")
        os.utime(extra, (1, 1))
    elif change == "staged-only":
        extra.write_text("unreviewed", encoding="utf-8")
        _git(repo, "add", str(extra))
        extra.unlink()
    elif change == "mixed":
        original = target.read_bytes()
        target.write_bytes(b"other bytes")
        _git(repo, "add", "src/x.py")
        target.write_bytes(original)
    elif change == "mode":
        _git(repo, "update-index", "--chmod=+x", "src/x.py")
    else:
        _git(repo, "add", "-f", ".architect-team/active-run.json")
    assert _audit(repo).returncode == 2
    result = _wrapper(repo, "commit", "-m", "reviewed")
    assert result.returncode == 2, result
    assert _git(repo, "rev-list", "--count", "HEAD") == "1"


def test_commit_isolates_prior_staging_and_publishes_exact_reviewed_tree(repo):
    owner = repo / "owner work"
    owner.write_text("owner staged", encoding="utf-8")
    _git(repo, "add", owner.name)
    owner.write_text("owner unstaged", encoding="utf-8")
    (repo / "owner private").write_text("private", encoding="utf-8")
    run_continuity.mark_complete(repo)
    _fresh(repo)
    _review(repo)
    assert _wrapper(repo, "commit", "-m", "not staged").returncode == 2
    _git(repo, "add", "src/x.py")
    result = _wrapper(repo, "-C", str(repo), "commit", "-m", "reviewed")
    assert result.returncode == 0, result
    assert _git(repo, "ls-tree", "-r", "--name-only", "HEAD") == "src/x.py"
    assert _git(repo, "diff", "--cached", "--name-only") == owner.name
    assert _git(repo, "show", ":owner work") == "owner staged"
    assert owner.read_text(encoding="utf-8") == "owner unstaged"
    branch = _git(repo, "branch", "--show-current")
    result = _wrapper(repo, "push", "-u", "origin", branch)
    assert result.returncode == 0, result
    assert _git(repo, "rev-parse", "@{upstream}") == _git(repo, "rev-parse", "HEAD")


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable Git hook")
def test_hook_rewrite_survives_locally_but_cannot_be_published(repo):
    _review(repo)
    _git(repo, "add", "src/x.py")
    hook = repo / ".git/hooks/pre-commit"
    hook.write_text("#!/bin/sh\nprintf 'rewritten' > src/x.py\ngit add src/x.py\n", encoding="utf-8")
    hook.chmod(0o755)
    result = _wrapper(repo, "commit", "-m", "changed")
    assert result.returncode == 2 and "changed during commit" in result.stderr
    assert _git(repo, "show", "HEAD:src/x.py") == "rewritten"
    # Restoring the reviewed worktree and stage cannot hide a bad committed object.
    _review(repo)
    _git(repo, "add", "src/x.py")
    result = _wrapper(repo, "push", "origin", _git(repo, "branch", "--show-current"))
    assert result.returncode == 2, result
    assert not _git(repo, "ls-remote", "origin")


def test_intermediate_commits_never_authorize_publication(repo):
    (repo / "red").write_text("red", encoding="utf-8")
    _git(repo, "add", "red")
    args = ("commit", "--intermediate", "-m", "local reproduction")
    assert _wrapper(repo, *args).returncode == 2
    run_continuity.update_marker(repo, phase="B2")
    result = _wrapper(repo, *args)
    assert result.returncode == 0, result
    branch = _git(repo, "branch", "--show-current")
    assert _wrapper(repo, "push", "origin", branch).returncode == 2
    run_continuity.mark_complete(repo)
    assert _wrapper(repo, "push", "origin", branch).returncode == 2
    assert not _git(repo, "ls-remote", "origin")


@pytest.mark.parametrize("phase", [None, "1", "8", "B8", "D8", "M7", "U9", "P9"])
def test_raw_shipping_is_guarded_even_with_an_explicit_author(repo, phase):
    run_continuity.update_marker(repo, phase=phase)
    for command in ('git -c user.name=Fixture -c user.email=fixture@example.invalid commit -m done',
                    'git push origin main'):
        code, message = check_payload({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(repo)})
        assert code == 2 and "exact tree" in message


@pytest.mark.parametrize("where", ["record", "result", "history", "record-history"])
def test_mismatched_serialized_final_reviewer_results_block(repo, where):
    recorder = load_module(ROOT / "scripts/converge/record.py", "shipping_converge")
    result = _result(repo)
    result["history"][-1]["verdicts"] = result["verdicts"]
    result = json.loads(json.dumps(result))
    recorder.declare(repo, "master-review", "MASTER REVIEW COMPLETE", 3)
    assert recorder.record(repo, "master-review", copy.deepcopy(result))["satisfied"]
    view = result["record"] if "record" in where else result
    if "history" in where:
        view = view["history"][-1]
    view["verdicts"][0]["status"] = "reject"
    assert not recorder.record(repo, "master-review", result)["satisfied"]


@pytest.mark.parametrize("condition", ["clean", "advanced-main", "hook-rewrite"])
def test_merge_verifies_source_and_actual_merged_tree_before_push_or_prune(tmp_path, monkeypatch, condition):
    from tests.test_auto_merge_main import _create_worktree_on_branch, _init_main_repo

    if condition == "hook-rewrite" and os.name == "nt":
        pytest.skip("POSIX executable Git hook")
    module = load_module(ROOT / "scripts/setup/worktree_lifecycle.py", "shipping_merge")
    main = tmp_path / "main"
    _init_main_repo(main)
    git_identity.record(main, "Fixture", "fixture@example.invalid")
    source = tmp_path / "run"
    branch = "architect-team/exact"
    _create_worktree_on_branch(main, source, branch)
    _fresh(source)
    _review(source)
    _git(source, "add", "src/x.py")
    assert _wrapper(source, "commit", "-m", "reviewed").returncode == 0
    if condition == "advanced-main":
        (main / "other").write_text("target changed", encoding="utf-8")
        _git(main, "add", "other")
        _git(main, "commit", "-qm", "advanced main")
    if condition == "hook-rewrite":
        hook = main / ".git/hooks/post-merge"
        hook.write_text("#!/bin/sh\nprintf 'different' > src/x.py\ngit commit -qam changed\n", encoding="utf-8")
        hook.chmod(0o755)
    monkeypatch.chdir(main)
    result = module.merge_branch_to_main_and_prune(branch, worktree_path=str(source), push=True)
    if condition == "clean":
        assert result["pushed"] and result["worktree_removed"], result
    else:
        assert not result["pushed"] and not result["worktree_removed"], result
        assert source.exists()
        assert result["reason"] == ("integrate-target-and-repeat-review" if condition == "advanced-main"
                                    else "merge-tree-changed-review-required")


def test_linked_worktree_cannot_bypass_review_via_parent_or_command_options(repo, tmp_path):
    child = tmp_path / "child"
    _git(repo, "worktree", "add", "-b", "child", str(child))
    _fresh(child)
    (child / "other").write_text("unreviewed", encoding="utf-8")
    _git(child, "add", "other")
    run_continuity.marker_path(repo).unlink()
    result = _wrapper(repo, "-C", str(child), "commit", "-m", "untested")
    assert result.returncode == 2
    assert _git(child, "rev-list", "--count", "HEAD") == "1"
    for command in ('git commit -m --dry-run', 'git push --dry-run --no-dry-run origin child',
                    'git push --delete --no-delete origin child', 'git push origin child'):
        payload = {"tool_name": "Bash", "tool_input": {"command": f'cd "{child}" && {command}'},
                   "cwd": str(repo)}
        assert check_payload(payload)[0] == 2, command
    for command in ('git push --dry-run origin child', 'git push origin --delete child',
                    'echo git push origin child'):
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(child)}
        assert check_payload(payload)[0] == 0, command


@pytest.mark.parametrize("mutation", [
    lambda r: r["record"].update(kind="unrelated"),
    lambda r: r["record"].update(promise="OTHER TASK"),
    lambda r: r["record"].update(schema="bogus"),
    lambda r: r["record"].update(rounds=0),
    lambda r: r["history"][-1].update(fix_result={"changed": ["src/x.py"]}),
    lambda r: r["verdicts"][1]["engineering_review"].update(reviewer="REVIEWER-0"),
])
def test_master_convergence_matches_the_declared_gate_and_final_review(repo, mutation):
    recorder = load_module(ROOT / "scripts/converge/record.py", "shipping_metadata")
    declaration = ("master-review", "MASTER REVIEW COMPLETE", 3)
    recorder.declare(repo, *declaration)
    result = _result(repo)
    valid = recorder.record(repo, "master-review", result)
    assert valid["satisfied"]
    mutation(result)
    path = Path(valid["record_path"])
    data = json.loads(path.read_text(encoding="utf-8"))
    data["result"] = result
    path.write_text(json.dumps(data), encoding="utf-8")
    audit = load_module(AUDIT, "shipping_check")
    assert audit._audit_declared_gates(repo / ".architect-team")
    assert not recorder.record(repo, "master-review", result)["satisfied"]


def test_main_checkout_cannot_publish_unreviewed_linked_ref_or_supply_fake_run_path(repo, tmp_path, monkeypatch):
    run_continuity.marker_path(repo).unlink()
    child = tmp_path / "linked"
    branch = "architect-team/target"
    _git(repo, "worktree", "add", "-b", branch, str(child))
    _fresh(child)
    run_continuity.update_marker(child, phase="B2")
    (child / "red").write_text("reproduction", encoding="utf-8")
    _git(child, "add", "red")
    result = _wrapper(child, "commit", "--intermediate", "-m", "red")
    assert result.returncode == 0, result
    for ref in (branch, f"refs/heads/{branch}:refs/heads/other", _git(child, "rev-parse", "HEAD"), "--all",
                f"{branch}^0:refs/heads/copy", f"refs/heads/{branch}~0:refs/heads/other"):
        command = f"git push origin {ref}"
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(repo)}
        assert check_payload(payload)[0] == 2, ref
        assert _wrapper(repo, "push", "origin", ref).returncode == 2, ref
    lifecycle = load_module(ROOT / "scripts/setup/worktree_lifecycle.py", "linked_merge")
    monkeypatch.chdir(repo)
    for source in (str(tmp_path / "wrong"), None):
        result = lifecycle.merge_branch_to_main_and_prune(
            branch, source, against=_git(repo, "branch", "--show-current"),
        )
        assert not result["merged"] and not result["pushed"], result
    assert not _git(repo, "ls-remote", "origin")


def test_private_trace_in_intermediate_history_blocks_publication_even_after_removal(repo):
    trace = repo / ".architect-team/traces/private-test.json"
    trace.parent.mkdir(parents=True, exist_ok=True)
    trace.write_text('{"fixture":true}', encoding="utf-8")
    _git(repo, "add", "-f", str(trace))
    identity = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid")
    _git(repo, *identity, "commit", "-qm", "private")
    _git(repo, "rm", "--cached", str(trace))
    _git(repo, *identity, "commit", "-qm", "removed")
    _review(repo)
    _git(repo, "add", "src/x.py")
    result = _wrapper(repo, "commit", "-m", "reviewed")
    assert result.returncode == 2 and "private records" in result.stderr
    _git(repo, *identity, "commit", "-qm", "reviewed")
    result = _wrapper(repo, "push", "origin", _git(repo, "branch", "--show-current"))
    assert result.returncode == 2 and "private records" in result.stderr
    assert trace.exists() and not _git(repo, "ls-remote", "origin")


def test_orphaned_master_review_cannot_publish_with_missing_run_marker(repo):
    _review(repo)
    _git(repo, "add", "src/x.py")
    assert _wrapper(repo, "commit", "-m", "reviewed").returncode == 0
    run_continuity.marker_path(repo).unlink()
    result = _wrapper(repo, "push", "origin", _git(repo, "branch", "--show-current"))
    assert result.returncode == 2 and "restore" in result.stderr
    assert not _git(repo, "ls-remote", "origin")


def test_convergence_checks_actual_staged_objects(repo):
    recorder = load_module(ROOT / "scripts/converge/record.py", "shipping_index")
    recorder.declare(repo, "master-review", "MASTER REVIEW COMPLETE", 3)
    result = _result(repo)
    source = repo / "src/x.py"
    original = source.read_bytes()
    source.write_bytes(b"other")
    _git(repo, "add", str(source))
    source.write_bytes(original)
    summary = recorder.record(repo, "master-review", result)
    assert not summary["satisfied"] and any("staged" in reason for reason in summary["reasons"])


@pytest.mark.parametrize("condition", ["green", "red", "advanced", "wrong-path", "no-push"])
def test_linked_mini_fast_forward_keeps_source_until_final_trace(tmp_path, monkeypatch, condition):
    from tests.test_auto_merge_main import _create_worktree_on_branch, _init_main_repo

    module = load_module(ROOT / "scripts/setup/worktree_lifecycle.py", "shipping_mini")
    main = tmp_path / "main"
    _init_main_repo(main)
    git_identity.record(main, "Fixture", "fixture@example.invalid")
    source = tmp_path / "mini"
    branch = "mini/feature"
    _create_worktree_on_branch(main, source, branch)
    run_continuity.engage_marker(source, "mini-architect-team-pipeline", "lead-1")
    if condition != "red":
        _review(source)
        _git(source, "add", "src/x.py")
        assert _wrapper(source, "commit", "-m", "reviewed").returncode == 0
    if condition == "advanced":
        _git(main, "commit", "--allow-empty", "-qm", "advanced")
    previous = _git(main, "rev-parse", "HEAD")
    monkeypatch.chdir(main)
    result = module.merge_branch_to_main_and_prune(
        branch, str(main if condition == "wrong-path" else source),
        mini_fast_forward=True, push=condition != "no-push",
    )
    assert source.exists() and run_continuity.read_marker(source)["status"] == "active"
    assert not result["worktree_removed"] and not result["branch_deleted"]
    if condition == "green":
        assert result["pushed"] and result["reason"] == "merged-awaiting-mini-closeout", result
        assert _git(main, "rev-parse", "main") == _git(source, "rev-parse", "HEAD")
    else:
        assert not result["pushed"] and not result["merged"], result
        assert _git(main, "rev-parse", "HEAD") == previous
