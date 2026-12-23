"""Converge-gate records -- declare before the loop, record after it (v4.1.0).

Why this exists. The retired ralph-loop plugin wrapped a prompt in a Stop hook
that re-fed the prompt until the model typed a completion promise. Its
strength was that the turn could not end while the loop was open; its weakness
was that the exit test was a string the model typed, compared by equality,
with nothing verifying it. ``ct6-converge`` keeps the first property and fixes
the second:

* ``declare`` appends gate ``converge:<kind>`` to the declared-gates registry
  (``<workspace>/.architect-team/declared-gates.json``). The Stop-hook arm
  ``_audit_declared_gates`` (hooks/pipeline-completion-audit.py) refuses to let
  the run end while a declared gate has no ``satisfied_at`` + non-empty
  ``evidence_path`` -- the same hold ralph-loop's Stop hook provided, enforced
  from disk rather than from the transcript.
* ``record`` takes the JSON the workflow returned, writes it to
  ``<workspace>/.architect-team/converge/<kind>-<ts>.json`` and satisfies the
  gate ONLY when ``converged`` is true, every reviewer returned in the final
  round and every one of them said ``ok``. A result that does not meet that
  exits 1 and leaves the gate open, so the Lead must run the loop again. A
  human-set ``maxRounds`` can pause the loop; it can never satisfy the gate.
* ``status`` lists the converge gates and whether each is satisfied.

The verdicts are what the exit condition reads, not a phrase. Stdlib-only.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Reuse the task-review contract in both harnesses; never maintain a second
# engineering rubric for master convergence.
_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
from hooks.review_evidence_schema import engineering_contract_status, validate_engineering_review, record_review_outcome, record_review_observation

SCHEMA = "ct6-converge/v1"
GATE_PREFIX = "converge:"
REGISTRY_RELATIVE = Path(".architect-team") / "declared-gates.json"
RECORDS_RELATIVE = Path(".architect-team") / "converge"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _registry_path(workspace: Path) -> Path:
    return Path(workspace) / REGISTRY_RELATIVE


def _read_registry(path: Path) -> List[Any]:
    if not path.exists():
        return []
    raw = path.read_text(encoding="utf-8")
    if not raw.strip():
        return []
    data = json.loads(raw)
    if not isinstance(data, list):
        raise ValueError(f"{path} is not a JSON array")
    return data


def _write_registry(path: Path, entries: List[Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def gate_id_for(kind: str) -> str:
    return f"{GATE_PREFIX}{kind.strip()}"


def declare(workspace: Path, kind: str, promise: str, reviewers: int,
            artifacts: Optional[List[str]] = None) -> Tuple[str, bool]:
    """Append the convergence gate for ``kind``. Returns (gate_id, appended);
    re-declaring an existing gate is a no-op so a re-run never duplicates it."""
    if not kind.strip():
        raise ValueError("kind must be a non-empty label")
    if type(reviewers) is not int or reviewers < 1:
        raise ValueError("reviewers must be >= 1")
    registry = _registry_path(workspace)
    entries = _read_registry(registry)
    gid = gate_id_for(kind)
    for existing in entries:
        if isinstance(existing, dict) and existing.get("gate_id") == gid:
            return gid, False
    required, policy_gaps = engineering_contract_status(workspace)
    if policy_gaps:
        raise ValueError("; ".join(policy_gaps))
    entry = {
        "gate_id": gid,
        "declaration_text": (
            f"{promise}: every one of {reviewers} independent reviewer(s) returned ok "
            f"for {kind}" + (f" over {', '.join(artifacts)}" if artifacts else "")
        ),
        "check_command_or_artifact": (
            f"ct6-converge workflow result recorded by scripts/converge/record.py "
            f"(.architect-team/converge/{kind}-<ts>.json with converged=true)"
        ),
        "declared_at": _utc_now_iso(),
        "kind": kind,
        "promise": promise,
        "reviewers": reviewers,
    }
    if required and kind == "master-review":
        entry["engineering_review_contract"] = 1
    entries.append(entry)
    _write_registry(registry, entries)
    return gid, True


def _verdict_views(result: dict, record: dict) -> list[Any]:
    """Every serialized copy of the final judgments. Earlier rounds may fail."""
    views = []
    for source in (result, record):
        if "verdicts" in source:
            views.append(source["verdicts"])
        rounds = source.get("history")
        if isinstance(rounds, list) and rounds and isinstance(rounds[-1], dict) and "verdicts" in rounds[-1]:
            views.append(rounds[-1]["verdicts"])
    return views


def _has_engineering_review(result: Any) -> bool:
    if not isinstance(result, dict):
        return False
    rec = result.get("record") if isinstance(result.get("record"), dict) else {}
    if "engineering_review_contract" in result or "engineering_review_contract" in rec:
        return True
    return any(
        isinstance(verdict, dict) and "engineering_review" in verdict
        for view in _verdict_views(result, rec) if isinstance(view, list) for verdict in view
    )


def evaluate(result: Dict[str, Any], expected_reviewers: Optional[int] = None, *,
             workspace: Path | str | None = None, engineering_required: bool = False,
             expected_producer: str | None = None,
             declaration: dict | None = None,
             required_artifacts: list[str] | None = None) -> Tuple[bool, List[str]]:
    """Decide whether a workflow result proves convergence. Returns
    (converged, reasons). Every reason names the exact rule that failed."""
    reasons: List[str] = []
    if not isinstance(result, dict):
        return False, ["result is not a JSON object"]
    rec = result.get("record") if isinstance(result.get("record"), dict) else {}
    if "record" in result and not isinstance(result["record"], dict):
        reasons.append("record must be an object")
    engineering_required = engineering_required or _has_engineering_review(result)
    # Never let precedence between two serialized copies hide a rejection.
    # Compare serialized values so JSON booleans cannot equal integer counts.
    for key in ("converged", "history", "reviewers", "rounds", "kind", "promise"):
        if key in result and key in rec and json.dumps(result[key], sort_keys=True) != json.dumps(rec[key], sort_keys=True):
            reasons.append(f"contradictory {key} in result and record")
    for candidate in (result, rec):
        if "schema" in candidate and candidate["schema"] != SCHEMA:
            reasons.append("unsupported workflow record schema")
        if engineering_required and declaration:
            for key in ("kind", "promise"):
                if key in candidate and key in declaration and candidate[key] != declaration[key]:
                    reasons.append(f"workflow {key} differs from declared gate")
        if "engineering_review_contract" in candidate:
            engineering_required = True
            if type(candidate["engineering_review_contract"]) is not int or candidate["engineering_review_contract"] != 1:
                reasons.append("result engineering_review_contract is unsupported")
    converged = result.get("converged", rec.get("converged"))
    if converged is not True:
        reasons.append("converged is not true")
    history = result.get("history") if isinstance(result.get("history"), list) else rec.get("history")
    reviewers = rec.get("reviewers", result.get("reviewers", expected_reviewers))
    if ("reviewers" in rec or "reviewers" in result) and type(reviewers) is not int:
        reasons.append("workflow reviewers must be an integer")
    if expected_reviewers is not None and reviewers not in (None, expected_reviewers):
        reasons.append(f"record names {reviewers} reviewers, the gate was declared with {expected_reviewers}")
    n = expected_reviewers if expected_reviewers is not None else reviewers
    if type(n) is not int or n < 1:
        reasons.append("reviewer count must be a positive integer")
    if not isinstance(history, list) or not history:
        reasons.append("history is empty: no reviewer round was recorded")
    else:
        last = history[-1] if isinstance(history[-1], dict) else {}
        rounds = result.get("rounds", rec.get("rounds", len(history)))
        if type(rounds) is not int or rounds != len(history):
            reasons.append("workflow rounds differ from recorded history")
        if any(not isinstance(item, dict) or ("round" in item and
               (type(item["round"]) is not int or item["round"] != i))
               for i, item in enumerate(history, start=1)):
            reasons.append("workflow history has invalid round numbering")
        if last.get("feedback") or "fix_result" in last:
            reasons.append("final round contains feedback or a fix requiring another review")
        ok = last.get("ok")
        returned = last.get("reviewers_returned")
        if n is None:
            reasons.append("reviewer count unknown: neither the record nor the gate names it")
        else:
            if type(returned) is not int or returned != n:
                reasons.append(f"final round: {returned} of {n} reviewers returned a verdict (silence is not ok)")
            if type(ok) is not int or ok != n:
                reasons.append(f"final round: {ok} of {n} reviewers said ok")
            if type(last.get("deficiencies", 0)) is not int or last.get("deficiencies", 0) != 0:
                reasons.append("final round still contains deficiencies")
    # A counted green is not evidence that an independent reviewer inspected
    # the objectives, engineering floor and platform execution model.
    views = _verdict_views(result, rec)
    verdicts = views[0] if views else None
    if views:
        canonical = json.dumps(verdicts, sort_keys=True)
        if any(json.dumps(view, sort_keys=True) != canonical for view in views[1:]):
            reasons.append("contradictory final verdicts in result, record or history")
        if not isinstance(verdicts, list) or len(verdicts) != n:
            reasons.append("each final reviewer must return one verdict")
        elif any(not isinstance(v, dict) or v.get("status") != "ok" or v.get("deficiencies") != []
                 for v in verdicts):
            reasons.append("individual final verdicts contradict approval")
    if engineering_required:
        if not isinstance(verdicts, list) or len(verdicts) != n:
            reasons.append("engineering review requires one individual final verdict per reviewer")
        else:
            identities: set[str] = set()
            for index, verdict in enumerate(verdicts):
                if not isinstance(verdict, dict):
                    reasons.append(f"reviewer {index + 1}: final verdict must be an object")
                    continue
                if verdict.get("status") != "ok" or verdict.get("deficiencies") != []:
                    reasons.append(f"reviewer {index + 1}: individual verdict did not pass")
                review = verdict.get("engineering_review")
                reasons.extend(f"reviewer {index + 1}: {gap}" for gap in validate_engineering_review(
                    review, workspace=workspace, expected_producer=expected_producer,
                    required_artifacts=required_artifacts,
                ))
                who = review.get("reviewer") if isinstance(review, dict) else None
                if isinstance(who, str) and who.strip():
                    if who.strip().casefold() in identities:
                        reasons.append(f"duplicate independent reviewer identity {who!r}")
                    identities.add(who.strip().casefold())
    return (not reasons), reasons


def _trace_review_rounds(workspace: Path, kind: str, result: Any, record_path: Path) -> None:
    """Trace returned reviewer judgments, including rounds rejected and fixed.

    These are the reviewers' observed results, not fresh hash validation of
    historical artifacts. The separate gate event records the authoritative
    acceptance decision against the current workspace. The full original
    result stays in record_path; excerpts pass through the bounded trace API.
    """
    if not isinstance(result, dict):
        return
    rec = result.get("record") if isinstance(result.get("record"), dict) else {}
    history = result.get("history", rec.get("history"))
    if not isinstance(history, list):
        history = []

    def trace_verdict(verdict: Any, summary: str) -> None:
        value = verdict if isinstance(verdict, dict) else {}
        review = value.get("engineering_review")
        reviewer = review.get("reviewer") if isinstance(review, dict) else None
        record_review_outcome(
            workspace, accepted=value.get("status") == "ok" and value.get("deficiencies") == [],
            summary=summary, reviewer=reviewer if isinstance(reviewer, str) else None,
            evidence_refs=[str(record_path)], scope=kind, source="convergence-reviewer",
            content_excerpt=json.dumps(verdict, ensure_ascii=False),
        )

    traced_final = False
    for round_index, item in enumerate(history, start=1):
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("verdicts"), list):
            if round_index == len(history):
                traced_final = True
            for reviewer_index, verdict in enumerate(item["verdicts"], start=1):
                trace_verdict(verdict, f"Convergence reviewer {reviewer_index} returned a verdict in round {round_index}")
        for field, event_type, label in (("feedback", "agent.feedback", "review feedback"),
                                         ("fix_result", "agent.result", "fixer result")):
            if field in item:
                record_review_observation(
                    workspace, event_type=event_type,
                    summary=f"Recorded historical {label} for convergence round {round_index}",
                    content_excerpt=json.dumps(item[field], ensure_ascii=False),
                    evidence_refs=[str(record_path)], scope=kind,
                )
    # Historical workflow results only retained the final individual verdicts.
    # Record those when present without inventing missing round evidence.
    verdicts = result.get("verdicts", rec.get("verdicts"))
    if not traced_final and isinstance(verdicts, list):
        for reviewer_index, verdict in enumerate(verdicts, start=1):
            trace_verdict(verdict, f"Convergence reviewer {reviewer_index} returned a final verdict")


def first_review(result: Any) -> dict | None:
    """Check staged bytes once. evaluate checks every review against the same files."""
    if not isinstance(result, dict):
        return None
    rec = result.get("record") if isinstance(result.get("record"), dict) else {}
    for view in _verdict_views(result, rec):
        if isinstance(view, list) and view and isinstance(view[0], dict):
            return view[0].get("engineering_review")
    return None


def _master_review_scope(workspace: Path, result: dict) -> tuple[list[str], list[str]]:
    """Use the Stop audit's authoritative integrated scope, never reviewer claims."""
    try:
        source = _ROOT / "hooks" / "pipeline-completion-audit.py"
        spec = importlib.util.spec_from_file_location("ct6_master_review_scope", source)
        if spec is None or spec.loader is None:
            return [], ["cannot load the integrated master review scope"]
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module._master_changed_artifacts(workspace / ".architect-team", first_review(result))
    except Exception as exc:
        return [], [f"cannot establish integrated master review scope ({type(exc).__name__}: {exc})"]


def record(workspace: Path, kind: str, result: Dict[str, Any]) -> Dict[str, Any]:
    """Write the result as a converge record and satisfy the gate when the
    verdicts prove convergence. Returns a summary dict; ``satisfied`` is False
    with ``reasons`` when the gate stays open."""
    workspace = Path(workspace)
    registry = _registry_path(workspace)
    entries = _read_registry(registry)
    gid = gate_id_for(kind)
    entry = next((e for e in entries if isinstance(e, dict) and e.get("gate_id") == gid), None)
    expected = entry.get("reviewers") if isinstance(entry, dict) else None
    required, policy_gaps = engineering_contract_status(workspace)
    required = required and kind == "master-review"
    required = required or _has_engineering_review(result)
    if isinstance(entry, dict) and "engineering_review_contract" in entry:
        if type(entry["engineering_review_contract"]) is not int or entry["engineering_review_contract"] != 1:
            policy_gaps.append("declared engineering_review_contract is unsupported")
        required = True
    master_required = required and kind == "master-review"
    marker_path = workspace / ".architect-team" / "active-run.json"
    marker = {}
    if master_required and not policy_gaps:
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            policy_gaps.append("master engineering review requires its run marker and lead identity")
    producer = marker.get("session_id") if isinstance(marker, dict) else None
    if master_required and not (isinstance(producer, str) and producer.strip()):
        policy_gaps.append("master engineering review requires the lead session identity")
    required_artifacts = None
    if master_required:
        required_artifacts, scope_gaps = _master_review_scope(workspace, result)
        policy_gaps.extend(scope_gaps)
    converged, reasons = evaluate(
        result, expected if isinstance(expected, int) else None,
        workspace=workspace, engineering_required=required, declaration=entry,
        expected_producer=producer if isinstance(producer, str) and producer.strip() else None,
        required_artifacts=required_artifacts,
    )
    reasons.extend(policy_gaps)
    converged = converged and not reasons
    stamp = _utc_now_iso().replace(":", "").replace("-", "")
    out_dir = workspace / RECORDS_RELATIVE
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{kind}-{stamp}.json"
    k = 2
    while out.exists():
        out = out_dir / f"{kind}-{stamp}-{k}.json"
        k += 1
    payload = {
        "schema": SCHEMA,
        "kind": kind,
        "gate_id": gid,
        "recorded_at": _utc_now_iso(),
        "converged": converged,
        "reasons": reasons,
        "result": result,
    }
    if required:
        payload["engineering_review_contract"] = 1
    out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    _trace_review_rounds(workspace, kind, result, out)
    summary: Dict[str, Any] = {
        "gate_id": gid, "record_path": str(out), "converged": converged,
        "reasons": reasons, "declared": entry is not None, "satisfied": False,
    }
    if entry is None:
        summary["reasons"] = reasons + [f"gate {gid} was never declared; declare it before the loop"]
        record_review_outcome(workspace, accepted=False, summary="Convergence result lacked a declared gate", evidence_refs=[str(out)], gaps=summary["reasons"], scope=kind)
        return summary
    if required and "engineering_review_contract" not in entry:
        entry["engineering_review_contract"] = 1
    if not converged:
        # A failed re-review invalidates an earlier green for the same gate.
        entry.pop("satisfied_at", None)
        entry.pop("evidence_path", None)
        _write_registry(registry, entries)
        record_review_outcome(workspace, accepted=False, summary="Convergence review did not pass", evidence_refs=[str(out)], gaps=reasons, scope=kind)
        return summary
    entry["satisfied_at"] = _utc_now_iso()
    entry["evidence_path"] = str(out)
    _write_registry(registry, entries)
    summary["satisfied"] = True
    record_review_outcome(workspace, accepted=True, summary="Convergence review passed", evidence_refs=[str(out)], scope=kind)
    return summary


def status(workspace: Path) -> List[Dict[str, Any]]:
    entries = _read_registry(_registry_path(workspace))
    out = []
    for e in entries:
        if isinstance(e, dict) and str(e.get("gate_id", "")).startswith(GATE_PREFIX):
            out.append({
                "gate_id": e.get("gate_id"), "kind": e.get("kind"), "reviewers": e.get("reviewers"),
                "declared_at": e.get("declared_at"), "satisfied_at": e.get("satisfied_at"),
                "evidence_path": e.get("evidence_path"),
                "satisfied": bool(e.get("satisfied_at")) and bool(e.get("evidence_path")),
            })
    return out


def _load_result(args: argparse.Namespace) -> Dict[str, Any]:
    if args.result_file:
        return json.loads(Path(args.result_file).read_text(encoding="utf-8"))
    if args.result:
        return json.loads(args.result)
    raw = sys.stdin.read()
    return json.loads(raw) if raw.strip() else {}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Converge-gate records: declare before the ct6-converge loop, record after it.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("declare", help="Declare the convergence gate for <kind> in the declared-gates registry.")
    d.add_argument("--workspace", required=True)
    d.add_argument("--kind", required=True)
    d.add_argument("--promise", required=True, help="The gate's label, e.g. 'CODEBASE MAP COMPLETE'.")
    d.add_argument("--reviewers", type=int, required=True)
    d.add_argument("--artifact", action="append", default=[], help="Repo-relative artifact the reviewers audit (repeatable).")
    r = sub.add_parser("record", help="Record the workflow's result; satisfies the gate only when the verdicts prove convergence.")
    r.add_argument("--workspace", required=True)
    r.add_argument("--kind", required=True)
    r.add_argument("--result", help="The JSON the workflow returned.")
    r.add_argument("--result-file", help="Path to a file holding that JSON (or pipe it on stdin).")
    s = sub.add_parser("status", help="List the converge gates and whether each is satisfied.")
    s.add_argument("--workspace", required=True)
    for sp in (d, r, s):
        sp.add_argument("--json", action="store_true", help="Emit JSON instead of a sentence.")
    args = parser.parse_args(argv)

    if args.cmd == "declare":
        gid, appended = declare(Path(args.workspace), args.kind, args.promise, args.reviewers, args.artifact or None)
        print(json.dumps({"gate_id": gid, "appended": appended}) if args.json else
              f"declared {gid}" if appended else f"{gid} already declared")
        return 0
    if args.cmd == "record":
        try:
            result = _load_result(args)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"record: could not read the result JSON: {exc}", file=sys.stderr)
            return 2
        summary = record(Path(args.workspace), args.kind, result)
        print(json.dumps(summary, indent=2) if args.json else
              (f"satisfied {summary['gate_id']} with {summary['record_path']}" if summary["satisfied"] else
               f"gate {summary['gate_id']} stays OPEN: " + "; ".join(summary["reasons"]) + f" (record {summary['record_path']})"))
        return 0 if summary["satisfied"] else 1
    if args.cmd == "status":
        rows = status(Path(args.workspace))
        print(json.dumps(rows, indent=2) if args.json else
              ("\n".join(f"{row['gate_id']}: {'satisfied' if row['satisfied'] else 'OPEN'}" for row in rows) or "(no converge gates declared)"))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
