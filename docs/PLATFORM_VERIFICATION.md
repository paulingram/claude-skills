# Verify a platform without touching project data

Use a source checkout. These checks separate three questions about the installation.

| Question | Check | What a pass establishes |
| --- | --- | --- |
| Do both packages enforce the review contract? | `python3 scripts/evals/verify_hosts.py` | Six disposable projects exercise the Claude and Codex hooks for Bauplan, Snowflake and Linux. Platform files, agents and measurements in this check are fixtures. |
| Is the data expectation reproducible locally? | `python3 scripts/evals/verify_platforms.py` | In-memory SQLite returned one row with the expected duplicates, null handling and sum. No provider is contacted. |
| Can a named service execute that same query? | Select **one** authorized test profile below. | A live pass requires the provider SDK to return the expected row within the timeout. Only that query and connection are covered. |

## Check supplied skills first

Follow the [platform review guide](../skills/common-pipeline-conventions/references/platform-engineering-discipline.md).
For each target, bind the supplied catalog and actual deployed versions. Confirm
that producers, reviewers and the integrating lead read the applicable skill
and its relevant references. Check that the cited instructions apply to the
specific operation. For example, a connection setup guide alone cannot justify
a query plan. Compare current first-party documentation with the target runtime.
A stale file or changed objective requires a new review.

## Opt in to a read-only service check

Use a trusted Python environment with the relevant optional SDK installed.
Use an existing non-production profile approved for a single query. Check
account, role, compute, branch and cost before running. Keep credentials
in the provider's configuration. Supply a profile name only.

| Service | Optional dependency | Existing connection |
| --- | --- | --- |
| Bauplan | `bauplan` with PyArrow | [Bauplan client profile](https://docs.bauplanlabs.com/reference/bauplan). The child drops ambient Bauplan API key and profile overrides and requests an uncached result. |
| Snowflake | `snowflake-connector-python` | [Named connection](https://docs.snowflake.com/en/developer-guide/python-connector/python-connector-connect) in the Python connector configuration. Use a least-privilege test role. |

Replace the example profile with the approved name. Each command issues
a fixed `SELECT` using literal values 7, 7 and NULL. The probe accepts
no SQL, table names, paths or connection strings.

```sh
python3 scripts/evals/verify_platforms.py bauplan --profile ct6-test --live
python3 scripts/evals/verify_platforms.py snowflake --profile ct6-test --live
```

The script first checks the local result. The service worker runs with isolated
Python imports and a 60-second process deadline. Provider errors, account
details and raw results stay out of the JSON report. A client timeout leaves
remote execution uncertain. Check provider history before repeating.

| Status | Interpretation |
| --- | --- |
| `local_only` | SQLite passed. The service remains unverified, even if a platform name was given. |
| `verified` | One hosted row matched the expected four integer values 3, 2, 1 and 14. |
| `mismatch` or `fixture_failed` | The hosted or local result did not meet the contract. |
| `blocked`, `timeout`, `unavailable` or `unverified` | Check flags, named profile, SDK availability, permissions or provider health. |

Only the first two statuses exit zero. For a hosted claim require
`hosted_verified=true` and the correct platform. Save a sanitized outcome
with the relevant test record. A real release still needs workload-specific
correctness checks, measured performance, a platform-fit review and an
independent decision on the final change. Verify logging separately with
the [cloud destination check](CLOUD_VERIFICATION.md).
