"""Validate a private CT6 test destination or send one synthetic event with --live."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from hooks import decision_trace as trace
from hooks import trace_cloud as cloud


def _receipt(response, destination, event_id):
    """Require the production adapter's exact, unambiguous single-event receipt."""
    row, = response["destinations"]
    batch, = row["batches"]
    errors = trace._cloud_error_codes(response, row)
    if (response.get("schema") != cloud.EXPORT_SCHEMA
            or row.get("id") != destination["id"] or row.get("provider") != destination["provider"]
            or row.get("submission_attempted") is not batch.get("attempted")
            or any(row.get(k) != batch.get(k) for k in (
                "status", "confirmed_event_ids", "failed_event_ids", "unknown_event_ids"))):
        return "unknown", ["invalid_receipt"]
    if (response.get("status") == row.get("status") == "confirmed"
            and response.get("submission_attempted") is True and row.get("submission_attempted") is True
            and row.get("confirmed_event_ids") == [event_id]
            and row.get("failed_event_ids") == row.get("unknown_event_ids") == [] and not errors):
        return "acknowledged", []
    if (response.get("status") == row.get("status") == "failed"
            and row.get("failed_event_ids") == [event_id]
            and row.get("confirmed_event_ids") == row.get("unknown_event_ids") == []):
        return "failed", errors or ["provider_rejected"]
    return "unknown", errors or ["unconfirmed_receipt"]


def verify(workspace: Path, test_destination: str, *, live: bool = False) -> dict:
    """Use the guarded adapter directly. Project journals and tickets never enter the call."""
    if type(live) is not bool:
        raise ValueError("live requires a boolean")
    report = {"schema": "ct6-cloud-verification/v1", "live": live, "readback_verified": False}
    if os.getenv("CT6_TRACE_DISABLED") == "1":
        return dict(report, status="disabled", error_codes=["tracing_disabled"])
    if not test_destination.startswith("smoke-") or test_destination == "smoke-":
        return dict(report, status="blocked", error_codes=["test_destination_required"])

    try:
        with trace._Directory.root(workspace) as root:
            if any((path / ".git").exists() for path in (root.path, *root.path.parents)):
                return dict(report, status="blocked", error_codes=["use_private_scratch_workspace"])
            with root.child(".architect-team") as state:
                config = trace._config(state)
        settings = config["cloud"]
        if not config["enabled"] or settings.get("enabled") is not True:
            return dict(report, status="disabled", error_codes=["cloud_or_tracing_disabled"])
        target = next((d for d in settings.get("destinations", []) if d["id"] == test_destination), None)
        if target is None:
            return dict(report, status="blocked", error_codes=["unknown_test_destination"])
        if target.get("enabled") is not True:
            return dict(report, status="disabled", error_codes=["enable_test_destination_explicitly"])
        settings["destinations"] = [target]
        # Empty input exercises the same validators without reading credentials.
        # An empty adapter result is never evidence of provider acknowledgement.
        check = cloud.export_events([], config)
        if check["status"] != "confirmed" or check["submission_attempted"] is not False:
            return dict(report, status="blocked", error_codes=trace._cloud_error_codes(check, {}) or ["invalid_config"])
        report["provider"] = target["provider"]
        if not live:
            return dict(report, status="ready", error_codes=[])
        event = trace.make_event(event_type="trace.export", summary="CT6 synthetic cloud verification",
                                 outcome="probe", max_event_bytes=config["max_event_bytes"])
    except (OSError, ValueError, RuntimeError):
        return dict(report, status="blocked", error_codes=["check_scratch_config"])

    try:
        response = cloud.export_events([event], config)
        status, codes = _receipt(response, target, event["event_id"])
    except Exception:
        # A write may have reached the service. Never echo transport exceptions or retry.
        status, codes = "unknown", ["unconfirmed_receipt"]
    return dict(report, status=status, event_id=event["event_id"], error_codes=codes)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # Unknown options can contain pasted credentials. Only display the usage.
        self.print_usage(sys.stderr)
        self.exit(2, "Invalid arguments. See docs/CLOUD_VERIFICATION.md.\n")


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--workspace", type=Path, required=True, help="private scratch directory outside Git")
    parser.add_argument("--test-destination", required=True, help="explicitly enabled smoke-* destination ID")
    parser.add_argument("--live", action="store_true", help="send one synthetic event to the selected test log")
    args = parser.parse_args(argv)
    result = verify(args.workspace, args.test_destination, live=args.live)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == ("acknowledged" if args.live else "ready") else 1


if __name__ == "__main__":
    raise SystemExit(main())
