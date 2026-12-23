"""Verify an unpacked CT6 marketplace using a disposable local Codex home."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.evals.verify_installation import inspect_plugin


def verify(market):
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp).resolve()
        home = project / "home"
        home.mkdir()
        env = {**os.environ, "CODEX_HOME": str(home), "RUST_LOG": "error"}

        def run(*args):
            return subprocess.check_output(args, cwd=project, env=env, text=True)

        print(run("codex", "--version").strip())
        run("codex", "plugin", "marketplace", "add", str(market.resolve()))
        info = json.loads(run("codex", "plugin", "add", "architect-team@ct6", "--json"))
        root = Path(info["installedPath"])
        catalog = json.loads((root / "catalog.json").read_text(encoding="utf-8"))
        names = catalog["skills"] + list(catalog["commands"].values()) + catalog["openspec"]
        skills, hooks = inspect_plugin(project, env)
        expected = sorted("architect-team:" + name for name in names)
        actual = sorted(skill["name"] for skill in skills if skill["enabled"])
        if actual != expected:
            raise RuntimeError(f"skill mismatch: {set(actual) ^ set(expected)}")
        events = json.loads((root / "codex-hooks.json").read_text(encoding="utf-8"))["hooks"]
        if sorted(item["eventName"].lower() for item in hooks) != sorted(e.lower() for e in events):
            raise RuntimeError("Codex did not discover the expected hooks")
        run(sys.executable, str(root / "ct6.py"), "profiles", str(project))
        roles = sorted(p.stem for p in (project / ".codex/agents").glob("*.toml"))
        if roles != sorted(catalog["agents"].values()):
            raise RuntimeError("missing or unexpected agent profiles")
        print(
            f"CT6 {info['version']}: {len(actual)} skills discovered, {len(hooks)} hooks "
            f"discovered, {len(roles)} profiles exported. Hook trust unchanged."
        )


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python3 codex/verify.py PATH_TO_MARKETPLACE")
    verify(Path(sys.argv[1]))
