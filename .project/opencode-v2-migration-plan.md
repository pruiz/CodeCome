# OpenCode V2 integration migration

## Status

Approved by the user for V2-only migration. Implementation and reviewer corrections complete. Final release validation: 1,070 tests passed in 52.02 seconds without warnings; frontmatter, phase-artifact, workspace, syntax, and diff checks pass. Commit is prepared for the user's fork; publication is authentication-dependent.

## Problem and verified evidence

The installed binary is OpenCode v2.5.1. The existing CodeCome runner sends uppercase log levels and uses V1 server contracts. A diagnostic private server returned HTML for /global/health, /session/status, and /session, while /api/info returned valid server identity JSON. The log-level normalization fix alone therefore cannot restore phase execution.

Sources of truth:
- https://opencode.ai/docs/migrate-v1
- https://opencode.ai/docs/build/api
- https://opencode.ai/docs/openapi.json
- The installed binary's /openapi.json and observed HTTP/SSE behavior.

The installed v2.5.1 server's /openapi.json was captured locally at tmp/opencode-v2-openapi.json (171 paths). Published online docs have evolved: for example, their model representation differs from this installed server. Implementation must use the installed schema and live observations, not assume the current website matches every 2.X release.

Installed V2 contracts verified so far:
- GET /api/info returns server identity rather than {healthy: true}.
- POST /api/session accepts a model reference object {id, providerID, variant?} and location {directory}, returning {data: Session.Info}.
- POST /api/session/{sessionID}/prompt accepts text and returns an inbox acknowledgement, not the assistant reply.
- GET /api/session/active returns {data: active-session map}; absent sessions are idle.
- GET /api/session/{sessionID}/message is paginated.
- GET /api/event is a volatile native event stream with session.execution, step, text, reasoning, and tool events.
- Permission replies use a session-scoped endpoint and {decision: ...}.

## Scope

Migrate the original CodeCome integration to V2, including native phase execution, recovery/resume, interactive chat, model discovery, permissions and blocking questions where applicable, rendering adapters, and mock parity infrastructure. Preserve CodeCome environment model/variant/thinking overrides and phase completion gates.

Do not modify audited src/, reset the existing audit, change real-provider credentials/configuration, or downgrade the shared OpenCode installation. The repository's local `test/mockmodel` provider definition is migrated to the verified V2 package/settings shape because the old `type: openai` route fails on v2.5.1. No real provider configuration is changed. Do not claim compatibility with untested V2 minor versions. Existing audit workspace copies are outside the PR scope.

## Implementation sequence

1. Inventory every V1 endpoint, response and event assumption and its existing tests.
2. Capture installed-server contracts and native event fixtures. Use an isolated temporary workspace/server and a deterministic local fake model provider for model-consuming tests; no real provider credentials or chargeable model requests.
3. Keep explicit V2 HTTP helpers under tools/codecome/session.py and native normalization under tools/events/v2.py; server lifecycle stays under tools/opencode. Avoid unnecessary abstraction and ad hoc endpoint replacements.
4. Migrate server readiness, session creation, prompt acknowledgements, status, paginated messages, model discovery, and permission/form replies.
5. Adapt native V2 events to existing internal rendering/phase/chat semantics. Test text/reasoning/tool execution, tokens, errors, completion, interruption, reconnect/recovery and subagent filtering. Keep event-loop ownership under tools/events.
6. Update the mock parity infrastructure to exercise V2 wire contracts, not synthetic V1-only success paths.
7. Update version checks and user-facing integration documentation to state the actually tested version range and migration requirements.
8. Run focused unit/contract tests, isolated live-server smoke tests and make tests; record any existing failures separately. Run make check, make frontmatter and syntax/diff checks before committing.
9. Review the final diff; prepare a feature branch and PR description with concrete evidence and limitations. Publish only if authenticated GitHub tooling is available.

## Acceptance criteria

- Server startup recognizes a live OpenCode V2 server and rejects HTML/non-JSON readiness responses with actionable diagnostics.
- Native runner and chat use verified request/response contracts and retain selected model/variant/agent/location.
- Prompt acceptance is not mistaken for successful agent completion.
- Successful, failed and interrupted executions reach correct terminal results; streamed and reconciled output are not duplicated or silently dropped.
- Permissions/questions and pagination are tested where used by CodeCome.
- Deterministic integration tests include an actual OpenCode V2 process and no external LLM calls.
- Existing test suite remains passing or pre-existing/environment-specific failures are documented explicitly.
- PR records commands, results, tested binary version and unsupported/unverified cases.

## Publication blocker

origin is https://github.com/pruiz/CodeCome. The GitHub CLI is not installed; neither GH_TOKEN nor GITHUB_TOKEN is configured, and no Git credential helper is configured. A noninteractive `git push --dry-run origin HEAD` fails because HTTPS credentials are unavailable. No issue, push, or PR has been published. Prepare the local branch and PR description, and publish only after the user provides authentication through their tooling (not by sharing secrets in chat).
