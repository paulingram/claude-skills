"""One routing contract for building and verifying the two CT6 packages."""
import json

PYTHON = "$(command -v python3 || command -v python)"
BRIDGE = PYTHON + ' "${PLUGIN_ROOT}/bridge.py"'
_EDIT_GUARD = ["pretool_unilateral_override_guard"]
HOOKS = {
    "PreToolUse": {
        "*": ["pretool_skill_gate", "decision_trace"],
        "Edit": _EDIT_GUARD, "Write": _EDIT_GUARD, "NotebookEdit": _EDIT_GUARD,
        "Bash": ["deletion_guard"],
    },
    "PostToolUse": {
        "TaskUpdate": ["review-gate-task"], "Skill": ["pretool_skill_gate"], "*": ["decision_trace"],
    },
    "SessionStart": {"*": ["sessionstart-run-continuity", "decision_trace"]},
    "Stop": {"*": ["pipeline-completion-audit", "timings_log", "decision_trace"]},
    "SubagentStart": {"*": ["timings_log", "decision_trace"]},
    "SubagentStop": {"*": ["teammate-idle-check", "timings_log", "decision_trace"]},
    "PreCompact": {"*": ["precompact-closeout", "decision_trace"]},
    "TaskCreated": {"*": ["timings_log", "decision_trace"]},
    "TaskCompleted": {"*": ["review-gate-task", "timings_log", "decision_trace"]},
    "TeammateIdle": {"*": ["teammate-idle-check", "decision_trace"]},
}
# The local board covers task creation and completion. SubagentStop covers idle.
EVENTS = [event for event in HOOKS if event not in {"TaskCreated", "TaskCompleted", "TeammateIdle"}]


def codex_hooks():
    return {event: [{"hooks": [{"type": "command", "command": BRIDGE}]}] for event in EVENTS}


def check_wiring(path):
    wiring = json.loads(path.read_text(encoding="utf-8"))["hooks"]
    expected = {
        event: [(matcher, [PYTHON + ' "${CLAUDE_PLUGIN_ROOT}/hooks/' + name + '.py"' for name in scripts])
                for matcher, scripts in groups.items()]
        for event, groups in HOOKS.items()
    }
    actual = {
        event: [(group["matcher"], [hook["command"] if hook["type"] == "command" else None
                                   for hook in group["hooks"]]) for group in groups]
        for event, groups in wiring.items()
    }
    if actual != expected:
        raise ValueError("Claude hook wiring changed. Review the Codex adapter before shipping.")
    return wiring


def package_hooks(folder, host):
    if host == "claude":
        wiring = check_wiring(folder / "hooks/hooks.json")
    else:
        wiring = json.loads((folder / "codex-hooks.json").read_text(encoding="utf-8"))["hooks"]
        if wiring != codex_hooks() or not (folder / "bridge.py").is_file():
            raise ValueError("Codex bridge wiring changed")
    for groups in HOOKS.values():
        for scripts in groups.values():
            for script in scripts:
                if not (folder / "hooks" / (script + ".py")).is_file():
                    raise ValueError("missing lifecycle script")
    return wiring
