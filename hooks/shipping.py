"""Bind the integrated engineering review to the Git tree being published.

The baseline and pre-existing edits are captured once at engagement. Git paths
are NUL-delimited. Compare object bytes and modes, never file dates or pretty
diffs. A private index keeps the owner's prior staging out of our commit.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path


class ShippingError(RuntimeError):
    """A candidate could not be verified. Leave all user work recoverable."""


def _git(root: Path, *args: str, env=None) -> bytes:
    try:
        return subprocess.run(
            ["git", *args], cwd=root, env=env, check=True, capture_output=True, timeout=30,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise ShippingError(f"cannot verify git {args[0]} in {root}: {exc}") from exc


def _oid(root: Path, *args: str, env=None) -> str:
    oid = _git(root, *args, env=env).strip().decode("ascii")
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", oid):
        raise ShippingError(f"git {args[0]} did not return an object ID")
    return oid


def _entries(root: Path, baseline: str, tree: str | None = None) -> dict:
    """Final mode and object for every path against baseline, including deletes."""
    refs = [baseline, tree] if tree else ["--cached", baseline]
    raw = _git(root, "diff", "--raw", "--no-ext-diff", "--no-abbrev",
               "--no-renames", "-z", *refs, "--").split(b"\0")
    entries = {}
    for header, path in zip(raw[::2], raw[1::2]):
        _, mode, _, oid, status = header.decode("ascii").split()
        if status not in {"A", "D", "M", "T"}:
            raise ShippingError(f"resolve the index before shipping {os.fsdecode(path)!r}")
        entries[os.fsdecode(path)] = [mode, oid]
    return entries


def _working_paths(root: Path, baseline: str) -> set[str]:
    changed = _git(root, "diff", "--name-only", "--no-renames", "-z", baseline, "--")
    others = _git(root, "ls-files", "--others", "--exclude-standard", "-z")
    return {os.fsdecode(p) for p in (changed + others).split(b"\0")
            if p and not p.startswith((b".architect-team/", b".git/"))}


def _signature(path: Path) -> list[int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return [info.st_mode, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def capture_prior_work(root: Path | str, baseline: str | None) -> dict | None:
    if not baseline:
        return None
    root = Path(root)
    try:
        return {
            "staged": _entries(root, baseline),
            "dirty": {p: _signature(root / p) for p in sorted(_working_paths(root, baseline))},
        }
    except (ShippingError, OSError):
        return None  # Final review reports an unavailable snapshot explicitly.


def _prior(marker: dict) -> dict:
    prior = marker.get("prior_work", {"staged": {}, "dirty": {}})
    if not isinstance(prior, dict) or not all(isinstance(prior.get(k), dict) for k in ("staged", "dirty")):
        raise ShippingError("cannot verify pre-run work; use a clean worktree and re-engage")
    return prior


def review_scope(root: Path, marker: dict, baseline: str, tree: str | None = None) -> tuple[list[str], dict]:
    """Return the run's full working diff and the actual objects to verify."""
    prior = _prior(marker)
    paths = _working_paths(root, baseline)
    staged = _entries(root, "HEAD")
    for path, original in prior["staged"].items():
        if staged.get(path) != original:
            raise ShippingError(f"pre-existing staging changed at {path!r}; preserve the owner's index")
        del staged[path]
    for path, original in prior["dirty"].items():
        if path in paths and path not in staged and original == _signature(root / path):
            paths.remove(path)
    if tree:
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", tree):
            raise ShippingError("expected a complete candidate tree ID")
        if _git(root, "rev-list", "--full-history", "-1", f"{baseline}..HEAD", "--", ".architect-team/"):
            raise ShippingError("run history contains private records; retain locally and publish only a clean history")
        entries = _entries(root, baseline, tree)
        if set(entries) != paths or any(entries.get(p) != obj for p, obj in staged.items()):
            raise ShippingError("candidate tree differs from the integrated diff; check staging and re-review")
    else:
        entries = staged
    if any(path.startswith(".architect-team/") for path in entries):
        raise ShippingError("run records must remain outside the product commit")
    if entries.keys() & (prior["dirty"].keys() | prior["staged"].keys()):
        raise ShippingError("candidate includes pre-existing work; isolate changes in a clean worktree")
    return sorted(paths | entries.keys()), entries


def check_objects(root: Path, entries: dict, review: dict) -> list[str]:
    """Compare Git blobs to the checked review, including mode-only changes."""
    artifacts = {a["path"].replace("\\", "/"): a for a in review["artifacts"]
                 if isinstance(a, dict) and isinstance(a.get("path"), str)}
    gaps = []
    for path, (mode, oid) in entries.items():
        artifact = artifacts.get(path, {})
        if mode == "000000":
            matches = artifact.get("deleted") is True
        else:
            matches = (mode in {"100644", "100755", "120000"}
                       and artifact.get("mode", "100644") == mode
                       and hashlib.sha256(_git(root, "cat-file", "blob", oid)).hexdigest()
                       == artifact.get("sha256"))
        if not matches:
            gaps.append(f"shipping tree: staged or committed bytes, mode or deletion differ for {path!r}")
    return gaps


def contract_marker(root: Path) -> dict | None:
    path = root / ".architect-team" / "active-run.json"
    try:
        marker = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if isinstance(marker, dict) and "engineering_review_contract" not in marker:
            for verdict in (path.parent / "master-review").glob("audit-*.json"):
                data = json.loads(verdict.read_text(encoding="utf-8"))
                if isinstance(data, dict) and "engineering_review" in data:
                    raise ShippingError("restore the original engineering run marker before shipping")
    except (ValueError, OSError) as exc:
        raise ShippingError(f"cannot verify run marker {path}") from exc
    if not isinstance(marker, dict):
        raise ShippingError(f"invalid run marker {path}")
    if "engineering_review_contract" in marker and marker.get("status") != "stood-down":
        return marker
    return None


def _audit(root: Path, tree: str) -> None:
    script = Path(__file__).with_name("pipeline-completion-audit.py")
    status = subprocess.call([sys.executable, str(script), "--check", "--final", "--ship-tree", tree], cwd=root)
    if status:
        raise ShippingError("final audit blocked shipping; resolve the reported gaps and re-review")


def verified_head(root: Path) -> tuple[str, str]:
    commit = _oid(root, "rev-parse", "--verify", "HEAD^{commit}")
    tree = _oid(root, "rev-parse", "--verify", f"{commit}^{{tree}}")
    _audit(root, tree)
    return commit, tree


def commit(root: Path, marker: dict, identity: list[str], args: list[str]) -> int:
    """Commit a verified index snapshot. The live index is never reset."""
    intermediate = args[:1] == ["--intermediate"]
    if intermediate:
        phase = re.sub(r"[\s_-]+", "", str(marker.get("phase")).lower()).removeprefix("phase")
        developing = {"3", "4", "5", "6", "b2", "b5", "m3", "m4", "m5", "m6",
                      "d3", "d4", "d5", "d6", "u4", "u5", "u6", "p4", "p5", "p6"}
        if (marker.get("status") != "active" or phase not in developing
                or any((root / ".architect-team/master-review").glob("audit-*.json"))):
            raise ShippingError("intermediate commits are limited to active development before master review")
        args = args[1:]
    if len(args) != 2 or args[0] not in {"-m", "--message", "-F", "--file"}:
        raise ShippingError("use commit -m <message> or -F <file> without path or index overrides")
    prior = _prior(marker)["staged"]
    with tempfile.TemporaryDirectory(prefix="ct6-index-") as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / "index"))
        _git(root, "read-tree", _oid(root, "write-tree"), env=env)
        if prior:
            _git(root, "--literal-pathspecs", "restore", "--source=HEAD", "--staged", "--", *prior, env=env)
        tree = _oid(root, "write-tree", env=env)
        if intermediate:
            # Local development may be red. Still protect staging and private records.
            baseline = marker.get("baseline_sha")
            if not isinstance(baseline, str) or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", baseline):
                raise ShippingError("intermediate commit requires the original run baseline")
            review_scope(root, marker, baseline)
        else:
            _audit(root, tree)
        status = subprocess.call(["git", *identity, "commit", *args], cwd=root, env=env)
        if not status and _oid(root, "rev-parse", "HEAD^{tree}") != tree:
            raise ShippingError("commit tree changed during commit; retain locally, re-review before pushing")
        return status


def push(root: Path, args: list[str]) -> int:
    """Pin the audited commit even if the branch moves while Git is running."""
    flags = [a for a in args if a.startswith("-")]
    operands = [a for a in args if not a.startswith("-")]
    if len(operands) != 2 or set(flags) - {"-u", "--set-upstream", "--force-with-lease"}:
        raise ShippingError("use push [-u] [--force-with-lease] <remote> <current-branch>")
    remote, branch = operands
    if branch != os.fsdecode(_git(root, "symbolic-ref", "--short", "HEAD").rstrip(b"\n")):
        raise ShippingError("only the reviewed current branch can be pushed")
    commit_id, _ = verified_head(root)
    refspec = f"{commit_id}:refs/heads/{branch}"
    opts = ["--force-with-lease"] if "--force-with-lease" in flags else []
    status = subprocess.call(["git", "push", *opts, remote, refspec], cwd=root)
    if not status and set(flags) & {"-u", "--set-upstream"}:
        status = subprocess.call(["git", "branch", "--set-upstream-to", f"{remote}/{branch}", branch], cwd=root)
    return status
