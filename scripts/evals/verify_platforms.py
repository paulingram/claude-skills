"""Check the local SQL fixture, or verify one named hosted profile with --live."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

# Duplicate and NULL values distinguish four different notions of "count".
SQL = """SELECT COUNT(*) AS ct6_rows, COUNT(x) AS ct6_present,
                COUNT(DISTINCT x) AS ct6_unique, SUM(x) AS ct6_sum
         FROM (SELECT 7 AS x UNION ALL SELECT 7 AS x
               UNION ALL SELECT CAST(NULL AS INTEGER) AS x) AS fixture"""
EXPECTED = (3, 2, 1, 14)
HOSTED = ("bauplan", "snowflake")


def _matches(rows):
    return (len(rows) == 1 and len(rows[0]) == len(EXPECTED)
            and all(type(value) is int for value in rows[0]) and tuple(rows[0]) == EXPECTED)


def _local():
    connection = sqlite3.connect(":memory:")
    try:
        return _matches(connection.execute(SQL).fetchmany(2))
    finally:
        connection.close()


def _query(platform, profile):
    """Only run inside the isolated child. Never pass external SQL to the SDK."""
    if platform == "bauplan":
        import bauplan

        client = bauplan.Client(profile=profile, client_timeout=25)
        table = client.query(SQL, cache="off", client_timeout=25)
        if table.num_rows != 1 or table.num_columns != len(EXPECTED):
            return False
        return _matches([[column[0].as_py() for column in table.columns]])
    if platform == "snowflake":
        import snowflake.connector

        with snowflake.connector.connect(connection_name=profile, login_timeout=20,
                                         network_timeout=25) as connection:
            with connection.cursor() as cursor:
                cursor.execute(SQL, timeout=25)
                return _matches(cursor.fetchmany(2))
    return False


def _profile_ok(profile):
    return isinstance(profile, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", profile))


def _live(platform, profile):
    # Isolate SDK diagnostics (including native errors), profiles and local
    # imports from the report. A clean exit alone cannot certify the values.
    env = os.environ.copy()
    if platform == "bauplan":
        for key in ("BAUPLAN_PROFILE", "BAUPLAN_API_KEY"):
            env.pop(key, None)
    else:
        env.pop("SNOWFLAKE_DEFAULT_CONNECTION_NAME", None)
    try:
        result = subprocess.run(
            [sys.executable, "-I", str(Path(__file__).resolve()), platform,
             "--profile", profile, "--live", "--worker"],
            env=env, timeout=60, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, check=False,
        )
    except subprocess.TimeoutExpired:
        return "timeout"
    except OSError:
        return "unavailable"
    if result.returncode == 0 and result.stdout.strip() == b"verified":
        return "verified"
    if result.returncode == 1 and result.stdout.strip() == b"mismatch":
        return "mismatch"
    return "unverified"


def verify(platform, profile=None, *, live=False):
    report = dict(platform=platform if platform in HOSTED else "local",
                  local_fixture_verified=False, hosted_verified=False)
    if (type(live) is not bool or platform not in (*HOSTED, "local") or (live and platform not in HOSTED)
            or (live and not _profile_ok(profile)) or (not live and profile is not None)):
        return dict(report, status="blocked")
    try:
        report["local_fixture_verified"] = _local()
    except sqlite3.Error:
        pass
    if not report["local_fixture_verified"]:
        return dict(report, status="fixture_failed")
    if not live:
        return dict(report, status="local_only")
    status = _live(platform, profile)
    report.update(status=status, hosted_verified=status == "verified")
    return report


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, "Invalid arguments. See docs/PLATFORM_VERIFICATION.md.\n")


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("platform", nargs="?", default="local", choices=("local", *HOSTED))
    parser.add_argument("--profile", help="existing authorized test profile name")
    parser.add_argument("--live", action="store_true", help="issue the fixed read-only query")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.worker:
        if not args.live or args.platform not in HOSTED or not _profile_ok(args.profile) or not sys.flags.isolated:
            return 2
        try:
            valid = _query(args.platform, args.profile)
        except Exception:
            return 2
        print("verified" if valid else "mismatch")
        return 0 if valid else 1
    result = verify(args.platform, args.profile, live=args.live)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] in ("verified", "local_only") else 1


if __name__ == "__main__":
    raise SystemExit(main())
