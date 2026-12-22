"""Adapt local Codex events to the original CT6 gates. Never modify a rollout."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import worktrees

ROOT = Path(__file__).resolve().parent
HOOKS = ROOT / "hooks"
sys.path.insert(0, str(HOOKS))
from hooks import (
    decision_trace,
    deletion_guard,
    pretool_skill_gate,
    pretool_unilateral_override_guard,
    run_continuity,
    timings_log,
)


class Blocked(Exception):
    pass


def configure(cwd, sid):
    os.chdir(cwd)
    os.environ.update(
        CT6_STOP_HOLD_MODE="block", PYTHONUTF8="1", CLAUDE_SESSION_ID=sid, CLAUDE_PLUGIN_ROOT=str(ROOT)
    )
    os.environ.setdefault("CT6_TASKS_ROOT", str(Path.cwd() / ".architect-team/codex/tasks"))


def run_hook(script, payload):
    result = subprocess.run(
        [sys.executable, str(HOOKS / script)],
        input=json.dumps(payload),
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise Blocked(result.stderr.strip() or f"{script} failed ({result.returncode})")
    if result.stderr:
        print(result.stderr, file=sys.stderr, end="")
    return json.loads(result.stdout) if result.stdout.strip() else {}


def user_prompt(text):
    # Only an explicit, leading user invocation grants unlock. Do not accept
    # command markers embedded in quoted docs or a tool's output.
    text = re.sub(r"</?command-name\b[^>]*>", "", text, flags=re.IGNORECASE)
    return re.sub(
        r"^\s*\$architect-team:ct6-([a-z0-9-]+)(?=\s|$)",
        r"<command-name>/architect-team:\1</command-name>",
        text,
    )


def loaded(command, output):
    if not isinstance(command, str) or not isinstance(output, str):
        return None
    match = re.search(r"(?m)^CT6-SKILL ([a-z0-9-]+)$", output)
    if match and re.search(r"""ct6\.py["']?\s+skill\s+""" + re.escape(match[1]) + r"\s*$", command):
        return match[1]
    return None


def records(path, worker=False):
    """Use genuine UserMessage events, never echoed skill bodies or developer context."""
    calls = {}
    if not path or not Path(path).is_file():
        return
    with Path(path).open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            data = row.get("payload")
            if not isinstance(data, dict):
                data = {}
            kind = data.get("type")
            role, content = "assistant", None
            if row.get("type") == "compacted":
                yield {"type": "system", "subtype": "compact_boundary"}
                continue
            if row.get("type") == "event_msg":
                item = data.get("item") or {}
                if kind == "item_completed" and item.get("type") == "UserMessage":
                    text = "\n".join(
                        x.get("text", "") for x in item["content"] if x.get("type") == "text"
                    )
                elif kind == "user_message":
                    text = data.get("message", "")
                else:
                    continue
                role, content = "user", user_prompt(text)
            elif row.get("type") == "response_item":
                if kind == "message" and data.get("role") == "assistant":
                    content = "\n".join(x.get("text", "") for x in data["content"])
                elif kind == "function_call" and data.get("name") in ("exec_command", "shell_command"):
                    try:
                        args = json.loads(data["arguments"])
                        calls[data["call_id"]] = args.get("cmd", args.get("command"))
                    except (KeyError, ValueError, AttributeError):
                        continue
                elif kind == "function_call_output":
                    command = calls.pop(data.get("call_id"), None)
                    name = loaded(command, data.get("output"))
                    if name:
                        content = [{"type": "tool_use", "name": "Skill", "input": {"skill": name}}]
            if content:
                yield {
                    "type": role,
                    "timestamp": row.get("timestamp"),
                    "isSidechain": worker,
                    "message": {"role": role, "content": content},
                }


def require(result):
    code, message = result
    if code:
        raise Blocked(message)


def deletion(result):
    if not result:
        return {}
    decision = result["hookSpecificOutput"]
    if decision["permissionDecision"] != "allow":
        # Returning "ask" would let the command through in Codex.
        raise Blocked(
            decision["permissionDecisionReason"] + "\n" + decision.get("additionalContext", "")
        )
    hint = decision.get("additionalContext")
    return (
        {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": hint}}
        if hint
        else {}
    )


def pretool(payload):
    name = payload.get("tool_name")
    args = payload.get("tool_input")
    command = args.get("command", "") if isinstance(args, dict) else ""
    if name == "apply_patch":
        paths = re.findall(
            r"^\*\*\* (Add File|Update File|Delete File|Move to): (.+)$", command, re.MULTILINE
        )
        if not paths:
            raise Blocked("CT6 could not identify the patch targets")
        deleted = []
        for action, path in paths:
            path = path.strip()
            edit = dict(payload, tool_name="Edit", tool_input={"file_path": str(Path(path).absolute())})
            target = Path(path).resolve()
            if target.parent.name == ".codex" and target.name in {"config.toml", "hooks.json"}:
                raise Blocked("CT6 protects Codex configuration. Ask the user to edit it.")
            require(pretool_skill_gate.check_payload(edit))
            require(pretool_unilateral_override_guard.check_payload(edit))
            if action == "Delete File":
                deleted.append(path)
        if deleted:
            return deletion(
                deletion_guard.build_decision(deletion_guard.cmd_classify(deleted, os.getcwd()))
            )
        return {}
    if str(name).split(".")[-1] in ("spawn_agent", "spawn_agents_on_csv"):
        payload = dict(payload, tool_name="Agent")
    if name == "Bash" and re.search(
        r"""ct6\.py["']?\s+task\s+(?:--session(?:=|\s+)\S+\s+)?(create|update)\b""", command
    ):
        require(pretool_skill_gate.check_payload(dict(payload, tool_name="TaskCreate")))
    require(pretool_skill_gate.check_payload(payload))
    if name == "Bash":
        return deletion(deletion_guard.evaluate_payload(payload))
    return {}


def start(payload):
    # Only the portable directive. The Claude entry point also changes
    # Claude-specific model, gateway and credential settings.
    spec = importlib.util.spec_from_file_location("continuity", HOOKS / "sessionstart-run-continuity.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    directive = module.build_directive(payload)
    context = (
        f"CT6 plugin root: {ROOT}. Lead session: {payload.get('session_id')}. "
        "For CT6 work read CODEX.md there. " + directive
    )
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context}}


def log_activity(payload, name=None):
    """Record skill loads and chapter reads even when intake assigns the id later."""
    state = Path.cwd() / ".architect-team"
    marker = run_continuity.read_marker(Path.cwd()) or {}
    sid = payload.get("session_id") or ""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", sid) or marker.get("status") != "active":
        return
    if marker.get("session_id") != sid:
        return
    history = state / "run-history"
    pending = history / f"codex-{sid}-pending.jsonl"
    entry = None
    if name:
        entry = {"tool": "Skill", "args": {"skill": name}}
    elif payload.get("tool_name") == "Bash":
        command = payload["tool_input"].get("command", "")
        output = payload.get("tool_response")
        if isinstance(output, str) and output.startswith("CT6-READ ") and "ct6.py" in command:
            chapter = output.splitlines()[0][9:]
            entry = {"tool": "Read", "args": {"file_path": chapter}}
        elif "run_continuity.py" in command or "notify.py" in command:
            from hooks.vao.required_reads import phases_named_by

            phases = phases_named_by({"tool": "Bash", "args": {"command": command}})
            if phases:
                # Keep only the phase, never a notifier's arguments or secrets.
                entry = {"tool": "Bash", "phase": phases[0]}
    if not entry and not pending.exists():
        return
    intake = pretool_unilateral_override_guard._read_intake_state(Path.cwd()) or {}
    run = marker.get("run_id") or intake.get("run_id") or intake.get("runId")
    history.mkdir(parents=True, exist_ok=True)
    if entry:
        entry.update(
            ts=datetime.now(timezone.utc).isoformat(),
            session_id=sid,
            started_at=marker.get("started_at"),
        )
        with pending.open("a", encoding="utf-8") as out:
            print(json.dumps(entry), file=out)
    if run and re.fullmatch(r"[A-Za-z0-9_.-]+", str(run)) and pending.exists():
        ledger = history / f"{run}-toolcalls.jsonl"
        with ledger.open("a", encoding="utf-8") as out:
            for line in pending.read_text(encoding="utf-8").splitlines():
                if json.loads(line).get("started_at") == marker.get("started_at"):
                    print(line, file=out)
        pending.unlink()


def _dispatch(payload):
    event = payload["hook_event_name"]
    if event == "SessionStart":
        return start(payload)
    if event in ("Stop", "SubagentStart", "SubagentStop"):
        timings_log.handle_event(payload, Path.cwd())
    if event == "SubagentStop":
        role = (payload.get("agent_type") or "").removeprefix("ct6-")
        agent_id = payload.get("agent_id")
        if agent_id:
            for manifest in Path(".architect-team/teammates").glob("*.json"):
                try:
                    data = json.loads(manifest.read_text(encoding="utf-8"))
                except (ValueError, OSError):
                    continue
                if isinstance(data, dict) and data.get("agent_id") == agent_id:
                    role = manifest.stem
                    break
        return run_hook("teammate-idle-check.py", dict(payload, subagent_name=role))
    if event == "SubagentStart":
        return {}
    if event == "PreCompact":
        result = run_hook("precompact-closeout.py", payload)
        return {"systemMessage": result["systemMessage"]} if result.get("systemMessage") else {}
    if event == "PostToolUse":
        name = None
        if payload.get("tool_name") == "Bash":
            name = loaded(payload["tool_input"].get("command"), payload.get("tool_response"))
        if not name:
            log_activity(payload)
            return {}
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "transcript.jsonl"
        with path.open("w", encoding="utf-8") as out:
            for row in records(payload.get("transcript_path"), bool(payload.get("agent_id"))):
                print(json.dumps(row), file=out)
        payload = dict(payload, transcript_path=str(path))
        if event == "PreToolUse":
            return pretool(payload)
        if event == "PostToolUse":
            pretool_skill_gate.record_engagement(
                dict(payload, tool_name="Skill", tool_input={"skill": name})
            )
            log_activity(payload, name)
            return {}
        if event == "Stop":
            # A new project has no tasks yet. Never create project state for
            # a read-only command or treat an existing unreadable store as empty.
            tasks = Path(os.environ["CT6_TASKS_ROOT"])
            if (
                not tasks.exists()
                and not tasks.is_symlink()
                and tasks == Path.cwd() / ".architect-team/codex/tasks"
            ):
                empty = Path(temp) / "empty"
                empty.mkdir()
                os.environ["CT6_TASKS_ROOT"] = str(empty)
            return run_hook("pipeline-completion-audit.py", payload)
    raise ValueError(f"unknown hook {event}")


def dispatch(payload):
    """Trace observable lifecycle events without changing gate decisions."""
    decision_trace.best_effort_event(payload, Path.cwd())
    try:
        result = _dispatch(payload)
    except Blocked:
        decision_trace.best_effort_record(
            Path.cwd(), event_type="review.result",
            summary="Codex lifecycle gate rejected the requested action",
            outcome="rejected", session_id=payload.get("session_id"),
            agent_id=payload.get("agent_id"), task_id=payload.get("task_id"),
            metadata={"check_name": payload.get("hook_event_name"), "verdict": "blocked"},
        )
        raise
    if isinstance(result, dict) and result.get("decision") == "block":
        decision_trace.best_effort_record(
            Path.cwd(), event_type="review.result",
            summary="Codex completion audit kept the run open",
            outcome="rejected", session_id=payload.get("session_id"),
            agent_id=payload.get("agent_id"),
            metadata={"check_name": payload.get("hook_event_name"), "verdict": "blocked"},
        )
    return result


if __name__ == "__main__":
    try:
        payload = json.load(sys.stdin)
        sid = payload.get("session_id") or ""
        payload["cwd"] = str(worktrees.resolve(Path(payload["cwd"]), sid))
        configure(payload["cwd"], sid)
        result = dispatch(payload)
        if result:
            print(json.dumps(result))
    except Exception as error:  # noqa: BLE001 -- report adapter failures as hook blocks
        print(f"CT6: {error}", file=sys.stderr)
        sys.exit(2)
