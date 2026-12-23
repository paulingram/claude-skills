"""Validate a private CT6 test destination, send a probe or look it up by ID."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from hooks import decision_trace as trace
from hooks import trace_cloud as cloud


SUMMARY = "CT6 synthetic cloud verification"
GUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.I)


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


def _read_config(target, workspace, table):
    if target["provider"] == "azure":
        return (isinstance(workspace, str) and GUID.fullmatch(workspace)
                and isinstance(table, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,96}_CL", table))
    # Cloud Logging returns canonical project IDs even when given numbers.
    return workspace is None and table is None and not target.get("project", "").isdigit()


def _query(args, timeout, env):
    result = cloud._run_cli(args, timeout, extra_env=env)
    if result.returncode or len(result.stdout) > 1_048_576:
        raise ValueError("unavailable readback")
    return json.loads(result.stdout)


def _aws(target, event_id, binding, timeout, since):
    region = target["region"]
    suffix = "amazonaws.com.cn" if region.startswith("cn-") else "amazonaws.com"
    spec = dict(logGroupName=target["log_group"], logStreamNames=[target["log_stream"]],
                startTime=int(since.timestamp() * 1000), limit=2,
                filterPattern=f'{{ $.event_id = "{event_id}" && $.correlation_id = "{binding}" }}')
    args = ["aws", "logs", "filter-log-events", "--region=" + region,
            "--endpoint-url=https://logs." + region + "." + suffix,
            "--no-paginate", "--no-cli-pager", "--output=json", "--cli-input-json=" + json.dumps(spec)]
    if "profile" in target:
        args.append("--profile=" + target["profile"])
    data = _query(args, timeout, {"AWS_MAX_ATTEMPTS": "1", "AWS_PAGER": "",
                                  "AWS_CLI_AUTO_PROMPT": "off", "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS": "true"})
    # An empty first page can have a continuation token. It never proves absence.
    return [json.loads(row["message"]) if row["logStreamName"] == target["log_stream"] else None
            for row in data["events"]]


def _azure(target, event_id, binding, timeout, workspace, table):
    kql = (f'{table} | where EventId == "{event_id}" and tostring(Event.correlation_id) == "{binding}"'
           ' | project EventId, Probe=tostring(Event) | take 2')
    args = ["az", "monitor", "log-analytics", "query", "--workspace", workspace,
            "--analytics-query", kql, "--timespan", "P1D", "--output", "json", "--only-show-errors"]
    if "subscription" in target:
        args.append("--subscription=" + target["subscription"])
    rows = _query(args, timeout, {"AZURE_EXTENSION_USE_DYNAMIC_INSTALL": "no",
                                 "AZURE_CORE_COLLECT_TELEMETRY": "no"})
    return [json.loads(row["Probe"]) if row["EventId"] == event_id else None for row in rows]


def _gcp(target, event_id, binding, timeout):
    log = cloud._payload(cloud._destination(target), [])["logName"]
    query = (f'logName="{log}" AND insertId="{event_id}" AND jsonPayload.correlation_id="{binding}"')
    args = ["gcloud", "logging", "read", query, "--project=" + target["project"],
            "--limit=2", "--freshness=1d", "--format=json", "--quiet", "--verbosity=error"]
    if "account" in target:
        args.append("--account=" + target["account"])
    if "quota_project" in target:
        args.append("--billing-project=" + target["quota_project"])
    rows = _query(args, timeout, {"CLOUDSDK_CORE_DISABLE_PROMPTS": "1", "CLOUDSDK_CORE_LOG_HTTP": "false",
                                  "CLOUDSDK_COMPONENT_MANAGER_DISABLE_UPDATE_CHECK": "true"})
    return [row["jsonPayload"] if row["insertId"] == event_id and row["logName"] == log else None
            for row in rows]


def _readback(report, target, binding, timeout, workspace, table):
    """One bounded query. Never retry a write or return a provider payload."""
    event_id = report["event_id"]
    since = datetime.now(timezone.utc) - timedelta(days=1)
    try:
        if target["provider"] == "aws":
            events = _aws(target, event_id, binding, timeout, since)
        elif target["provider"] == "azure":
            events = _azure(target, event_id, binding, timeout, workspace, table)
        else:
            events = _gcp(target, event_id, binding, timeout)
        if not events:
            return dict(report, status="pending", error_codes=["event_not_observed"])
        event = events[0]
        expected = dict(schema=trace.SCHEMA, event_id=event_id, correlation_id=binding,
                        summary=SUMMARY, event_type="trace.export", outcome="probe")
        if (len(events) != 1 or not isinstance(event, dict)
                or any(event.get(k) != v for k, v in expected.items())
                or not since <= cloud._timestamp(event) <= datetime.now(timezone.utc)):
            return dict(report, status="mismatch", error_codes=["unexpected_probe"])
        return dict(report, status="verified", readback_verified=True, error_codes=[])
    except Exception:
        # Provider errors, JSON failures and timeouts can include sensitive data.
        return dict(report, status="unverified", error_codes=["readback_unavailable"])


def verify(workspace: Path, test_destination: str, *, live: bool = False, readback: bool = False,
           event_id: str | None = None, azure_workspace: str | None = None,
           azure_table: str | None = None) -> dict:
    """Use the guarded adapter directly. Project journals and tickets never enter the call."""
    if type(live) is not bool or type(readback) is not bool:
        raise ValueError("live and readback require booleans")
    report = {"schema": "ct6-cloud-verification/v1", "live": live, "readback_verified": False}
    if os.getenv("CT6_TRACE_DISABLED") == "1":
        return dict(report, status="disabled", error_codes=["tracing_disabled"])
    if not test_destination.startswith("smoke-") or test_destination == "smoke-":
        return dict(report, status="blocked", error_codes=["test_destination_required"])
    supplied = any(value is not None for value in (event_id, azure_workspace, azure_table))
    invalid_id = event_id is not None and (not isinstance(event_id, str) or not GUID.fullmatch(event_id))
    if (readback and not live) or (supplied and not readback) or invalid_id:
        return dict(report, status="blocked", error_codes=["invalid_readback_request"])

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
        binding = "ct6-probe-" + trace._destination_key(target).rsplit(":", 1)[1]
        if readback:
            if not _read_config(target, azure_workspace, azure_table):
                return dict(report, status="blocked", error_codes=["invalid_readback_target"])
            timeout = settings.get("timeout_seconds", 10)
            if event_id is not None:
                return _readback(dict(report, event_id=event_id, write_status="not_requested"),
                                 target, binding, timeout, azure_workspace, azure_table)
        event = trace.make_event(event_type="trace.export", summary=SUMMARY, outcome="probe",
                                 correlation_id=binding, max_event_bytes=config["max_event_bytes"])
    except (OSError, ValueError, RuntimeError):
        return dict(report, status="blocked", error_codes=["check_scratch_config"])

    try:
        response = cloud.export_events([event], config)
        status, codes = _receipt(response, target, event["event_id"])
    except Exception:
        # A write may have reached the service. Never echo transport exceptions or retry.
        status, codes = "unknown", ["unconfirmed_receipt"]
    report.update(status=status, event_id=event["event_id"], error_codes=codes, write_status=status)
    if readback and status == "acknowledged":
        return _readback(report, target, binding, timeout, azure_workspace, azure_table)
    return report


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # Unknown options can contain pasted credentials. Only display the usage.
        self.print_usage(sys.stderr)
        self.exit(2, "Invalid arguments. See docs/CLOUD_VERIFICATION.md.\n")


class _Single(argparse.Action):
    """Never allow a later target or event to silently replace the selected one."""

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            parser.error("choose exactly one destination")
        setattr(namespace, self.dest, values)


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--workspace", action=_Single, type=Path, required=True, help="private scratch outside Git")
    parser.add_argument("--test-destination", action=_Single, required=True, help="enabled smoke-* destination ID")
    parser.add_argument("--live", action="store_true", help="allow the selected test log operation")
    parser.add_argument("--readback", action="store_true", help="require exact downstream visibility")
    parser.add_argument("--event-id", action=_Single, help="look up an existing UUID without sending another event")
    parser.add_argument("--azure-workspace", action=_Single, help="Azure Log Analytics workspace GUID")
    parser.add_argument("--azure-table", action=_Single, help="Azure custom table ending in _CL")
    args = parser.parse_args(argv)
    result = verify(**vars(args))
    print(json.dumps(result, sort_keys=True))
    expected = "verified" if args.readback else ("acknowledged" if args.live else "ready")
    return 0 if result["status"] == expected else 1


if __name__ == "__main__":
    raise SystemExit(main())
