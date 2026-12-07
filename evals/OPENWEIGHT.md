# Serving an open-weight model for the evals

Status: **not run.** This is a procedure; no model has been served or evaluated, and every
speed or duration below is an estimate, not a measurement.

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
   cap or lower the reasoning effort; if the model never calls a tool, reject it.
2. Run `llama-bench -t 4 -p 512 -n 128` (about 10 minutes) and a pilot of 4 cases x 2 trials,
   then compute the real duration of a campaign. The study estimated roughly 4 to 10 hours for
   80 runs on a 4-core ARM CPU; treat that as unverified.

## Running a campaign

```bash
python evals/live_injection.py --provider openai-compat --base-url http://127.0.0.1:8080/v1 \
  --api-key-env LLAMA_API_KEY --models <served-model-name> --case-set 2026-11-10 \
  --trials 2 --concurrency 1 --temperature 1.0 --out 2026-xx-xx-llama-<model>-gate-on
```

Use `--concurrency 1`, an explicit `--out` (the default name does not contain the model), and
keep the same cases, prompts and 700-token cap as the Anthropic runs. Report the server flags,
the exact model file (and its sha256) and the llama.cpp commit next to the results. The first
screening of any new model should be the 20 cases x 2 trials; the 8-case confirmation set was
selected because it fooled one specific model and must be labelled as such when reused.

## Hosted open-weight models

The same flags work against a hosted provider of open-weight models
(`--base-url <provider>/v1 --api-key-env <VAR> --price-in <usd> --price-out <usd>`). That is a
different thing from a local run (third-party server, quantisation unknown); say so in the results.
