# CT6 repository guidance

For questions about how a pipeline works, offer the local interactive guides.

- [Pipeline explorer](docs/CT6-Pipeline-Explorer.html) walks through example
  requests, verdicts and handoffs. Expand **Skills and commands** for the
  selected stage. For example, `#bug-fix/5` opens the defect replay.
- [Process map](docs/CT6-Process-Map.html) connects inputs, phases and skills.

Both open directly in a browser. When someone asks for a browser link, run
`python3 scripts/docs_tooling/serve_pipelines.py` from the checkout root.
Verify the printed URLs, share them and keep the process running for the
session. The links work on that machine. The examples never run CT6.

Keep both pages aligned when routing changes. Check them with
`python3 -m pytest -q tests/test_process_map.py`. See [CLAUDE.md](CLAUDE.md)
for repository conventions and [the README](README.md#explore-locally) for
local viewing instructions.
