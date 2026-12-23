# Verify a platform without touching project data

Use a source checkout. These checks separate three questions about the installation.

| Question | Check | What a pass establishes |
| --- | --- | --- |
| Do both packages enforce the review contract? | `python3 scripts/evals/verify_hosts.py` | Six disposable projects exercise the Claude and Codex hooks for Bauplan, Snowflake and Linux. Platform files, agents and measurements in this check are fixtures. |
| Is the data expectation reproducible locally? | `python3 scripts/evals/verify_platforms.py` | In-memory SQLite reproduced the three expected groups and their aggregates. No provider is contacted. |
| Can a named service execute that same query? | Select **one** authorized test profile below. | A live pass requires the provider SDK to return every expected value with the current probe ID within the timeout. Only that query and connection are covered. |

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
in the provider's configuration. Supply a profile name only. The caller
must confirm which account that profile selects. The probe does not
inspect or certify the remote account's identity.

| Service | Optional dependency | Existing connection |
| --- | --- | --- |
| Bauplan | `bauplan` with PyArrow | [Bauplan client profile](https://docs.bauplanlabs.com/reference/bauplan). The child drops ambient Bauplan API key and profile overrides and requests an uncached result. |
| Snowflake | `snowflake-connector-python` | [Named connection](https://docs.snowflake.com/en/developer-guide/python-connector/python-connector-connect) in the Python connector configuration. Use a least-privilege test role. |

Replace the example profile with the approved name and choose one command.
The probe accepts no SQL, table names, paths or connection strings.

```sh
python3 scripts/evals/verify_platforms.py bauplan --profile ct6-test --live
python3 scripts/evals/verify_platforms.py snowflake --profile ct6-test --live
```

## What the probe verifies

One fixed, read-only query joins two sets of literal values and aggregates
the result. The script checks SQLite first. The service must return the
same three ordered rows. A fresh integer in each row ties the response
to this invocation. The SDK requests one extra row to detect surplus output.

| Group | Matching amounts | Joined facts | Non-null amounts | Distinct amounts | Sum |
| --- | --- | --- | --- | --- | --- |
| 1 | 7, 7, NULL | 3 | 2 | 1 | 14 |
| 2 | 5, 6 | 2 | 2 | 2 | 11 |
| 3 | No match | 0 | 0 | 0 | NULL |

The left join preserves group 3. A fact worth 99 belongs to group 4, which
has no matching dimension row and must stay out of the result.

The isolated worker has a 60-second deadline. It reports the provider,
fixture fingerprint and installed SDK version for a successful query.
Profile names, provider diagnostics, account details and raw results stay
out of the JSON report. Every live invocation starts a fresh check. A timeout
leaves remote execution uncertain. Check provider history before repeating.

| Status | Interpretation |
| --- | --- |
| `local_only` | SQLite passed. The service remains unverified, even if a platform name was given. |
| `verified` | The named service returned the exact grouped results and current probe ID. |
| `mismatch` or `fixture_failed` | The hosted or local result did not meet the contract. |
| `blocked`, `timeout`, `unavailable` or `unverified` | Check flags, named profile, SDK availability, permissions or provider health. |

Only the first two statuses exit zero. A hosted gate must call
`hosted_passed(report, platform)` on the direct result of
`verify(platform, profile, live=True)`. This checks the platform, both
verification flags, status, current fixture fingerprint and SDK version.
Previously saved reports are historical evidence only. The SDK version
identifies the client. Check the deployed runtime separately.
Save a sanitized outcome with the relevant test record.
A real release still needs workload-specific
correctness checks, measured performance, a platform-fit review and an
independent decision on the final change. Verify logging separately with
the [cloud destination check](CLOUD_VERIFICATION.md).
