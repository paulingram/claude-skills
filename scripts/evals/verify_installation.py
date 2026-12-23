"""Inspect an installed CT6 marketplace. Only --upgrade invokes an update."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from hooks import decision_trace
from scripts.setup.host_wiring import package_hooks


IDS = {"claude": "architect-team@architect-team-marketplace", "codex": "architect-team@ct6"}


def _json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _command(project, *args):
    return subprocess.check_output(args, cwd=project, text=True, stdin=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=90)


def _installed(host, project):
    if host == "claude":
        listing = json.loads(_command(project, host, "plugin", "list", "--json"))
        key = "id"
    else:
        listing = json.loads(_command(project, host, "plugin", "list", "--marketplace", "ct6", "--json"))["installed"]
        key = "pluginId"
    matches = [row for row in listing if row.get(key) == IDS[host]]
    if len(matches) != 1:
        raise ValueError("expected one installed instance")
    return matches[0]


def _upgrade(host, project, market, row):
    if host == "claude":
        allowed = row.get("scope") == "user"
        source = row.get("readFromFolder")
        args = ("update", IDS[host], "--scope", "user")
    else:
        registered = row.get("marketplaceSource", {})
        plugin = row.get("source", {})
        allowed = (registered.get("sourceType") == "local" and row.get("installed") is True
                   and plugin.get("source") == "local" and plugin.get("path")
                   and Path(plugin["path"]).resolve(strict=True) == market / "plugins/architect-team")
        source = registered.get("source")
        args = ("add", IDS[host])
    if not allowed or not source or Path(source).resolve(strict=True) != market:
        return False
    _command(project, host, "plugin", *args, "--json")
    return True


def _version(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d+\.\d+\.\d+", value):
        raise ValueError("invalid CT6 release version")
    return tuple(map(int, value.split(".")))


def _package(host, market):
    folder = market if host == "claude" else market / "plugins/architect-team"
    manifest = _json(folder / f".{host}-plugin/plugin.json")
    catalog = _json(market / (".claude-plugin/marketplace.json" if host == "claude"
                              else ".agents/plugins/marketplace.json"))
    entry, = catalog["plugins"]
    local = "./" if host == "claude" else {"source": "local", "path": "./plugins/architect-team"}
    if (manifest["name"] != "architect-team" or entry["name"] != manifest["name"]
            or entry["source"] != local or f'architect-team@{catalog["name"]}' != IDS[host]
            or (host == "claude" and entry["version"] != manifest["version"])):
        raise ValueError("unexpected package identity")
    _version(manifest["version"])
    hooks = package_hooks(folder, host)
    for key in ("platform_evidence", "decision_trace", "trace_audit", "pipeline-completion-audit"):
        if not (folder / "hooks" / (key + ".py")).is_file():
            raise ValueError("missing CT6 component")
    return folder, manifest["version"], hooks


def _inventory(folder):
    if not folder.is_dir() or folder.is_symlink():
        raise ValueError("invalid package root")
    result = {}
    for path in folder.rglob("*"):
        if path.is_symlink() or path.name.casefold() == ".architect-team":
            raise ValueError("unexpected state in package")
        relative = path.relative_to(folder)
        if not path.is_file() or "__pycache__" in relative.parts or relative.as_posix() == "scripts/setup/.last-run.json":
            continue
        result[relative.as_posix()] = hashlib.sha256(path.read_bytes()).digest()
    return result


def inspect_plugin(cwd, env):
    server = subprocess.Popen(
        ["codex", "app-server"],
        cwd=cwd,
        env=env,
        text=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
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

    timer = threading.Timer(30, server.kill)
    timer.start()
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
        timer.cancel()
        server.terminate()
        server.wait(timeout=10)


def _codex_install(project, folder, hooks):
    skills, discovered = inspect_plugin(project, os.environ.copy())
    catalog = _json(folder / "catalog.json")
    expected = catalog["skills"] + list(catalog["commands"].values()) + catalog["openspec"]
    if (not expected or sorted(s["name"] for s in skills if s["enabled"])
            != sorted("architect-team:" + name for name in expected)):
        raise ValueError("skill discovery mismatch")
    roots = {Path(s["path"]).parents[2] for s in skills}
    root, = roots
    if (sorted(h["eventName"].casefold() for h in discovered) != sorted(k.casefold() for k in hooks)
            or any(Path(h["sourcePath"]) != root / "codex-hooks.json" for h in discovered)):
        raise ValueError("hook discovery mismatch")
    if any(h.get("enabled") is not True for h in discovered):
        policy = "disabled"
    elif all(h.get("trustStatus") == "trusted" for h in discovered):
        policy = "trusted"
    else:
        policy = "review_required"
    return root, policy


def _observed(project, host, version, session):
    """Look for one completed tool pair in the specified session, without logging its contents."""
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", session):
        return False
    page = decision_trace.scan_events(project, reverse=True, filters={"session_id": session})
    seen = set()
    for event in page["events"]:
        meta = event.get("metadata", {})
        if (meta.get("source") != "automatic-hook" or meta.get("platform") != host
                or meta.get("scope") != "plugin" or meta.get("version") != version
                or not meta.get("tool_use_id") or not meta.get("tool_name")):
            continue
        pair = (event.get("run_id"), meta["tool_use_id"], meta["tool_name"], event.get("agent_id"))
        if event["event_type"] == "tool.call" and meta.get("hook_event") == "PreToolUse":
            seen.add(pair)
        elif event["event_type"] == "tool.result" and meta.get("hook_event") == "PostToolUse" and pair in seen:
            return True
    return False


def verify(host, marketplace, *, project=None, upgrade=False, session=None):
    report = {"schema": "ct6-installation/v1", "host": host, "updated": False,
              "package_verified": False, "tool_pair_observed": False}
    try:
        if host not in IDS or type(upgrade) is not bool or (upgrade and session is not None):
            raise ValueError("invalid installation check")
        project = Path(project or Path.cwd()).resolve(strict=True)
        market = Path(marketplace).resolve(strict=True)
        folder, expected, hooks = _package(host, market)
        inventory = _inventory(folder)
        report["expected_version"] = expected
        row = _installed(host, project)
        current = _version(row["version"])
        report["installed_version"] = row["version"]
        if row.get("enabled") is not True:
            return dict(report, status="disabled")
        if current < _version(expected) and upgrade:
            if not _upgrade(host, project, market, row):
                return dict(report, status="source_mismatch")
            row = _installed(host, project)
            _version(row["version"])
            report["installed_version"] = row["version"]
        if row["version"] != expected or row.get("enabled") is not True:
            return dict(report, status="version_mismatch")
        if host == "codex":
            root, policy = _codex_install(project, folder, hooks)
        else:
            root, policy = Path(row["installPath"]), "host_managed"
            if row.get("readFromFolder") and _inventory(Path(row["readFromFolder"])) != inventory:
                return dict(report, status="source_mismatch")
        if _inventory(root) != inventory:
            return dict(report, status="content_mismatch")
        report.update(package_verified=True, updated=current != _version(expected),
                      hook_policy=policy, hook_events=len(hooks))
        if policy in ("disabled", "review_required"):
            return dict(report, status=policy)
        if session is None:
            return dict(report, status="installed")
        observed = _observed(project, host, expected, session)
        return dict(report, status="observed" if observed else "unobserved", tool_pair_observed=observed)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, IndexError, AttributeError,
            subprocess.SubprocessError):
        # CLI diagnostics may include account data, local paths and unrelated plugins.
        return dict(report, status="unverified")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--host", choices=tuple(IDS), required=True, action="append")
    parser.add_argument("--marketplace", type=Path, required=True, action="append")
    check = parser.add_mutually_exclusive_group()
    check.add_argument("--upgrade", action="store_true", help="refresh an older enabled local installation")
    check.add_argument("--session-id", help="require a matching pre/post tool pair in the current project")
    args = parser.parse_args(argv)
    if len(args.host) != 1 or len(args.marketplace) != 1:
        parser.error("select exactly one host and marketplace")
    result = verify(args.host[0], args.marketplace[0], upgrade=args.upgrade, session=args.session_id)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] in ("installed", "observed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
