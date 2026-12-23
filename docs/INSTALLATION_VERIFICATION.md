# Verify a CT6 installation or update an existing marketplace

A source merge updates the repository. Each client still chooses its plugin
version and hook permissions. Use the host CLI to inspect the actual installation
from the project where you work. The checker leaves trust, accounts, project
profiles and other plugins alone.

## Prepare the release

Use a clean checkout of the reviewed commit. From its root, run the builder
for the host you need. Use fresh output directories outside the checkout.
These examples use a POSIX shell. Substitute `python` on Windows if needed.

```sh
python3 codex/build.py --host claude "$HOME/ct6-claude"
python3 codex/build.py --host codex "$HOME/ct6-marketplace"
```

The Claude build keeps the source repository's maintainer instructions in
the checkout. Installed agents load guidance through the shared skills. Validate
the distribution with `claude plugin validate --strict --profile directory "$HOME/ct6-claude"`.
For Codex, `python3 codex/verify.py "$HOME/ct6-marketplace"` tests discovery
in an isolated home. Neither test confirms that your project runs the hooks.

If using the prebuilt ZIP, extract the entire directory including hidden files.
Keep the trusted release directory separate from the target project. For a
first installation, register only the marketplace for your host.

```sh
claude plugin marketplace add "$HOME/ct6-claude"
claude plugin install architect-team@architect-team-marketplace
```

```sh
codex plugin marketplace add "$HOME/ct6-marketplace"
codex plugin add architect-team@ct6
```

## Check the installed copy

From the target project, set `MARKET` to the absolute local marketplace path
and `HOST` to `claude` or `codex`. Define the checker from the release you
trust. Each distribution includes the checker.

```sh
HOST=codex
MARKET="$HOME/ct6-marketplace"
CHECK="$MARKET/plugins/architect-team/scripts/evals/verify_installation.py"
python3 "$CHECK" --host "$HOST" --marketplace "$MARKET"
```

For Claude use `HOST=claude`, `MARKET="$HOME/ct6-claude"` and
`CHECK="$MARKET/scripts/evals/verify_installation.py"`. The default check
compares the enabled installation with this reference copy, including hook
routing, files, and the release version. Keep the verification copy pristine.
Comparing two copies does not establish who published the reference.

## Upgrade an existing installation

1. Finish any active run and keep the prior approved release for recovery.
   Stage and verify the new release in a fresh directory. Keep custom settings
   and project files outside the marketplace.
2. For an existing **local** marketplace, keep its registered path stable.
   Move the previous marketplace aside and place the new release at that path.
   Avoid overlaying files. Stale files can survive an overlay.
3. Run the explicit update from your target project using the new checker.
   It checks the registered source and enabled state before invoking the CLI.
   It refuses to downgrade, enable a disabled plugin or change a different source.

```sh
python3 "$CHECK" --host "$HOST" --marketplace "$MARKET" --upgrade
```

4. Restart the client. Inspect hook policy and run the read-only check again.
   In Codex, open `/hooks` and review the actual commands. The checker never
   grants trust. If you exported Codex agent profiles, compare them with the
   release profiles before updating. Existing edits are preserved. See
   [Codex setup](../codex/README.md) for the profile workflow.
5. For a Git-backed Claude install, use the host's native marketplace refresh and
   `claude plugin update architect-team@architect-team-marketplace` in the
   original scope. Source installs may contain extra maintainer files and
   produce a content mismatch against a portable build. Compare like with like.
   Use native administrative controls for managed clients.
6. On failure, inspect both versions before retrying. Restore the previous
   marketplace directory and use the host's native reinstall controls if its
   cached version changed. The checker does not roll back or remove a plugin.

## Confirm activity in a specific project session

After restarting, perform a normal read-only tool operation. Supply the
session ID from the local journal. Run from the same project or worktree.

```sh
python3 "$CHECK" --host "$HOST" --marketplace "$MARKET" --session-id "$SESSION_ID"
```

| Status | Evidence and next action |
| --- | --- |
| `installed` | The host reports an enabled installation matching the reference files. No assertion about a running session. |
| `observed` | The current release recorded a corresponding pre/post tool pair for that session, host, run, agent and tool. |
| `review_required` or `disabled` | Review the host's policy. Updated files can still need review. |
| `unobserved` | No qualifying pair was found in the recent local journal. Check project, hook settings, session and trace policy. |
| `version_mismatch`, `source_mismatch` or `content_mismatch` | Resolve the reported difference before using this installation as release evidence. |
| `unverified` | Check the host CLI, current project and reference package. The checker suppresses raw CLI output. |

Only `installed` and `observed` exit zero. Session checks require `observed`.
A matched pair proves that activity was recorded. It cannot certify every
hook, authenticate a writable journal, or establish end-to-end service
behavior. Review the [warehouse checks](PLATFORM_VERIFICATION.md) and
[log readback](CLOUD_VERIFICATION.md) separately when claiming service readiness.
