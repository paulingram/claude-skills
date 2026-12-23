"""Keep the offline map accountable to both installable entry points."""
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "docs" / "CT6-Process-Map.html").read_text(encoding="utf-8")
MAP = json.loads(HTML.split('<script id="map" type="application/json">')[1].split("</script>")[0])


def test_process_map_matches_factory_inventory():
    skills = set()
    commands = []
    for _, command, skill, source, output, stages, correction in MAP["routes"]:
        assert source and output and correction
        assert len(stages) == 6
        if command == "mini":
            assert stages[-2][0] == "M6" and stages[-1][0] == "M7 or M8"
            assert "environment failure halts" in stages[-2][2]
        commands.append(command)
        skills.add(skill)
        phases = (ROOT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
        assert "Phase" in phases
        for phase, action, purpose, names in stages:
            assert phase and action and purpose
            skills.update(names.split())
    for _, _, names in MAP["support"]:
        skills.update(names.split())
    for _, names in MAP["utilities"]:
        commands.extend(names.split())
    assert len(MAP["routes"]) == 6
    assert len(commands) == len(set(commands)) == 30
    assert set(commands) == {p.stem for p in (ROOT / "commands").glob("*.md")}
    assert len(skills) == 60
    assert skills == {p.parent.name for p in (ROOT / "skills").glob("*/SKILL.md")}
    assert len(list((ROOT / "agents").glob("*.md"))) == 39
    assert len(list((ROOT / ".claude/skills").glob("*/SKILL.md"))) == 4
    assert len(list((ROOT / ".claude/commands/opsx").glob("*.md"))) == 4


def test_process_map_has_self_contained_valid_script():
    assert not re.search(r'<(?:script|img) [^>]*src=|<link ', HTML)
    script = HTML.split("<script>")[1].split("</script>")[0]
    subprocess.run(["node", "--check"], input=script.encode(), check=True, timeout=15)


def test_input_picker_and_evidence_links_resolve():
    routes = {row[1] for row in MAP["routes"]}
    sections = set(re.findall(r'^page\("([\w-]+)"', HTML, re.MULTILINE)) | routes
    entries = json.loads(HTML.split("const examples=")[1].split(";\n")[0])[1:]
    assert len(entries) == len({entry[0] for entry in entries}) == 18
    assert routes <= {entry[1] for entry in entries} <= sections
    assert all(label and chain and notice for label, _, chain, notice in entries)
    assert set(re.findall(r'href="#([\w-]+)"', HTML)) <= sections
    for relative in re.findall(r'link\("((?:docs|scripts|skills)/[^"]+\.(?:md|py))"', HTML):
        assert (ROOT / relative).is_file(), relative
    assert len(sections) == 11
