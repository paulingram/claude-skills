"""Cloud trace exports exercise mocked provider boundaries, never live services."""
from __future__ import annotations

import io
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

from hooks import trace_cloud as cloud


AWS = {"id": "audit-aws", "provider": "aws", "region": "us-east-1",
       "log_group": "/ct6/decisions", "log_stream": "development"}
AZURE = {"id": "audit-azure", "provider": "azure",
         "endpoint": "https://trace.eastus-2.ingest.monitor.azure.com",
         "rule_id": "dcr-1234567890abcdef1234567890abcdef", "stream": "Custom-CT6"}
GCP = {"id": "audit-gcp", "provider": "gcp", "project": "audit-project", "log_name": "ct6/decisions"}


def configured(*destinations, **options):
    return {"enabled": True, "cloud": {"enabled": True, "destinations": list(destinations), **options}}


def events(count=1):
    start = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)
    return [{"schema": "decision-trace/v1", "event_id": "event-" + str(i),
             "timestamp": (start + timedelta(minutes=i)).isoformat().replace("+00:00", "Z"),
             "event_type": "review.result", "summary": "Check completed", "outcome": "pass"}
            for i in range(count)]


@pytest.fixture(autouse=True)
def no_live_transports(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected live provider access")
    monkeypatch.setattr(cloud.subprocess, "run", unexpected)
    monkeypatch.setattr(cloud, "build_opener", unexpected)


def aws_transport(monkeypatch, responses=None):
    calls, paths = [], []
    pending = list(responses or [(0, "{}", "")])

    def run(args, **kwargs):
        assert isinstance(args, list) and kwargs["shell"] is False
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["timeout"] <= 30
        path = Path(next(arg.split("file://", 1)[1] for arg in args if arg.startswith("--cli-input-json=")))
        paths.append(path)
        calls.append((args, kwargs, json.loads(path.read_text(encoding="utf-8"))))
        response = pending.pop(0) if len(pending) > 1 else pending[0]
        if isinstance(response, BaseException):
            raise response
        return subprocess.CompletedProcess(args, *response)

    monkeypatch.setattr(cloud.subprocess, "run", run)
    return calls, paths


def http_transport(monkeypatch, *, status=200, failure=None, auth_failure=False):
    auth_calls, requests = [], []

    def run(args, **kwargs):
        assert kwargs["shell"] is False and kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["timeout"] <= 30
        auth_calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 1 if auth_failure else 0,
                                           "bearer-secret-canary\n", "private-auth-error-canary")

    class Response:
        def __init__(self):
            self.status = status

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class Opener:
        def open(self, request, *, timeout):
            requests.append((request, timeout))
            if failure:
                raise failure
            return Response()

    def opener(handler):
        assert isinstance(handler, cloud._NoRedirect)
        return Opener()

    monkeypatch.setattr(cloud.subprocess, "run", run)
    monkeypatch.setattr(cloud, "build_opener", opener)
    return auth_calls, requests


@pytest.mark.parametrize("config", [{}, {"enabled": True}, {"enabled": "true", "cloud": {"enabled": True}},
                                    {"enabled": True, "cloud": {"enabled": False, "destinations": [AWS]}}])
def test_export_requires_explicit_opt_in(config):
    assert cloud.export_events(events(), config)["status"] == "disabled"


@pytest.mark.parametrize("changes", [{"access_token": "secret"}, {"endpoint_url": "https://elsewhere.invalid"},
                                     {"region": "https://elsewhere.invalid"}, {"log_group": "name\nother"}])
def test_invalid_aws_config_never_reaches_credentials(changes):
    result = cloud.export_events(events(), configured({**AWS, **changes}))
    assert result["status"] == "failed" and result["error_code"] == "invalid_config"
    assert "secret" not in json.dumps(result)


@pytest.mark.parametrize("endpoint", ["http://trace.monitor.azure.com", "https://example.com",
                                      "https://trace.monitor.azure.com.attacker.invalid",
                                      "https://user:password@trace.monitor.azure.com",
                                      "https://trace.monitor.azure.com:8443", "https://trace.monitor.azure.com/path",
                                      "https://trace.monitor.azure.com?token=secret", "https://trace.monitor.azure.com#x",
                                      "https://monitor.azure.com", "https://127.0.0.1"])
def test_azure_rejects_unintended_destinations(endpoint):
    result = cloud.export_events(events(), configured({**AZURE, "endpoint": endpoint}))
    assert result["error_code"] == "invalid_config"


@pytest.mark.parametrize("endpoint,audience", [
    ("https://dce.eastus-2.ingest.monitor.azure.com", "https://monitor.azure.com"),
    ("https://dcr-abc.eastus.ingest.monitor.azure.com/", "https://monitor.azure.com"),
    ("https://my-url.monitor.azure.com", "https://monitor.azure.com"),
    ("https://trace.usgovvirginia.ingest.monitor.azure.us", "https://monitor.azure.us"),
    ("https://trace.chinanorth.ingest.monitor.azure.cn", "https://monitor.azure.cn"),
])
def test_azure_export_uses_existing_login_and_dcr_envelope(monkeypatch, endpoint, audience):
    auth, requests = http_transport(monkeypatch, status=204)
    event = events()[0]
    result = cloud.export_events([event], configured({**AZURE, "endpoint": endpoint, "subscription": "audit sub"}))
    assert result["status"] == "confirmed"
    assert result["destinations"][0]["confirmed_event_ids"] == [event["event_id"]]
    args = auth[0][0]
    assert args[:3] == ["az", "account", "get-access-token"]
    assert audience in args and "--subscription=audit sub" in args
    request, timeout = requests[0]
    assert request.full_url == endpoint.rstrip("/") + "/dataCollectionRules/" + AZURE["rule_id"] + "/streams/Custom-CT6?api-version=2023-01-01"
    assert json.loads(request.data) == [{"TimeGenerated": event["timestamp"], "EventId": event["event_id"], "Event": event}]
    assert request.get_header("Authorization") == "Bearer bearer-secret-canary"
    assert "bearer-secret-canary" not in json.dumps(result)


def test_gcp_preserves_id_resource_and_destination(monkeypatch):
    auth, requests = http_transport(monkeypatch)
    destination = {**GCP, "account": "agent@example.com", "quota_project": "billing-project",
                   "resource": {"type": "gce_instance", "labels": {"project_id": "audit-project", "zone": "us-east1-b", "instance_id": "123"}}}
    result = cloud.export_events(events(2), configured(destination))
    assert result["status"] == "confirmed"
    assert auth[0][0] == ["gcloud", "auth", "print-access-token", "--quiet", "--verbosity=error", "--account=agent@example.com"]
    request, _ = requests[0]
    assert request.full_url == "https://logging.googleapis.com/v2/entries:write"
    payload = json.loads(request.data)
    assert payload["logName"] == "projects/audit-project/logs/ct6%2Fdecisions"
    assert payload["resource"] == destination["resource"]
    assert payload["partialSuccess"] is False
    assert [entry["insertId"] for entry in payload["entries"]] == ["event-0", "event-1"]
    assert payload["entries"][0]["jsonPayload"]["event_id"] == "event-0"
    assert request.get_header("X-goog-user-project") == "billing-project"


def test_cloud_redacts_again_before_shipping(monkeypatch):
    _, requests = http_transport(monkeypatch)
    event = events()[0]
    event["metadata"] = {"api_key": "credential-secret-canary", "safe": "kept"}
    result = cloud.export_events([event], configured(GCP))
    assert result["status"] == "confirmed"
    payload = json.loads(requests[0][0].data)
    assert "credential-secret-canary" not in json.dumps(payload)
    assert payload["entries"][0]["jsonPayload"]["metadata"]["safe"] == "kept"
    assert event["metadata"]["api_key"] == "credential-secret-canary"  # Does not mutate the spool.


def test_aws_partial_rejection_and_chronological_order(monkeypatch):
    reply = {"rejectedLogEventsInfo": {"tooOldLogEventEndIndex": 1, "tooNewLogEventStartIndex": 3}}
    calls, paths = aws_transport(monkeypatch, [(0, json.dumps(reply), "")])
    source = events(4)
    result = cloud.export_events([source[2], source[0], source[3], source[1]], configured({**AWS, "profile": "audit"}))
    destination = result["destinations"][0]
    assert destination["confirmed_event_ids"] == ["event-1", "event-2"]
    assert destination["failed_event_ids"] == ["event-0", "event-3"]
    assert destination["unknown_event_ids"] == []
    args, kwargs, payload = calls[0]
    assert payload["logGroupName"] == AWS["log_group"] and payload["logStreamName"] == AWS["log_stream"]
    assert [json.loads(entry["message"])["event_id"] for entry in payload["logEvents"]] == ["event-0", "event-1", "event-2", "event-3"]
    assert "--endpoint-url=https://logs.us-east-1.amazonaws.com" in args and "--profile=audit" in args
    assert kwargs["env"]["AWS_MAX_ATTEMPTS"] == "1"
    assert kwargs["env"]["AWS_IGNORE_CONFIGURED_ENDPOINT_URLS"] == "true"
    assert all(not path.exists() for path in paths)


def test_aws_china_uses_its_partition_endpoint(monkeypatch):
    calls, _ = aws_transport(monkeypatch)
    assert cloud.export_events(events(), configured({**AWS, "region": "cn-north-1"}))["status"] == "confirmed"
    assert "--endpoint-url=https://logs.cn-north-1.amazonaws.com.cn" in calls[0][0]


def test_batch_count_and_aws_time_span(monkeypatch):
    calls, _ = aws_transport(monkeypatch)
    source = events(3)
    source[2]["timestamp"] = "2026-12-24T12:00:00Z"
    result = cloud.export_events(source, configured(AWS, batch_size=2))
    assert result["status"] == "confirmed"
    assert [len(call[2]["logEvents"]) for call in calls] == [2, 1]
    calls.clear()
    cloud.export_events(source, configured(AWS, batch_size=100))
    assert [len(call[2]["logEvents"]) for call in calls] == [2, 1]


def test_batch_byte_limit_is_honored(monkeypatch):
    calls, _ = aws_transport(monkeypatch)
    monkeypatch.setattr(cloud, "MAX_BATCH_BYTES", 1000)
    source = events(8)
    cloud.export_events(source, configured(AWS))
    assert len(calls) > 1
    for _, _, payload in calls:
        assert sum(len(event["message"].encode("utf-8")) + 26 for event in payload["logEvents"]) <= 1000


def test_aws_timeout_is_unknown_no_retry_and_temp_cleaned(monkeypatch):
    calls, paths = aws_transport(monkeypatch, [subprocess.TimeoutExpired("aws", 1, output="secret", stderr="secret")])
    result = cloud.export_events(events(3), configured(AWS, batch_size=2, timeout_seconds=1))
    destination = result["destinations"][0]
    assert destination["confirmed_event_ids"] == []
    assert destination["unknown_event_ids"] == ["event-0", "event-1"]
    assert destination["failed_event_ids"] == ["event-2"]
    assert destination["batches"][1]["attempted"] is False
    assert len(calls) == 1 and all(not path.exists() for path in paths)
    assert "secret" not in json.dumps(result)


@pytest.mark.parametrize("info", [{"tooOldLogEventEndIndex": -1}, {"tooOldLogEventEndIndex": True},
                                  {"tooNewLogEventStartIndex": 7}, {"unexpected": 0}, []])
def test_aws_malformed_ack_is_not_success(monkeypatch, info):
    aws_transport(monkeypatch, [(0, json.dumps({"rejectedLogEventsInfo": info}), "")])
    result = cloud.export_events(events(), configured(AWS))
    assert result["status"] == "unknown"
    assert result["destinations"][0]["confirmed_event_ids"] == []


def test_aws_known_auth_failure_does_not_expose_error(monkeypatch):
    aws_transport(monkeypatch, [(253, "", "Unable to locate credentials private-secret-canary")])
    result = cloud.export_events(events(), configured(AWS))
    assert result["status"] == "failed" and "private-secret-canary" not in json.dumps(result)
    assert result["destinations"][0]["failed_event_ids"] == ["event-0"]


@pytest.mark.parametrize("destination", [AZURE, GCP])
def test_expired_login_never_prompts_or_posts(monkeypatch, destination):
    auth, requests = http_transport(monkeypatch, auth_failure=True)
    result = cloud.export_events(events(3), configured(destination))
    assert len(auth) == 1 and requests == []
    assert result["status"] == "failed"
    assert result["destinations"][0]["failed_event_ids"] == ["event-0", "event-1", "event-2"]
    assert "canary" not in json.dumps(result)


@pytest.mark.parametrize("code,status", [(400, "failed"), (401, "failed"), (403, "failed"), (429, "failed"),
                                        (302, "failed"), (408, "unknown"), (500, "unknown"), (503, "unknown")])
def test_http_errors_have_safe_precise_disposition(monkeypatch, code, status):
    failure = HTTPError("https://private.invalid?token=secret", code, "private-error-canary", {}, io.BytesIO(b"private body"))
    _, requests = http_transport(monkeypatch, failure=failure)
    result = cloud.export_events(events(), configured(GCP))
    assert result["status"] == status and len(requests) == 1
    assert "private" not in json.dumps(result) and "secret" not in json.dumps(result)
    assert result["destinations"][0][status + "_event_ids"] == ["event-0"]


def test_http_connection_failure_is_unknown(monkeypatch):
    _, requests = http_transport(monkeypatch, failure=URLError("private-canary"))
    result = cloud.export_events(events(), configured(AZURE))
    assert result["status"] == "unknown" and len(requests) == 1
    assert "private-canary" not in json.dumps(result)


def test_redirect_handler_never_forwards_bearer_token():
    assert cloud._NoRedirect().redirect_request(None, None, 302, "redirect", {}, "https://elsewhere.invalid") is None


@pytest.mark.parametrize("change", [{"timestamp": "missing zone"}, {"timestamp": "2026-12-22T10:00:00"},
                                    {"event_id": "unsafe\nvalue"}, {"schema": "unrecognized"}])
def test_invalid_events_never_upload(change):
    source = events()
    source[0].update(change)
    assert cloud.export_events(source, configured(GCP))["error_code"] == "invalid_events"


def test_duplicate_event_and_destination_ids_rejected():
    source = events()
    assert cloud.export_events(source + source, configured(GCP))["error_code"] == "invalid_events"
    assert cloud.export_events(source, configured(GCP, GCP))["error_code"] == "duplicate_destination_id"


@pytest.mark.parametrize("options", [{"batch_size": 0}, {"batch_size": 501}, {"batch_size": True},
                                    {"timeout_seconds": 0}, {"timeout_seconds": 31}, {"retries": 2}])
def test_invalid_transport_tuning_rejected(options):
    assert cloud.export_events(events(), configured(GCP, **options))["error_code"] == "invalid_config"


def test_empty_or_disabled_destination_avoids_credentials():
    assert cloud.export_events([], configured(GCP))["status"] == "confirmed"
    result = cloud.export_events(events(), configured({**GCP, "enabled": False}))
    assert result["status"] == "disabled" and result["destinations"][0]["confirmed_event_ids"] == []


def test_invalid_provider_type_is_safe_preflight_failure():
    result = cloud.export_events(events(), configured({**GCP, "provider": []}))
    assert result["status"] == "failed" and result["submission_attempted"] is False


def test_batch_progress_is_preserved_before_ambiguous_write(monkeypatch):
    aws_transport(monkeypatch, [(0, "{}", ""), subprocess.TimeoutExpired("aws", 1)])
    result = cloud.export_events(events(3), configured(AWS, batch_size=1))
    destination = result["destinations"][0]
    assert destination["confirmed_event_ids"] == ["event-0"]
    assert destination["unknown_event_ids"] == ["event-1"]
    assert destination["failed_event_ids"] == ["event-2"]
    assert result["submission_attempted"] is True


def test_unstructured_aws_error_does_not_claim_non_delivery(monkeypatch):
    aws_transport(monkeypatch, [(254, "", "Connection lost while processing text AccessDenied")])
    result = cloud.export_events(events(), configured(AWS))
    assert result["status"] == "unknown"


def test_gcp_resource_secrets_rejected_before_authentication():
    destination = {**GCP, "resource": {"type": "global", "labels": {"api_key": "private-canary"}}}
    result = cloud.export_events(events(), configured(destination))
    assert result["status"] == "failed" and "private-canary" not in json.dumps(result)


def test_auth_failure_submission_flag_is_false(monkeypatch):
    http_transport(monkeypatch, auth_failure=True)
    result = cloud.export_events(events(), configured(GCP))
    assert result["submission_attempted"] is False
    assert result["destinations"][0]["submission_attempted"] is False


@pytest.mark.parametrize("info,failed,confirmed", [
    ({"tooOldLogEventEndIndex": 0}, [], [0, 1, 2, 3, 4]),
    ({"tooOldLogEventEndIndex": 5}, [0, 1, 2, 3, 4], []),
    ({"tooOldLogEventEndIndex": 2}, [0, 1], [2, 3, 4]),
    ({"tooNewLogEventStartIndex": 0}, [0, 1, 2, 3, 4], []),
    ({"tooNewLogEventStartIndex": 4}, [4], [0, 1, 2, 3]),
    ({"tooOldLogEventEndIndex": 2, "tooNewLogEventStartIndex": 4}, [0, 1, 4], [2, 3]),
    ({"tooOldLogEventEndIndex": 3, "tooNewLogEventStartIndex": 2}, [0, 1, 2, 3, 4], []),
])
def test_aws_documented_old_exclusive_new_inclusive_boundaries(monkeypatch, info, failed, confirmed):
    aws_transport(monkeypatch, [(0, json.dumps({"rejectedLogEventsInfo": info}), "")])
    result = cloud.export_events(events(5), configured(AWS))["destinations"][0]
    assert result["failed_event_ids"] == [f"event-{index}" for index in failed]
    assert result["confirmed_event_ids"] == [f"event-{index}" for index in confirmed]
    assert result["unknown_event_ids"] == []


@pytest.mark.parametrize("index", [0, 2, 5])
def test_aws_undocumented_expired_boundary_is_unknown_without_guessing(monkeypatch, index):
    info = {"expiredLogEventEndIndex": index, "tooOldLogEventEndIndex": 2}
    calls, _ = aws_transport(monkeypatch, [(0, json.dumps({"rejectedLogEventsInfo": info}), "")])
    result = cloud.export_events(events(5), configured(AWS))["destinations"][0]
    assert result["status"] == "unknown" and result["confirmed_event_ids"] == []
    assert result["failed_event_ids"] == []
    assert result["unknown_event_ids"] == [f"event-{i}" for i in range(5)]
    assert result["batches"][0]["error_code"] == "aws_expired_index_ambiguous"
    assert len(calls) == 1
