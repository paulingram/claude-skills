"""Verify an unpacked CT6 marketplace using a disposable local Codex home."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def inspect_plugin(cwd, env):
    server = subprocess.Popen(
        ["codex", "app-server"],
        cwd=cwd,
        env=env,
        text=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )

    def request(number, method, params):
        data = {"jsonrpc": "2.0", "id": number, "method": method, "params": params}
        print(json.dumps(data), file=server.stdin, flush=True)
        for line in server.stdout:
            response = json.loads(line)
            if response.get("id") != number:
                continue
            if "error" in response:
                raise RuntimeError(response["error"])
            return response["result"]
        raise RuntimeError(f"no response to {method}")

    try:
        request(
            1,
            "initialize",
            {"clientInfo": {"name": "ct6", "version": "1"}, "capabilities": {"experimentalApi": True}},
        )
        for number, kind in enumerate(("skills", "hooks"), 2):
            row = request(number, kind + "/list", {"cwds": [str(cwd)]})["data"][0]
            if row["errors"]:
                raise RuntimeError(row["errors"])
            yield [item for item in row[kind] if item.get("pluginId") == "architect-team@ct6"]
    finally:
        server.terminate()
        server.wait(timeout=10)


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
