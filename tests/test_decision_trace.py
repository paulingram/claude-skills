"""Behavioral coverage for private, concurrent, nonblocking decision traces."""
from __future__ import annotations

import copy
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from hooks import decision_trace as trace
from hooks import trace_cloud

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "hooks" / "decision_trace.py"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in ("CT6_TRACE_DISABLED", "CT6_TRACE_AGENT_ID", "CT6_TRACE_PARENT_AGENT_ID",
                "CT6_TRACE_TASK_ID", "CT6_TRACE_RUN_ID", "CT6_TRACE_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)


def event(workspace, **fields):
    return trace.record(workspace, **{"event_type": "decision", "summary": "Use native pipeline",
                                     "agent_id": "lead", **fields})


def config(workspace, **overrides):
    value = copy.deepcopy(trace.DEFAULT_CONFIG)
    value.update(overrides)
    return trace.configure(workspace, value)


def cloud_config(workspace, **destination):
    return config(workspace, cloud={"enabled": True, "timeout_seconds": 10, "batch_size": 100,
                  "destinations": [{"id": "audit", "provider": "aws", "region": "us-east-1",
                                    "log_group": "ct6", "log_stream": "review", **destination}]})


def receipt(events, *, status="confirmed", attempted=True):
    ids = [item["event_id"] for item in events]
    return {"status": status, "submission_attempted": attempted, "destinations": [
        {"id": "audit", "status": status, "confirmed_event_ids": ids if status == "confirmed" else [],
         "failed_event_ids": ids if status == "failed" else [],
         "unknown_event_ids": ids if status == "unknown" else []}]}


def cli(workspace, *args, stdin=None):
    return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=workspace,
                          input=stdin, capture_output=True, text=True, encoding="utf-8", timeout=15)


def git(workspace, *args):
    result = subprocess.run(["git", "-C", str(workspace), *args], capture_output=True,
                            text=True, encoding="utf-8", timeout=10)
    if result.returncode != 0:
        raise AssertionError(result.stderr)
    return result.stdout


def test_semantic_trace_links_questions_answers_feedback_and_acceptance(tmp_path):
    question = event(tmp_path, event_type="question.asked", summary="Clarify latency objective",
                     rationale="The freshness requirement determines pipeline scheduling",
                     decision_id="latency", correlation_id="design-1", task_id="T-7")
    answer = event(tmp_path, event_type="user.response", summary="User selected five-minute freshness",
                   content_excerpt="Five minutes is enough; keep the source rows intact.",
                   related_event_ids=[question["event_id"]], decision_id="latency")
    result = event(tmp_path, event_type="agent.result", summary="Worker proposed a transformation",
                   agent_id="worker-1", parent_agent_id="lead", evidence_refs=["reviews/T-7.json"],
                   related_event_ids=[answer["event_id"]])
    feedback = event(tmp_path, event_type="agent.feedback", summary="Requested null-preserving join",
                     rationale="The proposed speedup drops unmatched source rows",
                     outcome="rejected", related_event_ids=[result["event_id"]])
    accepted = event(tmp_path, event_type="acceptance", summary="Accepted reviewed implementation",
                     outcome="accepted", evidence_refs=["tests/join-result.json"],
                     related_event_ids=[feedback["event_id"]])
    rows = trace.read_events(tmp_path)
    assert [row["event_id"] for row in rows] == [r["event_id"] for r in (question, answer, result, feedback, accepted)]
    assert rows[1]["content_excerpt"] == "Five minutes is enough; keep the source rows intact."
    assert rows[2]["parent_agent_id"] == "lead"
    assert all(row["schema"] == trace.SCHEMA and row["timestamp"].endswith("Z") for row in rows)
    assert len({row["event_id"] for row in rows}) == 5


def test_marker_and_explicit_agent_environment_supply_context(tmp_path, monkeypatch):
    state = tmp_path / ".architect-team"
    state.mkdir()
    (state / "active-run.json").write_text(json.dumps({"run_id": "run-a", "session_id": "session-a"}), encoding="utf-8")
    monkeypatch.setenv("CT6_TRACE_AGENT_ID", "worker-4")
    monkeypatch.setenv("CT6_TRACE_PARENT_AGENT_ID", "lead")
    monkeypatch.setenv("CT6_TRACE_TASK_ID", "T-4")
    row = trace.record(tmp_path, event_type="assessment", summary="Inspect runtime")
    assert (row["run_id"], row["session_id"], row["agent_id"], row["parent_agent_id"], row["task_id"]) == (
        "run-a", "session-a", "worker-4", "lead", "T-4")
    explicit = event(tmp_path, run_id="explicit")
    assert explicit["run_id"] == "explicit" and explicit["agent_id"] == "lead"


def test_common_secrets_urls_and_credential_shaped_fields_are_redacted(tmp_path):
    fake_key = "AKIA" + "A" * 16
    fake_token = "ghp_" + "b" * 32
    fake_jwt = "eyJhbGciOiJIUzI1NiJ9.eyJ1c2VyIjoiYWxpY2UifQ.abcdefghijk"
    row = event(tmp_path, summary=f"Credential rejected {fake_key} {fake_token}",
                rationale=f"Authorization: Bearer secretbearer {fake_jwt} password=hunter2",
                content_excerpt="-----BEGIN PRIVATE KEY-----\nprivate-data\n-----END PRIVATE KEY-----",
                evidence_refs=["https://alice:pw@example.test/report?sig=private#token", "https://example.test/blob/main/f.py#L3-L9"])
    encoded = json.dumps(row)
    for secret in (fake_key, fake_token, fake_jwt, "secretbearer", "hunter2", "private-data", "alice:pw", "sig=private"):
        assert secret not in encoded
    assert "https://example.test/blob/main/f.py#L3-L9" in row["evidence_refs"]
    assert trace.redact({"password": "x", "nested": {"api_key": "y"}}) == {
        "password": "[REDACTED]", "nested": {"api_key": "[REDACTED]"}}


def test_payload_limit_tracks_truncation_and_drops_unapproved_metadata():
    row = trace.make_event(event_type="assessment", summary="\u03b1" * 6000,
                           rationale="\u4e00" * 5000, content_excerpt="a" * 9000,
                           evidence_refs=["docs/" + "b" * 900] * 30,
                           metadata={"tool_name": "Bash", "raw_prompt": "NEVER COPY", "token": "SECRET"},
                           max_event_bytes=2048)
    assert len(trace._json_bytes(row)) <= 2048
    assert row["truncated"] is True
    assert {"summary", "rationale", "content_excerpt", "evidence_refs", "metadata"} <= set(row["truncated_fields"])
    assert "NEVER COPY" not in json.dumps(row) and "SECRET" not in json.dumps(row)


@pytest.mark.parametrize("overrides", [
    {"max_file_bytes": 1}, {"max_event_bytes": 999999}, {"retention_days": -1},
    {"enabled": "true"}, {"schema": "unknown"}, {"mystery": True},
    {"cloud": {"enabled": True, "destinations": [{"id": "x", "api_key": "secret"}]}},
    {"cloud": {"enabled": True, "destinations": [{"id": "x", "endpoint": "https://example.test?sig=abc"}]}},
])
def test_config_rejects_unsafe_or_ambiguous_settings(tmp_path, overrides):
    with pytest.raises(trace.TraceError):
        config(tmp_path, **overrides)


def test_daily_size_rotation_and_retention_preserve_all_events(tmp_path):
    config(tmp_path, max_file_bytes=2048, max_event_bytes=2048, retention_days=1)
    ids = []
    for i in range(10):
        ids.append(event(tmp_path, summary="x" * 300, timestamp=f"2026-12-20T00:00:{i:02d}Z")["event_id"])
    assert len(trace.status(tmp_path)["active_segments"]) > 1
    for path in (tmp_path / trace.TRACE_RELATIVE_PATH).glob("*.jsonl"):
        assert path.stat().st_size <= 2048
    ids.append(event(tmp_path, timestamp="2026-12-22T00:00:00Z")["event_id"])
    summary = trace.status(tmp_path)
    assert summary["archived_segments"]
    assert len(summary["active_segments"]) == 1
    assert {row["event_id"] for row in trace.read_events(tmp_path)} == set(ids)
    event(tmp_path, timestamp="2099-12-22T00:00:00Z")
    assert trace.status(tmp_path)["event_count"] == 12


def test_manual_archive_can_be_followed_by_more_writes_same_day(tmp_path):
    first = event(tmp_path, timestamp="2026-12-22T10:00:00Z")
    trace.archive(tmp_path, now="2026-12-22T11:00:00Z", all_segments=True)
    second = event(tmp_path, timestamp="2026-12-22T12:00:00Z")
    trace.archive(tmp_path, now="2026-12-22T13:00:00Z", all_segments=True)
    assert [row["event_id"] for row in trace.read_events(tmp_path)] == [first["event_id"], second["event_id"]]
    assert len(trace.status(tmp_path)["archived_segments"]) == 2


def test_partial_last_write_rotates_without_destroying_old_evidence(tmp_path):
    first = event(tmp_path)
    segment = next((tmp_path / trace.TRACE_RELATIVE_PATH).glob("*.jsonl"))
    with segment.open("ab") as handle:
        handle.write(b'{"incomplete":')
    second = event(tmp_path)
    state = trace.status(tmp_path)
    assert state["invalid_records"] == 1 and len(state["active_segments"]) == 2
    assert {row["event_id"] for row in trace.read_events(tmp_path)} == {first["event_id"], second["event_id"]}
    assert segment.read_bytes().endswith(b'{"incomplete":')


def test_concurrent_processes_append_valid_unique_records_and_rotate(tmp_path):
    config(tmp_path, max_file_bytes=4096, max_event_bytes=2048)
    code = "from hooks.decision_trace import record; import sys; [record(sys.argv[1], event_type='assessment', summary='worker '+sys.argv[2], agent_id=sys.argv[2]) for _ in range(10)]"
    children = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path), f"worker-{i}"],
                                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                for i in range(6)]
    for child in children:
        stdout, stderr = child.communicate(timeout=30)
        assert child.returncode == 0, (stdout, stderr)
    rows = trace.read_events(tmp_path)
    assert len(rows) == 60 and len({row["event_id"] for row in rows}) == 60
    assert {row["agent_id"] for row in rows} == {f"worker-{i}" for i in range(6)}
    assert trace.status(tmp_path)["invalid_records"] == 0


def test_private_modes_for_trace_config_segments_and_locks(tmp_path):
    if os.name == "nt":
        pytest.skip("Windows uses inherited directory ACLs, not POSIX mode enforcement")
    event(tmp_path)
    directory = tmp_path / trace.TRACE_RELATIVE_PATH
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / trace.CONFIG_RELATIVE_PATH).stat().st_mode) == 0o600
    for path in directory.iterdir():
        if path.is_file():
            assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize("component", ["state", "traces", "archives", "config", "segment", "lock"])
def test_symlink_storage_components_are_rejected(tmp_path, component):
    if not hasattr(os, "symlink"):
        pytest.skip("symlinks unavailable")
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel"
    sentinel.write_text("preserve me", encoding="utf-8")
    state = tmp_path / ".architect-team"
    traces = state / "traces"
    try:
        if component == "state":
            state.symlink_to(outside, target_is_directory=True)
        else:
            state.mkdir()
            if component == "traces":
                traces.symlink_to(outside, target_is_directory=True)
            else:
                traces.mkdir()
                if component == "archives":
                    (traces / "archives").symlink_to(outside, target_is_directory=True)
                elif component == "config":
                    (state / "trace-config.json").symlink_to(sentinel)
                elif component == "lock":
                    (traces / ".trace.lock").symlink_to(sentinel)
                else:
                    (traces / "events-2026-12-22-000000.jsonl").symlink_to(sentinel)
    except OSError:
        pytest.skip("symlink permission unavailable")
    with pytest.raises((trace.TraceError, OSError)):
        event(tmp_path, timestamp="2026-12-22T00:00:00Z")
    assert sentinel.read_text(encoding="utf-8") == "preserve me"
    assert sorted(path.name for path in outside.iterdir()) == ["sentinel"]


def test_hard_linked_trace_file_is_rejected(tmp_path):
    first = event(tmp_path)
    path = next((tmp_path / trace.TRACE_RELATIVE_PATH).glob("*.jsonl"))
    linked = tmp_path / "linked"
    try:
        os.link(path, linked)
    except OSError:
        pytest.skip("hard links unavailable")
    before = linked.read_bytes()
    with pytest.raises(trace.TraceError):
        event(tmp_path)
    assert linked.read_bytes() == before and first["event_id"].encode() in before


def test_local_git_exclusion_is_added_without_touching_gitignore(tmp_path):
    git(tmp_path, "init", "-q")
    ignore = tmp_path / ".gitignore"
    ignore.write_text("*.pyc\n", encoding="utf-8")
    event(tmp_path)
    assert ignore.read_text(encoding="utf-8") == "*.pyc\n"
    excluded = (tmp_path / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert "/.architect-team/traces/" in excluded and "/.architect-team/trace-config.json" in excluded
    assert ".architect-team" not in git(tmp_path, "status", "--short", "--untracked-files=all")
    assert git(tmp_path, "ls-files", "--", ".architect-team") == ""


def test_already_tracked_trace_path_refuses_logging(tmp_path):
    git(tmp_path, "init", "-q")
    path = tmp_path / trace.TRACE_RELATIVE_PATH / "events-2026-12-22-000000.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("tracked evidence\n", encoding="utf-8")
    git(tmp_path, "add", str(path))
    with pytest.raises(trace.TraceError, match="tracked"):
        event(tmp_path)
    assert path.read_text(encoding="utf-8") == "tracked evidence\n"


def test_symlinked_git_exclude_does_not_modify_outside_file(tmp_path):
    git(tmp_path, "init", "-q")
    target = tmp_path / "outside.txt"
    target.write_text("keep", encoding="utf-8")
    exclude = tmp_path / ".git" / "info" / "exclude"
    exclude.unlink()
    try:
        exclude.symlink_to(target)
    except OSError:
        pytest.skip("symlink permission unavailable")
    with pytest.raises(trace.TraceError):
        event(tmp_path)
    assert target.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("name", list(trace.HOOK_EVENT_TYPES))
def test_hook_records_only_metadata_and_does_not_fabricate_success(tmp_path, name):
    payload = {"hook_event_name": name, "cwd": str(tmp_path), "agent_id": "worker-1",
               "parent_agent_id": "lead", "session_id": "s", "task_id": "T1", "tool_name": "Bash",
               "prompt": "PROMPT_SECRET", "transcript_path": "/secret/transcript.jsonl",
               "tool_input": {"command": "RAW_COMMAND"}, "tool_response": {"text": "RAW_OUTPUT"}}
    response = trace.handle_event(payload)
    assert response["status"] == "recorded"
    row = trace.read_events(tmp_path)[0]
    text = json.dumps(row)
    for value in ("PROMPT_SECRET", "transcript.jsonl", "RAW_COMMAND", "RAW_OUTPUT"):
        assert value not in text
    assert row["content_excerpt"] is None and row["outcome"] != "success"
    assert row["agent_id"] == "worker-1" and row["parent_agent_id"] == "lead"


def test_unknown_hook_actor_remains_unknown(tmp_path):
    trace.handle_event({"hook_event_name": "PostToolUse", "session_id": "s"}, tmp_path)
    row = trace.read_events(tmp_path)[0]
    assert row["agent_id"] is None and row["metadata"]["agent_identity"] == "unknown"


def test_disabled_trace_writes_nothing_with_env(tmp_path, monkeypatch):
    monkeypatch.setenv("CT6_TRACE_DISABLED", "1")
    assert event(tmp_path) is None
    assert not (tmp_path / ".architect-team").exists()


def test_disabled_config_retains_existing_events(tmp_path):
    first = event(tmp_path)
    config(tmp_path, enabled=False)
    assert event(tmp_path) is None
    assert [row["event_id"] for row in trace.read_events(tmp_path)] == [first["event_id"]]


def test_hook_invalid_json_and_io_errors_never_block_or_expose_input(tmp_path):
    result = cli(tmp_path, stdin="not-json SECRET_VALUE")
    assert result.returncode == 0 and result.stdout == ""
    assert "trace_unavailable" in result.stderr and "SECRET_VALUE" not in result.stderr
    state = tmp_path / ".architect-team"
    state.mkdir()
    (state / "trace-config.json").write_text("malformed PRIVATE", encoding="utf-8")
    result = cli(tmp_path, stdin=json.dumps({"hook_event_name": "Stop", "cwd": str(tmp_path)}))
    assert result.returncode == 0 and result.stdout == "" and "PRIVATE" not in result.stderr


def test_hook_bounded_input_and_empty_stdin(tmp_path):
    assert cli(tmp_path, stdin="").returncode == 0
    too_large = cli(tmp_path, stdin="x" * (trace.MAX_INPUT_BYTES + 1))
    assert too_large.returncode == 0 and "trace_unavailable" in too_large.stderr


def test_lock_timeout_refuses_unlocked_append_and_remains_nonblocking(tmp_path, monkeypatch, capsys):
    event(tmp_path)
    monkeypatch.setattr(trace, "LOCK_TIMEOUT_SECONDS", 0.05)
    with trace._store(tmp_path) as (_, directory), trace._mutex(directory):
        result = trace.best_effort_record(tmp_path, event_type="decision", summary="second")
    assert result == {"status": "error", "error_code": "lock_timeout"}
    assert trace.status(tmp_path)["event_count"] == 1
    assert "engineering gates remain active" in capsys.readouterr().err


def test_explicit_cli_records_result_and_returns_event_id(tmp_path):
    result = cli(tmp_path, "record", "--event-type", "user.response", "--summary", "Requirement received",
                 "--content-excerpt", "Keep all rows", "--agent-id", "lead", "--decision-id", "D1",
                 "--related-event-id", "previous", "--ref", "questions/1.json")
    assert result.returncode == 0, result.stderr
    row = json.loads(result.stdout)
    assert row["event_id"] and row["content_excerpt"] == "Keep all rows"
    assert row["related_event_ids"] == ["previous"]
    tail = cli(tmp_path, "tail", "--limit", "1", "--agent-id", "lead")
    assert json.loads(tail.stdout) == [row]
    assert cli(tmp_path, "tail", "--limit", "0").returncode != 0


def test_cloud_is_disabled_by_default_and_no_adapter_is_called(tmp_path, monkeypatch):
    event(tmp_path)
    def forbidden(*args, **kwargs):
        pytest.fail("network adapter must not run")
    monkeypatch.setattr(trace_cloud, "export_events", forbidden)
    result = trace.export(tmp_path)
    assert result["status"] == "disabled" and result["submission_attempted"] is False
    assert trace.status(tmp_path)["event_count"] == 1


def test_confirmed_exports_checkpoint_and_keep_local_events(tmp_path, monkeypatch):
    first = event(tmp_path)
    cloud_config(tmp_path)
    calls = []
    def confirmed(events, config):
        calls.append(events)
        return receipt(events)
    monkeypatch.setattr(trace_cloud, "export_events", confirmed)
    result = trace.export(tmp_path)
    assert result["destinations"][0]["confirmed_count"] == 1
    assert result["submission_attempted"] is True
    second = trace.export(tmp_path)
    assert second["destinations"][0]["status"] == "no_pending_events" and len(calls) == 1
    assert trace.read_events(tmp_path)[0]["event_id"] == first["event_id"]
    assert trace.status(tmp_path)["delivery"][0]["confirmed_count"] == 1


def test_known_failed_export_can_retry_but_unknown_needs_explicit_choice(tmp_path, monkeypatch):
    event(tmp_path)
    cloud_config(tmp_path)
    monkeypatch.setattr(trace_cloud, "export_events", lambda events, config: receipt(events, status="failed", attempted=False))
    assert trace.export(tmp_path)["destinations"][0]["failed_count"] == 1
    monkeypatch.setattr(trace_cloud, "export_events", lambda events, config: receipt(events, status="unknown"))
    assert trace.export(tmp_path, retry_failed=True)["destinations"][0]["unknown_count"] == 1
    monkeypatch.setattr(trace_cloud, "export_events", lambda events, config: receipt(events))
    skipped = trace.export(tmp_path)
    assert skipped["destinations"][0]["unknown_event_count"] == 1
    assert trace.export(tmp_path, retry_unknown=True)["destinations"][0]["confirmed_count"] == 1


def test_export_crash_is_unknown_and_retry_does_not_duplicate_silently(tmp_path, monkeypatch):
    first = event(tmp_path)
    cloud_config(tmp_path)
    def crashed(events, config):
        # The durable checkpoint must exist before the adapter could write.
        checkpoint = json.loads((tmp_path / trace.TRACE_RELATIVE_PATH / "export-state.json").read_text(encoding="utf-8"))
        assert next(iter(checkpoint["destinations"].values()))["unknown_event_ids"] == [first["event_id"]]
        raise TimeoutError("SECRET_CLI_OUTPUT")
    monkeypatch.setattr(trace_cloud, "export_events", crashed)
    result = trace.export(tmp_path)
    assert result["destinations"][0]["unknown_count"] == 1 and result["submission_attempted"] is None
    assert "SECRET_CLI_OUTPUT" not in json.dumps(result)
    monkeypatch.setattr(trace_cloud, "export_events", lambda *args: pytest.fail("unknown delivery must not retry"))
    assert trace.export(tmp_path)["destinations"][0]["unknown_event_count"] == 1


def test_export_known_preflight_failure_is_not_reported_as_unknown(tmp_path, monkeypatch):
    event(tmp_path)
    cloud_config(tmp_path)
    monkeypatch.setattr(trace_cloud, "export_events", lambda *args: {
        "status": "failed", "submission_attempted": False, "destinations": [], "error_code": "invalid_config"})
    result = trace.export(tmp_path)
    assert result["destinations"][0]["failed_count"] == 1
    assert result["destinations"][0]["unknown_count"] == 0 and result["submission_attempted"] is False


def test_destination_configuration_change_does_not_inherit_old_receipts(tmp_path, monkeypatch):
    event(tmp_path)
    cloud_config(tmp_path)
    monkeypatch.setattr(trace_cloud, "export_events", lambda events, config: receipt(events))
    assert trace.export(tmp_path)["destinations"][0]["confirmed_count"] == 1
    cloud_config(tmp_path, log_stream="other-review")
    assert trace.export(tmp_path)["destinations"][0]["confirmed_count"] == 1
    assert len(trace.status(tmp_path)["delivery"]) == 2


def test_malformed_checkpoint_is_preserved_and_prevents_export(tmp_path, monkeypatch):
    event(tmp_path)
    cloud_config(tmp_path)
    path = tmp_path / trace.TRACE_RELATIVE_PATH / "export-state.json"
    path.write_text("malformed", encoding="utf-8")
    monkeypatch.setattr(trace_cloud, "export_events", lambda *args: pytest.fail("cannot safely infer delivery"))
    with pytest.raises(trace.TraceError, match="checkpoint"):
        trace.export(tmp_path)
    assert path.read_text(encoding="utf-8") == "malformed"


def test_status_and_archive_do_not_call_cloud_adapter(tmp_path, monkeypatch):
    event(tmp_path)
    cloud_config(tmp_path)
    monkeypatch.setattr(trace_cloud, "export_events", lambda *args: pytest.fail("explicit export only"))
    assert trace.status(tmp_path)["event_count"] == 1
    assert trace.archive(tmp_path, all_segments=True)["deleted_events"] == 0
    assert len(trace.read_events(tmp_path)) == 1


def test_redaction_removes_auth_headers_partial_keys_and_raw_content():
    text = "Authorization: Basic dXNlcjpwYXNz\nCookie: sid=private-cookie\n-----BEGIN PRIVATE KEY-----\npartial-private"
    clean = trace.redact({"summary": text, "raw_prompt": "private prompt", "tool_input": {"command": "private tool"},
                          "content_excerpt": "Selected user answer", "rationale": "Public decision summary"})
    encoded = json.dumps(clean)
    for value in ("dXNlcjpwYXNz", "private-cookie", "partial-private", "private prompt", "private tool"):
        assert value not in encoded
    assert clean["content_excerpt"] == "Selected user answer"
    assert clean["rationale"] == "Public decision summary"


def test_status_reads_disabled_config_without_creating_trace_directory(tmp_path):
    state = tmp_path / ".architect-team"
    state.mkdir()
    (state / "trace-config.json").write_text(json.dumps({"enabled": False}), encoding="utf-8")
    assert trace.status(tmp_path)["config"]["enabled"] is False
    assert not (state / "traces").exists()


def test_reenabling_same_destination_does_not_resend_confirmed_events(tmp_path, monkeypatch):
    event(tmp_path)
    cloud_config(tmp_path)
    monkeypatch.setattr(trace_cloud, "export_events", lambda events, config: receipt(events))
    trace.export(tmp_path)
    cloud_config(tmp_path, enabled=False)
    assert trace.export(tmp_path)["destinations"][0]["status"] == "disabled"
    cloud_config(tmp_path, enabled=True)
    monkeypatch.setattr(trace_cloud, "export_events", lambda *args: pytest.fail("same destination already confirmed"))
    assert trace.export(tmp_path)["destinations"][0]["status"] == "no_pending_events"


def test_checkpoint_capacity_failure_preserves_prior_receipt_and_prevents_send(tmp_path, monkeypatch):
    event(tmp_path)
    cloud_config(tmp_path)
    monkeypatch.setattr(trace_cloud, "export_events", lambda *args: pytest.fail("no attempt without durable checkpoint"))
    monkeypatch.setattr(trace, "MAX_STATE_BYTES", 100)
    with pytest.raises(trace.TraceError, match="capacity"):
        trace.export(tmp_path)
    assert not (tmp_path / trace.TRACE_RELATIVE_PATH / "export-state.json").exists()
    assert len(trace.read_events(tmp_path)) == 1


def test_config_size_limit_does_not_replace_valid_existing_config(tmp_path):
    original = config(tmp_path)
    too_large = copy.deepcopy(original)
    too_large["cloud"]["destinations"] = [{"id": "big", "log_group": "x" * (trace.MAX_INPUT_BYTES + 1)}]
    with pytest.raises(trace.TraceError, match="size"):
        trace.configure(tmp_path, too_large)
    assert trace.status(tmp_path)["config"] == original


def _seed_many_events(workspace, count):
    config(workspace)
    rows = [trace.make_event(event_type="assessment", summary=f"item-{i:04d}",
                             timestamp=f"2026-12-22T00:00:00.{i:06d}Z") for i in range(count)]
    path = workspace / trace.TRACE_RELATIVE_PATH / "events-2026-12-22-000000.jsonl"
    path.write_bytes(b"".join(trace._json_bytes(row) for row in rows))
    return rows


def test_recent_tail_and_status_are_bounded_and_report_incomplete_totals(tmp_path):
    rows = _seed_many_events(tmp_path, 1005)
    recent = trace.scan_events(tmp_path, limit=3, reverse=True)
    assert [row["event_id"] for row in recent["events"]] == [row["event_id"] for row in rows[-3:]]
    assert recent["scan_complete"] is False
    summary = trace.status(tmp_path)
    assert summary["event_count"] == 1000 and summary["event_count_is_exact"] is False
    tail = cli(tmp_path, "tail", "--limit", "3")
    assert [row["event_id"] for row in json.loads(tail.stdout)] == [row["event_id"] for row in rows[-3:]]


def test_export_pending_pages_resume_without_losing_or_resending_confirmed_rows(tmp_path, monkeypatch):
    rows = _seed_many_events(tmp_path, 1005)
    cloud_config(tmp_path)
    batches = []
    def confirmed(events, config):
        batches.append([row["event_id"] for row in events])
        return receipt(events)
    monkeypatch.setattr(trace_cloud, "export_events", confirmed)
    first = trace.export(tmp_path)
    assert first["destinations"][0]["confirmed_count"] == 1000
    assert first["destinations"][0]["more_pending"] is True
    second = trace.export(tmp_path)
    assert second["destinations"][0]["confirmed_count"] == 5
    assert second["destinations"][0]["more_pending"] is False
    assert trace.export(tmp_path)["destinations"][0]["status"] == "no_pending_events"
    assert set(batches[0]).isdisjoint(batches[1])
    assert set(batches[0] + batches[1]) == {row["event_id"] for row in rows}
    assert len(trace.scan_events(tmp_path, limit=10000)["events"]) == 1005


def test_review_parsing_does_not_hold_the_append_mutex(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    first = event(tmp_path)
    started, release = Event(), Event()
    original = trace.json.loads
    def parsing(value, *args, **kwargs):
        if isinstance(value, bytes) and first["event_id"].encode() in value:
            started.set()
            assert release.wait(5), "test did not release parsing"
        return original(value, *args, **kwargs)
    monkeypatch.setattr(trace.json, "loads", parsing)
    with ThreadPoolExecutor(max_workers=1) as pool:
        reading = pool.submit(trace.scan_events, tmp_path)
        assert started.wait(2)
        try:
            second = event(tmp_path, summary="Append while review parsing is paused")
        finally:
            release.set()
        assert [row["event_id"] for row in reading.result(timeout=5)["events"]] == [first["event_id"]]
    assert second["event_id"] != first["event_id"]


def test_export_summary_keeps_fixed_failure_codes_without_provider_text(tmp_path, monkeypatch):
    event(tmp_path)
    cloud_config(tmp_path)
    monkeypatch.setattr(trace_cloud, "export_events", lambda *args: {
        "status": "failed", "submission_attempted": False, "destinations": [],
        "error_code": "invalid_config", "stderr": "PRIVATE_PROVIDER_OUTPUT"})
    first = trace.export(tmp_path)
    assert first["destinations"][0]["error_codes"] == ["invalid_config"]
    def failure(events, config):
        result = receipt(events, status="failed")
        result["destinations"][0]["batches"] = [
            {"error_code": "http_403"}, {"error_code": "not_attempted"},
            {"error_code": "PRIVATE_PROVIDER_OUTPUT"}]
        return result
    monkeypatch.setattr(trace_cloud, "export_events", failure)
    second = trace.export(tmp_path, retry_failed=True)
    assert second["destinations"][0]["error_codes"] == ["http_403", "not_attempted", "unrecognized_export_error"]
    assert "PRIVATE_PROVIDER_OUTPUT" not in json.dumps(first) + json.dumps(second)


def test_best_effort_wrappers_normalize_git_subdirectories(tmp_path):
    git(tmp_path, "init", "-q")
    sub = tmp_path / "src"
    sub.mkdir()
    first = trace.best_effort_record(sub, event_type="decision", summary="Lead selected approach", agent_id="lead")
    second = trace.best_effort_event({"hook_event_name": "PostToolUse", "tool_name": "Read"}, sub)
    assert first["status"] == second["status"] == "recorded"
    assert trace.status(tmp_path)["event_count"] == 2
    assert not (sub / ".architect-team").exists()


def test_active_marker_identity_wins_over_stale_intake_with_missing_field_fallback(tmp_path):
    state = tmp_path / ".architect-team"
    state.mkdir()
    (state / "active-run.json").write_text(json.dumps({"session_id": "current-session", "phase": "current"}), encoding="utf-8")
    (state / "intake-state.json").write_text(json.dumps({"session_id": "current-session", "run_id": "fallback-run",
                                                         "phase": "stale"}), encoding="utf-8")
    first = event(tmp_path)
    assert first["session_id"] == "current-session" and first["run_id"] == "fallback-run"
    (state / "active-run.json").write_text(json.dumps({"session_id": "current-session", "run_id": "current-run"}), encoding="utf-8")
    second = event(tmp_path)
    assert second["session_id"] == "current-session" and second["run_id"] == "current-run"


def test_known_failures_do_not_starve_fresh_events_and_require_explicit_retry(tmp_path, monkeypatch):
    _seed_many_events(tmp_path, 1005)
    cloud_config(tmp_path)
    monkeypatch.setattr(trace_cloud, "export_events", lambda events, config: receipt(events, status="failed"))
    assert trace.export(tmp_path)["destinations"][0]["failed_count"] == 1000
    assert trace.export(tmp_path)["destinations"][0]["failed_count"] == 5
    fresh = event(tmp_path, timestamp="2026-12-22T23:00:00Z")
    delivered = []
    def confirmed(events, config):
        delivered.extend(row["event_id"] for row in events)
        return receipt(events)
    monkeypatch.setattr(trace_cloud, "export_events", confirmed)
    result = trace.export(tmp_path)["destinations"][0]
    assert delivered == [fresh["event_id"]]
    assert result["confirmed_count"] == 1 and result["failed_event_count"] == 1005
    no_pending = trace.export(tmp_path)["destinations"][0]
    assert no_pending["status"] == "no_pending_events" and no_pending["failed_event_count"] == 1005
    retried = trace.export(tmp_path, retry_failed=True)["destinations"][0]
    assert retried["confirmed_count"] == 1000 and retried["failed_event_count"] == 5
    assert trace.export(tmp_path, retry_failed=True)["destinations"][0]["failed_event_count"] == 0


@pytest.mark.parametrize("provider,initial,changed", [
    ("azure", {"endpoint": "https://audit.ingest.monitor.azure.com", "rule_id": "dcr-a", "stream": "Custom-A", "subscription": "first"},
              {"subscription": "second"}),
    ("gcp", {"project": "audit-project", "log_name": "ct6", "account": "first@example.test", "quota_project": "first-project"},
            {"account": "second@example.test", "quota_project": "second-project"}),
])
def test_auth_change_for_globally_identified_target_does_not_replay(tmp_path, monkeypatch, provider, initial, changed):
    event(tmp_path)
    destination = {"id": "audit", "provider": provider, **initial}
    config(tmp_path, cloud={"enabled": True, "destinations": [destination]})
    monkeypatch.setattr(trace_cloud, "export_events", lambda events, config: receipt(events))
    assert trace.export(tmp_path)["destinations"][0]["confirmed_count"] == 1
    destination.update(changed)
    config(tmp_path, cloud={"enabled": True, "destinations": [destination]})
    monkeypatch.setattr(trace_cloud, "export_events", lambda *args: pytest.fail("auth-only change must not replay"))
    assert trace.export(tmp_path)["destinations"][0]["status"] == "no_pending_events"


def test_aws_profile_change_is_a_new_account_scoped_destination(tmp_path, monkeypatch):
    event(tmp_path)
    cloud_config(tmp_path, profile="first-account")
    monkeypatch.setattr(trace_cloud, "export_events", lambda events, config: receipt(events))
    assert trace.export(tmp_path)["destinations"][0]["confirmed_count"] == 1
    cloud_config(tmp_path, profile="second-account")
    assert trace.export(tmp_path)["destinations"][0]["confirmed_count"] == 1
    assert len(trace.status(tmp_path)["delivery"]) == 2


def test_interrupted_archive_cleanup_never_reuses_archived_segment(tmp_path, monkeypatch):
    first = event(tmp_path, timestamp="2026-12-22T10:00:00Z")
    original = trace._Directory.unlink
    blocked = False
    def interrupt(directory, name):
        nonlocal blocked
        if name.endswith(".jsonl") and not blocked:
            blocked = True
            raise OSError("simulated interrupted cleanup")
        return original(directory, name)
    monkeypatch.setattr(trace._Directory, "unlink", interrupt)
    result = trace.archive(tmp_path, now="2026-12-22T11:00:00Z", all_segments=True)
    assert result["archive_issues"][0]["code"] == "archive_cleanup_pending"
    monkeypatch.setattr(trace._Directory, "unlink", original)
    second = event(tmp_path, timestamp="2026-12-22T12:00:00Z")
    assert len(trace.status(tmp_path)["active_segments"]) == 2
    cleaned = trace.archive(tmp_path, now="2026-12-22T13:00:00Z", all_segments=True)
    assert cleaned["archive_issues"] == []
    third = event(tmp_path, timestamp="2027-02-01T00:00:00Z")
    assert {row["event_id"] for row in trace.read_events(tmp_path)} == {row["event_id"] for row in (first, second, third)}


def test_real_archive_conflict_preserves_both_copies_and_allows_future_appends(tmp_path):
    first = event(tmp_path, timestamp="2026-12-22T10:00:00Z")
    path = next((tmp_path / trace.TRACE_RELATIVE_PATH).glob("*.jsonl"))
    trace.archive(tmp_path, now="2026-12-22T11:00:00Z", all_segments=True)
    archive_path = path.parent / "archives" / (path.name + ".gz")
    original_archive = archive_path.read_bytes()
    conflicting = trace.make_event(event_type="decision", summary="Divergent retained raw evidence",
                                   timestamp="2026-12-22T12:00:00Z")
    original_raw = trace._json_bytes(conflicting)
    path.write_bytes(original_raw)
    third = event(tmp_path, timestamp="2027-02-01T00:00:00Z")
    assert archive_path.read_bytes() == original_archive and path.read_bytes() == original_raw
    summary = trace.status(tmp_path)
    assert summary["archive_status"]["issues"][0]["code"] == "archive_content_conflict"
    assert "Preserve both" in summary["archive_status"]["issues"][0]["action"]
    assert {row["event_id"] for row in trace.read_events(tmp_path)} == {row["event_id"] for row in (first, conflicting, third)}


def test_fresh_engagement_does_not_inherit_completed_previous_run(tmp_path):
    from hooks import run_continuity
    state = tmp_path / ".architect-team"
    state.mkdir()
    previous = {"status": "complete", "run_id": "old-run", "session_id": "old-session",
                "started_at": "2026-01-01T00:00:00Z"}
    for name in ("active-run.json", "intake-state.json"):
        (state / name).write_text(json.dumps(previous), encoding="utf-8")
    marker = run_continuity.engage_marker(tmp_path, "architect-team-pipeline", "new-session")
    recorded = event(tmp_path)
    assert recorded["session_id"] == "new-session"
    assert marker["run_id"] and recorded["run_id"] == marker["run_id"] != "old-run"


@pytest.mark.parametrize("intake", [
    {"session_id": "other", "status": "active", "started_at": "2026-12-22T12:00:00Z"},
    {"session_id": "same", "status": "complete", "started_at": "2026-12-22T12:00:00Z"},
    {"session_id": "same", "status": "active", "started_at": "2026-12-22T11:00:00Z"},
])
def test_demonstrably_prior_intake_is_not_used_but_explicit_run_context_wins(tmp_path, monkeypatch, intake):
    state = tmp_path / ".architect-team"
    state.mkdir()
    marker = {"status": "active", "session_id": "same", "started_at": "2026-12-22T12:00:00Z"}
    (state / "active-run.json").write_text(json.dumps(marker), encoding="utf-8")
    (state / "intake-state.json").write_text(json.dumps({"run_id": "old-run", **intake}), encoding="utf-8")
    assert event(tmp_path)["run_id"] is None
    monkeypatch.setenv("CT6_TRACE_RUN_ID", "explicit-current-run")
    assert event(tmp_path)["run_id"] == "explicit-current-run"


def test_explicit_new_session_does_not_borrow_old_marker_run(tmp_path):
    state = tmp_path / ".architect-team"
    state.mkdir()
    (state / "active-run.json").write_text(json.dumps({"status": "complete", "run_id": "old-run", "session_id": "old-session"}), encoding="utf-8")
    recorded = event(tmp_path, session_id="new-session")
    assert recorded["session_id"] == "new-session" and recorded["run_id"] is None


def test_git_inspection_failure_in_repository_refuses_unignored_event_and_config(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q")
    real_git = trace._git
    def refused(workspace, *args, **kwargs):
        if args == ("rev-parse", "--show-toplevel"):
            return subprocess.CompletedProcess(["git", *args], 128, "", "repository inspection refused")
        return real_git(workspace, *args, **kwargs)
    monkeypatch.setattr(trace, "_git", refused)
    with pytest.raises(trace.TraceError, match="exclusion"):
        event(tmp_path)
    with pytest.raises(trace.TraceError, match="exclusion"):
        trace.configure(tmp_path)
    assert not (tmp_path / trace.CONFIG_RELATIVE_PATH).exists()
    assert list((tmp_path / trace.TRACE_RELATIVE_PATH).glob("*.jsonl")) == []
