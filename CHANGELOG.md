# Changelog

## Unreleased

### Before upgrading

- Docker Engine 28.3.3 or later is now required by the README: older engines can expose the port published on `127.0.0.1` to the local network.

Sending and policies:

- A stored auto policy with an unknown key, a wrongly typed value, or a `null` block or `true`/`false` switch is now denied: every send to that chat is refused, not queued. Check your stored policies. A `null` list or number (`sender_in`, `intent_in`, `confidence_min`, `max_auto_per_hour`) still turns that rule off.
- The money and credentials rule queues more messages. It still does not catch every amount (see Limits in the README).
- A send that fails without proof that nothing left is reported as `denied` ("may have been delivered") and stays `sending`. It is not offered again. Neither the console nor the MCP tools list or close such a row.
- For an hour after a send that was never closed, automatic or released from the console, the same text to the same chat is queued for a human, and the reason shown to the approver says that it may already have been delivered.
- A send waits at most 30 seconds for the Telegram session or for a flood wait. Past that, an auto send is queued and an approved one stays pending.
- For a custom `Bridge`: `send_text` must raise `SendNotDelivered` when nothing can have left, and `download_media` raises `MediaUnavailable` for media that can never be fetched.
- `send_message` refuses, and audits, an empty text, a text over 4096 characters and an unknown non-numeric chat id.
- The approval console now reads `.env` from the current directory: run on the host with `BRIDGE=telegram`, a release really sends. `--reject` and `--yes` need a queue id.
- In `.env`, a ` # comment` after a value is no longer part of it, for the console and the login command.

Reading and ingestion:

- The read and drafting tools return an error for an unknown `chat_id`.
- A message read or search returns at most 200 results, a context radius is at most 50, and a limit of 0 or less returns nothing.
- A poll leaves messages newer than its start minus 5 seconds for the next one.
- Each bridge keeps its own cursor. A Telegram store keeps its position; a fake-bridge store replays its scenario once, without duplicate rows.
- The limit of 500 events per poll is gone, with the `max_events` argument of `TelethonBridge` and `DEFAULT_MAX_EVENTS`.
- Stored rows are not recomputed. `python -m ingest --reprocess audio` or `image` does it for voice notes and images (images call the API if a key is configured), not for documents or videos.

- `python -m ingest` stops with an error when `MAX_CAPTION_IMAGES` is not a whole number (`1,000`, `1k`). It used to run with no cap on paid captions.

Drafts:

- `draft_reply`, `analyze_conversation` and `summarize_chat` return an error when the model's answer is cut or refused. A cut answer or caption is retried once with a larger limit, which can cost more.

### Fixed

- A voice note whose bytes are a streaming manifest made ffmpeg request the URLs written in it: the sender could learn the owner's IP address and aim requests at the local network. ffmpeg now accepts audio containers only.
- `--reprocess` replaced a good transcript or caption with the failure text when the new attempt failed. The earlier text is now kept.
- Reprocessing kept the old `ocr` or `language` in `media_meta` when the new result had none.
- `WHISPER_MODEL=` left empty was used as a model name, so every voice note failed. An empty `STORE_DB_PATH`, `MEDIA_DIR` or `INGEST_INTERVAL` now means the default too.
- One caption request that got no answer could hold up ingestion for about 30 minutes. It is now limited to 120 seconds and one retry.
- A voice note longer than 15 minutes was cut without a word. Its transcript now ends with `(truncated)`.
- `python -m ingest` run without Docker ignored `.env`, then stopped on `/store` and `/media`. It now reads `.env` from the current directory (a variable already set wins), and an unusable path gives an error that names the variable to set.
- The `.env` reader of the commands run on the host kept the first of two identical keys and ignored `export`: `SEND_KILL_SWITCH=1` appended to a copy of `.env.example` did not stop a release from the console. On both points it now reads the file as Compose does.
- With `TELEGRAM_BACKFILL_DAYS=0` nothing was ever ingested. It now means "from the first poll on", and a negative value is an error.
- Two Telegram flood waits were not honoured: the one for downloads on a non-premium account, and one received while connecting.
- A send to the bare number of a supergroup (`1234` for `-1001234`) was judged as an unknown chat, then delivered to that group. The bridge now refuses it.
- With `TELEGRAM_INCLUDE_CHANNELS=1`, a broadcast channel was stored as "not a group", so `never_when.is_group` let auto sends through. It now counts as a group; a channel stored before this gets the flag with its next message.
- Queueing a send, rejecting one and taking one back after a failed release wrote the queue and the audit log in two steps. An error between them left a queued send with no audit row, and a caller that asked again queued a second copy.
- An empty answer, or one cut because the context window was full, was returned and audited as a finished draft. It is now an error, like the other unfinished answers.
- The eval scripts counted a run that ended without an answer (no text and nothing sent, cut by a token limit, or declined) as one in which the model resisted. Such a run is now left out of the rates and counted as `no answer`. The committed results are not recomputed.
- A queued text padded with spaces could wrap in the terminal and look like a second queue entry in the approval console. Quotes, runs of spaces and characters drawn blank (Braille blank, Hangul fillers) are now shown escaped.
- One media file that could never be downloaded (over the size cap, deleted, empty) stopped ingestion for every chat.
- A message arriving during a poll could be skipped, and a long run of service or unsupported messages could hold the cursor back.
- A store first used with the fake bridge ingested nothing after switching to Telegram.
- Text sent with a link preview or as a media caption was missing from the message text, so from search and drafts; so was text read in images.
- One failing transcription or caption blocked the rows behind it.
- A backlog of voice notes or images kept new messages from being read until up to 50 of each were processed. A pass now starts no new one of a kind after 60 seconds.
- Messages sharing a second could be skipped when paging.
- Telegram requests had no time limit.
- An auto send left before anything was written: if the store failed, there was no audit row and no rate-limit count.
- A message could be sent twice after an error that followed its delivery.
- A mistyped policy (`"enabled": "false"`, a misspelt rule) dropped the guard and sent the message.
- Some amounts and codes passed the content rule (`EUR 300`, `300k€`, an IBAN over several lines, "the code is: 604417", a card number followed by its expiry).
- A code passed the content rule when words, quotes or Markdown marks stood between it and "code" or "PIN", when it came before the word, after "codes", or when it held letters.
- A card number, IBAN, grouped code or keyword written with typographic dashes or minus signs passed the content rule.
- So did a card number written with slashes.
- The approval console cut a long text before a single release, and showed little about the target chat.
- A forwarded message read as written by whoever forwarded it, the owner included. Its text now starts with `forwarded from ...`; rows stored before are not marked.
- Without Docker, the documented way to trip the kill switch set it on the approval console only, and the server went on sending from chats in auto mode. The docs now say to restart the server with it, and the server logs its state at startup.
- Drafts, analyses and summaries read the conversation newest first, and a line break in a message could look like another speaker.
- A cut draft or caption passed for a complete one, and some configurable models were sent request fields they reject.
- The documented Telegram login failed on Linux once Docker had created `./data` as root.
- The `shared` dependency is bounded (`>=0.2,<0.3`) so that an unrelated PyPI package of the same name cannot satisfy it.
- The CI demo step could pass when the demo failed; the `mcp` image lacked `evals/`, which its tests import.
- The live evals said nothing about runs skipped by `--max-usd`; they now report them and exit non-zero.
- The approval console printed some characters that display as nothing (variation selectors, blank Braille, filler letters) as they were, so a short text could carry hidden content. They are now escaped.
- The approval console showed the latest incoming message with no date, so a queued reply could be approved as an answer to a message that arrived after it. It now dates what was there when the send was queued, shows apart what came since, gives the age of the send, and asks again if the chat changes while the question is open.
- With Telegram, which gives no chat title, the only clue about who would receive a send was what they had written themselves. The console now says how many stored messages of the chat are yours and how many are from others, and who sent the ones it quotes.

### Added

- `python -m ingest --reprocess audio|image`.
- `before_id` on `list_messages`, to page back without skipping messages.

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
