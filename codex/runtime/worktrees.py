"""Keep Codex hooks on the run checkout after CT6 changes worktrees."""

import re
import subprocess
from pathlib import Path


def binding(root, session):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", session):
        raise ValueError("expected lead session id")
    return root / ".architect-team/codex/bindings" / (session + ".txt")


def validate(root, target):
    # Resolve only Git-registered peers, never a free-form directory from state.
    raw = subprocess.check_output(["git", "worktree", "list", "--porcelain", "-z"], cwd=root)
    peers = {
        Path(item[9:].decode("utf-8")).resolve()
        for item in raw.split(b"\0")
        if item.startswith(b"worktree ")
    }
    if target not in peers or not target.is_dir():
        raise ValueError(f"expected an existing worktree of {root}: {target}")
    return target


def bind(root, session, target):
    path = binding(root, session)
    if not target:
        path.unlink(missing_ok=True)
        return root
    target = validate(root, target.resolve())
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as out:
        out.write(str(target))
    return target


def resolve(root, session):
    if not session:
        return root
    path = binding(root, session)
    if not path.exists():
        return root
    target = Path(path.read_text(encoding="utf-8")).resolve()
    if not target.exists():
        return root  # auto-cleanup has already removed the merged checkout
    return validate(root, target)
