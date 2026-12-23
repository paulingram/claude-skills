"""Offline contracts for local and opt-in named warehouse checks."""
import json
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from scripts.evals import verify_platforms as probe


def test_local_cli(capsys):
    assert probe.main([]) == 0
    assert json.loads(capsys.readouterr().out) == dict(
        platform="local", local_fixture_verified=True, hosted_verified=False, status="local_only"
    )


@pytest.mark.parametrize("platform", probe.HOSTED)
def test_local_never_claims_service(platform, monkeypatch):
    monkeypatch.setattr(probe, "_live", lambda *_: pytest.fail("unexpected SDK call"))
    assert probe.verify(platform)["status"] == "local_only"


@pytest.mark.parametrize(("platform", "profile", "live"), [
    ("snowflake", "", True), ("bauplan", None, True), ("snowflake", "--help", True),
    ("snowflake", "test", 1), ("bauplan", "test", "false"),
    ("local", "profile", True), ("bauplan", "a/b", True), ("invalid", "x", True),
    ("snowflake", "name\n", True), ("bauplan", "test", False), ("bauplan", "a" * 129, True),
])
def test_blocked(platform, profile, live, monkeypatch):
    monkeypatch.setattr(probe, "_live", lambda *_: pytest.fail("unexpected SDK call"))
    assert probe.verify(platform, profile, live=live)["status"] == "blocked"


@pytest.mark.parametrize("bad", [[], [(3, 2, True, 14)], [(3, 2, 1, 15)], [(3, 2, 1)],
                                 [probe.EXPECTED] * 2, [(3, 2, "1", 14)]])
def test_wrong_shape_or_value(bad):
    assert not probe._matches(bad)


def test_bauplan_query(monkeypatch):
    sdk = MagicMock()
    monkeypatch.setitem(sys.modules, "bauplan", sdk)
    table = sdk.Client.return_value.query.return_value
    table.num_rows, table.num_columns = 1, 4
    table.columns = [MagicMock() for _ in probe.EXPECTED]
    for column, value in zip(table.columns, probe.EXPECTED):
        column[0].as_py.return_value = value
    assert probe._query("bauplan", "ct6-test")
    sdk.Client.assert_called_once_with(profile="ct6-test", client_timeout=25)
    sdk.Client.return_value.query.assert_called_once_with(probe.SQL, cache="off", client_timeout=25)
    table.num_rows = 2
    assert not probe._query("bauplan", "ct6-test")


def test_snowflake_query(monkeypatch):
    sdk = MagicMock()
    monkeypatch.setitem(sys.modules, "snowflake", SimpleNamespace(connector=sdk))
    monkeypatch.setitem(sys.modules, "snowflake.connector", sdk)
    connection = sdk.connect.return_value.__enter__.return_value
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchmany.return_value = [probe.EXPECTED]
    assert probe._query("snowflake", "ct6-test")
    sdk.connect.assert_called_once_with(connection_name="ct6-test", login_timeout=20, network_timeout=25)
    cursor.execute.assert_called_once_with(probe.SQL, timeout=25)
    cursor.fetchmany.assert_called_once_with(2)
    cursor.fetchmany.return_value = []
    assert not probe._query("snowflake", "ct6-test")


@pytest.mark.parametrize(("code", "result", "status"), [
    (0, b"verified\n", "verified"), (1, b"mismatch", "mismatch"), (1, b"verified", "unverified"),
    (0, b"", "unverified"), (0, b"secret\nverified", "unverified"), (2, b"secret", "unverified"),
    (None, subprocess.TimeoutExpired("secret", 60), "timeout"), (None, OSError("secret"), "unavailable"),
])
def test_isolated_worker(monkeypatch, code, result, status):
    def run(cmd, **kwargs):
        assert cmd[1] == "-I" and cmd[3:] == ["bauplan", "--profile", "ct6-test", "--live", "--worker"]
        assert "BAUPLAN_API_KEY" not in kwargs["env"] and "BAUPLAN_PROFILE" not in kwargs["env"]
        assert kwargs["timeout"] == 60 and kwargs["stderr"] == subprocess.DEVNULL
        if code is None:
            raise result
        return subprocess.CompletedProcess(cmd, code, result)

    monkeypatch.setenv("BAUPLAN_API_KEY", "secret")
    monkeypatch.setenv("BAUPLAN_PROFILE", "other")
    monkeypatch.setattr(probe.subprocess, "run", run)
    report = probe.verify("bauplan", "ct6-test", live=True)
    assert report["status"] == status and report["hosted_verified"] == (status == "verified")
    assert "secret" not in str(report) and "ct6-test" not in str(report)


def test_local_failure_prevents_query(monkeypatch):
    def fail():
        raise sqlite3.Error("private")

    monkeypatch.setattr(probe, "_local", fail)
    monkeypatch.setattr(probe, "_live", lambda *_: pytest.fail("must not contact provider"))
    assert probe.verify("snowflake", "test", live=True)["status"] == "fixture_failed"


def test_explicit_enable_only(monkeypatch, capsys):
    monkeypatch.setattr(probe, "_query", lambda *_: pytest.fail("unexpected worker call"))
    assert probe.main(["bauplan", "--worker", "--profile", "test"]) == 2
    with pytest.raises(SystemExit):
        probe.main(["bauplan", "--li", "--profile", "secret"])
    assert "secret" not in capsys.readouterr().err
