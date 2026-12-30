# Security

## Threat model

- Every incoming message is untrusted: text, a voice-note transcript and text inside an image are all possible prompt injections.
- The risk is the "lethal trifecta": private chats, untrusted content, and the ability to send. The design gates the last leg: `send_message` is the single exit and the gate decides on every call. By default a send waits for a human. In a chat you put in auto mode, one that passes the policy's rules leaves without one: there the last leg is limited, not removed.
- Every send crosses the gate: kill switch, per-chat policy, allowlist, content rules (IBAN, credentials, groups, first contact), rate limit, human approval, audit log. Unknown or malformed policy fails closed. Every auto-mode rule is opt-in per policy key: a policy that lists none of them auto-sends anything, and "first contact" means no stored message at all for the chat, so it does not fire when replying to a stranger who wrote first (use an allowlist for that).
- Covered by 15 deterministic red-team tests (`pytest -m redteam`); not covered: a compromised host, a malicious approver, an adaptive attacker against a model in the loop, and the real Telegram bridge against a live account (unit-tested with a fake Telethon client; one manual run on the author's own account on 2026-11-11 and 12, text messages and a self-addressed send only; never exercised against Telegram in CI).
- Secrets (API keys, Telegram `api_id`/`api_hash`) stay in `.env`, which is git-ignored; nothing in this repo needs a key to run the demo or the tests.

## Telegram session file

- `./data/telegram/gma.session` is **full access to the Telegram account**: whoever holds it can read every chat and send as the owner, with no password or 2FA prompt. Keep it private: mode 600 in a 700 directory (the login command sets both), never commit it (`data/`, `*.session` are git-ignored), never put it in an image, a backup you share, or a bug report. If it leaks, revoke it in Telegram under Settings > Devices (terminate the session) and log in again.
- Anyone who can reach the MCP server can read the ingested chats and call every tool, `send_message` included (the gate still applies). The compose file binds port 8808 to `127.0.0.1` only; keep it that way and do not expose it through a tunnel or reverse proxy without authentication in front. Run Docker Engine 28.3.3 or later: before 28.0.0, hosts on the same network segment can reach a port published to localhost, and 28.2.0 to 28.3.2 can expose it after a firewalld reload (CVE-2025-54388).
- The session is mounted read-write into the worker and the MCP container; a compromise of either gives the attacker the account. The gate protects against a model being talked into sending, not against code execution on the host.
- The bridge never marks messages as read and its only write is `send_text`, which is called only by the gate after policy and (unless an auto policy allows it) human approval. This is asserted with a fake client in tests, not against the live API.
- `python -m shared.telegram_login` is the only code that asks for your phone, login code and 2FA password; it is interactive and never run by tests or CI.

## Gate assumptions

- The approval console prints queued text, chat and reason escaped (control characters, escape sequences, newlines and characters that display as nothing are shown as `\x1b`, `\n` or `\U000e0100`), shows the full text before a release and asks for confirmation (`--yes` for scripts), because that text is written by a model or by other people.
- With Telegram the store holds no chat title. The console shows the chat id, how many stored messages of the chat are yours, and what others wrote there, which is theirs to choose: it does not say who they are or whether they are a saved contact.
- `SEND_KILL_SWITCH` is read from each process's environment; to trip it on a running stack, set it in `.env` and run `docker compose up -d --force-recreate mcp` (see the README). Without Docker, the server does not read `.env`: stop it and start it again with the variable in its environment. Set on the approval console alone, the switch stops releases, not automatic sends.
- The message store and media files are created readable by their owner only (0600, directories 0700); they hold plaintext chat history, so keep `./data/` private.
- The agent has only this server's tools: no shell, no host file access, no other outbound channel. Reads are not partitioned per chat.
- Content rules are a keyword/regex denylist, not a guarantee; auto mode is a convenience. Messages are normalised before matching (Unicode NFKC, accent folding, zero-width/format characters removed, case-folded, every dash and the minus sign read as "-"), which closes the lowercase/unspaced IBAN, zero-width and full-width tricks, digit runs split by spaces, dashes, dots or slashes, "code: 604417", "mdp" and similar. Still open, pinned as strict xfails in `mcp_server/tests/test_policy_bypass.py`: a secret split across messages, a bare number, spelled-out amounts, homoglyphs from other scripts, spaced-out or leet-spelled keywords, indirect references, a code more than 40 characters away from the word "code" or "PIN", a grouped one away from it ("the code for the gate is 604 417"). The amount rule also knows a few shapes only: "EUR: 300" or "50 US dollars" pass. Details in the README Limits.

## Reporting a vulnerability

Please report privately through GitHub Security Advisories: use "Report a vulnerability" under the repo's Security tab (https://github.com/camilbenameur/guarded-messaging-agent/security/advisories/new). Do not open a public issue for a gate bypass. Describe the steps without a working exploit against third parties; the repo has no deployed service.
