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
