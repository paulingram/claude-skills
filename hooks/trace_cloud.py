"""Explicit, credential-safe export of CT6 decision traces to cloud logs.

This module does not discover destinations, install tools, create resources or
retry requests. Existing AWS/az/gcloud credentials are used only after both
local tracing and cloud export are explicitly enabled. The caller checkpoints
only ``confirmed_event_ids``; a timeout or other ambiguous write stays unknown.

Provider contracts (checked against official documentation, 2026-12-22):
https://docs.aws.amazon.com/AmazonCloudWatchLogs/latest/APIReference/API_PutLogEvents.html
https://docs.aws.amazon.com/AmazonCloudWatchLogs/latest/APIReference/API_RejectedLogEventsInfo.html
https://learn.microsoft.com/en-us/rest/api/ingestion/upload/upload?view=rest-ingestion-2023-01-01
https://docs.cloud.google.com/logging/docs/reference/v2/rest/v2/entries/write

Configuration is the full decision-trace config. Its ``cloud`` object accepts
``enabled``, ``destinations``, ``timeout_seconds`` (1..30; default 10) and
``batch_size`` (1..500; default 100). Each destination has ``id``, ``provider``
and an optional boolean ``enabled``. Provider-specific fields are:

* aws: region, log_group, log_stream, optional profile (AWS CLI v2).
* azure: endpoint, rule_id, stream, optional subscription (existing az login).
* gcp: project, log_name, optional resource, account, quota_project (gcloud).

Azure's existing DCR input stream must accept TimeGenerated (datetime), EventId
(string), and Event (dynamic). The exporter never modifies that schema.
"""
from __future__ import annotations

import json
from http.client import HTTPException
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


EXPORT_SCHEMA = "decision-trace-export/v1"
MAX_BATCH_BYTES = 800_000  # Below Azure's 1 MB and CloudWatch's 1,048,576 bytes.
MAX_EVENT_BYTES = 65_536
MAX_DESTINATIONS = 10
_EVENT_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")
_DESTINATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_PROVIDER_FIELDS = {
    "aws": {"region", "log_group", "log_stream", "profile"},
    "azure": {"endpoint", "rule_id", "stream", "subscription"},
    "gcp": {"project", "log_name", "resource", "account", "quota_project"},
}
_PROJECT = re.compile(r"(?:[a-z][a-z0-9-]{4,28}[a-z0-9]|[0-9]{1,20})\Z")


class _Failure(Exception):
    """Carry fixed error codes, never provider output, tokens or request data."""

    def __init__(self, status: str, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A redirect must never forward a bearer token outside the chosen host.
        return None


def _redact(value: Any) -> Any:
    try:
        from hooks.decision_trace import redact
    except ImportError:
        from decision_trace import redact
    return redact(value)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _text(value: Any, pattern: str | re.Pattern | None = None, maximum: int = 512) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= maximum
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
        or (pattern is not None and re.fullmatch(pattern, value) is None)
        or _redact(value) != value
    ):
        raise _Failure("failed", "invalid_config")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise _Failure("failed", "invalid_config") from None
    return value


def _integer(value: Any, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise _Failure("failed", "invalid_config")
    return value


def _azure_endpoint(value: Any) -> tuple[str, str]:
    endpoint = _text(value, maximum=512)
    try:
        parsed = urlsplit(endpoint)
        host, port = parsed.hostname or "", parsed.port
    except ValueError:
        raise _Failure("failed", "invalid_config") from None
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or not re.fullmatch(r"[a-z0-9]+(?:[a-z0-9.-]*[a-z0-9])?", host)
        or any(not part or part.startswith("-") or part.endswith("-") for part in host.split("."))
    ):
        raise _Failure("failed", "invalid_config")
    for suffix in ("com", "cn", "us"):
        if host.endswith(".monitor.azure." + suffix):
            return "https://" + host, "https://monitor.azure." + suffix
    raise _Failure("failed", "invalid_config")


def _destination(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _Failure("failed", "invalid_config")
    provider = value.get("provider")
    if not isinstance(provider, str) or provider not in _PROVIDER_FIELDS:
        raise _Failure("failed", "invalid_config")
    allowed = {"id", "provider", "enabled"} | _PROVIDER_FIELDS[provider]
    if set(value) - allowed or type(value.get("enabled", True)) is not bool:
        raise _Failure("failed", "invalid_config")
    result = dict(value)
    result["id"] = _text(value.get("id"), _DESTINATION_ID)
    if provider == "aws":
        region = _text(value.get("region"), r"(?:af|ap|ca|cn|eu|il|me|mx|sa|us)-(?:[a-z]+-)+[0-9]+")
        if any(part in region.split("-") for part in ("iso", "isob", "isoe", "isof")):
            raise _Failure("failed", "unsupported_aws_partition")
        result["region"] = region
        result["log_group"] = _text(value.get("log_group"), r"[.\-_/#A-Za-z0-9]+")
        result["log_stream"] = _text(value.get("log_stream"), r"[^:*]+")
        if "profile" in value:
            result["profile"] = _text(value["profile"], r"[A-Za-z0-9_.@+-]+", 128)
    elif provider == "azure":
        result["endpoint"], result["audience"] = _azure_endpoint(value.get("endpoint"))
        result["rule_id"] = _text(value.get("rule_id"), r"[A-Za-z0-9_-]+", 128)
        result["stream"] = _text(value.get("stream"), r"[A-Za-z][A-Za-z0-9_-]*", 256)
        if "subscription" in value:
            result["subscription"] = _text(value["subscription"], maximum=128)
    else:
        result["project"] = _text(value.get("project"), _PROJECT)
        result["log_name"] = _text(value.get("log_name"), r"[A-Za-z0-9_./-]+")
        if "account" in value:
            result["account"] = _text(value["account"], r"[A-Za-z0-9._+%=-]+@[A-Za-z0-9.-]+", 254)
        if "quota_project" in value:
            result["quota_project"] = _text(value["quota_project"], _PROJECT)
        resource = value.get("resource", {"type": "global", "labels": {"project_id": result["project"]}})
        if not isinstance(resource, dict) or set(resource) != {"type", "labels"}:
            raise _Failure("failed", "invalid_config")
        resource_type = _text(resource["type"], r"[A-Za-z0-9_.-]+", 128)
        labels = resource["labels"]
        if not isinstance(labels, dict) or len(labels) > 32:
            raise _Failure("failed", "invalid_config")
        clean_labels = {}
        for key, val in labels.items():
            key = _text(key, r"[A-Za-z0-9_.:/-]+", 128)
            clean_labels[key] = _text(val, maximum=256)
        if _redact(clean_labels) != clean_labels:
            raise _Failure("failed", "invalid_config")
        result["resource"] = {"type": resource_type, "labels": clean_labels}
    return result


def _timestamp(event: dict[str, Any]) -> datetime:
    value = event.get("timestamp")
    if not isinstance(value, str) or len(value) > 64:
        raise _Failure("failed", "invalid_events")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("timezone required")
        parsed = parsed.astimezone(timezone.utc)
        if parsed.timestamp() < 0:
            raise ValueError("invalid epoch")
        return parsed
    except (ValueError, OverflowError, OSError):
        raise _Failure("failed", "invalid_events") from None


def _events(values: Any) -> list[dict[str, Any]]:
    if not isinstance(values, (list, tuple)):
        raise _Failure("failed", "invalid_events")
    result, seen = [], set()
    for event in values:
        if (
            not isinstance(event, dict)
            or event.get("schema") != "decision-trace/v1"
            or not isinstance(event.get("event_id"), str)
            or not _EVENT_ID.fullmatch(event["event_id"])
            or event["event_id"] in seen
        ):
            raise _Failure("failed", "invalid_events")
        clean = _redact(event)
        if not isinstance(clean, dict) or clean.get("event_id") != event["event_id"]:
            raise _Failure("failed", "invalid_events")
        _timestamp(clean)
        try:
            size = len(_json(clean).encode("utf-8"))
        except (TypeError, ValueError, RecursionError):
            raise _Failure("failed", "invalid_events") from None
        if size > MAX_EVENT_BYTES:
            raise _Failure("failed", "event_too_large")
        seen.add(clean["event_id"])
        result.append(clean)
    return result


def _run_cli(args: list[str], timeout: int, *, extra_env: dict[str, str] | None = None):
    env = dict(os.environ)
    env.update(extra_env or {})
    return subprocess.run(
        args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        shell=False, timeout=timeout, check=False, text=True, encoding="utf-8",
        errors="replace", env=env,
    )


def _token(destination: dict[str, Any], timeout: int) -> str:
    if destination["provider"] == "azure":
        args = ["az", "account", "get-access-token", "--resource", destination["audience"],
                "--query", "accessToken", "--output", "tsv", "--only-show-errors"]
        if "subscription" in destination:
            args.append("--subscription=" + destination["subscription"])
        env = {"AZURE_EXTENSION_USE_DYNAMIC_INSTALL": "no", "AZURE_CORE_COLLECT_TELEMETRY": "no"}
    else:
        args = ["gcloud", "auth", "print-access-token", "--quiet", "--verbosity=error"]
        if "account" in destination:
            args.append("--account=" + destination["account"])
        env = {"CLOUDSDK_CORE_DISABLE_PROMPTS": "1", "CLOUDSDK_CORE_LOG_HTTP": "false",
               "CLOUDSDK_COMPONENT_MANAGER_DISABLE_UPDATE_CHECK": "true"}
    try:
        result = _run_cli(args, timeout, extra_env=env)
    except (OSError, subprocess.SubprocessError):
        raise _Failure("failed", "authentication_unavailable") from None
    # CLI stdout is a credential. Do not place it in exceptions or summaries.
    token = result.stdout.strip()
    if (result.returncode != 0 or not token or len(token) > 65_536
            or any(not "!" <= char <= "~" for char in token)):
        raise _Failure("failed", "authentication_unavailable")
    return token


def _post_json(url: str, payload: Any, token: str, timeout: int, success_code: int,
               quota_project: str | None = None) -> None:
    headers = {"Content-Type": "application/json", "Authorization": "Bearer " + token}
    if quota_project:
        headers["X-Goog-User-Project"] = quota_project
    request = Request(url, data=_json(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with build_opener(_NoRedirect()).open(request, timeout=timeout) as response:
            if response.status != success_code:
                raise _Failure("unknown", "unexpected_response")
    except HTTPError as exc:
        # 5xx, a request timeout, or a failed connection can follow a committed
        # write. Never infer that retrying one is duplicate-free.
        status = "unknown" if exc.code >= 500 or exc.code == 408 else "failed"
        code = "http_" + str(exc.code) if isinstance(exc.code, int) else "http_error"
        exc.close()
        raise _Failure(status, code) from None
    except (URLError, OSError, TimeoutError, HTTPException):
        raise _Failure("unknown", "transport_unconfirmed") from None


def _aws(destination: dict[str, Any], batch: list[dict[str, Any]], timeout: int) -> set[int]:
    payload = {"logGroupName": destination["log_group"], "logStreamName": destination["log_stream"],
               "logEvents": [{"timestamp": int(_timestamp(event).timestamp() * 1000),
                              "message": _json(event)} for event in batch]}
    suffix = "amazonaws.com.cn" if destination["region"].startswith("cn-") else "amazonaws.com"
    args = ["aws", "logs", "put-log-events", "--region=" + destination["region"],
            "--endpoint-url=https://logs." + destination["region"] + "." + suffix,
            "--output=json", "--no-cli-pager", "--cli-connect-timeout=" + str(timeout),
            "--cli-read-timeout=" + str(timeout)]
    if "profile" in destination:
        args.append("--profile=" + destination["profile"])
    # Keep even redacted event contents off the process command line. The
    # private temporary file is removed on every path, including a timeout.
    path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".json", delete=False) as out:
            path = Path(out.name)
            out.write(_json(payload))
        args.append("--cli-input-json=file://" + str(path))
        result = _run_cli(args, timeout, extra_env={"AWS_MAX_ATTEMPTS": "1", "AWS_PAGER": "",
                          "AWS_CLI_AUTO_PROMPT": "off", "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS": "true"})
    except FileNotFoundError:
        raise _Failure("failed", "aws_cli_unavailable") from None
    except subprocess.TimeoutExpired:
        raise _Failure("unknown", "transport_unconfirmed") from None
    except (OSError, subprocess.SubprocessError):
        raise _Failure("unknown", "aws_cli_unconfirmed") from None
    finally:
        if path is not None:
            try:
                path.unlink()
            except OSError:
                pass
    if result.returncode != 0:
        rejected = re.search(
            r"An error occurred \((?:AccessDenied|ResourceNotFound|UnrecognizedClient|"
            r"InvalidParameter|ExpiredToken|InvalidSignature|Throttling)(?:Exception)?\) "
            r"when calling the PutLogEvents operation", result.stderr,
        )
        known_failure = result.returncode in (252, 253) or rejected is not None
        raise _Failure("failed" if known_failure else "unknown", "aws_cli_failed")
    try:
        response = json.loads(result.stdout)
        info = response.get("rejectedLogEventsInfo", {})
        if not isinstance(info, dict):
            raise ValueError("invalid rejection information")
        if set(info) - {"expiredLogEventEndIndex", "tooOldLogEventEndIndex", "tooNewLogEventStartIndex"}:
            raise ValueError("unknown rejection field")
        if "expiredLogEventEndIndex" in info:
            index = info["expiredLogEventEndIndex"]
            if type(index) is not int or not 0 <= index <= len(batch):
                raise ValueError("invalid expiry index")
            # AWS documents no inclusive/exclusive convention for this field.
            # Preserve the batch as uncertain instead of silently resending a
            # possibly accepted boundary event on the next ordinary export.
            raise _Failure("unknown", "aws_expired_index_ambiguous")
        rejected_indices = set()
        for key in ("tooOldLogEventEndIndex", "tooNewLogEventStartIndex"):
            if key not in info:
                continue
            index = info[key]
            exclusive_end = key == "tooOldLogEventEndIndex"
            upper = len(batch) if exclusive_end else len(batch) - 1
            if type(index) is not int or not 0 <= index <= upper:
                raise ValueError("invalid rejection index")
            # The old-event end is EXCLUSIVE; the new-event start is INCLUSIVE.
            indices = range(index) if exclusive_end else range(index, len(batch))
            rejected_indices.update(indices)
        return rejected_indices
    except (ValueError, TypeError, AttributeError):
        raise _Failure("unknown", "invalid_aws_response") from None


def _payload(destination: dict[str, Any], batch: list[dict[str, Any]]) -> Any:
    if destination["provider"] == "azure":
        return [{"TimeGenerated": event["timestamp"], "EventId": event["event_id"], "Event": event}
                for event in batch]
    if destination["provider"] == "gcp":
        return {"logName": "projects/" + destination["project"] + "/logs/" + quote(destination["log_name"], safe=""),
                "resource": destination["resource"], "partialSuccess": False,
                "entries": [{"insertId": event["event_id"], "timestamp": event["timestamp"],
                             "jsonPayload": event} for event in batch]}
    return [{"timestamp": int(_timestamp(event).timestamp() * 1000), "message": _json(event)}
            for event in batch]


def _batches(destination: dict[str, Any], events: list[dict[str, Any]], size: int):
    ordered = sorted(events, key=_timestamp) if destination["provider"] == "aws" else events
    empty_size = len(_json(_payload(destination, [])).encode("utf-8"))
    batch_bytes = empty_size
    batch = []
    for event in ordered:
        # Split CloudWatch batches at 24 hours as well as by count and UTF-8
        # bytes; include AWS's per-event service overhead in the calculation.
        # Serialize each event only once, instead of rebuilding a growing batch.
        span = (_timestamp(event) - _timestamp(batch[0])).total_seconds() if batch else 0
        event_bytes = len(_json(_payload(destination, [event])).encode("utf-8")) - empty_size + 26
        if empty_size + event_bytes > MAX_BATCH_BYTES:
            raise _Failure("failed", "event_too_large")
        if batch and (len(batch) >= size or batch_bytes + event_bytes + 1 > MAX_BATCH_BYTES
                      or (destination["provider"] == "aws" and span > 86_400)):
            yield batch
            batch, batch_bytes = [], empty_size
        batch_bytes += event_bytes + (1 if batch else 0)
        batch.append(event)
    if batch:
        yield batch


def _result(destination: dict[str, Any], status: str = "confirmed") -> dict[str, Any]:
    return {"id": destination["id"], "provider": destination["provider"], "status": status,
            "confirmed_event_ids": [], "failed_event_ids": [], "unknown_event_ids": [],
            "submission_attempted": False, "batches": []}


def _add_batch(result: dict[str, Any], events: list[dict[str, Any]], status: str,
               code: str | None = None, rejected: set[int] | None = None, attempted: bool = True) -> None:
    item = {"index": len(result["batches"]), "status": status, "attempted": attempted,
            "confirmed_event_ids": [], "failed_event_ids": [], "unknown_event_ids": []}
    if code:
        item["error_code"] = code
    for index, event in enumerate(events):
        disposition = "failed" if rejected is not None and index in rejected else (
            "confirmed" if rejected is not None else status)
        item[disposition + "_event_ids"].append(event["event_id"])
        result[disposition + "_event_ids"].append(event["event_id"])
    result["batches"].append(item)
    result["submission_attempted"] = result["submission_attempted"] or attempted
    result["status"] = "unknown" if result["unknown_event_ids"] else (
        "failed" if result["failed_event_ids"] else "confirmed")


def _export(destination: dict[str, Any], events: list[dict[str, Any]], timeout: int, size: int):
    result = _result(destination)
    if destination.get("enabled", True) is False:
        result["status"] = "disabled"
        return result
    if not events:
        return result
    try:
        batches = list(_batches(destination, events, size))
    except _Failure as exc:
        _add_batch(result, events, exc.status, exc.code, attempted=False)
        return result
    token = None
    if destination["provider"] != "aws":
        try:
            token = _token(destination, timeout)
        except _Failure as exc:
            _add_batch(result, events, exc.status, exc.code, attempted=False)
            return result
    stop = False
    for batch in batches:
        if stop:
            _add_batch(result, batch, "failed", "not_attempted", attempted=False)
            continue
        try:
            if destination["provider"] == "aws":
                rejected = _aws(destination, batch, timeout)
                _add_batch(result, batch, "failed" if rejected else "confirmed",
                           "aws_events_rejected" if rejected else None, rejected=rejected)
            else:
                if destination["provider"] == "azure":
                    url = (destination["endpoint"] + "/dataCollectionRules/" + destination["rule_id"]
                           + "/streams/" + destination["stream"] + "?api-version=2023-01-01")
                    _post_json(url, _payload(destination, batch), token, timeout, 204)
                else:
                    _post_json("https://logging.googleapis.com/v2/entries:write", _payload(destination, batch),
                               token, timeout, 200, destination.get("quota_project"))
                _add_batch(result, batch, "confirmed")
        except _Failure as exc:
            _add_batch(result, batch, exc.status, exc.code)
            stop = True
    return result


def export_events(events: list[dict[str, Any]], config: dict[str, Any]) -> dict[str, Any]:
    """Export once to explicitly configured destinations; never retry a write.

    All configuration and events are validated before credentials are read.
    Raw provider errors are deliberately excluded. A successful response means
    the ingestion API acknowledged the batch, not that a downstream query or
    Azure transformation was independently verified.
    """
    summary = {"schema": EXPORT_SCHEMA, "status": "disabled", "submission_attempted": False,
               "destinations": []}
    if not isinstance(config, dict) or config.get("enabled") is not True:
        return summary
    cloud = config.get("cloud")
    if not isinstance(cloud, dict) or cloud.get("enabled") is not True:
        return summary
    try:
        if set(cloud) - {"enabled", "destinations", "timeout_seconds", "batch_size"}:
            raise _Failure("failed", "invalid_config")
        timeout = _integer(cloud.get("timeout_seconds", 10), 1, 30)
        size = _integer(cloud.get("batch_size", 100), 1, 500)
        raw = cloud.get("destinations")
        if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_DESTINATIONS:
            raise _Failure("failed", "invalid_config")
        destinations = [_destination(value) for value in raw]
        if len({value["id"] for value in destinations}) != len(destinations):
            raise _Failure("failed", "duplicate_destination_id")
        clean = _events(events)
    except _Failure as exc:
        summary.update(status="failed", error_code=exc.code)
        return summary
    summary["destinations"] = [_export(destination, clean, timeout, size) for destination in destinations]
    summary["submission_attempted"] = any(item["submission_attempted"] for item in summary["destinations"])
    states = {item["status"] for item in summary["destinations"]}
    summary["status"] = ("unknown" if "unknown" in states else "failed" if "failed" in states
                         else "confirmed" if "confirmed" in states else "disabled")
    return summary
