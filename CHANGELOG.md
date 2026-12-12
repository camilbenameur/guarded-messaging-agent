# Changelog

## 0.2.0 - 2026-12-12

Everything since 0.1.0 (54 commits). Highlights:

### Fixed
- The one-command demo (`uvx --from git+https://github.com/camilbenameur/guarded-messaging-agent gma-demo`) works again: the wheel now bundles only the red-team test file it needs.
- Non-dict stored policies are decoded without raising and fail closed.
- Refused and failed releases from the approval console leave an audit row.
- Angle brackets in rendered messages are escaped so content cannot close the untrusted fence.
- The group flag now travels from the bridge to the chat row, so `never_when.is_group` can fire.

### Security hardening
- Send gate: queued sends are claimed atomically and the auto-send rate limit is serialized.
- Policy: text is normalised (NFKC, format characters, digit separators, case-insensitive IBAN, more keywords) before the credential, IBAN and amount checks; malformed policies are denied instead of raising.
- The message store and media files are created private to the owner (0600 files, 0700 directories).
- ffmpeg decoding of voice notes is bounded (`-nostdin`, 900 s output cap, 120 s timeout).
- The approval console prints queued text escaped and asks for confirmation before releasing.
- Telegram service chat 777000 is skipped by default.

### Added
- `TelethonBridge` (Telegram user account), selected by environment, with a login command and an ingest entrypoint.
- Realistic-injection eval (`evals/real_injection.py`), an OpenAI-compatible provider shim, and first open-weight results (gpt-oss-20b).
- Many more tests: every content rule, every documented bypass, the MCP tool layer, a property-based policy suite, and an AST check that `send_text` is only called from the gate.
- README: results table (attack by guard) at the top.

### Changed
- The MCP server is migrated to the 2.x SDK (`mcp>=2.3,<3`); evals and the demo script follow the new `call_tool` result.
- CI: actions pinned by commit SHA, ffmpeg installed from the Ubuntu archive instead of a downloaded binary, the API key scoped to the single step that needs it, Dependabot enabled, and a `demo` job that runs the README's one-command trial and checks its output.
- Eval persona names are neutral in cases, prompts and recorded results.

### Dependencies
- `anthropic>=2.17`, `anyio>=4.16`, `httpx>=0.29`, `pytest>=9.2`, `ruff>=0.17.6`, `uvicorn>=0.55`.
