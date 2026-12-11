# Migrate the CodeCome integration to OpenCode V2

## Summary

Migrate CodeCome's runner/control plane from the V1 HTTP API to the installed and verified OpenCode v2.5.1 contracts. This is more than a route rename: inbox acknowledgements, native SSE events, message snapshots, model references, and execution completion have changed.

## Motivation

With OpenCode v2.5.1, the old `/global/health` and `/session` paths return the web application's HTML rather than API JSON. CodeCome consequently reports startup failure even though its private server is listening. Uppercase log levels also cause the V2 CLI to exit before startup.

## Changes

- Normalize log levels and recognize V2 `/api/info` readiness, with actionable failure diagnostics.
- Use V2 session creation/control endpoints, explicit workspace location, stable retry IDs, native model/variant references, and validated prompt inbox acknowledgements.
- Replace private database/model-consuming discovery with read-only public metadata.
- Adapt native V2 streaming and message reconciliation while preserving CodeCome rendering and phase semantics.
- Retire the unsupported V1 status-forwarder outside plugin auto-discovery.
- Update raw sweep rollup CLI selection to `provider/model#variant`.
- Repair mock provider error injection and update CLI/HTTP parity coverage.
- Set an explicit tested baseline and document unsupported/unverified version/provider cases.

## Verification

Verified with the installed **OpenCode v2.5.1**:

- `PYTEST_ADDOPTS='--basetemp=tmp/pytest-v2-release' make tests`: **1,070 passed in 52.02 seconds**, no warnings; frontmatter and phase-artifact checks also pass.
- `.venv/bin/python3 -m pytest -q tests/test_opencode_v2_live.py tests/test_opencode_v2_readiness.py --basetemp=tmp/pytest-v2-live`: **16 passed**.
- All **seven real CLI/HTTP parity scenarios** pass against the checked-in native test provider, with assertions for successful tools, permission rejection, and expected completion—not just equal streams of schema errors.
- Deterministic recovery regressions include dropped terminal SSE, current-vs-historical terminal snapshots, recovered failure/interruption, model `length` finish preservation, and real local socketpair timeout behavior.
- `make check`, `make frontmatter`, changed-file Python compilation, and `git diff --check`: pass.
- Wrapper smoke tests: `run-agent.py --help`, `run-agent.py --show-model --agent auditor`, `run-sweep.py --help`, and `mock-llm-parity.py --help`: pass.

The actual server OpenAPI was captured and compared with the evolving online reference. Isolated live tests cover native SSE, messages, successful execution, failed execution despite prompt acceptance, and native interruption.

## Publication

Prepared on `feat/opencode-v2-integration`. The requested push destination is the user's fork, `https://github.com/derekkddj/CodeCome`, with the PR targeting `pruiz/CodeCome`. Publication requires authenticated GitHub tooling; no PR is claimed until push and PR creation succeed.

## Safety and limitations

No real LLM provider is used by the live smoke tests. The tests isolate their server/config/data state and clean up only their own processes. No existing audit was reset or executed for this migration.

V2.5.1 is the verified baseline; current online docs are not assumed to match every 2.X release. Real-provider reasoning, third-party plugins, and a complete Docker-backed vulnerability audit are outside the local fake-provider smoke test.

## Deployment note

Control planes that copy CodeCome tools into per-audit workspaces must refresh those copies or create a new workspace after upgrading. A scan-state reset alone may retain old integration code.
