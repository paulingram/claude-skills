"""Run-scoped platform discovery, skill reads and measurable acceptance criteria.

The lead binds structured intake before dispatch. Readers consume the same
snapshot in both hosts. Receipts attest to file access, never understanding.
All verification is local, with no host credentials, telemetry or network.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

STATE = ".architect-team"
_CATALOGS = (".agents/skills", ".claude/skills", ".codex/skills", "skills")
_RATIO = re.compile(r"\b(\d+(?:\.\d+)?)\s*[x×](?!\w)", re.I)
_CHANGE = re.compile(
    r"\b(reduce|cut|lower|boost|increase|improve|optimi[sz]e)\s+(?:\w+\s+){0,3}"
    r"(latency|run ?time|elapsed time|duration|throughput|speed)\s+by\s+(?:at least\s+)?(\d+(?:\.\d+)?)\s*%", re.I,
)
_FASTER = re.compile(r"\b(\d+(?:\.\d+)?)\s*%\s+faster\b", re.I)
_SPEED_TERM = re.compile(r"\b(?:speed(?:up)?|performance|latency|run ?time|throughput|faster|elapsed|duration)\b", re.I)
_TWO_FOLD = re.compile(r"\b(halve|double)\s+(?:\w+\s+){0,3}?(run ?time|latency|duration|throughput|speed)\b", re.I)
_TIME_BUDGET = re.compile(
    r"\b(?:(p\d+)\s+)?(latency|duration|run ?time|elapsed time)\s*(?:must be\s+)?"
    r"(under|below|at most|within|to|<=|<|≤)\s*(\d+(?:\.\d+)?)\s*(ms|s|seconds?|milliseconds?)\b", re.I,
)
_IMPROVE = re.compile(
    r"\b(?:faster|speedup|speed up|speed improvement)\b|"
    r"\b(?:improve|optimi[sz]e|increase|reduce|cut|halve|double|lower|boost)\b.{0,48}"
    r"\b(?:speed|performance|latency|throughput|duration|elapsed(?: time)?|run ?time(?! version))\b", re.I,
)
_MEASURE = re.compile(
    r"\b(?:demonstrate|measure|verify|prove|deliver|achieve|show|target|benchmark)\b"
    r".{0,70}\b(?:speed|performance|latency|duration|run time|throughput|faster)\b|"
    r"\b(?:speedup|speed improvement|throughput|latency|duration|runtime)\b.{0,32}\d+(?:\.\d+)?\s*(?:[x×%]|ms\b|s\b)",
    re.I,
)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def resolved(value: Any) -> bool:
    """A placeholder or bare verdict cannot stand in for review evidence."""
    return _text(value) and value.strip().casefold().rstrip(".") not in {
        "", "unknown", "unverified", "latest", "n/a", "none", "unspecified", "tbd",
        "not verified", "not checked", "not applicable", "unavailable", "todo",
        "pass", "passed", "ok", "yes", "no", "pending", "placeholder", "skipped",
    }


def _positive(value: Any) -> bool:
    return type(value) in (float, int) and 0 < value <= sys.float_info.max and math.isfinite(value)


def _direction(metric: str) -> str | None:
    label = re.sub(r"[_/-]+", " ", metric.casefold())
    if re.search(r"\b(?:elapsed|latency|run ?time|duration|wall (?:clock )?time)\b", label):
        return "lower"
    if re.search(r"\b(?:throughput|speed|(?:rows|events|requests|queries) (?:per )?(?:s|sec|second))\b", label):
        return "higher"
    return None  # Other metrics depend on the domain and declared target.


def _local(root: Path, name: str) -> Path:
    """Only controlled evidence paths may be opened based on review data."""
    path = root / name
    if (Path(name).is_absolute() or ".." in Path(name).parts
            or not path.resolve().is_relative_to(root) or path.resolve() != path):
        raise ValueError("unsafe engineering evidence path")
    return path


def _json(path: Path) -> dict:
    if not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
        raise ValueError(f"missing or oversized {path.name}")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must contain an object")
    return value


def _read_skill(path: Path) -> bytes:
    if not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
        raise ValueError("skill must be a regular file up to 2 MiB")
    raw = path.read_bytes()
    if not raw.strip():
        raise ValueError("skill file is empty")
    return raw


def _reference(directory: Path, name: str) -> bytes:
    if not _text(name):
        raise ValueError("skill reference must name a document")
    path = Path(name)
    if (path.suffix.casefold() not in (".md", ".txt") or path.name.casefold() == "skill.md"
            or "\\" in name or any(part.startswith(".") for part in name.split("/"))
            or (path.name != name and not name.startswith("references/"))):
        raise ValueError("skill reference must be a sibling document or a document under references/")
    return _read_skill(_local(directory, name))


def _during_run(marker: dict, stamp: str) -> bool:
    start = datetime.fromisoformat(marker["started_at"].replace("Z", "+00:00"))
    rebound = marker.get("engineering_inventory", {}).get("rebound_at")
    if rebound is not None:
        start = max(start, datetime.fromisoformat(rebound.replace("Z", "+00:00")))
    checked = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return start <= checked <= datetime.now(timezone.utc)


def _discovery_error(exc: OSError) -> None:
    # os.walk normally suppresses unreadable folders. That would let a failed
    # inventory masquerade as a project with no applicable guidance.
    raise exc


def _mandatory(line: str) -> bool:
    return bool(re.search(r"\b(?:must|require[ds]?|always|use|read|load|invoke)\b", line, re.I)
                and not re.search(r"\b(?:optional|never|do not|don't|if available|if installed)\b", line, re.I))


def _discover(root: Path) -> list[dict]:
    instructions = []
    for name in ("AGENTS.md", "CLAUDE.md"):
        path = root / name
        if path.is_file() and not path.is_symlink():
            instructions.extend(path.read_text(encoding="utf-8").splitlines())
    # External catalogs are explicitly supplied by the host. A path in
    # project prose never authorizes scanning an arbitrary external directory.
    roots = [root / rel for rel in _CATALOGS]
    for value in os.environ.get("CT6_PLATFORM_SKILL_ROOTS", "").split(os.pathsep):
        if value:
            catalog = Path(value).expanduser()
            if not catalog.is_absolute() or not catalog.is_dir():
                raise ValueError("CT6_PLATFORM_SKILL_ROOTS requires existing absolute directories")
            roots.append(catalog.resolve())
    paths, mandated = set(), set()
    for line in instructions:
        for relative in re.findall(r"(?<![\w/.:~-])(?:[\w.-]+/)+SKILL\.md\b", line):
            if ".." not in Path(relative).parts:
                paths.add(root / relative)
                if _mandatory(line):
                    mandated.add(root / relative)
    scopes = {}
    for folder in roots:
        if not folder.is_dir() or folder.resolve() != folder:
            continue
        for directory, children, files in os.walk(folder, onerror=_discovery_error):
            here = Path(directory)
            children[:] = [name for name in children
                           if name not in {".git", ".venv", "__pycache__", "node_modules", STATE}
                           and (here / name).resolve() == here / name]
            if "SKILL.md" in files:
                path = here / "SKILL.md"
                paths.add(path)
                # Match provider names within the supplied catalog, never in
                # unrelated parent directories such as the user's home path.
                parts = here.relative_to(folder).parts
                if len(parts) > 1:
                    scopes.setdefault(path, list(parts[:-1]))
    records = []
    for path in sorted(paths):
        if not path.exists() or path.resolve() != path:
            if path in mandated:
                raise ValueError(f"required project skill missing or linked: {path.relative_to(root)}")
            continue
        raw = _read_skill(path)
        header = raw.decode("utf-8").split("---", 2)
        field = re.search(r"""^name:\s*['"]?([a-zA-Z0-9_.:-]+)""", header[1], re.M) if len(header) == 3 else None
        name = field[1] if field else path.parent.name
        source = path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)
        required = path in mandated or any(str(path) in line and _mandatory(line) for line in instructions)
        record = dict(name=name, source=source, sha256=_sha(raw), required=required)
        if path in scopes:
            record["scope"] = scopes[path]
        records.append(record)
    return records


def inventory(workspace: Path | str) -> dict:
    """Never allow a discovery failure to erase the fresh-run marker."""
    result: dict[str, Any] = {"revision": uuid.uuid4().hex}
    try:
        result["skills"] = _discover(Path(workspace).resolve())
    except (OSError, RuntimeError, ValueError) as exc:
        result["error"] = type(exc).__name__
    return result


def _catalog(marker: dict) -> dict[str, dict]:
    snap = marker["engineering_inventory"]
    if not isinstance(snap, dict) or not _text(snap.get("revision")) or not isinstance(snap.get("skills"), list):
        raise ValueError("platform catalog unreadable, correct discovery and run bind")
    return {item["source"]: item for item in snap["skills"]}


def _objectives(intake: dict) -> list[dict]:
    items = intake.get("engineering_objectives")
    if not isinstance(items, list) or not items:
        raise ValueError("intake requires a nonempty engineering_objectives list")
    seen = set()
    for item in items:
        if not isinstance(item, dict) or not _text(item.get("id")) or not _text(item.get("criterion")):
            raise ValueError("engineering_objectives requires stable id and criterion")
        if item["id"] in seen:
            raise ValueError("duplicate engineering objective ID")
        seen.add(item["id"])
        for key in ("task_ids", "skill_sources"):
            values = item.get(key, [])
            if not isinstance(values, list) or not all(_text(s) for s in values):
                raise ValueError(f"invalid objective {key}")
        if "platform" in item and not _text(item["platform"]):
            raise ValueError("invalid objective platform")
        if "runtime_version" in item and (not item.get("platform") or not _text(item["runtime_version"])):
            raise ValueError("a pinned runtime_version requires an objective platform")
        if "min_speedup" in item and (not _positive(item["min_speedup"]) or item["min_speedup"] < 1):
            raise ValueError("min_speedup must be a finite ratio of at least one")
        if "requires_measurement" in item and type(item["requires_measurement"]) is not bool:
            raise ValueError("requires_measurement must be boolean")
        _speedup(item)
        _performance_target(item)
    return items


def _performance_target(item: dict) -> dict | None:
    budget = _TIME_BUDGET.search(item["criterion"])
    if "performance_target" not in item:
        if budget:
            raise ValueError("bind an explicit performance_target for an absolute time budget")
        return None
    target = item["performance_target"]
    if (not isinstance(target, dict) or not resolved(target.get("metric"))
            or not resolved(target.get("unit")) or not _positive(target.get("limit"))
            or target.get("direction") not in ("lower", "higher")
            or _direction(target["metric"]) not in (None, target["direction"])):
        raise ValueError("performance_target requires metric, unit, positive limit and consistent direction")
    if budget:
        percentile, measure, op, limit, unit = (v.casefold() for v in budget.groups(""))
        labels = re.split(r"[^a-z0-9]+", target["metric"].casefold())
        units = {"ms", "millisecond", "milliseconds"} if unit.startswith("m") else {"s", "second", "seconds"}
        if (target["direction"] != "lower" or target["limit"] != float(limit)
                or target["unit"].casefold() not in units or (percentile and percentile not in labels)
                or (measure == "latency" and "latency" not in labels)):
            raise ValueError("performance_target must match the stated time budget, metric and unit")
        return {**target, "strict": op in {"under", "below", "<"}}
    return target


def _marker(root: Path) -> dict:
    marker = _json(_local(root, STATE + "/active-run.json"))
    if marker.get("status") != "active" or "engineering_inventory" not in marker:
        raise ValueError("engage a new CT6 engineering run before binding or reading skills")
    return marker


def _snapshot(root: Path) -> list[dict]:
    return _objectives(_json(_local(root, STATE + "/intake-state.json")))


def bind(root: Path, reason: str = "") -> dict:
    """Lead-only intake step. Revisions are explicit and leave prior bindings."""
    try:
        from hooks import run_continuity as continuity
    except ImportError:
        import run_continuity as continuity
    marker = _marker(root)
    objectives = _snapshot(root)
    previous = marker.get("engineering_intake")
    current = marker["engineering_inventory"]
    discovered = _discover(root)
    lookup = {entry["source"] for entry in discovered}
    for objective in objectives:
        if set(objective.get("skill_sources", [])) - lookup:
            raise ValueError("required skill outside supplied catalogs, configure CT6_PLATFORM_SKILL_ROOTS")
    if previous == objectives and current.get("skills") == discovered and not reason.strip():
        return current
    changed = previous is not None or current.get("skills", []) != discovered
    if changed and not reason.strip():
        raise ValueError("intake or catalog changed, supply --reason and repeat affected reviews")
    updated = {"skills": discovered, "revision": uuid.uuid4().hex if changed else current["revision"]}
    if changed:
        # A rebind and fresh reads often happen in the same second.
        updated["rebound_at"] = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        path = _local(root, STATE + "/engineering-history/" + current["revision"] + ".json")
        if not continuity._atomic_write_json(path, dict(previous=previous, catalog=current,
                                                        reason=reason, changed_at=updated["rebound_at"])):
            raise ValueError("could not preserve earlier engineering intake")
    if not continuity.update_marker(root, engineering_inventory=updated, engineering_intake=objectives):
        raise ValueError("could not bind engineering intake")
    return updated


def _receipt(marker: dict, entry: dict, agent: str) -> tuple[str, dict]:
    expected = dict(revision=marker["engineering_inventory"]["revision"], agent_id=agent,
                    sha256=entry["sha256"], source=entry["source"])
    key = _sha(json.dumps(expected, sort_keys=True).encode())
    return f"{STATE}/skill-reads/{key}.json", expected


def read_skill(root: Path, source: str, agent: str, references: tuple[str, ...] = ()) -> tuple[str, str]:
    """Load only a supplied SKILL.md and persist the documented read receipt."""
    try:
        from hooks import run_continuity as continuity
    except ImportError:
        import run_continuity as continuity
    marker = _marker(root)
    entry = _catalog(marker).get(source)
    if not entry or not _text(agent) or Path(source).name != "SKILL.md":
        raise ValueError("choose the exact catalog skill path and supply an agent identity")
    path = root / source
    if path.resolve() != path:
        raise ValueError("skill path changed since discovery")
    raw = _read_skill(path)
    if _sha(raw) != entry["sha256"]:
        raise ValueError("skill changed since discovery, refresh intake before proceeding")
    text = raw.decode("utf-8")
    name, receipt = _receipt(marker, entry, agent)
    target = _local(root, name)
    prior = _json(target) if target.exists() else {}
    if prior and any(prior.get(k) != v for k, v in receipt.items()):
        raise ValueError("skill read receipt identity mismatch")
    receipt["references"] = prior.get("references", {})
    if not isinstance(receipt["references"], dict):
        raise ValueError("invalid skill reference receipt")
    for ref in dict.fromkeys(references):
        data = _reference(path.parent, ref)
        digest = _sha(data)
        # A review links this receipt by actor and revision. Updating a
        # digest in place would silently renew a superseded approval.
        if ref in receipt["references"] and receipt["references"][ref] != digest:
            raise ValueError("skill reference changed, bind with --reason and repeat affected reviews")
        receipt["references"][ref] = digest
        text += f"\n\n{ref}\n" + data.decode("utf-8")
    if not continuity._atomic_write_json(target, {**receipt, "read_at": datetime.now(timezone.utc).isoformat()}):
        raise ValueError("cannot record skill read receipt")
    return text, name


def _matches(entry: dict, platform: str) -> bool:
    name = re.escape(platform.strip().casefold().split()[0])
    return any(re.search(rf"(^|[.:\-_]){name}($|[.:\-_])", label.casefold())
               for label in (entry["name"], Path(entry["source"]).parent.name, *entry.get("scope", [])))


def _skills(root: Path, marker: dict, review: dict, objectives: list[dict], task_id: str | None) -> list[str]:
    gaps: list[str] = []
    catalog = _catalog(marker)
    contexts = review["platform"]["contexts"]
    claimed = {ctx["platform"].casefold() for ctx in contexts}
    requested = {o["platform"].casefold() for o in objectives if o.get("platform")}
    if requested - claimed:
        gaps.append(f"missing intake platform contexts {sorted(requested - claimed)}")
    for item in objectives:
        if not item.get("platform"):
            continue
        matching = [ctx for ctx in contexts if ctx["platform"].casefold() == item["platform"].casefold()
                    and ("runtime_version" not in item or ctx["version"] == item["runtime_version"])]
        if item.get("runtime_version") and not matching:
            gaps.append(f"platform version differs from pinned runtime for {item['id']}")
        used_here = {s["source"] for ctx in matching for s in ctx["skills"]}
        if set(item.get("skill_sources", [])) - used_here:
            gaps.append(f"missing required skills in the platform context for {item['id']}")
    required = {source for o in objectives for source in o.get("skill_sources", [])}
    # New guidance must not go unnoticed. Unrelated edits to projects that
    # themselves ship skills do not invalidate an otherwise current review.
    for entry in _discover(root):
        if entry["required"] or any(_matches(entry, p) for p in claimed):
            if catalog.get(entry["source"]) != entry:
                gaps.append(f"supplied skill changed since discovery, bind again: {entry['source']}")
    required.update(source for source, item in catalog.items() if item["required"] and (
        task_id is None or not objectives or any(_matches(item, p) for p in claimed)))
    used: set[str] = set()
    native_required = {src for src, item in catalog.items()
                       if item["required"] and any(_matches(item, p) for p in claimed)}
    for ctx in contexts:
        candidates = {s for s, item in catalog.items() if _matches(item, ctx["platform"])}
        covered: set[str] = set()
        for skill in ctx["skills"]:
            src = skill["source"]
            entry = catalog.get(src)
            if not entry or entry["name"] != skill["name"]:
                gaps.append(f"skill absent from supplied catalog: {skill['name']}")
                continue
            path = root / src
            if path.resolve() != path or not path.is_file() or _sha(_read_skill(path)) != entry["sha256"]:
                gaps.append(f"skill changed after discovery: {src}")
                continue
            covered.add(src)
            used.add(src)
            refs = skill.get("references", [])
            if not isinstance(refs, list):
                raise ValueError("platform skill references must be a list")
            expected_refs = {ref: _sha(_reference(path.parent, ref)) for ref in refs}
            for who in {review["reviewer"], *review["producers"]}:
                name, identity = _receipt(marker, entry, who)
                if who == review["reviewer"] and skill["read_evidence"] != name:
                    gaps.append(f"skill read_evidence must name the reviewer's receipt {name}")
                receipt = _local(root, name)
                actual = _json(receipt) if receipt.is_file() else {}
                recorded = actual.get("references", {})
                if (any(actual.get(k) != v for k, v in identity.items())
                        or not _during_run(marker, actual.get("read_at", ""))
                        or not isinstance(recorded, dict)
                        or any(recorded.get(k) != v for k, v in expected_refs.items())
                        or any(_sha(_reference(path.parent, k)) != v for k, v in recorded.items())):
                    gaps.append(f"missing current skill read receipt for {who}: {src}")
        if candidates and not (covered & candidates):
            gaps.append(f"supplied platform skill for {ctx['platform']} requires a current read")
        native_required -= covered & candidates
    if native_required:
        gaps.append(f"required skills missing from their matching platform context: {sorted(native_required)}")
    if required - used:
        gaps.append(f"missing required supplied skills {sorted(required - used)}")
    return gaps


def _acceptance(root: Path, marker: dict, review: dict, task_id: str | None) -> list[dict]:
    """The master owns full coverage, workers own explicitly assigned criteria."""
    old = marker.get("engineering_intake")
    path = _local(root, STATE + "/intake-state.json")
    if old is not None and not path.is_file():
        raise ValueError("bound intake-state.json is missing, restore the reviewed objectives")
    intake = _json(path) if path.exists() else {}
    if old is None:
        if set(intake) - {"baseline_sha"}:
            raise ValueError("run platform_evidence.py bind after capturing engineering_objectives")
        return []  # Standalone gate with no CT6 intake.
    current = _objectives(intake)
    if current != old:
        raise ValueError("intake has changed, bind it with --reason and refresh affected evidence")
    if review.get("intake_revision") != marker["engineering_inventory"]["revision"]:
        raise ValueError("engineering_review.intake_revision must match the current bound intake")
    declared = {o["id"]: o for o in current}
    selected = {o["id"] for o in current if task_id is None or task_id in o.get("task_ids", [])}
    claimed = set()
    for item in review["objectives"]:
        key = item.get("id")
        if not _text(key) or key not in declared or key in claimed or item["criterion"] != declared[key]["criterion"]:
            raise ValueError("objective ID and criterion must match a distinct bound intake objective")
        claimed.add(key)
    if selected - claimed:
        raise ValueError(f"missing assigned intake objectives {sorted(selected - claimed)}")
    return [declared[key] for key in sorted(claimed)]


def _speedup(item: dict) -> tuple[float, str | None]:
    """Recognize common unambiguous requests in addition to structured intake."""
    text = item["criterion"]
    ratios = list(map(float, _RATIO.findall(text))) if _SPEED_TERM.search(text) else []
    ratios.extend((100 + float(pct)) / 100 for pct in _FASTER.findall(text))
    changes = _CHANGE.findall(text)
    changes.extend((v, m, "50" if v.casefold() == "halve" else "100") for v, m in _TWO_FOLD.findall(text))
    if len(changes) > 1:
        raise ValueError("split multiple performance targets into separate objectives")
    # A generic speed request permits an elapsed-time or a throughput test.
    # A named rate or time objective carries its direction into the benchmark.
    direction = None
    if ratios or item.get("min_speedup"):
        named = re.search(r"\b(throughput|run ?time|latency|duration|elapsed)\b", text, re.I)
        if named:
            direction = _direction(named[1])
    for verb, metric, pct in changes:
        direction = _direction(metric)
        lower = direction == "lower"
        if (verb.casefold() not in ("improve", "optimize", "optimise")
                and lower != (verb.casefold() in ("reduce", "cut", "lower", "halve"))):
            raise ValueError("conflicting performance objective")
        percent = float(pct)
        if lower and percent >= 100:
            raise ValueError("invalid reduction target")
        ratios.append(100 / (100 - percent) if lower else (100 + percent) / 100)
    return max(float(item.get("min_speedup", 0)), max(ratios, default=0)), direction


def _performance(root: Path, marker: dict, review: dict, objectives: list[dict]) -> list[str]:
    performance = review["performance"]
    criteria = {o.get("id", o["criterion"]): o for o in objectives or review["objectives"]}
    requirements = {key: _speedup(o) for key, o in criteria.items()}
    missing = {key for key, o in criteria.items()
               if o.get("requires_measurement") or _performance_target(o) or requirements[key][0]
               or _IMPROVE.search(o["criterion"]) or _MEASURE.search(o["criterion"])}
    if performance["status"] != "measured":
        return ["required performance objective needs measured evidence"] if missing else []
    links = performance.get("benchmarks")
    if not isinstance(links, list) or not links:
        return ["measured performance requires benchmark artifact bindings"]
    for link in links:
        if not isinstance(link, dict) or not _text(link.get("path")):
            raise ValueError("benchmark must name path and sha256")
        name = link["path"]
        if not name.startswith(STATE + "/benchmarks/") or not name.endswith(".json"):
            raise ValueError("benchmarks must be JSON under .architect-team/benchmarks/")
        path = _local(root, name)
        result = _json(path)
        if link.get("sha256") != _sha(path.read_bytes()):
            raise ValueError("benchmark bytes changed since review")
        if result.get("revision") != marker["engineering_inventory"]["revision"]:
            raise ValueError("benchmark revision does not match current engineering intake")
        files = result.get("artifacts")
        if not isinstance(files, list) or not files or any(
            not isinstance(item, dict) or not item.get("sha256") or item not in review["artifacts"]
            for item in files
        ):
            raise ValueError("benchmark must identify the current measured artifact bindings")
        if marker.get("baseline_sha") and result.get("baseline_sha") != marker["baseline_sha"]:
            raise ValueError("benchmark must identify the run baseline_sha")
        if not all(resolved(result.get(k)) for k in ("objective_id", "metric", "unit", "workload",
                                                     "environment", "command", "correctness_check")):
            raise ValueError("benchmark requires objective_id, metric, unit, workload, environment, command and correctness_check")
        key = result["objective_id"]
        if key not in criteria:
            raise ValueError("benchmark objective_id is not reviewed")
        if result.get("correctness_passed") is not True or result.get("exit_code") != 0 or type(result["exit_code"]) is not int:
            raise ValueError("benchmark must pass its correctness check and exit successfully")
        baseline, candidate = result.get("baseline"), result.get("candidate")
        if not (_positive(baseline) and _positive(candidate)) or result.get("direction") not in ("lower", "higher"):
            raise ValueError("comparable positive finite baseline and candidate with lower/higher direction required")
        direction = result["direction"]
        minimum, requested_direction = requirements[key]
        if (_direction(result["metric"]) not in (None, direction)
                or requested_direction not in (None, direction)):
            raise ValueError("benchmark direction contradicts the stated metric")
        target = _performance_target(criteria[key])
        if target:
            if any(target[field] != result[field] for field in ("metric", "unit", "direction")):
                raise ValueError(f"benchmark differs from bound performance_target for {key}")
            if ((target.get("strict") and candidate == target["limit"])
                    or (direction == "lower" and candidate > target["limit"])
                    or (direction == "higher" and candidate < target["limit"])):
                raise ValueError(f"benchmark misses bound performance_target for {key}")
        ratio = baseline / candidate if direction == "lower" else candidate / baseline
        misses = ratio < minimum and not math.isclose(ratio, minimum, rel_tol=1e-12)
        if not math.isfinite(ratio) or misses or (ratio <= 1 and _IMPROVE.search(criteria[key]["criterion"])):
            raise ValueError(f"benchmark misses required speedup for {key}")
        missing.discard(key)
    return [f"missing benchmarks for {sorted(missing)}"] if missing else []


def validate(root: Path, review: dict, task_id: str | None = None) -> list[str]:
    """Called after structural validation. A bad receipt must fail the gate."""
    try:
        root = root.resolve()
        path = _local(root, STATE + "/active-run.json")
        if not path.exists():
            return []
        marker = _json(path)
        if "engineering_intake" in marker and not {"engineering_review_contract", "engineering_inventory"} <= marker.keys():
            return ["bound engineering intake requires its original review contract and platform catalog"]
        if "engineering_review_contract" not in marker:
            return []
        gaps = []
        for context in review["platform"]["contexts"]:
            for source in context["sources"]:
                if not _during_run(marker, source["checked_at"]):
                    gaps.append("platform source checked_at must be during the current run")
        if "engineering_inventory" not in marker:
            return gaps  # Existing in-flight contract before inventory support.
        objectives = _acceptance(root, marker, review, task_id)
        gaps += _skills(root, marker, review, objectives, task_id)
        gaps += _performance(root, marker, review, objectives)
        return gaps
    except (ValueError, OSError, RuntimeError, KeyError, TypeError, AttributeError, OverflowError) as exc:
        return [f"engineering_review cannot verify evidence: {exc}"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for verb in ("bind", "read", "status"):
        cmd = sub.add_parser(verb)
        cmd.add_argument("--workspace", type=Path, default=Path.cwd())
        if verb == "read":
            cmd.add_argument("--source", required=True)
            cmd.add_argument("--agent-id", required=True)
            cmd.add_argument("--reference", action="append", default=[])
        if verb == "bind":
            cmd.add_argument("--reason", default="")
    args = parser.parse_args()
    root = args.workspace.resolve()
    try:
        if args.command == "read":
            text, receipt = read_skill(root, args.source, args.agent_id, tuple(args.reference))
            print(text)
            print(json.dumps({"read_evidence": receipt}))
        else:
            snapshot = bind(root, args.reason) if args.command == "bind" else _marker(root)["engineering_inventory"]
            print(json.dumps(snapshot, indent=2))
    except (ValueError, OSError, KeyError, RuntimeError) as exc:
        print(f"platform_evidence: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
