"""Check the local SQL fixture, or verify one named hosted profile with --live."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys

# One read-only statement for SQLite, Bauplan and Snowflake. The only variable
# is a fresh integer echoed on every row. No profile or external SQL goes here.
SQL = """WITH ct6_groups AS (
    SELECT 1 AS group_id UNION ALL SELECT 2 UNION ALL SELECT 3
), ct6_facts AS (
    SELECT 1 AS group_id, 7 AS amount UNION ALL SELECT 1, 7
    UNION ALL SELECT 1, CAST(NULL AS INTEGER)
    UNION ALL SELECT 2, 5 UNION ALL SELECT 2, 6
    UNION ALL SELECT 4, 99
)
SELECT g.group_id, COUNT(f.group_id) AS ct6_joined, COUNT(f.amount) AS ct6_present,
       COUNT(DISTINCT f.amount) AS ct6_unique, SUM(f.amount) AS ct6_sum,
       {probe_id} AS ct6_probe
FROM ct6_groups g LEFT JOIN ct6_facts f ON g.group_id = f.group_id
GROUP BY g.group_id ORDER BY g.group_id"""
EXPECTED = ((1, 3, 2, 1, 14), (2, 2, 2, 2, 11), (3, 0, 0, 0, None))
FIXTURE_SHA256 = hashlib.sha256(json.dumps([SQL, EXPECTED], separators=(",", ":")).encode()).hexdigest()
HOSTED = ("bauplan", "snowflake")
_SDK = {"bauplan": "bauplan", "snowflake": "snowflake-connector-python"}
_VERSION = re.compile(r"\d{1,6}\.\d{1,6}\.\d{1,6}(?:(?:a|b|rc|\.post|\.dev)\d{1,6})?")


def _statement(probe_id):
    if type(probe_id) is not int or not 0 < probe_id < 2**52:
        raise ValueError("invalid fixture identifier")
    return SQL.format(probe_id=probe_id)


def _matches(rows, probe_id):
    return len(rows) == len(EXPECTED) and all(
        isinstance(row, (tuple, list))
        and all(type(value) is int or value is None for value in row)
        and tuple(row) == (*expected, probe_id)
        for row, expected in zip(rows, EXPECTED)
    )


def _local(probe_id):
    with closing(sqlite3.connect(":memory:")) as db:
        return _matches(db.execute(_statement(probe_id)).fetchall(), probe_id)


def _query(platform, profile, probe_id):
    """Read one extra row so a correct prefix cannot conceal a wrong result."""
    sql = _statement(probe_id)
    limit = len(EXPECTED) + 1
    if platform == "bauplan":
        import bauplan

        client = bauplan.Client(profile=profile, client_timeout=25)
        table = client.query(sql, max_rows=limit, cache="off", client_timeout=25)
        if table.num_rows != len(EXPECTED) or table.num_columns != len(EXPECTED[0]) + 1:
            return False
        return _matches(list(zip(*(column.to_pylist() for column in table.columns), strict=True)), probe_id)
    if platform == "snowflake":
        import snowflake.connector

        with snowflake.connector.connect(connection_name=profile, login_timeout=20,
                                         network_timeout=25) as connection:
            with connection.cursor() as cursor:
                cursor.execute(sql, timeout=25)
                return _matches(cursor.fetchmany(limit), probe_id)
    return False


def _profile_ok(profile):
    return isinstance(profile, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", profile))


def hosted_passed(report, platform):
    """Check a fresh verify() result for the intended service and current fixture."""
    return (platform in HOSTED and isinstance(report, dict)
            and report.get("platform") == platform and report.get("status") == "verified"
            and report.get("hosted_verified") is True and report.get("local_fixture_verified") is True
            and report.get("fixture_sha256") == FIXTURE_SHA256
            and isinstance(report.get("sdk_version"), str)
            and _VERSION.fullmatch(report["sdk_version"]) is not None)


def _worker(platform):
    """Keep provider diagnostics inside the isolated child process."""
    try:
        profile, probe_id = json.loads(sys.stdin.buffer.read(512))
        if not _profile_ok(profile):
            return 2
        version = metadata.version(_SDK[platform])
        if not _VERSION.fullmatch(version):
            return 2
        valid = _query(platform, profile, probe_id)
    except metadata.PackageNotFoundError:
        return 3
    except Exception:
        return 2
    status = "verified" if valid else "mismatch"
    print(json.dumps([platform, FIXTURE_SHA256, probe_id, version, status]))
    return 0 if valid else 1


def _live(platform, profile, probe_id):
    # Pass the selected profile by pipe, keeping it out of worker process listings.
    env = os.environ.copy()
    if platform == "bauplan":
        for key in ("BAUPLAN_PROFILE", "BAUPLAN_API_KEY"):
            env.pop(key, None)
    else:
        env.pop("SNOWFLAKE_DEFAULT_CONNECTION_NAME", None)
    try:
        result = subprocess.run(
            [sys.executable, "-I", str(Path(__file__).resolve()), platform, "--live", "--worker"],
            input=json.dumps([profile, probe_id]).encode(), env=env, timeout=60,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
        )
    except subprocess.TimeoutExpired:
        return "timeout", None
    except OSError:
        return "unavailable", None
    if result.returncode == 3:
        return "unavailable", None
    # Reject stale responses, mismatched exit codes and any extra SDK output.
    if result.returncode in (0, 1) and len(result.stdout) <= 512:
        try:
            reply = json.loads(result.stdout)
        except (ValueError, RecursionError):
            return "unverified", None
        status = "verified" if result.returncode == 0 else "mismatch"
        if (isinstance(reply, list) and len(reply) == 5 and type(reply[2]) is int
                and reply[:3] == [platform, FIXTURE_SHA256, probe_id] and reply[4] == status
                and isinstance(reply[3], str) and _VERSION.fullmatch(reply[3])):
            return status, reply[3]
    return "unverified", None


def verify(platform, profile=None, *, live=False):
    report = dict(platform=platform if platform in HOSTED else "local",
                  local_fixture_verified=False, hosted_verified=False, fixture_sha256=FIXTURE_SHA256)
    if (type(live) is not bool or platform not in (*HOSTED, "local") or (live and platform not in HOSTED)
            or (live and not _profile_ok(profile)) or (not live and profile is not None)):
        return dict(report, status="blocked")
    probe_id = 1 + secrets.randbelow(2**52 - 1)
    try:
        report["local_fixture_verified"] = _local(probe_id)
    except sqlite3.Error:
        pass
    if not report["local_fixture_verified"]:
        return dict(report, status="fixture_failed")
    if not live:
        return dict(report, status="local_only")
    status, version = _live(platform, profile, probe_id)
    report.update(status=status, sdk_version=version, hosted_verified=status == "verified")
    return report


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, "Invalid arguments. See docs/PLATFORM_VERIFICATION.md.\n")


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("platform", nargs="?", default="local", choices=("local", *HOSTED))
    parser.add_argument("--profile", action="append", help="existing authorized test profile name")
    parser.add_argument("--live", action="store_true", help="issue the fixed read-only query")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.worker:
        if not args.live or args.platform not in HOSTED or args.profile or not sys.flags.isolated:
            return 2
        return _worker(args.platform)
    if args.profile and len(args.profile) != 1:
        parser.error("choose one profile")
    result = verify(args.platform, args.profile[0] if args.profile else None, live=args.live)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] in ("verified", "local_only") else 1


if __name__ == "__main__":
    raise SystemExit(main())
