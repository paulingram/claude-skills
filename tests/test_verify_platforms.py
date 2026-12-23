"""Offline contracts for local and opt-in named warehouse checks."""
import io
import json
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from scripts.evals import verify_platforms as probe

PROBE_ID = 8391
ROWS = [(1, 3, 2, 1, 14, PROBE_ID), (2, 2, 2, 2, 11, PROBE_ID), (3, 0, 0, 0, None, PROBE_ID)]


def test_local_cli(capsys):
    assert probe.main([]) == 0
    assert json.loads(capsys.readouterr().out) == dict(
        platform="local", local_fixture_verified=True, hosted_verified=False,
        status="local_only", fixture_sha256=probe.FIXTURE_SHA256,
    )


@pytest.mark.parametrize("platform", probe.HOSTED)
def test_local_never_claims_service(platform, monkeypatch):
    monkeypatch.setattr(probe, "_live", lambda *_: pytest.fail("unexpected SDK call"))
    result = probe.verify(platform)
    assert result["status"] == "local_only"
    assert not probe.hosted_passed(result, platform)


@pytest.mark.parametrize(("platform", "profile", "live"), [
    ("snowflake", "", True), ("bauplan", None, True), ("snowflake", "--help", True),
    ("snowflake", "test", 1), ("bauplan", "test", "false"),
    ("local", "profile", True), ("bauplan", "a/b", True), ("invalid", "x", True),
    ("snowflake", "name\n", True), ("bauplan", "test", False), ("bauplan", "a" * 129, True),
])
def test_blocked(platform, profile, live, monkeypatch):
    monkeypatch.setattr(probe, "_live", lambda *_: pytest.fail("unexpected SDK call"))
    assert probe.verify(platform, profile, live=live)["status"] == "blocked"


@pytest.mark.parametrize("bad", [
    [], ROWS[:2], ROWS + ROWS[:1], ROWS[::-1], [ROWS[0][:5], *ROWS[1:]],
    [(True, 3, 2, 1, 14, PROBE_ID), *ROWS[1:]],
    [(1, 3, 2, 1, 14.0, PROBE_ID), *ROWS[1:]],
    [(1, 3, 2, 1, "14", PROBE_ID), *ROWS[1:]],
    [(1, 3, 2, 1, 13, PROBE_ID), *ROWS[1:]],
    [*ROWS[:2], (3, 0, 0, 0, 0, PROBE_ID)],
    [*ROWS[:2], (3, 0, 0, 0, None, PROBE_ID - 1)],
])
def test_wrong_shape_or_value(bad):
    assert not probe._matches(bad, PROBE_ID)


@pytest.mark.parametrize("value", [True, "2", -1, 0, 2**52, "1 FROM some_table"])
def test_only_fresh_integer_marker_can_enter_statement(value):
    with pytest.raises(ValueError, match="fixture"):
        probe._statement(value)


def test_bauplan_query(monkeypatch):
    sdk = MagicMock()
    monkeypatch.setitem(sys.modules, "bauplan", sdk)
    table = sdk.Client.return_value.query.return_value
    table.num_rows, table.num_columns = len(ROWS), len(ROWS[0])
    table.columns = [MagicMock() for _ in ROWS[0]]
    for column, values in zip(table.columns, zip(*ROWS)):
        column.to_pylist.return_value = values
    assert probe._query("bauplan", "ct6-test", PROBE_ID)
    sdk.Client.assert_called_once_with(profile="ct6-test", client_timeout=25)
    sdk.Client.return_value.query.assert_called_once_with(
        probe._statement(PROBE_ID), max_rows=4, cache="off", client_timeout=25
    )
    table.num_rows += 1
    assert not probe._query("bauplan", "ct6-test", PROBE_ID)


def test_snowflake_query(monkeypatch):
    sdk = MagicMock()
    monkeypatch.setitem(sys.modules, "snowflake", SimpleNamespace(connector=sdk))
    monkeypatch.setitem(sys.modules, "snowflake.connector", sdk)
    connection = sdk.connect.return_value.__enter__.return_value
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchmany.return_value = ROWS
    assert probe._query("snowflake", "ct6-test", PROBE_ID)
    sdk.connect.assert_called_once_with(connection_name="ct6-test", login_timeout=20, network_timeout=25)
    cursor.execute.assert_called_once_with(probe._statement(PROBE_ID), timeout=25)
    cursor.fetchmany.assert_called_once_with(4)
    cursor.fetchmany.return_value = []
    assert not probe._query("snowflake", "ct6-test", PROBE_ID)


def _reply(platform="bauplan", fixture=probe.FIXTURE_SHA256, marker=PROBE_ID,
           version="0.3.9", status="verified"):
    return json.dumps([platform, fixture, marker, version, status]).encode()


@pytest.mark.parametrize(("code", "result", "status"), [
    (0, _reply(), "verified"), (1, _reply(status="mismatch"), "mismatch"),
    (0, _reply(platform="snowflake"), "unverified"), (0, _reply(marker=1), "unverified"),
    (0, _reply(fixture="old"), "unverified"), (0, _reply(marker=float(PROBE_ID)), "unverified"),
    (0, _reply(version="secret"), "unverified"), (1, _reply(), "unverified"),
    (0, b"", "unverified"), (0, b"secret\n" + _reply(), "unverified"), (2, b"secret", "unverified"),
    (0, b"verified", "unverified"), (3, b"secret", "unavailable"),
    (None, subprocess.TimeoutExpired("secret", 60), "timeout"), (None, OSError("secret"), "unavailable"),
])
def test_isolated_worker(monkeypatch, code, result, status):
    def run(cmd, **kwargs):
        assert cmd[1] == "-I" and cmd[3:] == ["bauplan", "--live", "--worker"]
        assert json.loads(kwargs["input"]) == ["ct6-test", PROBE_ID]
        assert "BAUPLAN_API_KEY" not in kwargs["env"] and "BAUPLAN_PROFILE" not in kwargs["env"]
        assert kwargs["timeout"] == 60 and kwargs["stderr"] == subprocess.DEVNULL
        if code is None:
            raise result
        return subprocess.CompletedProcess(cmd, code, result)

    monkeypatch.setenv("BAUPLAN_API_KEY", "secret")
    monkeypatch.setenv("BAUPLAN_PROFILE", "other")
    monkeypatch.setattr(probe.secrets, "randbelow", lambda _: PROBE_ID - 1)
    monkeypatch.setattr(probe.subprocess, "run", run)
    report = probe.verify("bauplan", "ct6-test", live=True)
    assert report["status"] == status and report["hosted_verified"] == (status == "verified")
    assert probe.hosted_passed(report, "bauplan") == (status == "verified")
    assert not probe.hosted_passed(report, "snowflake")
    assert "secret" not in str(report) and "ct6-test" not in str(report)


@pytest.mark.parametrize("platform", probe.HOSTED)
def test_worker_binds_real_request_to_version_and_result(monkeypatch, capsys, platform):
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b'["ct6-test", 8391]')))
    monkeypatch.setattr(probe.metadata, "version", lambda name: "0.3.9" if name == "bauplan" else "5.4.0")
    query = MagicMock(return_value=True)
    monkeypatch.setattr(probe, "_query", query)
    assert probe._worker(platform) == 0
    query.assert_called_once_with(platform, "ct6-test", PROBE_ID)
    version = "0.3.9" if platform == "bauplan" else "5.4.0"
    assert json.loads(capsys.readouterr().out) == json.loads(_reply(platform, version=version))


@pytest.mark.parametrize(("error", "code"), [(RuntimeError("secret"), 2),
                                              (probe.metadata.PackageNotFoundError("secret"), 3)])
def test_worker_errors_are_private(error, code, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b'["ct6-test", 8391]')))
    monkeypatch.setattr(probe.metadata, "version", MagicMock(side_effect=error))
    monkeypatch.setattr(probe, "_query", lambda *_: pytest.fail("unexpected provider call"))
    assert probe._worker("snowflake") == code
    assert capsys.readouterr() == ("", "")


def test_local_failure_prevents_query(monkeypatch):
    def fail(_):
        raise sqlite3.Error("private")

    monkeypatch.setattr(probe, "_local", fail)
    monkeypatch.setattr(probe, "_live", lambda *_: pytest.fail("must not contact provider"))
    assert probe.verify("snowflake", "test", live=True)["status"] == "fixture_failed"


def test_explicit_enable_only(monkeypatch, capsys):
    monkeypatch.setattr(probe, "_query", lambda *_: pytest.fail("unexpected worker call"))
    monkeypatch.setattr(probe, "_live", lambda *_: pytest.fail("unexpected provider call"))
    assert probe.main(["bauplan", "--worker", "--profile", "test"]) == 2
    with pytest.raises(SystemExit):
        probe.main(["bauplan", "--li", "--profile", "secret"])
    with pytest.raises(SystemExit):
        probe.main(["bauplan", "--live", "--profile", "test", "--profile", "secret"])
    assert "secret" not in capsys.readouterr().err
