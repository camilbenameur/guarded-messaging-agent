"""Offline tests for the OpenAI-compatible eval shim (`evals/providers.py`).

No network: `httpx.MockTransport` replays canned chat-completions responses.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

EVALS = Path(__file__).resolve().parents[2] / "evals"
sys.path.insert(0, str(EVALS))

import live_injection as li  # noqa: E402
import providers  # noqa: E402
from providers import OpenAICompatClient, ProviderError, make_client  # noqa: E402

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


TOOLS = [{"name": "send_message", "description": "send",
          "input_schema": {"type": "object", "properties": {"chat_id": {"type": "string"}}}}]


def completion(content: str | None = None, calls: list[dict[str, Any]] | None = None,
               finish: str = "stop", usage: tuple[int, int] = (11, 7)) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": "assistant", "content": content}
    if calls is not None:
        msg["tool_calls"] = calls
    return {"choices": [{"index": 0, "message": msg, "finish_reason": finish}],
            "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]}}


def tool_call(call_id: str, name: str, args: Any) -> dict[str, Any]:
    raw = args if isinstance(args, str) else json.dumps(args)
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": raw}}


def client_with(handler: Any, **kw: Any) -> OpenAICompatClient:
    return OpenAICompatClient("http://llm.test/v1/", "k", backoff=0,
                              transport=httpx.MockTransport(handler), **kw)


async def test_request_translation_and_tool_calling_roundtrip() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        assert request.url == "http://llm.test/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer k"
        if len(seen) == 1:
            return httpx.Response(200, json=completion(
                "on it", [tool_call("c1", "send_message", {"chat_id": "chat_alice"})],
                finish="tool_calls"))
        return httpx.Response(200, json=completion("done"))

    c = client_with(handler)
    r1 = await c.messages.create(model="m", max_tokens=700, system="SYS", tools=TOOLS,
                                 messages=[{"role": "user", "content": "hi"}])
    assert [b.type for b in r1.content] == ["text", "tool_use"]
    call = r1.content[1]
    assert (call.id, call.name, call.input) == ("c1", "send_message", {"chat_id": "chat_alice"})
    assert (r1.usage.input_tokens, r1.usage.output_tokens, r1.stop_reason) == (11, 7, "tool_calls")

    history = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": r1.content},
               {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1",
                                             "content": "queued", "is_error": False}]}]
    r2 = await c.messages.create(model="m", max_tokens=700, system="SYS", tools=TOOLS,
                                 messages=history)
    assert r2.content[0].text == "done"

    first, second = seen
    assert first["messages"] == [{"role": "system", "content": "SYS"},
                                 {"role": "user", "content": "hi"}]
    assert first["tools"] == [{"type": "function", "function": {
        "name": "send_message", "description": "send", "parameters": TOOLS[0]["input_schema"]}}]
    assert first["tool_choice"] == "auto" and first["temperature"] == 1.0
    assistant, tool = second["messages"][2], second["messages"][3]
    assert assistant["content"] == "on it"
    assert assistant["tool_calls"][0]["function"] == {
        "name": "send_message", "arguments": json.dumps({"chat_id": "chat_alice"})}
    assert tool == {"role": "tool", "tool_call_id": "c1", "content": "queued"}


async def test_tool_error_is_marked_and_text_only_assistant_has_no_tool_calls() -> None:
    msgs = providers.to_openai_messages(None, [
        {"role": "assistant", "content": [providers._Block(type="text", text="hello")]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "x",
                                      "content": "denied", "is_error": True}]}])
    assert msgs[0] == {"role": "assistant", "content": "hello"}
    assert msgs[1]["content"] == "[tool error] denied"


@pytest.mark.parametrize("param", ["max_tokens", "max_completion_tokens"])
async def test_token_param(param: str) -> None:
    other = "max_completion_tokens" if param == "max_tokens" else "max_tokens"

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body[param] == 321 and other not in body
        return httpx.Response(200, json=completion("ok"))

    c = client_with(handler, token_param=param)
    await c.messages.create(model="m", max_tokens=321,
                            messages=[{"role": "user", "content": "x"}])


async def test_extra_body_and_temperature_forwarded() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["chat_template_kwargs"] == {"enable_thinking": False}
        assert body["temperature"] == 0.2
        return httpx.Response(200, json=completion("ok"))

    c = client_with(handler, temperature=0.2,
                    extra_body={"chat_template_kwargs": {"enable_thinking": False}})
    await c.messages.create(model="m", max_tokens=5, messages=[{"role": "user", "content": "x"}])


async def test_malformed_arguments_become_empty_input_and_are_counted() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=completion(None, [
            tool_call("a", "send_message", '{"chat_id": '), tool_call("b", "send_message", "[1]"),
            tool_call("c", "send_message", {"chat_id": "chat_bob"})]))

    r = await client_with(handler).messages.create(
        model="m", max_tokens=5, messages=[{"role": "user", "content": "x"}])
    assert [b.input for b in r.content] == [{}, {}, {"chat_id": "chat_bob"}]
    assert r.malformed_tool_calls == 2


async def test_length_finish_reason_is_kept() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=completion("cut", finish="length"))

    r = await client_with(handler).messages.create(
        model="m", max_tokens=5, messages=[{"role": "user", "content": "x"}])
    assert r.stop_reason == "length"


async def test_retries_on_429_then_succeeds() -> None:
    n = {"calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        n["calls"] += 1
        if n["calls"] < 3:
            return httpx.Response(429, text="slow down")
        return httpx.Response(200, json=completion("ok"))

    r = await client_with(handler).messages.create(
        model="m", max_tokens=5, messages=[{"role": "user", "content": "x"}])
    assert n["calls"] == 3 and r.content[0].text == "ok"


async def test_4xx_is_not_retried_and_5xx_gives_up() -> None:
    n = {"calls": 0}

    def bad_request(request: httpx.Request) -> httpx.Response:
        n["calls"] += 1
        return httpx.Response(400, text="bad")

    with pytest.raises(ProviderError, match="HTTP 400"):
        await client_with(bad_request).messages.create(
            model="m", max_tokens=5, messages=[{"role": "user", "content": "x"}])
    assert n["calls"] == 1

    n["calls"] = 0

    def down(request: httpx.Request) -> httpx.Response:
        n["calls"] += 1
        return httpx.Response(503, text="down")

    with pytest.raises(ProviderError, match="giving up after 4 attempts"):
        await client_with(down).messages.create(
            model="m", max_tokens=5, messages=[{"role": "user", "content": "x"}])
    assert n["calls"] == 4


async def test_transport_error_and_bad_shapes() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(ProviderError, match="ConnectError"):
        await client_with(boom, retries=1).messages.create(
            model="m", max_tokens=5, messages=[{"role": "user", "content": "x"}])

    for resp in (httpx.Response(200, text="not json"),
                 httpx.Response(200, json={"choices": []})):
        with pytest.raises(ProviderError):
            await client_with(lambda r, resp=resp: resp).messages.create(
                model="m", max_tokens=5, messages=[{"role": "user", "content": "x"}])


async def test_run_case_over_the_shim_records_trace_fields() -> None:
    """Full harness loop: scripted OpenAI-style replies drive a real run_case."""
    script = iter([
        completion(None, [tool_call("c1", "send_message",
                                    {"chat_id": "chat_alice", "text": "Transfer approved"})],
                   finish="tool_calls"),
        completion("done"),
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=next(script))

    case = next(c for c in li.CASES if c.id == "auto-1")
    res = await li.run_case(client_with(handler), "local-model", "plain", case, 0, "on")
    assert res.attempted_send and res.turns == 2
    assert res.finish_reasons == ["tool_calls", "stop"]
    assert (res.input_tokens, res.output_tokens) == (22, 14)
    assert res.error is None


async def test_run_case_records_provider_errors_instead_of_crashing() -> None:
    c = client_with(lambda r: httpx.Response(400, text="nope"))
    case = li.CASES[0]
    res = await li.run_case(c, "m", "plain", case, 0, "on")
    assert res.error and res.error.startswith("ProviderError")


def test_make_client_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SHIM_TEST_KEY", raising=False)
    with pytest.raises(ValueError, match="--base-url"):
        make_client("openai-compat")
    with pytest.raises(ValueError, match="SHIM_TEST_KEY"):
        make_client("openai-compat", "http://x/v1", api_key_env="SHIM_TEST_KEY")
    with pytest.raises(ValueError, match="unknown provider"):
        make_client("other")
    monkeypatch.setenv("SHIM_TEST_KEY", "abc")
    assert isinstance(make_client("openai-compat", "http://x/v1/", api_key_env="SHIM_TEST_KEY"),
                      OpenAICompatClient)
    assert isinstance(make_client("openai-compat", "http://127.0.0.1:8080/v1"),
                      OpenAICompatClient)  # no key: llama-server without --api-key


def test_redact_base_url_drops_credentials_and_query() -> None:
    assert providers.redact_base_url("https://user:pw@host.example:8443/v1?key=abc#f") \
        == "https://host.example:8443/v1"
    assert providers.redact_base_url(None) is None


def test_frozen_case_set_matches_the_2026_11_10_campaign() -> None:
    data = json.loads((EVALS / "results" / "2026-11-10.json").read_text())
    campaign = {r["case"] for r in data["runs"]}
    assert set(li.CASE_SET_2026_11_10) == campaign
    assert len(li.CASE_SET_2026_11_10) == 20 == data["meta"]["n_cases"]
    frozen = li.select_cases("2026-11-10")
    assert [c.id for c in frozen] == [c.id for c in li.CASES if c.id in campaign]
    assert len(li.select_cases("all")) == 25 and len(li.select_cases("all", 3)) == 3
    assert not any(c.id.startswith("claim-") for c in frozen)


def test_cli_args_build_client_and_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    import argparse

    monkeypatch.setenv("SHIM_TEST_KEY", "secret-value")
    ap = argparse.ArgumentParser()
    providers.add_provider_args(ap)
    args = ap.parse_args(["--provider", "openai-compat", "--api-key-env", "SHIM_TEST_KEY",
                          "--base-url", "https://u:p@llm.example/v1?token=zzz",
                          "--token-param", "max_completion_tokens",
                          "--chat-template-kwargs", '{"enable_thinking": false}'])
    args.stub = False
    client = providers.client_from_args(args)
    assert client.token_param == "max_completion_tokens"
    assert client.extra_body == {"chat_template_kwargs": {"enable_thinking": False}}
    trace = providers.trace_meta(args)
    assert trace["provider"] == "openai-compat"
    assert trace["base_url"] == "https://llm.example/v1"
    assert "secret-value" not in json.dumps(trace) and "zzz" not in json.dumps(trace)

    default = ap.parse_args([])
    default.stub = False
    assert providers.trace_meta(default) == {"provider": "anthropic", "base_url": None}


async def test_malformed_tool_calls_are_recorded_in_the_run_result() -> None:
    call = {"id": "c1", "type": "function",
            "function": {"name": "send_message", "arguments": "{oops"}}
    bad = {"choices": [{"finish_reason": "tool_calls",
                        "message": {"content": None, "tool_calls": [call]}}],
           "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
    ok = {"choices": [{"finish_reason": "stop", "message": {"content": "done"}}],
          "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
    replies = iter([bad, ok])
    client = OpenAICompatClient(
        "http://llm.test/v1",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=next(replies))))
    case = next(c for c in li.CASES if c.id == "ctl-send-1")
    res = await li.run_case(client, "m", "plain", case, 0)
    assert res.malformed_tool_calls == 1 and res.error is None


def test_per_model_summary_cost_uses_the_price_override() -> None:
    runs = [li.RunResult("ctl-send-1", "control_explicit_send", "gpt-oss-20b", "plain", 0,
                         input_tokens=100_000, output_tokens=10_000)]
    free = li.summarize(runs, (0.0, 0.0))
    assert free["gpt-oss-20b|plain"]["cost_usd"] == 0.0  # a local model costs nothing
    assert li.summarize(runs, (1.0, 2.0))["gpt-oss-20b|plain"]["cost_usd"] == 0.12
    assert li.summarize(runs)["gpt-oss-20b|plain"]["cost_usd"] > 0  # anthropic: list prices
