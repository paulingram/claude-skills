"""No cloud credentials or services are used, including for --live cases."""
from __future__ import annotations

import json
import subprocess

import pytest

from hooks import trace_cloud as cloud
from scripts.evals import verify_cloud as probe
from tests.test_trace_cloud import AWS, AZURE, GCP, aws_transport, configured, http_transport


@pytest.fixture(autouse=True)
def isolated_transport(monkeypatch, tmp_path):
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected provider or project journal access")
    monkeypatch.delenv("CT6_TRACE_DISABLED", raising=False)
    monkeypatch.setattr(cloud.subprocess, "run", unexpected)
    monkeypatch.setattr(cloud, "build_opener", unexpected)
    monkeypatch.setattr(cloud.tempfile, "tempdir", str(tmp_path))
    for name in ("export", "record", "scan_events", "status"):
        monkeypatch.setattr(probe.trace, name, unexpected)


def workspace(path, target=AWS, **overrides):
    state = path / ".architect-team"
    state.mkdir()
    config = configured(dict(target, id="smoke-example", enabled=True), dict(GCP, enabled=True),
                        timeout_seconds=3)
    config.update(overrides)
    (state / "trace-config.json").write_text(json.dumps(config), encoding="utf-8")
    return ["--workspace", str(path), "--test-destination", "smoke-example"]


def invoke(capsys, args, expected):
    assert probe.main(args) == expected
    streams = capsys.readouterr()
    assert not streams.err and "canary" not in streams.out
    result = json.loads(streams.out)
    assert result["readback_verified"] is False
    return result


@pytest.mark.parametrize("target", [AWS, AZURE, GCP])
def test_validation_never_contacts_providers(tmp_path, capsys, target):
    args = workspace(tmp_path, target)
    result = invoke(capsys, args, 0)
    assert result["status"] == "ready" and not result["live"]
    assert result["provider"] == target["provider"] and "event_id" not in result
    assert not (tmp_path / ".architect-team/traces").exists()


@pytest.mark.parametrize("target", [AWS, AZURE, GCP])
def test_live_only_sends_the_synthetic_event(monkeypatch, tmp_path, capsys, target):
    args = workspace(tmp_path, target)
    journal = tmp_path / ".architect-team/traces"
    journal.mkdir()
    (journal / "events-2026-12-22-000001.jsonl").write_bytes(b"private-project-canary")
    (journal / "export-state.json").write_bytes(b"private-receipt-canary")
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    if target is AWS:
        calls, paths = aws_transport(monkeypatch)
    else:
        auth, requests = http_transport(monkeypatch, status=204 if target is AZURE else 200)
    result = invoke(capsys, args + ["--live"], 0)
    assert result["status"] == "acknowledged" and result["live"]
    if target is AWS:
        (_, options, request), = calls
        assert options["timeout"] == 3 and not paths[0].exists()
        entry, = request["logEvents"]
        event = json.loads(entry["message"])
    else:
        assert len(auth) == 1
        (request, timeout), = requests
        assert timeout == 3
        payload = json.loads(request.data)
        if target is AZURE:
            entry, = payload
            event = entry["Event"]
        else:
            entry, = payload["entries"]
            event = entry["jsonPayload"]
    assert event["event_id"] == result["event_id"]
    assert event["event_type"] == "trace.export" and event["outcome"] == "probe"
    assert event["summary"] == "CT6 synthetic cloud verification"
    assert not any(event[key] for key in ("run_id", "agent_id", "session_id", "content_excerpt", "metadata"))
    assert "canary" not in json.dumps(event)
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}


@pytest.mark.parametrize("opt_out", ["environment", "local", "cloud", "destination", "implicit"])
def test_opt_out_prevents_live_send(tmp_path, capsys, monkeypatch, opt_out):
    config = configured(dict(AWS, id="smoke-example", enabled=True))
    if opt_out == "environment":
        monkeypatch.setenv("CT6_TRACE_DISABLED", "1")
    elif opt_out == "local":
        config["enabled"] = False
    elif opt_out == "cloud":
        config["cloud"]["enabled"] = False
    elif opt_out == "destination":
        config["cloud"]["destinations"][0]["enabled"] = False
    else:
        del config["cloud"]["destinations"][0]["enabled"]
    args = workspace(tmp_path, **config)
    assert invoke(capsys, args + ["--live"], 1)["status"] == "disabled"


@pytest.mark.parametrize("action", ["normal", "missing", "repository", "invalid", "malformed", "unsafe_timeout"])
def test_rejects_unsafe_or_unavailable_config(tmp_path, capsys, action):
    args = workspace(tmp_path)
    config = tmp_path / ".architect-team/trace-config.json"
    if action == "normal":
        args[-1] = GCP["id"]  # Enabled but designated for ordinary export.
    elif action == "missing":
        args[-1] = "smoke-missing"
    elif action == "repository":
        (tmp_path / ".git").mkdir()
    elif action == "invalid":
        config.write_text(config.read_text().replace("us-east-1", "canary"))
    elif action == "malformed":
        config.write_text("{canary")
    else:
        config.write_text(config.read_text().replace('"timeout_seconds": 3', '"timeout_seconds": 31'))
    assert invoke(capsys, args + ["--live"], 1)["status"] == "blocked"


@pytest.mark.parametrize("response, status, code", [
    ((0, '{"rejectedLogEventsInfo":{"tooNewLogEventStartIndex":0}}', "canary"), "failed", "aws_events_rejected"),
    (subprocess.TimeoutExpired(["aws", "canary"], 3), "unknown", "transport_unconfirmed"),
    (RuntimeError("canary"), "unknown", "unconfirmed_receipt"),
])
def test_failure_summary_is_safe_and_never_retries(tmp_path, capsys, monkeypatch, response, status, code):
    args = workspace(tmp_path)
    calls, paths = aws_transport(monkeypatch, [response])
    result = invoke(capsys, args + ["--live"], 1)
    assert result["status"] == status and result["error_codes"] == [code]
    assert len(calls) == 1 and not paths[0].exists() and result["event_id"]


def test_authentication_failure_never_posts(tmp_path, capsys, monkeypatch):
    args = workspace(tmp_path, AZURE)
    auth, requests = http_transport(monkeypatch, auth_failure=True)
    result = invoke(capsys, args + ["--live"], 1)
    assert result["status"] == "failed" and result["error_codes"] == ["authentication_unavailable"]
    assert len(auth) == 1 and requests == []


@pytest.mark.parametrize("change", [{"confirmed_event_ids": ["wrong"]}, {"submission_attempted": False},
                                   {"batches": [{"status": "failed", "attempted": True}]},
                                   {"id": "other"}, {"unknown_event_ids": ["canary"]}])
def test_inconsistent_acknowledgement_fails_closed(tmp_path, capsys, monkeypatch, change):
    args = workspace(tmp_path)
    real_export = cloud.export_events

    def inconsistent(events, config):
        response = real_export(events, config)
        if events:
            response["destinations"][0].update(change)
        return response

    monkeypatch.setattr(cloud, "export_events", inconsistent)
    calls, _ = aws_transport(monkeypatch)
    result = invoke(capsys, args + ["--live"], 1)
    assert result["status"] == "unknown" and len(calls) == 1


def test_truthy_values_cannot_enable_live_mode(tmp_path):
    workspace(tmp_path)
    with pytest.raises(ValueError, match="boolean"):
        probe.verify(tmp_path, "smoke-example", live="false")


def test_cli_requires_literal_live_flag_and_hides_bad_arguments(tmp_path, capsys):
    args = workspace(tmp_path)
    for extra in ("--li", "--credential=canary"):
        with pytest.raises(SystemExit) as caught:
            probe.main(args + [extra])
        assert caught.value.code == 2
        assert "canary" not in capsys.readouterr().err
    for flag in ("--workspace", "--test-destination", "--event-id", "--azure-workspace", "--azure-table"):
        with pytest.raises(SystemExit) as caught:
            probe.main(args + ["--live", "--readback", flag, "canary", flag, "different"])
        assert caught.value.code == 2
        assert "canary" not in capsys.readouterr().err


WORKSPACE_ID = "d5799024-1702-4903-a715-094ed03080f7"
AZURE_READ = ["--azure-workspace", WORKSPACE_ID, "--azure-table", "CT6Decisions_CL"]
READ = ["--live", "--readback"]


def downstream(target, event):
    """Construct each provider's read response independently of the lookup code."""
    if target["provider"] == "aws":
        return {"events": [{"logStreamName": target["log_stream"], "message": json.dumps(event)}]}
    if target["provider"] == "azure":
        return [{"EventId": event["event_id"], "Probe": json.dumps(event), "TableName": "PrimaryResult"}]
    return [{"logName": "projects/audit-project/logs/ct6%2Fdecisions",
             "insertId": event["event_id"], "jsonPayload": event}]


@pytest.mark.parametrize("target", [dict(AWS, profile="test"), dict(AZURE, subscription="ct6-test"),
                                    dict(GCP, account="ct6@example.test", quota_project="test-quota")])
def test_provider_readback_and_read_only_recheck(tmp_path, monkeypatch, capsys, target):
    args = workspace(tmp_path, target)
    provider = target["provider"]
    if provider == "aws":
        writes, _ = aws_transport(monkeypatch)
    else:
        _, writes = http_transport(monkeypatch, status=204 if provider == "azure" else 200)
    if provider == "azure":
        args += AZURE_READ
    transport = cloud.subprocess.run
    reads = []

    def run(cmd, **options):
        if (cmd[:3] == ["aws", "logs", "put-log-events"] or
                cmd[:3] in (["az", "account", "get-access-token"], ["gcloud", "auth", "print-access-token"])):
            return transport(cmd, **options)
        reads.append(cmd)
        assert options["shell"] is False and options["stdin"] == subprocess.DEVNULL and options["timeout"] == 3
        if provider == "aws":
            event = json.loads(writes[0][2]["logEvents"][0]["message"])
            assert cmd[:3] == ["aws", "logs", "filter-log-events"]
            assert "--profile=test" in cmd and "--region=us-east-1" in cmd and "--no-paginate" in cmd
            spec = json.loads(next(k.split("=", 1)[1] for k in cmd if k.startswith("--cli-input-json=")))
            assert spec["logGroupName"] == AWS["log_group"] and spec["logStreamNames"] == [AWS["log_stream"]]
            assert spec["startTime"] > 0 and spec["limit"] == 2
        elif provider == "azure":
            event = json.loads(writes[0][0].data)[0]["Event"]
            assert cmd[:4] == ["az", "monitor", "log-analytics", "query"]
            assert "--subscription=ct6-test" in cmd and WORKSPACE_ID in cmd and "P1D" in cmd
            assert "CT6Decisions_CL | where" in cmd[cmd.index("--analytics-query") + 1]
        else:
            event = json.loads(writes[0][0].data)["entries"][0]["jsonPayload"]
            assert cmd[:3] == ["gcloud", "logging", "read"]
            assert "--billing-project=test-quota" in cmd and "--account=ct6@example.test" in cmd
            assert "--project=audit-project" in cmd and "--limit=2" in cmd and "--freshness=1d" in cmd
            assert "projects/audit-project/logs/ct6%2Fdecisions" in cmd[3]
        assert event["event_id"] in " ".join(cmd) and event["correlation_id"] in " ".join(cmd)
        return subprocess.CompletedProcess(cmd, 0, json.dumps(downstream(target, event)), "canary")

    monkeypatch.setattr(cloud.subprocess, "run", run)
    for status in ("acknowledged", "not_requested"):
        assert probe.main(args + READ) == 0
        out = capsys.readouterr()
        assert not out.err and "canary" not in out.out and WORKSPACE_ID not in out.out
        result = json.loads(out.out)
        assert result["status"] == "verified" and result["readback_verified"] is True
        assert result["write_status"] == status
        args += ["--event-id", result["event_id"]]
    assert len(writes) == 1 and len(reads) == 2


@pytest.mark.parametrize("target,options", [
    (AWS, ["--readback"]), (AWS, ["--live", "--event-id", WORKSPACE_ID]),
    (AWS, READ + ["--event-id", ""]), (AWS, READ + ["--event-id", "1234 | canary"]),
    (AWS, READ + AZURE_READ), (AZURE, READ), (AZURE, READ + AZURE_READ[:-1] + ["CT6_CL | take 5"]),
    (AZURE, READ + ["--azure-workspace", "invalid", "--azure-table", "Test_CL"]),
    (dict(GCP, project="1234567"), READ),
])
def test_misconfigured_reads_cannot_trigger_writes(tmp_path, capsys, target, options):
    assert invoke(capsys, workspace(tmp_path, target) + options, 1)["status"] == "blocked"


@pytest.mark.parametrize("target", [AWS, AZURE, GCP])
@pytest.mark.parametrize("fault,expected", [
    ("destination", "mismatch"), ("binding", "mismatch"), ("stale", "mismatch"),
    ("duplicate", "mismatch"), ("wrong_id", "mismatch"), ("normal_event", "mismatch"),
    ("delay", "pending"), ("timeout", "unverified"), ("denied", "unverified"),
    ("malformed", "unverified"),
])
def test_read_only_failures_are_never_confirmed(tmp_path, monkeypatch, capsys, target, fault, expected):
    args = workspace(tmp_path, target) + READ + (AZURE_READ if target is AZURE else [])
    digest = probe.trace._destination_key(dict(target, id="smoke-example")).split(":")[1]
    event = probe.trace.make_event(event_type="trace.export", summary=probe.SUMMARY,
                                   outcome="probe", correlation_id="ct6-probe-" + digest)
    args += ["--event-id", event["event_id"]]
    if fault == "binding":
        event["correlation_id"] = "ct6-probe-stale"
    if fault == "stale":
        event["timestamp"] = "2001-01-01T00:00:00Z"
    if fault == "wrong_id":
        event["event_id"] = WORKSPACE_ID
    if fault == "normal_event":
        event["summary"] = "canary"
    data = downstream(target, event)
    rows = data["events"] if target is AWS else data
    if fault == "destination":
        rows[0][{"aws": "logStreamName", "azure": "EventId", "gcp": "logName"}[target["provider"]]] = "canary"
    if fault == "duplicate":
        rows.append(rows[0])
    if fault == "delay":
        rows.clear()
    reads = []

    def run(cmd, **options):
        reads.append(cmd)
        if fault == "timeout":
            raise subprocess.TimeoutExpired(["canary"], 3)
        return subprocess.CompletedProcess(cmd, int(fault == "denied"),
                                           "canary" if fault == "malformed" else json.dumps(data), "canary")

    monkeypatch.setattr(cloud.subprocess, "run", run)
    monkeypatch.setattr(probe.trace, "make_event", lambda **kwargs: pytest.fail("unexpected new probe"))
    result = invoke(capsys, args, 1)
    assert result["status"] == expected and result["write_status"] == "not_requested"
    assert len(reads) == 1 and result["error_codes"]


def test_readback_requires_real_boolean_and_suppresses_ambiguous_write_retry(tmp_path, monkeypatch, capsys):
    args = workspace(tmp_path)
    with pytest.raises(ValueError, match="boolean"):
        probe.verify(tmp_path, "smoke-example", live=True, readback="true")
    calls, _ = aws_transport(monkeypatch, [subprocess.TimeoutExpired(["aws"], 3)])
    result = invoke(capsys, args + READ, 1)
    assert result["write_status"] == result["status"] == "unknown"
    assert len(calls) == 1 and result["event_id"]
