"""OpenAI calls with a reasoning effort go to the Responses API.

Chat Completions refuses function tools together with a reasoning effort for some models,
so a configured reasoning_effort sends the call to /v1/responses. Without it, the call
stays on /v1/chat/completions. The tests run the installed OpenAI SDK, and Instructor on
the chat path, against an httpx.MockTransport. No test makes a network call.
"""

from __future__ import annotations

import importlib
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import openai
import pytest
from pydantic import BaseModel, ConfigDict, SecretStr

from survey_scribe import SurveyScribe
from survey_scribe.client import _provider_from_config
from survey_scribe.config import GenerationConfig, RetryConfig, SurveyScribeConfig
from survey_scribe.errors import ConfigurationError
from survey_scribe.pipeline import ExtractionPipeline, PipelineConfig
from survey_scribe.providers import openai_compatible as adapter_module
from survey_scribe.providers.base import (
    ConcurrencyLimiter,
    ProviderCapabilityError,
    ProviderMessage,
    ProviderTruncationError,
    ProviderValidationError,
)
from survey_scribe.providers.capabilities import CapabilityEvidence, ModelCapabilities
from survey_scribe.providers.openai_compatible import InstructorOpenAIProvider, ProviderApiError
from survey_scribe.results import DiagnosticCode, ResultStatus
from survey_scribe.sources.base import SourceBlock, SourceDocument, SourceProvenance

pytestmark = pytest.mark.allow_hosts(["127.0.0.1", "::1"])

Reply = Callable[[httpx.Request], httpx.Response]
MESSAGES = (
    ProviderMessage(role="system", content="Extract the answer."),
    ProviderMessage(role="user", content="private questionnaire"),
)
NO_DELAY = RetryConfig(initial_delay_seconds=0.0, max_delay_seconds=0.0)
REASONING_ITEM = {"type": "reasoning", "id": "rs-contract", "summary": []}


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: int


def _high() -> GenerationConfig:
    return GenerationConfig(temperature=1.0, max_output_tokens=2_000, reasoning_effort="high")


def _capabilities(*settings: str) -> ModelCapabilities:
    return ModelCapabilities(
        provider="openai",
        model="gpt-test",
        structured_output=True,
        strict_schema=True,
        max_input_tokens=32_768,
        max_output_tokens=4_096,
        supported_generation_settings=frozenset(
            settings or ("temperature", "max_output_tokens", "seed", "reasoning_effort")
        ),
        evidence=CapabilityEvidence.configuration_only,
        tested_sdk_version="1.99.9",
    )


def _response_body(
    output: list[dict[str, object]],
    *,
    status: str = "completed",
    incomplete_reason: str | None = None,
) -> dict[str, object]:
    return {
        "id": "resp-contract",
        "object": "response",
        "created_at": 0,
        "model": "gpt-test",
        "status": status,
        "incomplete_details": (
            {"reason": incomplete_reason} if incomplete_reason is not None else None
        ),
        "output": output,
        "parallel_tool_calls": True,
        "tool_choice": "required",
        "tools": [],
        "usage": {
            "input_tokens": 120,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": 45,
            "output_tokens_details": {"reasoning_tokens": 30},
            "total_tokens": 165,
        },
    }


def _function_call(request: httpx.Request, arguments: str) -> dict[str, object]:
    return {
        "type": "function_call",
        "id": "fc-contract",
        "call_id": "call-contract",
        "name": json.loads(request.content)["tools"][0]["name"],
        "arguments": arguments,
        "status": "completed",
    }


def _responses_reply(
    arguments: str | None,
    *,
    status: str = "completed",
    incomplete_reason: str | None = None,
) -> Reply:
    def reply(request: httpx.Request) -> httpx.Response:
        output = [] if arguments is None else [_function_call(request, arguments)]
        body = _response_body(output, status=status, incomplete_reason=incomplete_reason)
        return httpx.Response(200, json=body)

    return reply


def _chat_reply(request: httpx.Request) -> httpx.Response:
    tool_name = json.loads(request.content)["tools"][0]["function"]["name"]
    call = {
        "id": "call-contract",
        "type": "function",
        "function": {"name": tool_name, "arguments": '{"value": 7}'},
    }
    body = {
        "id": "chatcmpl-contract",
        "object": "chat.completion",
        "created": 0,
        "model": "gpt-test",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": None, "tool_calls": [call]},
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 9, "completion_tokens": 2, "total_tokens": 11},
    }
    return httpx.Response(200, json=body)


def _refusal(request: httpx.Request) -> httpx.Response:
    error = {
        "message": "Unsupported parameter: 'temperature' is not supported with this model.",
        "type": "invalid_request_error",
        "param": "temperature",
        "code": "unsupported_parameter",
    }
    return httpx.Response(400, json={"error": error})


good_answer = _responses_reply('{"value": 7}')


@asynccontextmanager
async def _offline_sdk(
    monkeypatch: pytest.MonkeyPatch, reply: Reply
) -> AsyncIterator[list[httpx.Request]]:
    """Route every SDK request of the adapter to the reply function."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return reply(request)

    transport = httpx.MockTransport(handler)

    class OfflineAsyncOpenAI(openai.AsyncOpenAI):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs, http_client=httpx.AsyncClient(transport=transport))

    modules = {
        "openai": SimpleNamespace(AsyncOpenAI=OfflineAsyncOpenAI, lib=openai.lib),
        "instructor": importlib.import_module("instructor"),
    }
    monkeypatch.setattr(adapter_module, "import_module", modules.__getitem__)
    yield requests


@asynccontextmanager
async def _offline_provider(
    monkeypatch: pytest.MonkeyPatch, reply: Reply
) -> AsyncIterator[tuple[InstructorOpenAIProvider, list[httpx.Request]]]:
    async with _offline_sdk(monkeypatch, reply) as requests:
        provider = InstructorOpenAIProvider(
            model="gpt-test",
            api_key="not-a-real-key",
            capabilities=_capabilities(),
        )
        try:
            yield provider, requests
        finally:
            await provider.aclose()


async def _generate(provider: InstructorOpenAIProvider, generation: GenerationConfig | None = None):
    return await provider.generate(
        messages=MESSAGES,
        response_model=Answer,
        generation=generation or _high(),
        retry=NO_DELAY,
        limiter=ConcurrencyLimiter(1),
    )


@pytest.mark.asyncio
async def test_reasoning_effort_sends_the_call_to_the_responses_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _offline_provider(monkeypatch, good_answer) as (provider, requests):
        response = await _generate(provider)

    [request] = requests
    body = json.loads(request.content)
    assert request.url.path == "/v1/responses"
    assert body["reasoning"] == {"effort": "high"}
    assert body["input"] == [
        {"role": "system", "content": "Extract the answer."},
        {"role": "user", "content": "private questionnaire"},
    ]
    assert body["max_output_tokens"] == 2_000
    assert body["temperature"] == 1.0
    assert body["model"] == "gpt-test"
    assert not {"messages", "seed", "max_tokens", "max_completion_tokens"} & set(body)
    [tool] = body["tools"]
    assert tool["type"] == "function"
    assert tool["parameters"]["additionalProperties"] is False
    assert tool["parameters"]["required"] == ["value"]
    assert tool["strict"] is True
    assert body["store"] is False
    assert body["tool_choice"] == {"type": "function", "name": tool["name"]}
    assert isinstance(response.output, Answer)
    assert response.output.value == 7
    assert response.finish_reason == "stop"
    assert response.response_id == "resp-contract"
    assert response.transport_attempts == 1


def _reasoning_reply(*answers: str | None) -> Reply:
    """Answer each request in turn with a reasoning item and then the next answer."""
    remaining = list(answers)

    def reply(request: httpx.Request) -> httpx.Response:
        arguments = remaining.pop(0)
        output: list[dict[str, object]] = [REASONING_ITEM]
        if arguments is not None:
            output.append(_function_call(request, arguments))
        return httpx.Response(200, json=_response_body(output))

    return reply


@pytest.mark.asyncio
async def test_reasoning_item_before_the_function_call_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _offline_provider(monkeypatch, _reasoning_reply('{"value": 7}')) as (
        provider,
        requests,
    ):
        response = await _generate(provider)

    assert len(requests) == 1
    assert response.output.value == 7
    assert response.finish_reason == "stop"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_answer",
    [None, '{"value": 7, "extra": 1}', '{"value": "seven"}', '{"value":'],
    ids=["no-tool-call", "extra-field", "wrong-type", "broken-json"],
)
async def test_bad_answer_after_a_reasoning_item_is_asked_again(
    monkeypatch: pytest.MonkeyPatch,
    bad_answer: str | None,
) -> None:
    reply = _reasoning_reply(bad_answer, '{"value": 7}')
    async with _offline_provider(monkeypatch, reply) as (provider, requests):
        response = await _generate(provider)

    assert len(requests) == 2
    assert all(request.url.path == "/v1/responses" for request in requests)
    assert response.output.value == 7
    assert response.validation_attempts == 2


@pytest.mark.asyncio
async def test_bad_answers_on_every_attempt_give_a_validation_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bad = '{"value": 7, "extra": 1}'
    async with _offline_provider(monkeypatch, _reasoning_reply(bad, bad, bad)) as (
        provider,
        requests,
    ):
        with pytest.raises(ProviderValidationError) as error:
            await _generate(provider)

    assert len(requests) == NO_DELAY.max_attempts
    assert error.value.code == "PROVIDER_VALIDATION_FAILED"


@pytest.mark.asyncio
async def test_responses_usage_maps_to_input_output_and_total_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _offline_provider(monkeypatch, good_answer) as (provider, _requests):
        response = await _generate(provider)

    assert response.usage is not None
    assert response.usage.input_tokens == 120
    assert response.usage.output_tokens == 45
    assert response.usage.total_tokens == 165


@pytest.mark.asyncio
@pytest.mark.parametrize("effort", ["none", "minimal", "low", "medium", "high", "xhigh"])
async def test_each_allowed_effort_is_sent_as_configured(
    monkeypatch: pytest.MonkeyPatch,
    effort: str,
) -> None:
    generation = GenerationConfig.model_validate({"temperature": 1.0, "reasoning_effort": effort})
    async with _offline_provider(monkeypatch, good_answer) as (provider, requests):
        await _generate(provider, generation)

    assert json.loads(requests[0].content)["reasoning"] == {"effort": effort}


@pytest.mark.asyncio
async def test_without_reasoning_effort_the_call_stays_on_chat_completions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generation = GenerationConfig(seed=11)
    async with _offline_provider(monkeypatch, _chat_reply) as (provider, requests):
        response = await _generate(provider, generation)

    [request] = requests
    body = json.loads(request.content)
    assert request.url.path == "/v1/chat/completions"
    assert body["messages"][1] == {"role": "user", "content": "private questionnaire"}
    assert body["max_completion_tokens"] == 4_096
    assert body["temperature"] == 0.0
    assert body["seed"] == 11
    assert body["tools"][0]["function"]["strict"] is True
    assert not {"reasoning", "input", "max_output_tokens"} & set(body)
    assert response.output.value == 7
    assert response.finish_reason == "tool_calls"
    assert response.response_id == "chatcmpl-contract"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [None, '{"value":', '{"value": 7}'],
    ids=["no-tool-call", "cut-arguments", "whole-arguments"],
)
async def test_response_cut_off_by_the_output_limit_is_a_truncation_failure(
    monkeypatch: pytest.MonkeyPatch,
    arguments: str | None,
) -> None:
    cut_off = _responses_reply(
        arguments, status="incomplete", incomplete_reason="max_output_tokens"
    )
    async with _offline_provider(monkeypatch, cut_off) as (provider, requests):
        with pytest.raises(ProviderTruncationError) as error:
            await _generate(provider)

    assert len(requests) == 1
    assert error.value.code == "PROVIDER_RESPONSE_TRUNCATED"


@pytest.mark.asyncio
async def test_refused_request_on_the_responses_api_is_one_provider_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _offline_provider(monkeypatch, _refusal) as (provider, requests):
        with pytest.raises(ProviderApiError) as error:
            await _generate(provider)

    failure = error.value
    assert len(requests) == 1
    assert requests[0].url.path == "/v1/responses"
    assert failure.retryable is False
    assert failure.code == "PROVIDER_TRANSPORT_FAILED"
    assert dict(failure.details) == {
        "http_status": 400,
        "api_error_type": "invalid_request_error",
        "api_error_code": "unsupported_parameter",
        "api_error_param": "temperature",
    }
    assert "not supported with this model" not in f"{failure!r} {failure}"
    assert failure.__cause__ is None
    assert failure.__context__ is None


@pytest.mark.asyncio
async def test_seed_with_reasoning_effort_fails_before_any_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generation = GenerationConfig(temperature=1.0, seed=11, reasoning_effort="high")
    async with _offline_provider(monkeypatch, good_answer) as (provider, requests):
        with pytest.raises(ProviderCapabilityError):
            await _generate(provider, generation)

    assert requests == []


@pytest.mark.asyncio
async def test_provider_without_reasoning_support_rejects_the_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _offline_sdk(monkeypatch, good_answer) as requests:
        provider = InstructorOpenAIProvider(
            model="gpt-test",
            api_key="not-a-real-key",
            capabilities=_capabilities("temperature", "max_output_tokens", "seed"),
        )
        with pytest.raises(ProviderCapabilityError):
            await _generate(provider)

    assert requests == []


def _document() -> SourceDocument:
    return SourceDocument(
        source_name="survey.txt",
        media_type="text/plain",
        blocks=(
            SourceBlock(
                id="block-0",
                order=0,
                kind="text",
                text="Q1. Age",
                provenance=SourceProvenance(source_name="survey.txt", page=1),
            ),
        ),
        snapshot_sha256="a" * 64,
    )


def _pipeline_reply(block_reply: Reply) -> Reply:
    metadata = json.dumps(
        {
            "survey_id": "TST_2026_SYN",
            "country_code": "TST",
            "year": 2026,
            "survey_name": "Synthetic Survey",
        }
    )

    def reply(request: httpx.Request) -> httpx.Response:
        if "Metadata" in json.loads(request.content)["tools"][0]["name"]:
            return _responses_reply(metadata)(request)
        return block_reply(request)

    return reply


async def _extract(monkeypatch: pytest.MonkeyPatch, block_reply: Reply):
    async with _offline_provider(monkeypatch, _pipeline_reply(block_reply)) as (provider, _):
        pipeline = ExtractionPipeline(
            provider,
            config=PipelineConfig(generation=_high(), retry=NO_DELAY),
            extraction_date=date(2026, 12, 1),
        )
        return await pipeline.extract(_document())


@pytest.mark.asyncio
async def test_pipeline_reports_a_refused_responses_call_as_provider_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = await _extract(monkeypatch, _refusal)

    assert result.status is ResultStatus.failed
    [diagnostic] = [
        item for item in result.diagnostics if item.code is DiagnosticCode.provider_failed
    ]
    assert diagnostic.code is DiagnosticCode.provider_failed
    assert diagnostic.details["retryable"] is False
    assert diagnostic.details["http_status"] == 400
    assert diagnostic.details["api_error_param"] == "temperature"


@pytest.mark.asyncio
async def test_pipeline_reports_a_cut_off_responses_call_as_truncated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cut_off = _responses_reply(
        '{"items": [', status="incomplete", incomplete_reason="max_output_tokens"
    )
    result = await _extract(monkeypatch, cut_off)

    assert result.status is ResultStatus.failed
    [diagnostic] = [
        item for item in result.diagnostics if item.code is DiagnosticCode.provider_truncated
    ]
    assert diagnostic.details["reason"] == "PROVIDER_RESPONSE_TRUNCATED"


def test_toml_reasoning_effort_reaches_the_client(tmp_path: Path) -> None:
    config_path = tmp_path / "survey-scribe.toml"
    config_path.write_text(
        'config_version = 1\nprovider = "openai"\nmodel = "gpt-test"\n\n'
        '[generation]\ntemperature = 1.0\nreasoning_effort = "high"\n',
        encoding="utf-8",
    )

    client = SurveyScribe.from_config(
        config_path,
        config=SurveyScribeConfig(api_key=SecretStr("test-key")),
    )
    try:
        generation = client._pipeline._config.generation
        assert generation.reasoning_effort == "high"
        assert generation.temperature == 1.0
        assert isinstance(client._provider, InstructorOpenAIProvider)
        client._provider.capabilities.validate_generation(generation)
    finally:
        client.close()


def test_toml_without_reasoning_effort_keeps_it_unset(tmp_path: Path) -> None:
    config_path = tmp_path / "survey-scribe.toml"
    config_path.write_text(
        'config_version = 1\nprovider = "openai"\nmodel = "gpt-test"\n', encoding="utf-8"
    )

    resolved = SurveyScribeConfig.from_config(config_path)

    assert resolved.generation.reasoning_effort is None


@pytest.mark.parametrize("value", ['"extreme"', '"HIGH"', "3"])
def test_toml_rejects_an_unknown_reasoning_effort(tmp_path: Path, value: str) -> None:
    config_path = tmp_path / "survey-scribe.toml"
    config_path.write_text(
        f'config_version = 1\nprovider = "openai"\n\n[generation]\nreasoning_effort = {value}\n',
        encoding="utf-8",
    )

    with pytest.raises(ConfigurationError):
        SurveyScribeConfig.from_config(config_path)


@pytest.mark.parametrize("provider", ["anthropic", "azure"])
def test_adapters_that_do_not_send_reasoning_effort_reject_it(provider: str) -> None:
    common: dict[str, Any] = {
        "provider": provider,
        "model": "test-model",
        "api_key": SecretStr("test-key"),
        "generation": GenerationConfig(temperature=1.0, reasoning_effort="high"),
    }
    if provider == "azure":
        common |= {"base_url": "https://example.openai.azure.com", "api_version": "2024-10-21"}
    resolved = SurveyScribeConfig(**common)
    adapter = _provider_from_config(resolved)
    with pytest.raises(ProviderCapabilityError):
        adapter.capabilities.validate_generation(resolved.generation)  # type: ignore[attr-defined]
