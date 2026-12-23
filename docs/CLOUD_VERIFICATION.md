# Verify one cloud trace destination

Use this optional check before enabling project export. The default command
validates configuration locally. Only `--live` requests a write. Each live
invocation sends at most one synthetic `trace.export` event to one existing
test log. A write can incur provider charges and is subject to that log's
retention policy. Use an authorized, non-production account and test resource.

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

| JSON status | Exit | Action |
| --- | --- | --- |
| `ready` | 0 | Review the intended account and test resource before using `--live`. |
| `acknowledged` | 0 | The ingestion API acknowledged the synthetic event. Look up the returned `event_id` independently. |
| `disabled` or `blocked` | 1 | Check the opt-out, scratch path, selected ID and configuration. Respect any intentional opt-out. |
| `failed` | 1 | Review the fixed `error_codes`, authentication, permissions, target and provider schema. |
| `unknown` | 1 | A write may have succeeded. Search for the event ID before considering another run. Each run generates a new ID. |

Invalid arguments exit 2. The JSON field `readback_verified` stays false.
To verify downstream visibility, allow for ingestion delay and check the
exact event ID, timestamp and `CT6 synthetic cloud verification` summary in
the selected log. Record the sanitized outcome in private operational evidence.
Do not attach private configuration or cloud logs to a commit. Remove the
temporary configuration and directory when finished.

For the normal local journal, retention, explicit export and retry workflow,
see [Decision trace](../skills/common-pipeline-conventions/references/decision-trace.md).
The offline regression tests in `tests/test_verify_cloud.py` exercise all
three adapters with simulated CLI and HTTP responses.
