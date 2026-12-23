"""Local Codex bindings for CT6 skills, tasks, profiles and setup."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

from bridge import (
    ROOT,
    Blocked,
    configure,
    decision_trace,
    pretool_skill_gate,
    require,
    run_hook,
    timings_log,
)
from worktrees import bind


def identifier(value):
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", value):
        raise ValueError(f"invalid identifier: {value!r}")
    return value


def task(args):
    sid = identifier(args.session or os.environ.get("CODEX_THREAD_ID", ""))
    configure(os.getcwd(), sid)
    directory = Path(os.environ["CT6_TASKS_ROOT"]) / sid
    if args.action == "list":
        return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(directory.glob("*.json"))]
    key = identifier(args.id)
    path = directory / (key + ".json")
    if args.action == "get":
        return json.loads(path.read_text(encoding="utf-8"))
    directory.mkdir(parents=True, exist_ok=True)
    if directory.is_symlink() or path.is_symlink():
        raise ValueError("refusing symlink in task store")
    # Only one writer per task. Keep the old file visible during validation.
    lock = path.with_suffix(".lock")
    lock.touch(exist_ok=False)
    try:
        event = {"session_id": sid, "cwd": os.getcwd(), "task_id": key}
        timing = None
        if args.action == "create":
            if path.exists():
                raise ValueError(f"task {key} already exists")
            row = {
                "id": key,
                "subject": args.subject,
                "status": "pending",
                "description": args.description,
                "owner": args.owner,
            }
            timing = "TaskCreated"
        else:
            row = json.loads(path.read_text(encoding="utf-8"))
            if row["status"] in ("completed", "deleted"):
                raise ValueError("closed task")
            if args.owner is not None:
                row["owner"] = args.owner
            if args.status:
                row["status"] = args.status
            payload = dict(event, tool_name="TaskUpdate", tool_input={"taskId": key, **row})
            require(pretool_skill_gate.check_payload(dict(payload, hook_event_name="PreToolUse")))
            if row["status"] == "completed":
                run_hook("review-gate-task.py", dict(payload, hook_event_name="PostToolUse"))
                timing = "TaskCompleted"
        if row["status"] == "deleted":
            path.unlink()
        else:
            with tempfile.TemporaryDirectory(dir=directory) as temp:
                stage = Path(temp) / path.name
                stage.write_text(json.dumps(row) + "\n", encoding="utf-8")
                stage.replace(path)
        if timing:
            timings_log.handle_event(dict(event, hook_event_name=timing, task=row), Path.cwd())
            decision_trace.best_effort_event(dict(event, hook_event_name=timing, task=row), Path.cwd())
        else:
            decision_trace.best_effort_record(
                Path.cwd(), event_type="plan.changed", summary="CT6 task state updated",
                outcome=row["status"], session_id=sid, task_id=key,
                agent_id=row.get("owner"), metadata={"source": "codex-task-board"},
            )
        return row
    finally:
        lock.unlink()


def profiles(project):
    directory = project.resolve() / ".codex/agents"
    directory.mkdir(parents=True, exist_ok=True)
    sources = sorted((ROOT / "profiles").glob("*.toml"))
    for source in sources:
        target = directory / source.name
        if target.is_symlink() or (target.exists() and source.read_bytes() != target.read_bytes()):
            raise ValueError(f"preserving existing agent, resolve conflict first: {target}")
    for source in sources:
        target = directory / source.name
        if not target.exists():
            with target.open("xb") as out:
                out.write(source.read_bytes())
    return {"directory": str(directory), "agents": len(sources)}


def setup(args):
    from scripts.setup import setup as shared

    rows = []
    for name, check in (("python", shared.check_python_version), ("node", shared.check_node_version)):
        ok, detail = check()
        rows.append((name, "present" if ok else "failed", detail))
    rows.append(("codex", "present" if shutil.which("codex") else "missing", shutil.which("codex")))
    rows.append(
        (
            "openspec-propose",
            "present" if (ROOT / "skills/openspec-propose/SKILL.md").is_file() else "missing",
            "bundled skill",
        )
    )
    for check in (shared.ensure_openspec, shared.ensure_python_test_tools, shared.ensure_playwright):
        rows.append(check(args.check_only, args.force_reinstall))
    if args.project_root:
        project = args.project_root.resolve(strict=True)
        rows.append(shared.check_publish_config(project, args.check_only, args.no_prompt, args.yes))
        rows.append(shared.build_first_homepage(project, args.check_only))
    shared._print_report(rows, [], [])
    return int(any(status in {"failed", "missing", "fail"} for _, status, _ in rows))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="verb", required=True)
    sub.add_parser("skill").add_argument("name", type=identifier)
    sub.add_parser("read").add_argument("chapter")
    sub.add_parser("profiles").add_argument("project", type=Path)
    install = sub.add_parser("setup")
    for option in ("check-only", "force-reinstall", "no-prompt", "yes"):
        install.add_argument("--" + option, action="store_true")
    install.add_argument("--project-root", type=Path)
    checkout = sub.add_parser("bind")
    checkout.add_argument("target", nargs="?", type=Path)
    checkout.add_argument("--session", default=os.environ.get("CODEX_THREAD_ID", ""))
    board = sub.add_parser("task")
    board.add_argument("--session", help="lead session id, defaults to CODEX_THREAD_ID")
    actions = board.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    for action in ("get", "create", "update"):
        cmd = actions.add_parser(action)
        cmd.add_argument("id")
        if action != "get":
            cmd.add_argument("--owner")
        if action == "create":
            cmd.add_argument("subject")
            cmd.add_argument("--description", default="")
        elif action == "update":
            cmd.add_argument("--status", choices=["pending", "in_progress", "completed", "deleted"])
    args = parser.parse_args()
    if args.verb == "skill":
        body = (ROOT / "skills" / args.name / "SKILL.md").read_text(encoding="utf-8")
        if args.name == "ct6-unlock":
            raise ValueError("only an explicit user invocation can release a hold")
        print(f"CT6-SKILL {args.name}\n{body}")
    elif args.verb == "bind":
        print(bind(Path.cwd(), args.session, args.target))
    elif args.verb == "read":
        chapter = (ROOT / args.chapter).resolve()
        if not chapter.is_relative_to(ROOT) or chapter.suffix != ".md":
            raise ValueError("expected a plugin markdown chapter")
        text = chapter.read_text(encoding="utf-8")
        print(f"CT6-READ {chapter.relative_to(ROOT).as_posix()}\n{text}")
    elif args.verb == "setup":
        return setup(args)
    else:
        print(json.dumps(profiles(args.project) if args.verb == "profiles" else task(args), indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, Blocked) as error:
        sys.exit(f"CT6: {error}")
