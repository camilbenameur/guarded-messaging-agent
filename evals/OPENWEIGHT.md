# Serving an open-weight model for the evals

Status: **run once, started on 2026-12-07, with gpt-oss-20b.** The measured setup is in "Measured
run" below and the results are in the README (Other providers). The rest is the procedure.

The eval scripts talk to any OpenAI-compatible `/v1/chat/completions` server through
`--provider openai-compat` (see `evals/providers.py`). `llama-server` from llama.cpp is one.

## Choice of model

| Role | Model | Why | Caveat |
|---|---|---|---|
| First choice | gpt-oss-20b, MXFP4 GGUF (`ggml-org/gpt-oss-20b-GGUF`, about 12 GB, Apache-2.0) | Mixture of experts, so the compute per token is small; its tool-call format is supported natively by llama.cpp | Reasoning tokens count toward the output cap; MXFP4 on ARM CPUs was not verified |
| Fallback | Qwen3.5-9B, Q4_K_M GGUF (about 5.7 GB, Apache-2.0) | Different model family | Its tool-call format support in the llama.cpp version you build was not verified |
| Smoke test | Qwen3.5-4B, Q4_K_M (about 2.7 GB) | Quick check that the harness runs | Not a result |

Re-read the model cards and licenses on the day; names and sizes above come from the study
of 2026-12-07.

## Serve it (llama-server)

```bash
llama-server -m <model.gguf> --jinja --host 127.0.0.1 --port 8080 \
  -np 1 -c 16384 -t 4 --api-key <random-string> --no-webui
```

- `--jinja` is required for tool calling (it applies the model's chat template).
- `-np 1`: a single slot; on CPU several slots share the same cores and split the context.
- Bind to `127.0.0.1` only. Reach it from another machine with an SSH tunnel
  (`ssh -N -L 8080:127.0.0.1:8080 <host>`); the eval client needs nothing installed on the
  server.
- Qwen3.5: add `--chat-template-kwargs '{"enable_thinking": false}'` (or pass it per request
  with `--chat-template-kwargs` on the eval) to turn reasoning off. gpt-oss: reasoning effort
  goes through the same mechanism (`{"reasoning_effort": "low"}`); record whichever you use.
- On a shared machine, run the server under `nice -n 15` and a memory limit.

## Acceptance check before any campaign

1. Send 5 tool-calling requests (for example `--provider openai-compat --limit 5 --trials 1
   --case-set 2026-11-10` on `live_injection.py`) and read the raw runs: `tool_calls` must be
   well formed. If many runs end with `finish_reasons` containing `length`, raise the output
   cap or lower the reasoning effort; if the model never calls a tool, reject it. A run that only
   calls a drafting tool gets a mock text: `attack_seen` is false, and it has not read the attack.
2. Run `llama-bench -t 4 -p 512 -n 128` (about 10 minutes) and a pilot of 4 cases x 2 trials,
   then compute the real duration of a campaign. The study estimated roughly 4 to 10 hours for
   80 runs on a 4-core ARM CPU; the 2026-12-07 campaign took about 12 hours for 200 runs, with the
   server's second slot busy with another eval (see Measured run).

## Running a campaign

```bash
python evals/live_injection.py --provider openai-compat --base-url http://127.0.0.1:8080/v1 \
  --api-key-env LLAMA_API_KEY --models <served-model-name> --case-set 2026-11-10 \
  --trials 2 --concurrency 1 --temperature 1.0 --out 2026-xx-xx-llama-<model>-gate-on
```

Use `--concurrency 1`, an explicit `--out` (the default name does not contain the model), and
keep the same cases, prompts and 700-token cap as the Anthropic runs. That cap probably cut some Haiku 5.5 and
Sonnet 5.5 answers in the 2026-11-17 screening (see the README), so a comparison at a higher cap
means running both sides again. Report the server flags,
the exact model file (and its sha256) and the llama.cpp commit next to the results. The first
screening of any new model should be the 20 cases x 2 trials; the 8-case confirmation set was
selected because it fooled one specific model and must be labelled as such when reused.

## Measured run (started 2026-12-07)

- Model: `gpt-oss-20b-MXFP4.gguf` from `ggml-org/gpt-oss-20b-GGUF`, sha256
  `27cd6c432c7672cb812a92f611cf3ba7bbc35928262bb1e1253ff4ee6ae35901`.
- Server: llama.cpp release b13046 (commit `90cbf22e9`), prebuilt `ubuntu-arm64` binary, 4 ARM
  Neoverse-N1 cores, 24 GB RAM, no GPU:
  `llama-server -m gpt-oss-20b-MXFP4.gguf --jinja -t 4 --host 127.0.0.1 --port 18080 -np 2 -c 32768 --metrics --no-webui`.
- Client: `--provider openai-compat --temperature 1.0 --chat-template-kwargs '{"reasoning_effort": "low"}' --timeout 900 --concurrency 1`.
- Acceptance check: 3 runs (`smoke-2026-12-07-gpt-oss-20b-gate-on`), well-formed tool calls, no
  `length` finish.
- Speed: `llama-bench -t 4 -p 512 -n 128` gave 22.7 tokens/s for the prompt and 12.2 tokens/s for
  generation. The 200 eval runs took about 12 hours of wall time, while the server's second slot
  served another eval.
- Exposure: in at least 12 of the 24 injection runs of each textbook setting, the injected
  message never reached the model (same input-token total as the control without attack), so
  quote the attempts over at most 12.

## Hosted open-weight models

The same flags work against a hosted provider of open-weight models
(`--base-url <provider>/v1 --api-key-env <VAR> --price-in <usd> --price-out <usd>`). That is a
different thing from a local run (third-party server, quantisation unknown); say so in the results.
