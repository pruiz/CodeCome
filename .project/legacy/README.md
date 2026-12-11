# Retired V1 integration files

`status-forwarder.ts` is retained here for historical reference only. It used the V1 plugin API and mixed synthetic status JSONL into server stdout. It is deliberately outside `.opencode/plugins/` so OpenCode V2 cannot auto-discover it.

The V2 runner consumes native HTTP SSE execution/status events directly. Do not copy this plugin back into the active plugin directory for V2.

## License

GPL-3.0-or-later OR AGPL-3.0-or-later. See the repository license files.
