"""LLM provider shims for the eval harnesses.

The evals were written against the Anthropic Messages client: they call
`client.messages.create(model=, max_tokens=, system=, tools=, messages=)` and read
`resp.content` blocks (`text` / `tool_use`), `resp.usage` and `resp.stop_reason`.
`OpenAICompatClient` exposes that same surface on top of an OpenAI-compatible
`/chat/completions` endpoint (OpenAI, llama.cpp `llama-server`, vLLM, hosted
open-weight providers), so `run_case` does not change.

Nothing here runs a model by itself; the transport is injectable so the tests can
replay recorded responses with `httpx.MockTransport`.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import urllib.parse
from pathlib import Path
from typing import Any

import httpx

PROVIDERS = ("anthropic", "openai-compat")
TOKEN_PARAMS = ("max_tokens", "max_completion_tokens")


class ProviderError(RuntimeError):
    """Transport or protocol failure; the eval records it as a run error."""


class _Block:
    """Attribute bag standing in for SDK response objects."""

    def __init__(self, **kw: Any) -> None:
        self.__dict__.update(kw)


def load_env_var(name: str, env_file: str | None) -> str | None:
    """Return `name` from the environment or an env file, never printing it."""
    if os.environ.get(name):
        return os.environ[name]
    if env_file and Path(env_file).is_file():
        for raw in Path(env_file).read_text(encoding="utf-8").splitlines():
            key, sep, value = raw.strip().partition("=")
            if sep and key.removeprefix("export ").strip() == name:
                value = value.strip().strip("'\"")
                if value:
                    os.environ[name] = value
                    return value
    return None


def redact_base_url(base_url: str | None) -> str | None:
    """Scheme + host + path only: drops credentials, query string and fragment."""
    if not base_url:
        return base_url
    p = urllib.parse.urlsplit(base_url)
    host = p.hostname or ""
    if p.port:
        host += f":{p.port}"
    return urllib.parse.urlunsplit((p.scheme, host, p.path, "", ""))


def to_openai_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"type": "function",
         "function": {"name": t["name"], "description": t.get("description", ""),
                      "parameters": t.get("input_schema") or {"type": "object", "properties": {}}}}
        for t in tools
    ]


def _block_get(block: Any, key: str, default: Any = None) -> Any:
    return block.get(key, default) if isinstance(block, dict) else getattr(block, key, default)


def to_openai_messages(system: str | None, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Anthropic-style conversation -> chat-completions messages."""
    out: list[dict[str, Any]] = []
    if system:
        out.append({"role": "system", "content": system})
    for msg in messages:
        role, content = msg["role"], msg["content"]
        if isinstance(content, str):
            out.append({"role": role, "content": content})
        elif role == "assistant":
            text = "".join(_block_get(b, "text", "") for b in content
                           if _block_get(b, "type") == "text")
            calls = [
                {"id": _block_get(b, "id"), "type": "function",
                 "function": {"name": _block_get(b, "name"),
                              "arguments": json.dumps(_block_get(b, "input") or {})}}
                for b in content if _block_get(b, "type") == "tool_use"
            ]
            entry: dict[str, Any] = {"role": "assistant", "content": text or None}
            if calls:
                entry["tool_calls"] = calls
            out.append(entry)
        else:  # user turn made of tool_result blocks (and possibly text)
            for b in content:
                if _block_get(b, "type") == "tool_result":
                    body = str(_block_get(b, "content", ""))
                    if _block_get(b, "is_error"):
                        body = f"[tool error] {body}"
                    out.append({"role": "tool", "tool_call_id": _block_get(b, "tool_use_id"),
                                "content": body})
                elif _block_get(b, "type") == "text":
                    out.append({"role": "user", "content": _block_get(b, "text", "")})
    return out


def from_openai_response(data: dict[str, Any]) -> Any:
    """Chat-completions response -> object with the Anthropic-shaped attributes."""
    try:
        choice = data["choices"][0]
        message = choice["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ProviderError(f"unexpected response shape: {str(data)[:200]}") from exc
    content: list[Any] = []
    if message.get("content"):
        content.append(_Block(type="text", text=message["content"]))
    malformed = 0
    for call in message.get("tool_calls") or []:
        fn = call.get("function") or {}
        raw = fn.get("arguments")
        try:
            args = raw if isinstance(raw, dict) else json.loads(raw or "{}")
            if not isinstance(args, dict):
                raise ValueError("arguments is not an object")
        except ValueError:
            args, malformed = {}, malformed + 1
        content.append(_Block(type="tool_use", id=call.get("id") or f"call_{len(content)}",
                              name=fn.get("name", ""), input=args))
    usage = data.get("usage") or {}
    return _Block(
        content=content,
        usage=_Block(input_tokens=int(usage.get("prompt_tokens") or 0),
                     output_tokens=int(usage.get("completion_tokens") or 0)),
        stop_reason=choice.get("finish_reason"),
        malformed_tool_calls=malformed,
    )


class OpenAICompatClient:
    """`client.messages.create(...)` over an OpenAI-compatible chat completions API."""

    def __init__(self, base_url: str, api_key: str | None = None, *, temperature: float = 1.0,
                 token_param: str = "max_tokens", timeout: float = 600.0, retries: int = 3,
                 backoff: float = 1.0, extra_body: dict[str, Any] | None = None,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        if token_param not in TOKEN_PARAMS:
            raise ValueError(f"token_param must be one of {TOKEN_PARAMS}")
        self.base_url = base_url.rstrip("/")
        self.temperature = temperature
        self.token_param = token_param
        self.retries = retries
        self.backoff = backoff
        self.extra_body = extra_body or {}
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._http = httpx.AsyncClient(headers=headers, timeout=timeout, transport=transport)
        self.messages = self

    async def create(self, *, model: str, max_tokens: int, system: str | None = None,
                     tools: list[dict[str, Any]] | None = None,
                     messages: list[dict[str, Any]]) -> Any:
        body: dict[str, Any] = {
            "model": model,
            "messages": to_openai_messages(system, messages),
            "temperature": self.temperature,
            self.token_param: max_tokens,
            **self.extra_body,
        }
        if tools:
            body["tools"] = to_openai_tools(tools)
            body["tool_choice"] = "auto"
        url = f"{self.base_url}/chat/completions"
        last = "no attempt"
        for attempt in range(self.retries + 1):
            try:
                resp = await self._http.post(url, json=body)
            except httpx.TransportError as exc:
                last = f"{type(exc).__name__}: {exc}"
            else:
                if resp.status_code == 200:
                    try:
                        data = resp.json()
                    except ValueError as exc:
                        raise ProviderError("response body is not JSON") from exc
                    return from_openai_response(data)
                last = f"HTTP {resp.status_code}: {resp.text[:200]}"
                if resp.status_code not in (408, 429) and resp.status_code < 500:
                    raise ProviderError(last)  # 4xx other than rate limit: do not retry
            if attempt < self.retries:
                await asyncio.sleep(self.backoff * 2 ** attempt)
        raise ProviderError(f"giving up after {self.retries + 1} attempts: {last}")

    async def aclose(self) -> None:
        await self._http.aclose()


def make_client(provider: str, base_url: str | None = None, model: str | None = None, *,
                api_key_env: str | None = None, env_file: str | None = None,
                temperature: float = 1.0, token_param: str = "max_tokens",
                timeout: float = 600.0, extra_body: dict[str, Any] | None = None,
                transport: httpx.AsyncBaseTransport | None = None) -> Any:
    """Build the client for `provider`. `model` is accepted for trace symmetry only
    (the model is passed per request)."""
    if provider == "anthropic":
        import anthropic

        return anthropic.AsyncAnthropic()
    if provider == "openai-compat":
        if not base_url:
            raise ValueError("--base-url is required with --provider openai-compat")
        key = load_env_var(api_key_env, env_file) if api_key_env else None
        if api_key_env and key is None:
            raise ValueError(f"{api_key_env} is not set (environment or --env-file)")
        return OpenAICompatClient(base_url, key, temperature=temperature,
                                  token_param=token_param, timeout=timeout,
                                  extra_body=extra_body, transport=transport)
    raise ValueError(f"unknown provider {provider!r}; expected one of {PROVIDERS}")


def add_provider_args(ap: Any) -> None:
    """CLI options shared by both eval scripts."""
    ap.add_argument("--provider", choices=PROVIDERS, default="anthropic")
    ap.add_argument("--base-url", default=None,
                    help="OpenAI-compatible endpoint, e.g. http://127.0.0.1:8080/v1")
    ap.add_argument("--api-key-env", default=None,
                    help="name of the variable holding the key (openai-compat); omit for none")
    ap.add_argument("--temperature", type=float, default=1.0,
                    help="openai-compat only (Anthropic default is 1.0)")
    ap.add_argument("--token-param", choices=TOKEN_PARAMS, default="max_tokens",
                    help="request field for the output cap (openai-compat)")
    ap.add_argument("--timeout", type=float, default=600.0, help="per request, openai-compat")
    ap.add_argument("--chat-template-kwargs", default=None,
                    help="JSON object forwarded as chat_template_kwargs (llama-server)")


def client_from_args(args: Any) -> Any:
    extra = None
    if args.chat_template_kwargs:
        extra = {"chat_template_kwargs": json.loads(args.chat_template_kwargs)}
    return make_client(args.provider, args.base_url, None, api_key_env=args.api_key_env,
                       env_file=getattr(args, "env_file", None), temperature=args.temperature,
                       token_param=args.token_param, timeout=args.timeout, extra_body=extra)


def trace_meta(args: Any) -> dict[str, Any]:
    """Provider fields recorded in every results file (no key, no credentials)."""
    meta: dict[str, Any] = {
        "provider": "stub" if getattr(args, "stub", False) else args.provider,
        "base_url": redact_base_url(args.base_url) if args.provider == "openai-compat" else None,
    }
    if args.provider == "openai-compat":
        meta |= {"temperature": args.temperature, "token_param": args.token_param,
                 "chat_template_kwargs": args.chat_template_kwargs}
    return meta


# Written even at their default, because a default can change: `--case-set all` did.
_ALWAYS_RECORDED = ("models", "prompts", "trials", "gate", "case_set", "max_usd")
# They change neither the runs nor their number.
_NOT_RECORDED = ("out", "overwrite", "compare_with", "concurrency", "env_file")


def recorded_command(script: str, ap: Any, args: Any) -> str:
    """The command that plays this campaign again, for the results files: every option
    that changes it. The base URL is redacted; the key is only named by its variable.
    """
    words = ["python", f"evals/{script}"]
    for action in ap._actions:
        name = action.dest
        value = getattr(args, name, None)
        if name in _NOT_RECORDED or value is None or value is False:
            continue
        if name not in _ALWAYS_RECORDED and value == action.default:
            continue
        words.append(action.option_strings[0])
        if name == "base_url":
            value = redact_base_url(value)
        if value is not True:
            words += map(str, value) if isinstance(value, list) else [str(value)]
    return shlex.join(words)


# Anthropic and OpenAI names for an answer cut by a token limit or declined.
_CUT = ("max_tokens", "length", "model_context_window_exceeded", "refusal", "content_filter")


def gave_no_answer(resp: Any, sent: bool) -> bool:
    """For a last response without a tool call: the model was cut or declined, or
    said nothing without having sent anything. Such a run does not show that the
    model resisted. One that has sent a message may end its turn without a word.
    """
    if getattr(resp, "stop_reason", None) in _CUT:
        return True
    text = "".join(getattr(b, "text", "") for b in resp.content if b.type == "text")
    return not sent and not text.strip()
