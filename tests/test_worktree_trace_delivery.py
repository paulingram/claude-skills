"""Real linked checkout policy and post-removal delivery. No network calls."""
import json

import pytest

from hooks import decision_trace as trace, trace_cloud, trace_delivery, trace_preservation
from tests.test_decision_trace import _seed_many_events, cloud_config, event, receipt
from tests.test_trace_preservation import git, worktrees  # noqa: F401


@pytest.fixture
def accepted(monkeypatch):
    submissions = []

    def acknowledge(events, config):
        submissions.extend(events)
        return receipt(events)

    monkeypatch.setattr(trace_cloud, "export_events", acknowledge)
    return submissions


def remove(main, run):
    with trace_preservation.preserve_run_audit_state(run) as bundle:
        git(main, "worktree", "remove", "--force", str(run))
    return bundle


def test_worktree_follows_primary_policy_and_explicit_local_limits(worktrees, accepted):
    main, run = worktrees
    policy = cloud_config(main)
    policy["retention_days"] = 3
    trace.configure(main, policy)
    assert trace.status(run)["config"] == policy
    assert trace.configure(run) == policy
    assert not (run / trace.CONFIG_RELATIVE_PATH).exists()
    event(run)
    trace.configure(run, {"retention_days": 7})
    actual = trace.status(run)["config"]
    assert actual["retention_days"] == 7 and actual["cloud"] == policy["cloud"]
    with pytest.raises(trace.TraceError, match="primary"):
        cloud_config(run, log_group="redirect")
    trace.configure(run, {"cloud": {"enabled": False}})
    assert trace.export(run)["status"] == "disabled"
    trace.configure(run, {"enabled": True})
    policy["enabled"] = False
    trace.configure(main, policy)
    assert event(run) is None
    assert trace.export(run)["status"] == "disabled"
    assert not accepted
    assert not git(run, "status", "--short", "--untracked-files=all")


@pytest.mark.parametrize("checkout", (0, 1))
def test_tracked_settings_cannot_authorize_export(worktrees, accepted, checkout):
    main, run = worktrees
    cloud_config(main)
    event(run)
    trace.configure(run, {"enabled": True})
    git(worktrees[checkout], "add", "-f", trace.CONFIG_RELATIVE_PATH)
    with pytest.raises(trace.TraceError, match="tracked"):
        trace.export(run)
    assert not accepted


def test_main_delivers_only_pending_events_after_cleanup(worktrees, accepted):
    main, run = worktrees
    cloud_config(main)
    first = event(run)
    trace.export(run)
    second = event(run)
    trace.archive(run, all_segments=True)
    third = event(run)
    (run / ".architect-team" / "review.json").write_text('{"local_evidence":"private"}')
    bundle = remove(main, run)
    assert accepted == [first]
    assert trace.status(main)["worktree_delivery_tickets"] == 1
    report = trace.export(main)
    assert report["destinations"][0]["archive"] == bundle.name
    assert report["destinations"][0]["confirmed_count"] == 2
    assert report["worktree_delivery_tickets"] == 0
    trace.export(main)
    assert accepted == [first, second, third]
    assert bundle.exists()
    assert not git(main, "status", "--short", "--untracked-files=all")
    folder = main / trace.TRACE_RELATIVE_PATH / trace_delivery.QUEUE
    done, = folder.glob("*.receipt")
    state = json.loads(done.read_text())["checkpoint"]["destinations"]
    assert set(next(iter(state.values()))["confirmed_event_ids"]) == {e["event_id"] for e in accepted}


def test_failed_git_removal_leaves_live_journal_in_charge(worktrees, accepted):
    main, run = worktrees
    cloud_config(main)
    first = event(run)
    with trace_preservation.preserve_run_audit_state(run):
        pass
    trace.export(main)
    assert not accepted
    trace.export(run)
    second = event(run)
    remove(main, run)
    trace.export(main)
    assert accepted == [first, second]


def test_opt_out_before_removal_cancels_previous_handoff(worktrees, accepted):
    main, run = worktrees
    cloud_config(main)
    event(run)
    with trace_preservation.preserve_run_audit_state(run):
        pass
    trace.configure(run, {"cloud": {"enabled": False}})
    remove(main, run)
    assert trace.export(main)["worktree_delivery_tickets"] == 0
    assert not accepted


def test_queued_data_stays_bound_to_original_destination(worktrees, accepted):
    main, run = worktrees
    cloud_config(main)
    item = event(run)
    remove(main, run)
    cloud_config(main, log_stream="another")
    assert trace.export(main)["status"] == "incomplete"
    assert not accepted
    cloud_config(main)
    assert trace.export(main)["worktree_delivery_tickets"] == 0
    assert accepted == [item]


@pytest.mark.parametrize("outcome", ["unknown", "failed"])
def test_held_receipts_survive_cleanup_and_require_explicit_retry(worktrees, accepted, monkeypatch, outcome):
    main, run = worktrees
    cloud_config(main)
    item = event(run)
    with monkeypatch.context() as patch:
        patch.setattr(trace_cloud, "export_events", lambda events, config: receipt(events, status=outcome))
        trace.export(run)
    remove(main, run)
    assert trace.main(["export", "--workspace", str(main)]) == 1
    assert not accepted
    assert trace.main(["export", "--workspace", str(main), "--retry-" + outcome]) == 0
    assert accepted == [item]


def test_corrupt_snapshot_cannot_be_delivered(worktrees, accepted):
    main, run = worktrees
    cloud_config(main)
    event(run)
    bundle = remove(main, run)
    bundle.write_bytes(b"changed")
    live = event(main)
    result = trace.export(main)
    assert result["status"] == "incomplete"
    assert result["destinations"][0]["error_code"] == "invalid_worktree_snapshot"
    assert accepted == [live]
    assert trace.status(main)["worktree_delivery_tickets"] == 1


def test_handoff_write_failure_prevents_deletion(worktrees, accepted, monkeypatch):
    main, run = worktrees
    cloud_config(main)
    event(run)

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(trace_delivery, "save", fail)
    with pytest.raises(trace_preservation.PreservationError):
        remove(main, run)
    assert run.exists() and not accepted


@pytest.mark.parametrize("archived", [True, False])
def test_interrupted_record_is_visible_to_scheduler(worktrees, accepted, capsys, archived):
    main, run = worktrees
    cloud_config(main)
    target = run if archived else main
    item = event(target)
    section, = (target / trace.TRACE_RELATIVE_PATH).glob("*.jsonl")
    with section.open("ab") as stream:
        stream.write(b'{"event_id":')
    if archived:
        remove(main, run)
    assert trace.main(["export", "--workspace", str(main), "--destination", "audit"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["invalid_local_records"] == 1
    assert report["status"] == report["destinations"][0]["status"] == "incomplete"
    assert accepted == [item]
    assert trace.main(["export", "--workspace", str(main)]) == 1
    assert accepted == [item]


def test_retired_local_selection_does_not_break_recording_or_redirect(worktrees, accepted):
    main, run = worktrees
    primary = cloud_config(main)
    trace.configure(run, {"cloud": primary["cloud"]})
    cloud_config(main, log_stream="new")
    assert event(run)
    assert trace.export(run)["status"] == "disabled"
    remove(main, run)
    assert trace.export(main)["worktree_delivery_tickets"] == 0
    assert not accepted


def test_git_hook_environment_cannot_mask_tracked_primary_config(worktrees, accepted, monkeypatch):
    main, run = worktrees
    cloud_config(main)
    event(run)
    git(main, "add", "-f", trace.CONFIG_RELATIVE_PATH)
    monkeypatch.setenv("GIT_INDEX_FILE", git(run, "rev-parse", "--absolute-git-dir").strip() + "/index")
    with pytest.raises(trace.TraceError, match="tracked"):
        trace.export(run)
    assert not accepted


@pytest.mark.parametrize("archived", [False, True])
def test_reader_rejects_injected_payloads_in_otherwise_valid_envelopes(worktrees, accepted, archived):
    main, run = worktrees
    cloud_config(main)
    target = run if archived else main
    item = event(target)
    path, = (target / trace.TRACE_RELATIVE_PATH).glob("*.jsonl")
    with path.open("ab") as segment:
        for variant in ({"tool_input": "local only"}, {"metadata": {"raw_message": "local only"}},
                        {"metadata": {"source": {"private": "local only"}}}, {"evidence_refs": [{}]},
                        {"timestamp": "invalid"}):
            segment.write(trace._json_bytes({**item, **variant}))
    if archived:
        remove(main, run)
    result = trace.export(main)
    assert result["invalid_local_records"] == 5 and result["status"] == "incomplete"
    assert accepted == [item]


def test_unreadable_ticket_does_not_block_delivery_of_other_journals(worktrees, accepted):
    main, run = worktrees
    cloud_config(main)
    event(run)
    remove(main, run)
    path, = (main / trace.TRACE_RELATIVE_PATH / trace_delivery.QUEUE).glob("*.json")
    path.write_text("{")
    item = event(main)
    result = trace.export(main)
    assert result["invalid_worktree_tickets"] == 1 and result["status"] == "incomplete"
    assert accepted == [item] and path.read_text() == "{"


def test_backlog_is_bounded_and_does_not_starve_live_delivery(worktrees, accepted):
    main, run = worktrees
    cloud_config(main)
    rows = _seed_many_events(run, 505)
    trace.configure(run, {})  # Replace the seed helper's local-only policy with inheritance.
    remove(main, run)
    current = event(main)
    assert trace.main(["export", "--workspace", str(main)]) == 1
    assert accepted == rows[:500] + [current]
    assert trace.main(["export", "--workspace", str(main)]) == 0
    assert accepted == rows[:500] + [current] + rows[500:]
    assert trace.status(main)["worktree_delivery_tickets"] == 0


def test_each_authorized_destination_drains_its_own_checkpoint(worktrees, monkeypatch):
    main, run = worktrees
    policy = cloud_config(main)
    destinations = policy["cloud"]["destinations"]
    destinations.append({**destinations[0], "id": "mirror", "log_group": "other"})
    trace.configure(main, policy)
    local = event(run)
    remove(main, run)
    calls = []

    def confirm(events, config):
        dest, = config["cloud"]["destinations"]
        calls.append((dest["id"], events))
        response = receipt(events)
        response["destinations"][0]["id"] = dest["id"]
        return response

    monkeypatch.setattr(trace_cloud, "export_events", confirm)
    for _ in range(2):
        report = trace.export(main, destination_id="mirror")
        assert report["worktree_delivery_tickets"] == 1
        assert not report["unavailable_worktree_destinations"]
    assert trace.export(main)["worktree_delivery_tickets"] == 0
    assert calls == [("mirror", [local]), ("audit", [local])]
