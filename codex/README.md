# CT6 for Codex

Use this package with the **local Codex CLI**. It keeps CT6 in one repository and builds a separate Codex marketplace from the same version, playbooks, evidence schema, scripts and review workflow. The Claude installation still uses the repository root.

## Explore before installing

Open the [pipeline explorer](../docs/CT6-Pipeline-Explorer.html) in a browser
and expand **Skills and commands** to see the Codex invocation for each route.
Use the [process map](../docs/CT6-Process-Map.html) to trace a skill across
pipelines. Both work offline. For local links, see [Explore locally](../README.md#explore-locally).

## Platform guardrails and local trace

The shared rules load supplied platform skills before generic implementation
guidance and verify current documentation against the actual runtime version.
New runs require independent objective, engineering-quality, platform-fit, and
performance evidence for task and final reviews, including lead-authored work.
Reviews bind to the current artifacts; a stale pass cannot approve later edits.

Decision events and lifecycle metadata are written locally under
`.architect-team/traces/`, excluded from Git, with size/time rotation and local
archives. Semantic records cover assessments, questions and reasons, user
answers and impact, agent assignments/results/feedback, acceptance, reviews, and
tests. Hooks capture metadata, so agents must explicitly write the semantic
records. Use `hooks/decision_trace.py status`, `tail`, and `archive` from the
installed plugin root with `--workspace` naming the target project.

CT6 worktree cleanup first retains traced runs' complete local runtime evidence
under the main checkout's `.architect-team/traces/worktree-archives/`. If that
preservation fails, cleanup leaves the run checkout and branch in place. The
archives stay local and excluded from Git; see the trace guide for review.

Cloud export defaults off. Copy the committed
`.architect-team-trace.example.json` to the project's local
`.architect-team/trace-config.json`, set the real existing destination, and
explicitly enable cloud export and the selected destination. AWS uses the
existing AWS CLI credential chain; Azure and GCP use existing CLI logins. Azure's
configured DCR stream must accept `TimeGenerated` (datetime), `EventId` (string),
and `Event` (dynamic). Run `hooks/decision_trace.py export --workspace <project>`
to export. Confirmed API acknowledgements are checkpointed; uncertain outcomes
require explicit retry and are never reported as guaranteed delivery.

See the shared [platform discipline](../skills/common-pipeline-conventions/references/platform-engineering-discipline.md)
and [decision trace](../skills/common-pipeline-conventions/references/decision-trace.md)
for the operational contract. Local hook trust is still required; this does not
enable local hooks inside cloud-orchestrated ChatGPT Work.

## Confirm the release

Use the [installation verifier](../docs/INSTALLATION_VERIFICATION.md) to check
a user's enabled plugin against the marketplace and examine optional tool-pair
evidence. The explicit local upgrade leaves trust and exported profiles alone.
Restart the client and review changed definitions in `/hooks`.

Use the active marker's run ID in intake and child sessions. Run
`python3 "$CT6_ROOT/hooks/platform_evidence.py" bind --workspace .` after
recording engineering objectives. Each actor reads the applicable platform
guidance and references. The final decision audit checks linked returns,
reviewer independence, parent dispositions and the latest lead acceptance.

From the source checkout, `python3 scripts/evals/verify_hosts.py` runs offline
contract checks across both packages with disposable platform fixtures.
`python3 codex/verify.py "$MARKET"` exercises local Codex discovery in an
isolated home. Neither step signs in to a project or changes global hook trust.

Check [warehouse behavior](../docs/PLATFORM_VERIFICATION.md) and
[cloud delivery](../docs/CLOUD_VERIFICATION.md) separately from local discovery.
These optional source-checkout tools require explicit targets and `--live`
to use a connection. A later failure, correction or scope change requires
current evidence and another independent review before final acceptance.

## 1. Check the local CLI

Use Git, Python 3.10+, Node 20.19+ and a POSIX shell. The [Codex CLI](https://developers.openai.com/codex/cli/) needs plugin and hook support. Sign in to Codex before starting a session. Cloud-orchestrated ChatGPT Work does not run local plugin hooks.

```bash
git --version
python3 --version
node --version
codex --version
codex plugin --help
```

If `codex plugin` is unavailable, update the CLI using the same method you used to install it. CT6 runs directly in Codex. The Claude Code setup flags `--codex` and `--external-llm` belong to Claude's provider configuration.

## 2. Prepare the local marketplace

Run these commands **in a terminal**, starting from the root of the project you want CT6 to work on. The plugin source and build stay separate from that project. Keep using the same shell so the variables remain available.

### From GitHub

```bash
git clone --branch main https://github.com/paulingram/claude-skills.git "$HOME/ct6-source"
CT6_SRC="$HOME/ct6-source"
MARKET="$HOME/ct6-marketplace"
python3 "$CT6_SRC/codex/build.py" "$MARKET"
python3 "$CT6_SRC/codex/verify.py" "$MARKET"
```

If you already have `main` checked out, skip the clone and set `CT6_SRC` to its absolute path. Use a Git checkout because the builder reads the tracked file list. Pick a fresh `MARKET` directory outside the source tree. The builder refuses to overwrite an existing directory.

Verification uses a disposable Codex home. Expect **98 skills discovered, 7 hooks discovered, 39 profiles exported**. This checks the package without installing it into your normal Codex profile.

### From a prebuilt marketplace ZIP

If you have the built archive, skip the GitHub build. Extract the ZIP and open a terminal in the directory that contains the extracted `ct6-marketplace` folder. A GitHub source ZIP does not contain the built marketplace.

```bash
MARKET="$PWD/ct6-marketplace"
test -f "$MARKET/.agents/plugins/marketplace.json" && echo "Marketplace found"
```

Confirm that you see `Marketplace found`, then return to your target project in that shell.

## 3. Install and verify the plugin

```bash
codex plugin marketplace add "$MARKET"
codex plugin add architect-team@ct6
codex plugin list --marketplace ct6 --json
```

Keep the marketplace directory in place. The list should show `architect-team@ct6` with `installed` and `enabled` both true. This installs the plugin for the current Codex home. Hooks can affect other projects where the plugin is enabled.

**Optional named roles.** From the target project's root, run the following to export all 39 role profiles into `.codex/agents/`. The exporter leaves identical files alone and stops on conflicts. Review the new files before trusting project configuration. Without the profiles, the lead can pass the same instructions to a general subagent.

```bash
python3 "$MARKET/plugins/architect-team/ct6.py" profiles .
```

Launch a fresh session in the target project.

```bash
codex
```

Inside Codex, open `/hooks`. Review the seven hooks from `architect-team@ct6` and trust them only after reviewing the code. Codex skips untrusted hooks. Changed hooks may need a new review. These hooks can block shell deletions and edits, check review evidence and continue a turn with open work. See the [Codex hook documentation](https://developers.openai.com/codex/hooks/) for client and managed-policy limits.

## 4. Run CT6

Enter these **inside Codex**, one prompt at a time. The dollar sign is part of the skill name.

```text
$architect-team:ct6-status
$architect-team:ct6-architect-team-setup --check-only
```

Status reports the dispatch mode, active worktrees, open issues, last completed run and homepage freshness. An empty history is normal on a new project. Setup reports missing dependencies such as OpenSpec, Python test tools and Playwright. To install missing prerequisites, run `$architect-team:ct6-architect-team-setup`, then repeat the check. Add `--project-root .` to opt into the project's publishing question and homepage setup.

For a one-off status request **from a terminal**, single quotes keep the shell from expanding the dollar sign.

```bash
codex exec '$architect-team:ct6-status'
```

### Try a local change

CT6 can create worktrees, commit, push and merge by default. The following **Codex prompt** edits files and runs checks while suppressing the final commit, push and merge. Replace the example requirement with your own.

```text
$architect-team:ct6-mini --no-commit --no-merge --no-compact Add a CSV export to the orders page
```

Keep `.architect-team/` out of version control. It holds local session state, including task subjects and evidence. For a full pipeline or other commands, replace `/architect-team:<command>` with `$architect-team:ct6-<command>`. The complete map is in `$MARKET/plugins/architect-team/catalog.json`.

| Task | Prompt inside Codex |
| --- | --- |
| Inspect the project | `$architect-team:ct6-status` |
| Refine a requirement | `$architect-team:ct6-refine-prompt Add an export to the orders page` |
| Run a full plan from requirements | `$architect-team:ct6-architect-team --no-commit --no-auto-merge ./requirements` |
| Investigate a bug | `$architect-team:ct6-bug-fix --no-commit --no-auto-merge The orders export drops the final row` |

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| The build cannot find Git files | Clone the branch with Git. Run the builder from that checkout. |
| The CLI cannot find the marketplace | Check that `$MARKET/.agents/plugins/marketplace.json` exists. In a new shell, set `MARKET` to the same absolute path again. |
| The prompt appears as plain text | Use the full `$architect-team:ct6-status` name. Check the plugin list and restart Codex in the same Codex home. |
| Review gates do not run | Check `/hooks` for trust or policy restrictions. A successful package verification alone does not enable hooks. |
| Named agents are missing | Confirm that you exported the profiles in the target project, reviewed project trust and restarted Codex. |

The [runtime guide](CODEX.md) describes the task board, worktrees, reviewer workflow and role dispatch.

## Repository review and parity

The review baseline is CT6 4.1.7 at `0c9313284db0bc89c87e32a3383b89f0e19c21ee`. The initial inventory covered all 1,662 tracked files, including 83 current OpenSpec documents, 94 archived change directories, the test fixtures, services and release history. The review used a repository-wide content scan, Python syntax parsing, host-dependency analysis and targeted inspection of runtime code and playbooks. The tests exercise the shipped contracts. This is not a line-by-line manual audit of every historical record.

A second repository would duplicate version coordination, skill references and gate changes. Here a build reads the Git inventory and current working files. Add new source files to Git first. The build refuses untracked entry points, conflicting names and unknown hook script mappings. Only the generated marketplace belongs in a distribution. Building into the Claude source tree risks duplicate command discovery. The original command files live under `source/commands` in the package so Codex won't auto-import additional aliases.

| Source | Codex behavior | Boundary |
| --- | --- | --- |
| 60 skills and 201 supporting files | Skill bodies and references translated together. The loader records skill and chapter reads. | Context limits still apply. Agents must read any truncated remainder. |
| 30 slash commands | 30 namespaced skills. Original argument hints and tool scopes retained where applicable. | Setup uses shared dependency checks and project setup, omitting Claude settings, gateway and login repair. Tool scopes are instructions unless enforced by the host. |
| Four OpenSpec skills and four OPSX commands | Eight additional explicit skills from the vendored sources. | OpenSpec CLI required for real change operations. |
| 39 named agents | Generated TOML profiles and fallback briefs each include the shared agent core. | Codex subagents replace Claude Agent Teams. Permissions, concurrency, available models and messaging depend on the client. |
| Ten lifecycle events | Seven Codex hooks plus task creation and completion in the board, with idle checks at SubagentStop. | No native shared Claude task list. Board files are workspace data. An agent with shell write access can modify them. |
| Deletion and edit guards | Each patch target goes through the edit gate. Shell deletions and patch deletes use the source classifier. | Codex ignores the Claude ask decision, so the adapter blocks it. A human can review and perform the operation separately. Shell writes have the source gate's coverage limitations. |
| Task review, run continuity and Stop | Board validates v7 evidence before completion. The adapter projects local rollout events into the shared gates and uses Codex's blocking Stop response. | Rollout format is version-dependent. Missing transcripts reduce evidence. User-only release requires an explicit leading unlock command. |
| Reviewer workflow | Node replays the shipped JavaScript with the workers' actual responses and the original recorder checks the final result. | Codex coordinates the requested reviews and fixes. Never fabricate missing verdicts. |
| Verification, data, phenotypes, publishing and services | Reuse the Python engines and supporting assets. MCP registration examples use Codex syntax. | Services still require their real dependencies and credentials. Installation does not deploy or enable them. The legacy `claude` publishing mode returns a local HTML file in Codex. It cannot mint a Claude Artifact link. |

The optional model split is a build-time mapping. Repeat `--model TIER=MODEL` for any of `fable`, `opus`, `sonnet` and `haiku`. Supply model identifiers supported by your Codex provider. Unmapped roles inherit the current model. This mapping applies to exported named profiles. It does not recreate Claude's credit failover or gateway.

## Verify and maintain

Run the following from a Git checkout with pytest installed. PyYAML enables extra frontmatter checks.

```bash
python3 -m pytest -q tests/test_codex_port.py
python3 -m pytest -q
python3 codex/verify.py "$MARKET"
```

The last command installs into a temporary CODEX_HOME, queries the Codex app server for the exact skill and hook sets and exports the profiles in a temporary project. It leaves user trust settings alone. A warning about PATH aliases under a temporary directory does not affect this test.

Tested on Linux with Codex CLI 0.172.0-alpha.2. Local fixture sessions checked explicit loading of all 98 entries and profile discovery, an open-task hold, and a successful evidence-backed completion. The model responses and evidence in those sessions were fixtures. This verifies loading and event routing. It does not establish identical model behavior, live browser or external service results, or managed-cloud enforcement. Cloud-orchestrated ChatGPT Work does not run local plugin hooks.

To update, build and verify a new directory, remove the old installation and add the new one. Keep any edited profiles safe and compare them before replacing them. To remove the plugin and marketplace, run the following. Project-local profiles are separate. Remove only the `.codex/agents/ct6-*.toml` files you installed.

```bash
codex plugin remove architect-team@ct6
codex plugin marketplace remove ct6
```

**OpenSpec baseline.** With OpenSpec CLI 2.4.1, all 83 existing specs passed ordinary validation. Strict validation promoted 225 existing warnings to failures across all 83 specs, including 78 placeholder purpose sections and 147 long requirements. This port leaves those specs untouched. The vendored OpenSpec helpers also refer to two unbundled workflows. The runtime guide supplies continuation and sync procedures for those cases.
