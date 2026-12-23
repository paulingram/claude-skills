"""Reconcile a run's observable obligations. Never infer answers or approval."""
from __future__ import annotations

import os
from collections import Counter, defaultdict
from pathlib import Path

try:
    from . import decision_trace as trace
except ImportError:
    import decision_trace as trace


def reconcile(workspace: Path | str, run_id: str | None = None) -> dict:
    """Report only identifiers and missing relationships, never raw content."""
    root = Path(workspace)
    with trace._Directory.root(root) as directory:
        if directory._stat(".architect-team"):
            with directory.child(".architect-team") as state:
                run_id = run_id or trace._context(state).get("run_id")
                enabled = trace._config(state)["enabled"]
        else:
            enabled = trace.status(root)["config"]["enabled"]
    if os.environ.get("CT6_TRACE_DISABLED") == "1" or not enabled:
        return {"status": "disabled", "complete": False, "run_id": run_id, "issues": []}
    if not run_id:
        return {"status": "missing_run_id", "complete": False, "issues": []}

    # Review every segment for this run, including compressed archives. Retain
    # links and dispositions only. Never certify a truncated recent-events page.
    seen = set()
    rows = []
    invalid = 0
    while True:
        page = trace.scan_events(root, filters={"run_id": run_id}, limit=5000,
                                 skip_ids=seen, max_scan_bytes=None)
        invalid = max(invalid, page["invalid_records"])
        for event in page["events"]:
            seen.add(event["event_id"])
            try:
                if not isinstance(event["metadata"], dict) or not all(
                    isinstance(event[k], list) and all(isinstance(s, str) for s in event[k])
                    for k in ("evidence_refs", "related_event_ids")
                ) or any(k not in event or not isinstance(event[k], (str, type(None)))
                         for k in ("agent_id", "parent_agent_id", "task_id", "decision_id", "outcome", "rationale")):
                    raise trace.TraceError("invalid event fields")
                trace._check_record(event)
            except (TypeError, KeyError, trace.TraceError):
                event = {"event_id": event["event_id"], "event_type": "invalid", "metadata": {},
                         "related_event_ids": []}
            if event["event_type"] in {"tool.call", "tool.result", "tool.failure"} and not event["metadata"].get("activity"):
                continue
            event.pop("summary", None)
            event.pop("content_excerpt", None)
            rows.append(event)
        if page["scan_complete"]:
            break
        if not page["events"]:
            raise trace.TraceError("cannot complete trace scan")
    return evaluate(rows, run_id, seen, invalid)


def evaluate(rows: list[dict], run_id: str, seen: set[str], invalid: int) -> dict:
    by_type = defaultdict(list)
    children = defaultdict(list)
    by_id = {}
    issues = []
    counts = Counter()

    def issue(code, item=None):
        counts[code] += 1
        if len(issues) < 100:
            issues.append({"code": code, **({key: item.get(key) for key in
                           ("event_id", "task_id", "agent_id", "decision_id")} if item else {})})

    if invalid:
        issue("unreadable_records")
    for row in rows:
        kind = row["event_type"]
        if kind == "invalid":
            issue("invalid_event", row)
            continue
        by_id[row["event_id"]] = row
        # Historical convergence observations are supplemental. The recorder
        # validates individual verdicts and complete fixer rounds separately.
        if kind in ("agent.result", "agent.feedback") and row["metadata"].get("source") == "convergence-history":
            continue
        by_type[kind].append(row)
        for key in row["related_event_ids"]:
            if key not in seen or row["event_id"] == key:
                issue("invalid_link", row)
            else:
                children[key].append(row)

    def links(row, *types):
        return [child for child in children[row["event_id"]] if child["event_type"] in types]

    def targets(row, *types):
        return [by_id[k] for k in row["related_event_ids"]
                if k in by_id and by_id[k]["event_type"] in types]

    for kind in ("assessment", "decision", "review.result", "test.result", "acceptance"):
        if not by_type[kind]:
            issue("missing_" + kind)
    for kind in ("assessment", "decision"):
        if by_type[kind] and not any(e["agent_id"] and e["decision_id"] and e["rationale"]
                                     for e in by_type[kind]):
            issue("incomplete_" + kind)
    for row in by_type["question.asked"]:
        answers = links(row, "user.response", "question.closed")
        if not any(e["decision_id"] == row["decision_id"] for e in answers):
            issue("unanswered_question", row)
    for row in by_type["user.response"]:
        if row["outcome"] != "volunteered" and not any(
            q["decision_id"] == row["decision_id"] for q in targets(row, "question.asked")
        ):
            issue("missing_question", row)
        if not any(e["decision_id"] == row["decision_id"] and e["rationale"]
                   for e in links(row, "plan.changed", "decision")):
            issue("missing_response_impact", row)
    for row in by_type["question.closed"]:
        if not any(q["decision_id"] == row["decision_id"] for q in targets(row, "question.asked")):
            issue("missing_question", row)

    for row in by_type["agent.dispatch"]:
        results = links(row, "agent.result")
        if not any(all(row[k] == r[k] for k in ("agent_id", "parent_agent_id", "task_id")) for r in results):
            issue("missing_agent_result", row)
    for row in by_type["agent.result"]:
        if not any(all(row[k] == d[k] for k in ("agent_id", "parent_agent_id", "task_id"))
                   for d in targets(row, "agent.dispatch")):
            issue("missing_dispatch", row)
        if not any(r["agent_id"] == row["parent_agent_id"] and r["task_id"] == row["task_id"]
                   for r in links(row, "acceptance")):
            issue("missing_parent_disposition", row)
    # A later rejection or another handoff invalidates an earlier final signoff.
    # Gate observations may be appended by the very audit checking this record.
    final = None
    for row in sorted(rows, key=lambda r: r.get("timestamp", "")):
        kind = row["event_type"]
        if row["metadata"].get("source") in {"review-gate", "convergence-history", "convergence-reviewer"}:
            continue
        if kind == "acceptance" and not row["task_id"] and not targets(row, "agent.result"):
            final = row if row["outcome"] == "accepted" else None
        elif kind in ("agent.dispatch", "agent.result", "user.response", "plan.changed", "test.result") or (
            kind == "review.result" and row["outcome"] == "rejected"
        ):
            final = None
    for row in by_type["acceptance"]:
        if not row["rationale"]:
            issue("missing_acceptance_reason", row)
        if not targets(row, "agent.result", "review.result", "test.result"):
            issue("unlinked_disposition", row)
        if row["outcome"] == "accepted":
            returns = targets(row, "agent.result")
            producers = {e["agent_id"].casefold() for e in returns} or {row["agent_id"].casefold()}
            reviews = targets(row, "review.result")
            for result in returns or [None]:
                if not any(r["outcome"] == "accepted" and r["agent_id"] and r["agent_id"].casefold() not in producers
                           and r["evidence_refs"] and r["task_id"] == row["task_id"]
                           and (not result or result["event_id"] in r["related_event_ids"]) for r in reviews):
                    issue("missing_independent_review", row)
            if any(e["agent_id"] == row["agent_id"] or e["parent_agent_id"] != row["agent_id"]
                   or e["task_id"] != row["task_id"] for e in returns):
                issue("wrong_parent_or_task", row)
            if not returns and not row["task_id"]:
                if not any(e["outcome"] == "passed" or (e["outcome"] == "not-applicable" and e["rationale"])
                           for e in targets(row, "test.result")):
                    issue("missing_final_test", row)
            for review in targets(row, "review.result", "test.result"):
                if review["outcome"] in {"rejected", "failed", "unavailable"}:
                    issue("contradictory_acceptance", row)
        elif row["outcome"] in {"rejected", "unverified"} and not links(row, "agent.feedback"):
            issue("missing_feedback", row)
    for row in by_type["agent.feedback"]:
        if not links(row, "agent.dispatch", "agent.result", "decision"):
            issue("missing_followup", row)
    observed = set()
    for row in by_type["agent.start"] + by_type["agent.stop"]:
        kind = "agent.dispatch" if row["event_type"] == "agent.start" else "agent.result"
        match = next((e for e in by_type[kind] if e["event_id"] not in observed
                      and (not row["parent_agent_id"] or row["parent_agent_id"] == e["parent_agent_id"])
                      and (not row["task_id"] or row["task_id"] == e["task_id"])
                      and (row["agent_id"] == e["agent_id"] if row["agent_id"]
                           else row["event_id"] in e["related_event_ids"])), None)
        if not match:
            issue("unmatched_" + row["event_type"], row)
        else:
            observed.add(match["event_id"])
    for row in by_type["task.completed"]:
        if not any(row["task_id"] and row["task_id"] == r["task_id"] and r["outcome"] == "accepted"
                   for r in by_type["review.result"]):
            issue("missing_task_review", row)

    # Correlate individual observed questions/checks one-to-one. A command
    # exit status alone is not evidence of what a check established.
    claimed = set()
    for row in by_type["tool.result"] + by_type["tool.failure"]:
        meta = row["metadata"]
        kind = "test.result" if meta.get("activity") == "test" else "question.asked"
        matches = [e for e in by_type[kind] if e["event_id"] not in claimed
                   and (not row["agent_id"] or row["agent_id"] == e["agent_id"]) and (
            row["event_id"] in e["related_event_ids"] or
            (meta.get("tool_use_id") and e["metadata"].get("tool_use_id") == meta["tool_use_id"]))]
        if not matches:
            issue("missing_tool_" + kind, row)
            continue
        matched = matches[0]
        claimed.add(matched["event_id"])
        if kind == "test.result" and (
            (meta.get("exit_code") is not None and meta["exit_code"] != matched["metadata"].get("exit_code"))
            or (row["event_type"] == "tool.failure" and matched["outcome"] == "passed")
        ):
            issue("test_exit_mismatch", matched)

    return {"schema": "decision-trace-audit/v1", "run_id": run_id,
            "complete": not counts, "status": "incomplete" if counts else "complete",
            "events": len(seen), "final_acceptance": final is not None and not counts,
            "counts": {k: len(v) for k, v in by_type.items() if v},
            "invalid_records": invalid, "gap_counts": dict(counts), "issues": issues,
            "issues_truncated": sum(counts.values()) > len(issues)}


def final_check(root: Path, marker: dict, intake: dict) -> list[str]:
    """Separate availability from completeness. Honor an explicit opt-out."""
    strict = os.environ.get("CT6_TRACE_REQUIRE_COMPLETE") == "1"
    structured = marker.get("engineering_review_contract") == 1 and bool(
        marker.get("engineering_intake") or intake.get("engineering_objectives"))
    if not (strict or structured):
        return []
    if marker.get("engineering_intake") and not intake.get("engineering_objectives"):
        return ["Decision audit cannot reconcile missing bound intake objectives."]
    if marker.get("run_id") and intake.get("run_id") and marker["run_id"] != intake["run_id"]:
        return ["Decision audit requires the same run ID in the active marker and intake."]
    report = reconcile(root, marker.get("run_id"))
    if report["complete"]:
        return [] if report["final_acceptance"] else ["Decision audit requires a final lead acceptance linked to independent review and tests."]
    if report["status"] == "disabled" and not strict:
        return []
    details = ", ".join(sorted(report.get("gap_counts", {}))) or report["status"]
    return [f"Decision audit incomplete ({details}). Run hooks/decision_trace.py audit --workspace . "
            "and reconcile the listed event IDs with actual evidence."]
