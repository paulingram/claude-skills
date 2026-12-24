# Claude Team Six
<!-- architect-team:readme-theme=midnight -->

```
             █▀▀  ▀█▀  █▀▀
             █▄▄   █   █▄█    v 4 . 4 . 0
```

**CT6** coordinates coding agents in Claude Code and Codex. Describe a feature,
report a defect or supply a design. CT6 maps the work, assigns each task and
checks the result against your requirements.

[![Version](https://img.shields.io/badge/version-4.4.0-2563EB?style=flat-square)](docs/RELEASE_HISTORY.md)
[![Release tests](https://img.shields.io/badge/tests-9644%20passing-3FB950?style=flat-square)](docs/measurements/2026-12-23-v4.4.0-suite.json)
[![License](https://img.shields.io/badge/license-MIT-3FB950?style=flat-square)](LICENSE)

**[Explore locally](#explore-locally)** · [Choose a pipeline](#choose-a-pipeline) · [Try it](#try-it) · [Install](#install)

## Explore locally

Open either page in your browser from the `docs/` folder. Both work offline
without installing CT6, starting agents or changing your project.

- **[Pipeline explorer](docs/CT6-Pipeline-Explorer.html)** — Choose a pipeline and
  a stage. In **Defect → Replay**, choose **Still missing** to return to diagnosis
  or **All IDs match** to see the evidence for closing the bug. Expand **Skills
  and commands** for the Claude Code and Codex commands.
- **[Process map](docs/CT6-Process-Map.html)** — Use **Follow an input** for 18
  examples or **Locate a skill** to see which phases use it. Source links open GitHub.

On GitHub, choose **Download raw file** for each page. Keep both files in the
same folder so you can switch views. Bookmark a stage to return to it.

For clickable local links, run this from the repository root.

```bash
python3 scripts/docs_tooling/serve_pipelines.py
```

Open either printed URL. The server shares only these two pages on this
computer. Press **Ctrl+C** to stop it. Add `--port 4441` to reuse a specific
port when it’s free.

## Choose a pipeline

Start with `/architect-team` in Claude Code or `$architect-team:ct6-architect-team`
in Codex. CT6 routes features, defects and data work automatically. Choose
Mini, UX test or Playwright suite explicitly.

| Pipeline | Example request | What happens |
| --- | --- | --- |
| [Feature](skills/architect-team-pipeline/SKILL.md) | Add CSV export to Orders. | Map the app, plan the work, build the feature and review it in context. |
| [Defect](skills/bug-fix-pipeline/SKILL.md) | The export drops the last order. | Reproduce the failure, diagnose it, fix it and replay it in development. |
| [Data engineering](skills/data-eng-pipeline/SKILL.md) | Build a daily orders table. | Trace the sources, build and validate the transformation, then update the catalog. |
| [Mini](skills/mini-architect-team-pipeline/SKILL.md) | Rename the export button. | Plan a small change, cross-review the code and test it. Escalate recurring failures to Feature. |
| [UX test](skills/ux-test-builder/SKILL.md) | Can a manager export filtered orders? | Run the journey in a browser, report the outcome and route confirmed product bugs to Defect. |
| [Playwright suite](skills/playwright-suite-builder/SKILL.md) | Cover exports for every role. | Fill coverage gaps and record each test’s role and environment safety in `suite-manifest.json`. |

CT6 can work on a bug fix and a feature in parallel. If they touch the same
files, it fixes the bug first.

<details>
<summary>All six commands for Claude Code and Codex</summary>

| Pipeline | Claude Code | Codex |
| --- | --- | --- |
| Feature | `/architect-team` | `$architect-team:ct6-architect-team` |
| Defect | `/architect-team:bug-fix` | `$architect-team:ct6-bug-fix` |
| Data engineering | `/architect-team:data-eng` | `$architect-team:ct6-data-eng` |
| Mini | `/architect-team:mini` | `$architect-team:ct6-mini` |
| UX test | `/architect-team:ux-test` | `$architect-team:ct6-ux-test` |
| Playwright suite | `/architect-team:playwright-suite` | `$architect-team:ct6-playwright-suite` |

</details>

## How a change gets reviewed

```mermaid
flowchart LR
    accTitle: Logic map for a code change
    accDescr: A failed review sends work back to the author. Delivery requires independent review of the integrated change.
    Goal["Define success"] --> Work["Build and test"]
    Work --> Task{"▣ Task review"}
    Task -->|Revise| Work
    Task -->|Pass| Join["Integrate and retest"]
    Join -->|Fail| Work
    Join -->|Pass| Final{"▣ Final review"}
    Final -->|Revise| Work
    Final -->|Pass| Deliver["Deliver"]
    classDef review fill:#1e3a8a,stroke:#2563EB,color:#fff
    class Task,Final review
```

Suppose the filter returns **51 orders** and the CSV contains **50**. A
successful download alone would miss the defect. CT6 reproduces it, fixes
the cause and compares the exported IDs with all 51 matching orders.

Before coding, the team agrees on the acceptance criteria and checks the
target platform. A different agent reviews each change. A failed check goes
back to the author for correction, a fresh test and another review. The final
review covers the combined changes, including the lead’s work. A change in
scope reopens the affected steps.

The [decision history](skills/common-pipeline-conventions/references/decision-trace.md)
links the request, review findings, corrections and test results. It stays
under `.architect-team/traces/` locally. Cloud export is opt-in.

## Try it

After [installation](#install), adapt the example to a defect in your project.
**Some pipelines commit, push and merge by default.** These flags let CT6
edit files and run tests while leaving the changes uncommitted.

**Claude Code**

```text
/architect-team:bug-fix --no-commit --no-auto-merge The orders CSV drops the last row.
```

**Codex**

```text
$architect-team:ct6-bug-fix --no-commit --no-auto-merge The orders CSV drops the last row.
```

For a feature, use `--proposal-first` to review the plan before implementation.

## Install

Use Git, Python 3.10+ and Node.js 20.19+. The plugin name is `architect-team`
in both clients. Follow the [installation guide](docs/INSTALLATION_VERIFICATION.md)
to verify or upgrade an existing installation.

<details>
<summary>Claude Code</summary>

In Claude Code, register the marketplace and install the plugin.

```text
/plugin marketplace add paulingram/claude-skills
/plugin install architect-team@architect-team-marketplace
```

Start a fresh session in your project and run
`/architect-team:architect-team-setup --check-only`. For Agent Teams, use
Claude Code 2.1.32+ with `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1`. Otherwise
CT6 uses subagents.

</details>

<details>
<summary>Local Codex CLI</summary>

In a POSIX shell at the root of this Git checkout, build the marketplace in a
new directory outside the checkout. Keep it after installation.

```bash
MARKET="$HOME/ct6-marketplace"
python3 codex/build.py --host codex "$MARKET"
python3 codex/verify.py "$MARKET"
codex plugin marketplace add "$MARKET"
codex plugin add architect-team@ct6
```

Start Codex in your project. Open `/hooks` and review the seven CT6 hooks
before trusting them. Run `$architect-team:ct6-status`, then
`$architect-team:ct6-architect-team-setup --check-only`.
See the [Codex guide](codex/README.md) for prerequisites and troubleshooting.

</details>

<details>
<summary>Python setup</summary>

Check `python3 --version`. On macOS, run `brew install python`. On Ubuntu or
Debian, install `python3` and use `python-is-python3` if you need the `python`
alias. On Windows, install Python from [python.org](https://www.python.org/downloads/)
and add it to PATH.

</details>

## Reference

```
┌─ SKILLS (60) ───┬─ AGENTS (39) ───┬─ COMMANDS (30) ┐
│  How to work    │  Who does it    │  How to start  │
└─────────────────┴─────────────────┴────────────────┘
```

[Capability index](docs/CAPABILITY_INDEX.md) · [Platform guidance](skills/common-pipeline-conventions/references/platform-engineering-discipline.md) · [Completion holds](skills/common-pipeline-conventions/references/completion-unlock.md)

<details>
<summary>What evidence does the reviewer check?</summary>

The [review contract](skills/team-spawning-and-review-gates/references/review-gate-evidence-file.md)
covers the changed files, tests, platform requirements and independent verdict.

**Plus 6 OPTIONAL VAO fields** for Verified Agent Output

- `interactions_honored_review` and `live_verification_review` for user interactions and live checks
- `appearance_scope_review` and `principles_review` for design constraints and project rules
- `check_integrity_review` and `claim_instrument_binding_review` for test integrity and how each claim was measured

</details>

```
█▓▒░  ◆  RELEASE HISTORY  ◆  ░▒▓█
```

[All releases and the previous README](docs/RELEASE_HISTORY.md) · [Changelog](CHANGELOG.md) · [Archived notes](docs/CHANGELOG_ARCHIVE.md)

```
█▓▒░  ◆  NEW IN v4.4.0  ◆  ░▒▓█
```

CT6 can [verify an upgrade](docs/INSTALLATION_VERIFICATION.md), check [warehouse results](docs/PLATFORM_VERIFICATION.md)
and confirm [cloud log delivery](docs/CLOUD_VERIFICATION.md). Service checks
run offline unless you explicitly request a live check.
