"""Keep both offline guides aligned with CT6 and accessible from a local browser."""
import json
import re
import subprocess
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread

from scripts.docs_tooling import serve_pipelines

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "docs" / serve_pipelines.PROCESS_MAP).read_text(encoding="utf-8")
EXPLORER = (ROOT / "docs" / serve_pipelines.EXPLORER).read_text(encoding="utf-8")
MODEL = EXPLORER.split('<script id="ct6-model">')[1].split("</script>")[0]
MAP = json.loads(HTML.split('<script id="map" type="application/json">')[1].split("</script>")[0])


def test_interactive_guides_match_factory_inventory():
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

    # Both pages must open via file://, so neither fetches the other's data.
    # Compare the explorer's command, skill and phase index with the full map.
    result = subprocess.run(
        ["node"], input=(MODEL + "\nconsole.log(JSON.stringify(index))").encode(),
        stdout=subprocess.PIPE, check=True, timeout=15,
    )
    assert json.loads(result.stdout) == [
        [command, skill, [[phase, names] for phase, _, _, names in stages]]
        for _, command, skill, _, _, stages, _ in MAP["routes"]
    ]
    version = json.loads((ROOT / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))["version"]
    assert f">v{version}</span>" in EXPLORER


def test_local_server_serves_only_the_two_offline_guides():
    for page in (HTML, EXPLORER):
        assert not re.search(r'<(?:script|img) [^>]*src=|<link |\bfetch\(|window\.openai', page)
        script = page.split("<script>")[1].split("</script>")[0]
        subprocess.run(["node", "--check"], input=script.encode(), check=True, timeout=15)
    assert f'href="{serve_pipelines.EXPLORER}"' in HTML
    assert f'href="{serve_pipelines.PROCESS_MAP}"' in EXPLORER

    with serve_pipelines.make_server() as server:
        assert server.server_address[0] == "127.0.0.1"
        thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        conn = HTTPConnection(*server.server_address, timeout=5)
        try:
            for path, name in (("/", serve_pipelines.EXPLORER),
                               ("/" + serve_pipelines.EXPLORER, serve_pipelines.EXPLORER),
                               ("/" + serve_pipelines.PROCESS_MAP, serve_pipelines.PROCESS_MAP)):
                conn.request("GET", path)
                response = conn.getresponse()
                assert response.status == 200
                assert response.getheader("Content-Type") == "text/html; charset=utf-8"
                assert response.read() == (ROOT / "docs" / name).read_bytes()
            for path in ("/README.md", "/../.git/config", "/.architect-team/active-run.json"):
                conn.request("GET", path)
                response = conn.getresponse()
                assert response.status == 404
                response.read()
        finally:
            conn.close()
            server.shutdown()
            thread.join(timeout=5)


def check_explorer_paths():
    # Run the same navigation model the browser uses, with no DOM or npm dependency.
    checks = """
    const assert = require('node:assert/strict')
    const pending = index.map(([cmd]) => readHash('#'+cmd))
    const seen = new Set()
    while (pending.length) {
      const state = pending.pop()
      const hash = hashFor(state)
      if (seen.has(hash)) continue
      seen.add(hash)
      assert.deepEqual(readHash(hash), {...state,from:null})
      const step = current(state)
      assert.ok(step[1] && step[2] && phaseName(state) && request(state))
      assert.ok(step.length>5)
      step.slice(5).forEach((choice,n) => pending.push(destination(state,n)))
    }
    for (const [cmd] of index) {
      for (let i=1; i<=6; i++) {
        const stage = '#'+cmd+'/'+i
        // M6 leads directly to M7 or M8. The combined view is a menu entry.
        if (stage==='#mini/6') {
          assert.ok(seen.has(stage+'/green') && seen.has(stage+'/red'))
          assert.equal(follow(stage,'See verdicts'),'#mini/5')
        } else {
          assert.ok(seen.has(stage),stage)
        }
      }
    }
    function follow(hash, label) {
      const state = readHash(hash)
      const n = current(state).slice(5).findIndex(([name])=>name===label)
      assert.ok(n>=0, label)
      return hashFor(destination(state,n))
    }
    assert.equal(follow('#bug-fix/5','Still missing'),'#bug-fix/2')
    assert.equal(follow('#bug-fix/5','All IDs match'),'#bug-fix/6')
    assert.equal(follow('#ux-test/6','Follow into Defect'),'#bug-fix/1')
    assert.equal(follow('#mini/5','Pass'),'#mini/6/green')
    assert.equal(follow('#mini/5','Environment down'),'#mini/5/hold')
    const retry = follow('#mini/5','Fail with evidence')
    assert.equal(retry,'#mini/6/red')
    assert.equal(follow(retry,'Revised plan'),'#mini/3')
    const escalation = readHash(follow(retry,'Recurring failure'))
    assert.equal(hashFor(escalation),'#architect-team/1/mini')
    assert.equal(request(escalation),request(readHash('#mini')))
    assert.deepEqual(readHash('#mini/6/invalid'),initial())
    """
    subprocess.run(["node"], input=(MODEL + checks).encode(), check=True, timeout=15)


def test_input_picker_outcomes_and_evidence_links_resolve():
    check_explorer_paths()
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
