"""Reconcile a run's observable obligations. Never infer answers or approval."""
from __future__ import annotations

import json
import os
from collections import Counter, defaultdict
from pathlib import Path

try:
    from . import decision_trace as trace
    from .platform_evidence import resolved
except ImportError:
    import decision_trace as trace
    from platform_evidence import resolved


def reconcile(workspace: Path | str, run_id: str | None = None, *, marker: dict | None = None) -> dict:
    """Report only identifiers and missing relationships, never raw content."""
    root = Path(workspace)
    with trace._Directory.root(root) as directory:
        if directory._stat(".architect-team"):
            with directory.child(".architect-team") as state:
                run_id = run_id or trace._context(state).get("run_id")
                enabled = trace._config(state)["enabled"]
                if marker is None and enabled and run_id and state._stat("active-run.json"):
                    marker = json.loads(state.read("active-run.json"))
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
    # A rebind can happen without plan.changed (including when tracing was
    # temporarily disabled). Retain the history, but renew the final evidence.
    inventory = marker.get("engineering_inventory") if marker and marker.get("run_id") == run_id else None
    rebound = inventory.get("rebound_at") if isinstance(inventory, dict) else None
    return evaluate(rows, run_id, seen, invalid, rebound)


def _withdrawal(row: dict, lead: str | None) -> bool:
    return bool(lead and row["event_type"] == "decision" and row["outcome"] in {"withdrawn", "cancelled"}
                and row["agent_id"] == lead and row["rationale"] and row["evidence_refs"])


_ADVERSE_RETURNS = {"failed", "rejected", "unverified", "unavailable", "cancelled"}


def _task_blockers(ordered: list[dict], by_id: dict, lead: str | None, corrected: dict) -> list[dict]:
    """A fresh run review alone cannot settle a rejected task or stale parent verdict."""
    pending, latest = {}, {}
    reviews = defaultdict(set)
    for row in ordered:
        scope, event_id = row["task_id"], row["event_id"]
        if not scope:
            continue
        kind, outcome = row["event_type"], row["outcome"]
        if kind == "agent.result":
            latest[scope] = row
        result = latest.get(scope)
        if ((kind == "review.result" and outcome != "accepted")
                or (kind == "agent.result" and outcome in _ADVERSE_RETURNS)
                or (kind == "acceptance" and outcome in {"rejected", "unverified"})):
            pending[scope] = event_id
            reviews[scope].clear()
        elif kind == "test.result" and (outcome == "failed" or event_id in corrected):
            # Preserve a prior rejection even if this particular check later
            # leaves scope. A review before a successful retry is stale.
            pending.setdefault(scope, corrected.get(event_id, event_id))
            reviews[scope].clear()
        if scope not in pending:
            continue
        links = row["related_event_ids"]
        if kind in {"agent.result", "agent.feedback"}:
            reviews[scope].clear()
        elif kind == "review.result" and outcome == "accepted" and row["agent_id"] and row["evidence_refs"]:
            if not result or result["event_id"] in links:
                reviews[scope].add(event_id)
        elif kind == "acceptance" and outcome == "accepted":
            if result and (result["outcome"] in _ADVERSE_RETURNS
                           or result["event_id"] not in links or row["agent_id"] != result["parent_agent_id"]):
                continue
            producer = (result or row)["agent_id"].casefold()
            if any(key in reviews[scope] and by_id[key]["agent_id"].casefold() != producer for key in links):
                del pending[scope]
        elif _withdrawal(row, lead):
            targets = (by_id[k] for k in links if k in by_id)
            if pending[scope] in links or any(
                e["event_type"] == "agent.feedback" and e["task_id"] == scope
                and pending[scope] in e["related_event_ids"] for e in targets
            ):
                del pending[scope]
    return [{"code": "unresolved_task_review", "task_id": scope, "event_id": key}
            for scope, key in pending.items()]


def _approval_blockers(ordered: list[dict], by_id: dict, rebound: str | None) -> list[dict]:
    """A complete history may describe a rejected or superseded delivery."""
    lead = None
    final = None
    failures, corrected = {}, {}
    tests, reviews, producers = {}, set(), set()
    for row in ordered:
        kind, outcome = row["event_type"], row["outcome"]
        scope, event_id = row["task_id"], row["event_id"]
        if kind == "assessment" and not scope and not row["parent_agent_id"] and not lead:
            if resolved(row["agent_id"]) and row["decision_id"] and row["rationale"]:
                lead = row["agent_id"]

        # A new handoff, changed requirement, or adverse finding makes prior
        # integrated evidence stale. Re-linking it cannot renew the signoff.
        if (kind in {"agent.dispatch", "agent.result", "agent.feedback", "user.response", "plan.changed"}
                or (kind == "review.result" and outcome != "accepted")
                or (kind == "acceptance" and (scope or outcome != "accepted"))
                or _withdrawal(row, lead)
                or (kind == "test.result" and outcome == "failed")):
            final = None
            tests.clear()
            reviews.clear()

        if kind == "test.result":
            final = None
            key = (scope, row["metadata"]["check_name"])
            if outcome == "failed":
                failures[key] = event_id
            if outcome == "passed" and key in failures:
                corrected[event_id] = failures.pop(key)
            if not scope:
                # Only the most recent result of a named check can support
                # acceptance, including when its rerun was unavailable.
                tests.pop(key, None)
                if outcome in {"passed", "not-applicable"}:
                    tests[key] = event_id
        elif kind == "review.result" and not scope and outcome == "accepted":
            if (lead and row["agent_id"] and row["agent_id"].casefold() != lead.casefold()
                    and row["agent_id"].casefold() not in producers and row["evidence_refs"]):
                reviews.add(event_id)
        elif kind == "acceptance" and outcome == "accepted":
            if scope:
                producers.update(by_id[key]["agent_id"].casefold() for key in row["related_event_ids"]
                                 if key in by_id and by_id[key]["event_type"] == "agent.result")
            else:
                final = row

        # Explicitly linked replacement checks can be renamed. Only the lead
        # can document withdrawal of an obsolete check with supporting evidence.
        if (kind == "test.result" and outcome == "passed") or _withdrawal(row, lead):
            for target in row["related_event_ids"]:
                prior = by_id.get(target)
                if prior and prior["event_type"] == "test.result":
                    key = (scope, prior["metadata"]["check_name"])
                    if failures.get(key) == target:
                        if kind == "test.result":
                            corrected[event_id] = target
                        del failures[key]
        if event_id in corrected:
            reviews.clear()

    blockers = [{"code": "unresolved_test_failure", "event_id": key} for key in failures.values()]
    blockers.extend(_task_blockers(ordered, by_id, lead, corrected))
    if not lead:
        blockers.append({"code": "missing_lead_assessment"})
    if not final:
        blockers.append({"code": "missing_current_acceptance"})
    else:
        if final["agent_id"] != lead or final["parent_agent_id"]:
            blockers.append({"code": "wrong_final_lead", "event_id": final["event_id"]})
        since = trace._utc(rebound) if rebound is not None else None
        linked = {k for k in final["related_event_ids"] if k in by_id
                  and (since is None or trace._utc(by_id[k]["timestamp"]) >= since)}
        for evidence, code in ((set(tests.values()), "missing_current_run_test"), (reviews, "missing_current_run_review")):
            if evidence.isdisjoint(linked):
                blockers.append({"code": code, "event_id": final["event_id"]})
    return blockers


def evaluate(rows: list[dict], run_id: str, seen: set[str], invalid: int,
             rebound: str | None = None) -> dict:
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
        # Historical convergence observations are supplemental. The recorder
        # validates individual verdicts and complete fixer rounds separately.
        if kind in ("agent.result", "agent.feedback") and row["metadata"].get("source") == "convergence-history":
            continue
        if kind == "review.result" and row["metadata"].get("source") in {"review-gate", "convergence-reviewer"}:
            continue
        if kind == "review.result" and row["outcome"] == "accepted" and not resolved(row["agent_id"]):
            issue("missing_reviewer_identity", row)
        by_id[row["event_id"]] = row
        by_type[kind].append(row)
    timestamps = {key: trace._utc(row["timestamp"]) for key, row in by_id.items()}
    for row in by_id.values():
        for key in row["related_event_ids"]:
            if key not in seen or row["event_id"] == key:
                issue("invalid_link", row)
            elif key in timestamps and timestamps[key] > timestamps[row["event_id"]]:
                issue("forward_link", row)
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
        if row["agent_id"].casefold() == row["parent_agent_id"].casefold():
            issue("non_independent_delegation", row)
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
        elif row["outcome"] in {"rejected", "unverified"}:
            if not any(e["agent_id"] == row["agent_id"] and e["task_id"] == row["task_id"]
                       for e in links(row, "agent.feedback")):
                issue("missing_feedback", row)
    for row in by_type["agent.feedback"]:
        if not (links(row, "agent.dispatch", "agent.result") or
                any(e["rationale"] for e in links(row, "decision"))):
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
                   and r["evidence_refs"] and r["agent_id"] and (
                       not row["agent_id"] or r["agent_id"].casefold() != row["agent_id"].casefold())
                   for r in by_type["review.result"]):
            issue("missing_task_review", row)

    # Correlate individual observed questions/checks one-to-one. A command
    # exit status alone is not evidence of what a check established.
    claimed = set()
    for row in by_type["tool.result"] + by_type["tool.failure"]:
        meta = row["metadata"]
        kind = "test.result" if meta.get("activity") == "test" else "question.asked"
        matches = [e for e in by_type[kind] if e["event_id"] not in claimed
                   and (not row["task_id"] or row["task_id"] == e["task_id"])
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

    blockers = _approval_blockers(sorted(by_id.values(), key=lambda r: timestamps[r["event_id"]]), by_id, rebound)
    return {"schema": "decision-trace-audit/v1", "run_id": run_id,
            "complete": not counts, "status": "incomplete" if counts else "complete",
            "events": len(seen), "final_acceptance": not blockers and not counts,
            "approval_blockers": blockers[:100], "approval_blockers_truncated": len(blockers) > 100,
            "counts": {k: len(v) for k, v in by_type.items() if v},
            "invalid_records": invalid, "gap_counts": dict(counts), "issues": issues,
            "issues_truncated": sum(counts.values()) > len(issues)}


def final_check(root: Path, marker: dict, intake: dict) -> list[str]:
    """Separate availability from completeness. Honor an explicit opt-out."""
    strict = os.environ.get("CT6_TRACE_REQUIRE_COMPLETE") == "1"
    # Standalone engineering reviews can run without any pipeline intake or
    # with only a baseline. Missing intake on a real run must fail closed.
    state = root / ".architect-team"
    structured = marker.get("engineering_review_contract") == 1 and bool(
        "engineering_intake" in marker or marker.get("phase") not in (None, "") or marker.get("slug")
        or set(intake) - {"baseline_sha"} or (not intake and (state / "intake-state.json").exists())
        or any((state / name).is_dir() and any((state / name).iterdir())
               for name in ("teammates", "reviews", "solution-requirements", "test-completeness", "bug-fix"))
    )
    if not (strict or structured):
        return []
    if structured and (not marker.get("engineering_intake")
                       or marker["engineering_intake"] != intake.get("engineering_objectives")):
        return ["Decision audit cannot reconcile missing bound intake objectives or changed objectives. "
                "Restore intake-state.json or bind the current objectives and refresh affected evidence."]
    run_id, intake_id = marker.get("run_id"), intake.get("run_id")
    if (structured and not run_id) or ((structured or (run_id and intake_id)) and run_id != intake_id):
        return ["Decision audit requires the same run ID in the active marker and intake."]
    report = reconcile(root, run_id, marker=marker)
    if report["complete"]:
        if report["final_acceptance"]:
            return []
        reasons = ", ".join(sorted({b["code"] for b in report["approval_blockers"]}))
        return ["Decision audit requires a final lead acceptance linked to current independent review and tests "
                f"({reasons}). Run hooks/decision_trace.py audit --workspace . to inspect approval_blockers."]
    if report["status"] == "disabled" and not strict:
        return []
    details = ", ".join(sorted(report.get("gap_counts", {}))) or report["status"]
    return [f"Decision audit incomplete ({details}). Run hooks/decision_trace.py audit --workspace . "
            "and reconcile the listed event IDs with actual evidence."]
