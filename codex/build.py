"""Build a standalone local Codex marketplace from CT6's tracked sources."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HERE = ROOT / "codex"
MARKET = "ct6"
PREFIX = "ct6-"
RUNTIME = {
    "hooks",
    "skills",
    "commands",
    "agents",
    "scripts",
    "services",
    "phenotypes",
    "workflows",
    "docs",
}
# Each value names the source contracts covered by bridge.py or ct6.py.
# Keep these explicit so that a future Claude hook cannot silently disappear.
HOOKS = {
    "PreToolUse": {"pretool_skill_gate", "pretool_unilateral_override_guard", "deletion_guard", "decision_trace"},
    "PostToolUse": {"review-gate-task", "pretool_skill_gate", "decision_trace"},
    "SessionStart": {"sessionstart-run-continuity", "decision_trace"},
    "Stop": {"pipeline-completion-audit", "timings_log", "decision_trace"},
    "SubagentStart": {"timings_log", "decision_trace"},
    "SubagentStop": {"teammate-idle-check", "timings_log", "decision_trace"},
    "PreCompact": {"precompact-closeout", "decision_trace"},
    "TaskCreated": {"timings_log", "decision_trace"},
    "TaskCompleted": {"review-gate-task", "timings_log", "decision_trace"},
    "TeammateIdle": {"teammate-idle-check", "decision_trace"},
}
EVENTS = [event for event in HOOKS if event not in {"TaskCreated", "TaskCompleted", "TeammateIdle"}]


def check_wiring(path):
    wiring = json.loads(path.read_text(encoding="utf-8"))["hooks"]
    current = {}
    for event, groups in wiring.items():
        current[event] = set()
        for group in groups:
            for hook in group["hooks"]:
                match = re.search(r"/hooks/([a-zA-Z0-9_-]+)\.py", hook.get("command", ""))
                if not match:
                    raise ValueError(f"unmapped {event} hook: {hook}")
                current[event].add(match[1])
    if current != HOOKS:
        raise ValueError("Claude hook wiring changed. Review the Codex adapter before shipping.")


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def dump(path, obj):
    write(path, json.dumps(obj, indent=2, ensure_ascii=False) + "\n")


def split(path):
    _, header, body = path.read_text(encoding="utf-8").split("---", 2)
    meta = dict(
        line.split(": ", 1) for line in header.splitlines() if ": " in line and not line.startswith(" ")
    )
    return meta, body.strip()


def publishing(text):
    # Keep the on-disk config enum "claude" for existing projects. Codex
    # delivers that mode's HTML outbox file directly.
    return (
        text.replace("Claude artifacts only (default)", "Local HTML files (default)")
        .replace("Viewers need a Claude login.", "Open the local HTML file in a browser.")
        .replace("WITHOUT a Claude login", "outside this workspace")
        .replace("the Claude Artifact tool as today", "the local HTML outbox")
        .replace(
            "Hand this file to the Claude Artifact tool (publish {target}); ",
            "Return the local file path {target}. ",
        )
        .replace(
            "no URL was minted -- the artifact's private link is the share link.", "No URL was minted."
        )
        .replace(
            "The artifact's own private link\nis the share link, with every Claude-native feature intact.",
            "Return the absolute local file path.",
        )
        .replace(
            "republishes the SAME artifact\n  URL via the Artifact tool",
            "returns the updated local HTML path",
        )
        .replace(
            "publish the file through the Artifact tool and\n  republish to the SAME artifact URL on every rebuild.",
            "return the updated HTML file on each rebuild.",
        )
        .replace("the Claude Artifact tool", "the local HTML outbox")
        .replace("the Artifact tool", "the local HTML outbox")
    )


def adapt(text):
    text = publishing(text)
    # These two references are optional upstream workflows, absent from the
    # four vendored OpenSpec skills. Use the installed CLI on the same change.
    for missing in ("`/opsx:continue`", "openspec-continue-change"):
        text = text.replace(
            f"suggest using {missing}", "follow the existing-change continuation steps in CODEX.md"
        )
    if "scripts/claude_md/claude_md_efficiency.py" in text and "## What a pointer-style" in text:
        text = text.replace("CLAUDE.md", "AGENTS.md")
    text = re.sub(
        r"(?<![\w.])/architect-team(?=[\s`.,)]|$)", r"$architect-team:ct6-architect-team", text
    )
    text = re.sub(r"/opsx:([a-z-]+)", r"$architect-team:opsx-\1", text)
    text = re.sub(r"/architect-team:([\w-]+)", r"$architect-team:ct6-\1", text)
    return (
        text.replace("${CLAUDE_PLUGIN_ROOT}", "${CT6_ROOT}")
        .replace("AskUserQuestion", "ask the user")
        .replace("claude mcp add", "codex mcp add")
        .replace("```!", "```bash")
    )


def skill(dest, name, meta, body, implicit):
    if not re.fullmatch(r"[a-z0-9-]{1,64}", name):
        raise ValueError(name)
    desc = json.dumps(adapt(meta["description"]), ensure_ascii=False)
    hint = meta.get("argument-hint", '""').strip('"')
    tools = meta.get("allowed-tools")
    lead = (
        "Read `../../CODEX.md` relative to this SKILL.md before acting. "
        "Its Codex runtime mappings govern every referenced chapter and role."
    )
    if hint:
        lead += f"\n\nArguments: `{adapt(hint)}`"
    if tools:
        lead += f"\n\nRespect this tool scope via the Codex equivalents: {adapt(tools)}."
    write(dest / "SKILL.md", f"---\nname: {name}\ndescription: {desc}\n---\n\n{lead}\n\n{adapt(body)}\n")
    if not implicit:
        write(dest / "agents/openai.yaml", "policy:\n  allow_implicit_invocation: false\n")


def build(out, models=None):
    models = models or {}
    manifest = json.loads((ROOT / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
    slug = manifest["name"]
    plugin = out / "plugins" / slug
    files = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode().split("\0")
    for folder, pattern in (
        ("skills", "*/SKILL.md"),
        ("agents", "*.md"),
        ("commands", "*.md"),
        (".claude/commands/opsx", "*.md"),
        (".claude/skills", "*/SKILL.md"),
    ):
        for path in (ROOT / folder).glob(pattern):
            if path.relative_to(ROOT).as_posix() not in files:
                raise ValueError(f"untracked entry point: {path}. Add it to Git before building.")
    for rel in filter(None, files):
        source = ROOT / rel
        if (
            Path(rel).parts[0] not in RUNTIME
            and rel not in {"LICENSE", "README.md", "CHANGELOG.md"}
            and not rel.endswith(".example.json")
        ):
            continue
        # Codex tries to auto-migrate bare commands/*.md a second time.
        target = plugin / "source" / rel if rel.startswith("commands/") else plugin / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if rel == "hooks/skill_invocation_audit.py":
            write(
                target,
                source.read_text(encoding="utf-8").replace(
                    'parent.parent / "commands"', 'parent.parent / "source" / "commands"'
                ),
            )
        elif rel in {"scripts/setup/install_knowledge_server.py", "scripts/setup/install_mempalace.py"}:
            write(target, source.read_text(encoding="utf-8").replace("claude mcp add", "codex mcp add"))
        elif rel in {"scripts/publish/publish.py", "scripts/publish/setup_question.py"}:
            write(target, publishing(source.read_text(encoding="utf-8")))
        elif rel == "scripts/claude_md/claude_md_efficiency.py":
            write(target, source.read_text(encoding="utf-8").replace("CLAUDE.md", "AGENTS.md"))
        elif rel.startswith("skills/") and source.suffix == ".md":
            write(target, adapt(source.read_text(encoding="utf-8")))
        else:
            shutil.copyfile(source, target)
    for name in ("bridge.py", "ct6.py", "worktrees.py"):
        shutil.copyfile(HERE / "runtime" / name, plugin / name)
    shutil.copyfile(HERE / "CODEX.md", plugin / "CODEX.md")
    write(
        plugin / "codex/README.md",
        (HERE / "README.md").read_text(encoding="utf-8").replace("](CODEX.md)", "](../CODEX.md)"),
    )
    shutil.copyfile(HERE / "teams_mode.py", plugin / "scripts/setup/teams_mode.py")
    shutil.copyfile(HERE / "converge.cjs", plugin / "converge.cjs")
    # Never default to the source Claude wiring or run Claude's SessionStart repairs.
    check_wiring(plugin / "hooks/hooks.json")
    (plugin / "hooks/hooks.json").unlink()
    catalog = {"skills": [], "commands": {}, "agents": {}}
    for source in sorted((ROOT / "skills").glob("*/SKILL.md")):
        meta, body = split(source)
        name = source.parent.name
        if name != meta["name"]:
            raise ValueError(f"skill name mismatch: {source}")
        skill(plugin / "skills" / name, name, meta, body, meta.get("user-invocable") != "false")
        catalog["skills"].append(name)
    catalog["openspec"] = []
    vendored = list((ROOT / ".claude/skills").glob("*/SKILL.md"))
    vendored.extend((ROOT / ".claude/commands/opsx").glob("*.md"))
    for source in sorted(vendored):
        meta, body = split(source)
        name = source.parent.name if source.name == "SKILL.md" else "opsx-" + source.stem
        if (plugin / "skills" / name).exists():
            raise ValueError(f"skill collision: {name}")
        skill(plugin / "skills" / name, name, meta, body, False)
        catalog["openspec"].append(name)
    for source in sorted((ROOT / "commands").glob("*.md")):
        meta, body = split(source)
        name = PREFIX + source.stem
        if (plugin / "skills" / name).exists():
            raise ValueError(f"skill collision: {name}")
        if source.stem == "architect-team-setup":
            body = (HERE / "setup.md").read_text(encoding="utf-8")
            meta = {
                "description": "Check or install CT6 prerequisites for Codex and optionally initialize a project."
            }
        skill(plugin / "skills" / name, name, meta, body, False)
        catalog["commands"][source.stem] = name
    core = adapt(split(ROOT / "skills/ct6-agent-core/SKILL.md")[1])
    for source in sorted((ROOT / "agents").glob("*.md")):
        meta, body = split(source)
        name = meta["name"]
        role = PREFIX + name
        if name != source.stem:
            raise ValueError(f"role name mismatch: {source}")
        prompt = (
            f"Use the CT6 plugin root and lead session ID supplied in the brief. "
            f"Read CODEX.md there first. Respect the original tool scope via "
            f"Codex equivalents: {meta['tools']}.\n\n{core}\n\n{adapt(body)}"
        )
        write(plugin / "roles" / (name + ".md"), prompt + "\n")
        fields = {
            "name": role,
            "description": adapt(meta["description"]),
            "developer_instructions": prompt,
        }
        if meta["model"] in models:
            fields["model"] = models[meta["model"]]
        if not {"Edit", "Write"}.intersection(meta["tools"].split(", ")):
            fields["sandbox_mode"] = "read-only"
        write(
            plugin / "profiles" / (role + ".toml"),
            "".join(f"{k} = {json.dumps(v, ensure_ascii=False)}\n" for k, v in fields.items()),
        )
        catalog["agents"][name] = role
    dump(plugin / "catalog.json", catalog)
    manifest.update(
        skills="./skills/",
        hooks="./codex-hooks.json",
        interface={
            "displayName": "CT6 for Codex",
            "shortDescription": "Spec-to-production team workflows and review gates",
        },
    )
    dump(plugin / ".codex-plugin/plugin.json", manifest)
    command = '$(command -v python3 || command -v python) "${PLUGIN_ROOT}/bridge.py"'
    dump(
        plugin / "codex-hooks.json",
        {"hooks": {event: [{"hooks": [{"type": "command", "command": command}]}] for event in EVENTS}},
    )
    dump(
        out / ".agents/plugins/marketplace.json",
        {
            "name": MARKET,
            "interface": {"displayName": "CT6"},
            "plugins": [
                {
                    "name": slug,
                    "source": {"source": "local", "path": "./plugins/" + slug},
                    "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
                    "category": "Coding",
                }
            ],
        },
    )
    return catalog


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new marketplace directory")
    parser.add_argument(
        "--model",
        action="append",
        default=[],
        metavar="TIER=MODEL",
        help="map a Claude role tier to a configured Codex model, repeatable",
    )
    args = parser.parse_args()
    out = args.output.resolve()
    models = {}
    for pair in args.model:
        tier, _, model = pair.partition("=")
        if tier not in {"opus", "sonnet", "haiku", "fable"} or not model.strip():
            parser.error("expected fable, opus, sonnet or haiku followed by =MODEL")
        models[tier] = model
    if out.exists():
        parser.error(f"{out} exists. Choose a new output directory.")
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as temp:
        stage = Path(temp) / "marketplace"
        catalog = build(stage, models)
        stage.rename(out)
    print(out, {k: len(v) for k, v in catalog.items()})


if __name__ == "__main__":
    main()
