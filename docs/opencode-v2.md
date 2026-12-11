# OpenCode V2 integration

## Supported and tested version

This integration uses the OpenCode **V2 server API**. Its tested baseline is **v2.5.1**. The version gate rejects V1, older V2 releases, unrecognized version output, and other major versions. Newer V2 versions emit an unverified-compatibility warning; passing the version gate is not proof that their contracts are unchanged.

The current OpenCode website describes a moving API. In particular, its newer model-reference shape differs from v2.5.1. Use the installed server's `/openapi.json`, not an assumed generic “2.X” contract, when extending this integration.

Sources:
- [V1 to V2 migration](https://opencode.ai/docs/migrate-v1)
- [Plugin migration](https://opencode.ai/docs/build/plugins/migrate-v1)
- [API reference](https://opencode.ai/docs/build/api)
- The installed v2.5.1 server's `/openapi.json` and live loopback tests.

## Changed contracts

| Operation | V2.5.1 contract |
| --- | --- |
| Readiness | `GET /api/info` returns server identity JSON, including `version` and `pid`. |
| Create session | `POST /api/session`; explicit `location: {directory}`; response `{data: Session.Info}`. |
| Model selection | `Model.Ref` is `{providerID, id, variant?}`. Agent/model switches use separate session-scoped endpoints. |
| Submit prompt | `POST /api/session/{sessionID}/prompt` with `text` and a stable message ID; response is an inbox acknowledgement, **not an assistant result**. |
| Active status | `GET /api/session/active` returns `{data: activeSessionMap}`; an absent session is idle. |
| Reconcile messages | `GET /api/session/{sessionID}/message`; native message objects and cursor pagination. |
| Stream events | `GET /api/event`; native event `data` and execution/step/text/reasoning/tool events. The stream is volatile, so reconnect requires snapshot reconciliation. |
| Reply to permission | Session-scoped permission endpoint with `{decision: "reject", ...}`. |

Native CodeCome model overrides remain `CODECOME_MODEL`, `CODECOME_MODEL_VARIANT`, and `CODECOME_THINKING`. Their precedence relative to CLI arguments and `codecome.yml` is unchanged. Native model discovery now uses public read-only metadata instead of private SQL or throwaway model prompts.

The retained websearch plugin is pinned to **opencode-websearch@0.7.1**, whose actual package uses V2 `Plugin.define()` and native websearch transformation. This is static compatibility verification, not a live model-backed search test. No dedicated V2 `codesearch` equivalent has been verified; an old permission entry alone does not provide that tool. Use local grep/glob/read for source inspection and validate a dedicated integration separately if indexed external code search is required.

The old status-forwarder plugin is retired outside the auto-discovery directory at `.project/legacy/status-forwarder.ts`. The runner consumes native events directly; recreating V1 stdout forwarding would mix duplicate/synthetic events into the stream. Existing supported V1 configuration and agent definitions need not all be rewritten; V1 plugin implementations are a separate breaking change.

## Verification

Install development requirements in the local virtual environment, then run:

```bash
make tests
make check
make frontmatter
```

Focused live transport verification:

```bash
.venv/bin/python3 -m pytest -q tests/test_opencode_v2_live.py --basetemp=tmp/pytest-v2-live
```

The live tests require an installed OpenCode V2 binary. They verify successful, failed, and interrupted executions; successful/failed execution events are observed directly on native SSE. They start a private server, use isolated state/config directories and a loopback-only fake model provider, and shut down only their own processes. Project discovery is disabled and checked with an ancestor-config sentinel; policies deny other providers, tools, MCP, skills, plugins, and search. Local HTTP probes bypass proxies. These are configuration/policy isolation checks, not a general operating-system network sandbox. It does not invoke a real provider or modify an audit's source/results. If OpenCode is absent or is not V2, that test explicitly skips; a skip is not live verification.

Deterministic event tests cover normalization and recovery independently of network/model timing. The mock parity harness compares the CLI and HTTP paths using local scripted model responses and bounded execution time.

## Deployment and limitations

This change belongs to the original CodeCome project. CodeComeWEB copies CLI files into audit workspaces at creation time; its current Reset action does not refresh those copied tools. Updating this checkout alone therefore does not upgrade an already-created audit workspace. Refresh that workspace through the control plane's supported mechanism or create a new audit after deploying the updated checkout.

No guarantee is made for an untested provider, third-party plugin, or newer V2 minor release. The live fake-provider smoke test proves transport and execution contracts, not a full vulnerability audit, provider-specific reasoning, Docker sandbox behavior, or production findings quality.

## License

GPL-3.0-or-later OR AGPL-3.0-or-later. See `LICENSE` and `AGPL-LICENSE`.
