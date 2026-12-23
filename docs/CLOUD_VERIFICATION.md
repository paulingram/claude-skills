# Verify one cloud trace destination

Use this optional check before enabling project export. The default command
validates configuration locally. Network operations require `--live`.
A probe writes one synthetic `trace.export` event. A lookup by event ID is
read-only. Queries and writes can incur charges, and the destination's
retention policy applies. Use an authorized test resource.

## Prepare a private test workspace

Run the following from the repository root in a POSIX shell. On Windows,
create the same directory layout in a private temporary folder outside Git.

```sh
scratch="$(mktemp -d)" || exit 1
mkdir "$scratch/.architect-team"
cp .architect-team-trace.example.json "$scratch/.architect-team/trace-config.json"
```

Edit **only the private copy**. Keep top-level `enabled` true, set
`cloud.enabled` to true, and explicitly set the selected destination's
`enabled` to true. Give it an ID beginning with `smoke-` and replace the
example destination values. Leave unused destinations disabled. Check the
active CLI identity and the physical destination before sending anything.
The ID distinguishes test configuration from ordinary export configuration.
It cannot establish that the remote resource belongs to a test account.

| Provider and example ID | Existing connection and test target | Find the returned event ID |
| --- | --- | --- |
| AWS CloudWatch Logs, `smoke-aws` | AWS CLI with the intended profile, region, log group and stream | Inspect the JSON message in the selected stream for `event_id`. |
| Azure Monitor, `smoke-azure` | Azure CLI login, approved ingestion endpoint, immutable rule ID and stream | Look for `EventId` in the mapped table and confirm the expected transformation. |
| Google Cloud Logging, `smoke-gcp` | gcloud login, project and log name | Filter the selected log by `insertId` or `jsonPayload.event_id`. |

Keep credentials in your existing CLI connection. Never put tokens or keys
in JSON, command arguments or review evidence. No resources are provisioned.
The check honors `CT6_TRACE_DISABLED=1` and all three enable flags in the
scratch workspace. The scratch directory must be outside Git to keep these
test destinations out of the normal project export policy.

## Validate, send and verify

Substitute the selected ID in both commands. Start with local validation.

```sh
python3 scripts/evals/verify_cloud.py --workspace "$scratch" --test-destination smoke-aws
```

A `ready` result verifies configuration only. This command runs the normal
adapter validators with an empty event list and performs no authentication,
network activity or writes to the trace store. After reviewing the test
target and receiving authorization for the write, use the explicit live form.

```sh
python3 scripts/evals/verify_cloud.py --workspace "$scratch" --test-destination smoke-aws --live
```

The probe constructs a fresh event in memory and calls the production
adapter. It never reads project journal entries, archived worktree tickets
or delivery checkpoints. It has no project backlog to flush. The normal
adapter timeout is 10 seconds per CLI or HTTP operation, configurable from
1 to 30 seconds. Authentication and ingestion can take separate operations.
The probe never retries automatically.

## Confirm downstream visibility

Use `--live --readback` for a new probe that must also appear in the test log.
The command submits once and attempts one lookup after acknowledgement.
If you already have a probe ID, skip directly to the lookup command below.

```sh
python3 scripts/evals/verify_cloud.py --workspace "$scratch" --test-destination smoke-aws --live --readback
```

To recheck an acknowledged, delayed or uncertain event **without writing a
second one**, set `PROBE_ID` to the original report's `event_id` and retain the
same test settings. A missing or malformed argument after `--event-id` blocks
the operation. Omitting the flag entirely requests a new probe.

```sh
python3 scripts/evals/verify_cloud.py --workspace "$scratch" --test-destination smoke-aws \
    --live --readback --event-id "$PROBE_ID"
```

The CLI needs permission to query the specific log. Use the same provider
account for ingestion and lookup. Adapt both commands for your destination.

| Provider | Readback requirements |
| --- | --- |
| [AWS CloudWatch](https://docs.aws.amazon.com/cli/latest/reference/logs/filter-log-events.html) | Use the configured region, group, stream and optional profile with permission for `logs:FilterLogEvents`. Use a dedicated, low-volume test stream. A partial or empty first page cannot prove absence. |
| [Azure Monitor](https://learn.microsoft.com/en-us/cli/azure/monitor/log-analytics#az-monitor-log-analytics-query) | Add `--azure-workspace "$WORKSPACE_GUID" --azure-table CT6Decisions_CL` for both lookup forms. Use the actual workspace GUID and custom table mapped by the data collection rule. Preserve string `EventId` and dynamic `Event` columns. Ensure the Azure CLI has the query command available. |
| [Google Cloud Logging](https://docs.cloud.google.com/sdk/gcloud/reference/logging/read) | Use the existing project and log name with read access. Set `project` to the textual ID because Cloud Logging normalizes project numbers in returned log names. |

Each query asks for up to two matching events within one day. The verifier
requires a single matching row, a recent timestamp, an exact probe UUID, the
synthetic summary, schema, event type, outcome and a fingerprint of the
configured destination. Probes issued before this fingerprint was added need
manual verification. Provider payloads and raw errors stay out of the report.
This check establishes visibility of that event. Project workload delivery,
long-term retention and exactly-once delivery require separate evidence.

| JSON status | Exit | Action |
| --- | --- | --- |
| `ready` | 0 | Review the intended account and test resource before using `--live`. |
| `acknowledged` | 0 | The ingestion API accepted the synthetic event. Look it up by `event_id` to check visibility. |
| `verified` | 0 | The targeted lookup found the matching probe. Require `readback_verified=true` for this claim. |
| `pending` | 1 | No match was observed. Allow for ingestion delay, then retry with `--event-id`. |
| `mismatch` | 1 | Inspect duplicate or inconsistent results, destination settings and transformations. |
| `unverified` | 1 | Check read permissions, provider CLI and query responses. Retry the lookup by ID. |
| `disabled` or `blocked` | 1 | Check the opt-out, scratch path, selected ID and configuration. Respect any intentional opt-out. |
| `failed` | 1 | Review the fixed `error_codes`, authentication, permissions, target and provider schema. |
| `unknown` | 1 | A write may have succeeded. Search for the event ID before considering another run. Each run generates a new ID. |

Invalid CLI syntax exits 2. The `write_status` field distinguishes a
write acknowledgement from a read-only lookup (`not_requested`).
Record the sanitized outcome in private operational evidence.
Do not attach private configuration or cloud logs to a commit. Remove the
temporary configuration and directory when finished.

For the normal local journal, retention, explicit export and retry workflow,
see [Decision trace](../skills/common-pipeline-conventions/references/decision-trace.md).
The offline regression tests in `tests/test_verify_cloud.py` exercise all
three adapters with simulated CLI and HTTP responses.
