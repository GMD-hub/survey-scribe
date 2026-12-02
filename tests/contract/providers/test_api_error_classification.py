"""Classification of SDK API errors that Instructor wraps in its retry exception.

Instructor wraps every error of the SDK call in InstructorRetryException, even when it
makes no retry. These tests check that the adapter classifies the SDK error and not the
wrapper. The first group uses the installed OpenAI SDK and the installed Instructor
library with an httpx.MockTransport. The second group builds the SDK errors by hand. No
test makes a network call.
"""

from __future__ import annotations

import asyncio
import importlib
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast

import httpx
import openai
import pytest
from instructor.exceptions import IncompleteOutputException, InstructorRetryException
from pydantic import BaseModel, ConfigDict
from tenacity import Future, RetryError

from survey_scribe.config import GenerationConfig, RetryConfig
from survey_scribe.providers import openai_compatible as adapter_module
from survey_scribe.providers.base import (
    ConcurrencyLimiter,
    ProviderAuthenticationError,
    ProviderMessage,
    ProviderRateLimitError,
    ProviderTransportError,
    ProviderTruncationError,
    ProviderValidationError,
)
from survey_scribe.providers.capabilities import CapabilityEvidence, ModelCapabilities
from survey_scribe.providers.openai_compatible import InstructorOpenAIProvider, ProviderApiError

pytestmark = pytest.mark.allow_hosts(["127.0.0.1", "::1"])

API_MESSAGE = (
    "Unsupported parameter: 'max_tokens' is not supported with this model. "
    "Use 'max_completion_tokens' instead."
)
MESSAGE_FRAGMENTS = ("not supported with this model", "max_completion_tokens")
MAX_TOKENS_FACTS = {
    "http_status": 400,
    "api_error_type": "invalid_request_error",
    "api_error_code": "unsupported_parameter",
    "api_error_param": "max_tokens",
}

Reply = Callable[[httpx.Request], httpx.Response]


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: int


def _capabilities() -> ModelCapabilities:
    return ModelCapabilities(
        provider="openai",
        model="gpt-test",
        structured_output=True,
        strict_schema=True,
        max_input_tokens=32_768,
        max_output_tokens=4_096,
        supported_generation_settings=frozenset({"temperature", "max_output_tokens", "seed"}),
        evidence=CapabilityEvidence.configuration_only,
        tested_sdk_version="1.99.9",
    )


def _provider_frames(error: BaseException) -> str:
    values: list[str] = []
    traceback = error.__traceback__
    while traceback is not None:
        filename = traceback.tb_frame.f_code.co_filename.replace("\\", "/")
        if "/src/survey_scribe/providers/" in f"/{filename}":
            values.append(repr(traceback.tb_frame.f_locals))
        traceback = traceback.tb_next
    return repr(values)


async def _generate(provider: InstructorOpenAIProvider, *, max_attempts: int = 3):
    return await provider.generate(
        messages=(ProviderMessage(role="user", content="private questionnaire"),),
        response_model=Answer,
        generation=GenerationConfig(),
        retry=RetryConfig(
            max_attempts=max_attempts,
            initial_delay_seconds=0.0,
            max_delay_seconds=0.0,
        ),
        limiter=ConcurrencyLimiter(1),
    )


def _completion_body(message: dict[str, object], finish_reason: str) -> dict[str, object]:
    return {
        "id": "chatcmpl-contract",
        "object": "chat.completion",
        "created": 0,
        "model": "gpt-test",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", **message},
                "finish_reason": finish_reason,
            }
        ],
        "usage": {"prompt_tokens": 9, "completion_tokens": 2, "total_tokens": 11},
    }


def _api_error(status: int, **fields: object) -> Reply:
    def reply(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": {"message": API_MESSAGE, **fields}})

    return reply


def _tool_call(arguments: str, *, finish_reason: str = "tool_calls") -> Reply:
    def reply(request: httpx.Request) -> httpx.Response:
        tool_name = json.loads(request.content)["tools"][0]["function"]["name"]
        call = {
            "id": "call-contract",
            "type": "function",
            "function": {"name": tool_name, "arguments": arguments},
        }
        body = _completion_body({"content": None, "tool_calls": [call]}, finish_reason)
        return httpx.Response(200, json=body)

    return reply


def _no_tool_call(_request: httpx.Request) -> httpx.Response:
    body = _completion_body({"content": "I cannot answer that."}, "stop")
    return httpx.Response(200, json=body)


def _timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow", request=request)


def _connection_failure(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("down", request=request)


unsupported_max_tokens = _api_error(
    400,
    type="invalid_request_error",
    param="max_tokens",
    code="unsupported_parameter",
)
good_answer = _tool_call('{"value": 7}')
wrong_type = _tool_call('{"value": "not-a-number"}')
invalid_json = _tool_call('{"value":')


@asynccontextmanager
async def _offline_provider(
    monkeypatch: pytest.MonkeyPatch,
    *replies: Reply,
) -> AsyncIterator[tuple[InstructorOpenAIProvider, list[httpx.Request]]]:
    """Run the provider on the real SDK stack. The last reply repeats when the list ends."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return replies[min(len(requests), len(replies)) - 1](request)

    transport = httpx.MockTransport(handler)

    class OfflineAsyncOpenAI(openai.AsyncOpenAI):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs, http_client=httpx.AsyncClient(transport=transport))

    modules = {
        "openai": SimpleNamespace(AsyncOpenAI=OfflineAsyncOpenAI),
        "instructor": importlib.import_module("instructor"),
    }
    monkeypatch.setattr(adapter_module, "import_module", modules.__getitem__)
    provider = InstructorOpenAIProvider(
        model="gpt-test",
        api_key="not-a-real-key",
        capabilities=_capabilities(),
    )
    try:
        yield provider, requests
    finally:
        await provider.aclose()


@pytest.mark.asyncio
async def test_unsupported_parameter_400_is_one_provider_failure_with_safe_api_facts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _offline_provider(monkeypatch, unsupported_max_tokens) as (provider, requests):
        with pytest.raises(ProviderTransportError) as error:
            await _generate(provider)

    failure = error.value
    assert isinstance(failure, ProviderApiError)
    assert len(requests) == 1
    assert failure.retryable is False
    assert failure.code == "PROVIDER_TRANSPORT_FAILED"
    assert str(failure) == "The structured provider transport failed."
    assert dict(failure.details) == MAX_TOKENS_FACTS
    carried = f"{failure!r} {failure} {dict(failure.details)} {_provider_frames(failure)}"
    assert not any(fragment in carried for fragment in MESSAGE_FRAGMENTS)
    assert "not-a-real-key" not in carried
    assert failure.__cause__ is None
    assert failure.__context__ is None
    assert not any(hasattr(failure, name) for name in ("request", "response", "body"))
    with pytest.raises(TypeError):
        failure.details["http_status"] = 200  # type: ignore[index]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 404, 413, 422])
async def test_client_errors_make_one_attempt_and_report_their_status(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    async with _offline_provider(monkeypatch, _api_error(status, code="rejected")) as (
        provider,
        requests,
    ):
        with pytest.raises(ProviderApiError) as error:
            await _generate(provider)

    assert len(requests) == 1
    assert error.value.retryable is False
    assert error.value.details["http_status"] == status
    assert error.value.details["api_error_code"] == "rejected"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [wrong_type, invalid_json, _no_tool_call],
    ids=["wrong-type", "invalid-json", "no-tool-call"],
)
async def test_answer_that_fails_the_schema_stays_a_validation_failure(
    monkeypatch: pytest.MonkeyPatch,
    reply: Reply,
) -> None:
    async with _offline_provider(monkeypatch, reply) as (provider, requests):
        with pytest.raises(ProviderValidationError) as error:
            await _generate(provider)

    assert len(requests) == 3
    assert error.value.code == "PROVIDER_VALIDATION_FAILED"
    assert "not-a-real-key" not in repr(error.value)


@pytest.mark.asyncio
async def test_validation_failure_respects_the_attempt_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _offline_provider(monkeypatch, wrong_type) as (provider, requests):
        with pytest.raises(ProviderValidationError):
            await _generate(provider, max_attempts=2)

    assert len(requests) == 2


@pytest.mark.asyncio
async def test_validation_failure_recovers_when_a_later_answer_fits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _offline_provider(monkeypatch, wrong_type, good_answer) as (provider, requests):
        response = await _generate(provider)

    assert isinstance(response.output, Answer)
    assert response.output.value == 7
    assert len(requests) == 2
    assert response.transport_attempts == 2
    assert response.validation_attempts == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "failure_type", "retryable"),
    [
        (_api_error(429, type="requests"), ProviderRateLimitError, True),
        (_api_error(500, type="server_error"), ProviderApiError, True),
        (_api_error(503, type="server_error"), ProviderApiError, True),
        (_timeout, ProviderTransportError, True),
        (_connection_failure, ProviderTransportError, True),
    ],
    ids=["429", "500", "503", "timeout", "connection"],
)
async def test_retryable_failures_use_every_attempt_and_keep_their_category(
    monkeypatch: pytest.MonkeyPatch,
    reply: Reply,
    failure_type: type[ProviderTransportError],
    retryable: bool,
) -> None:
    async with _offline_provider(monkeypatch, reply) as (provider, requests):
        with pytest.raises(ProviderTransportError) as error:
            await _generate(provider)

    assert len(requests) == 3
    assert type(error.value) is failure_type
    assert error.value.retryable is retryable


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        _api_error(429, type="requests"),
        _api_error(500, type="server_error"),
        _timeout,
        _connection_failure,
    ],
    ids=["429", "500", "timeout", "connection"],
)
async def test_retryable_failures_recover_on_the_next_attempt(
    monkeypatch: pytest.MonkeyPatch,
    reply: Reply,
) -> None:
    async with _offline_provider(monkeypatch, reply, good_answer) as (provider, requests):
        response = await _generate(provider)

    assert isinstance(response.output, Answer)
    assert response.output.value == 7
    assert len(requests) == 2
    assert response.transport_attempts == 2
    assert response.validation_attempts == 1


@pytest.mark.asyncio
async def test_retryable_failures_keep_the_backoff_schedule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delays: list[float] = []

    async def no_wait(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    async with _offline_provider(monkeypatch, _api_error(500, type="server_error")) as (
        provider,
        requests,
    ):
        with pytest.raises(ProviderApiError):
            await provider.generate(
                messages=(ProviderMessage(role="user", content="questionnaire"),),
                response_model=Answer,
                generation=GenerationConfig(),
                retry=RetryConfig(initial_delay_seconds=0.1, max_delay_seconds=1.0),
                limiter=ConcurrencyLimiter(1),
            )

    assert len(requests) == 3
    assert delays == [0.1, 0.2]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_rejected_credentials_stay_an_authentication_error_without_retry(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    async with _offline_provider(
        monkeypatch, _api_error(status, type="invalid_request_error", code="invalid_api_key")
    ) as (provider, requests):
        with pytest.raises(ProviderAuthenticationError, match="authentication failed") as error:
            await _generate(provider)

    failure = error.value
    assert len(requests) == 1
    assert failure.retryable is False
    assert failure.code == "PROVIDER_AUTHENTICATION_FAILED"
    assert failure.__cause__ is None
    assert failure.__context__ is None
    assert not any(fragment in f"{failure!r} {failure}" for fragment in MESSAGE_FRAGMENTS)


@pytest.mark.asyncio
async def test_response_cut_off_by_the_length_limit_is_a_truncation_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cut_off = _tool_call('{"value":', finish_reason="length")
    async with _offline_provider(monkeypatch, cut_off) as (provider, requests):
        with pytest.raises(ProviderTruncationError):
            await _generate(provider)

    assert len(requests) == 1


def _request() -> httpx.Request:
    return httpx.Request("POST", "https://example.test/v1/chat/completions")


def _status_error(status: int, **fields: object) -> openai.APIStatusError:
    classes: dict[int, type[openai.APIStatusError]] = {
        400: openai.BadRequestError,
        401: openai.AuthenticationError,
        403: openai.PermissionDeniedError,
        404: openai.NotFoundError,
        422: openai.UnprocessableEntityError,
        429: openai.RateLimitError,
        500: openai.InternalServerError,
        503: openai.InternalServerError,
    }
    body = {"message": API_MESSAGE, **fields}
    response = httpx.Response(status, request=_request(), json={"error": body})
    return classes[status](f"Error code: {status} - {body}", response=response, body=body)


def _wrapped(error: Exception) -> InstructorRetryException:
    # Instructor annotates the first argument as a list, but its retry loop passes the error.
    return InstructorRetryException(cast(Any, error), n_attempts=1, total_usage=0)


async def _run_completion(
    completion: Callable[..., object],
    *,
    max_attempts: int = 3,
) -> BaseException | None:
    provider = InstructorOpenAIProvider(
        model="gpt-test",
        capabilities=_capabilities(),
        completion=completion,
    )
    try:
        await _generate(provider, max_attempts=max_attempts)
    except Exception as error:
        return error
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped", [False, True], ids=["bare", "wrapped"])
@pytest.mark.parametrize(
    ("make_error", "failure_type", "retryable", "attempts"),
    [
        (lambda: _status_error(400, code="unsupported_parameter"), ProviderApiError, False, 1),
        (lambda: _status_error(404, code="model_not_found"), ProviderApiError, False, 1),
        (lambda: _status_error(401, code="invalid_api_key"), ProviderAuthenticationError, False, 1),
        (lambda: _status_error(403), ProviderAuthenticationError, False, 1),
        (lambda: _status_error(429, code="rate_limit_exceeded"), ProviderRateLimitError, True, 3),
        (lambda: _status_error(500), ProviderApiError, True, 3),
        (lambda: _status_error(503), ProviderApiError, True, 3),
        (lambda: openai.APITimeoutError(request=_request()), ProviderTransportError, True, 3),
        (lambda: openai.APIConnectionError(request=_request()), ProviderTransportError, True, 3),
        (lambda: TimeoutError("slow"), ProviderTransportError, True, 3),
        (lambda: RuntimeError("unknown failure"), ProviderTransportError, False, 1),
    ],
    ids=[
        "400",
        "404",
        "401",
        "403",
        "429",
        "500",
        "503",
        "sdk-timeout",
        "sdk-connection",
        "timeout",
        "unknown",
    ],
)
async def test_wrapper_does_not_change_how_an_error_is_classified(
    wrapped: bool,
    make_error: Callable[[], Exception],
    failure_type: type[ProviderTransportError],
    retryable: bool,
    attempts: int,
) -> None:
    calls = 0

    def completion(**_kwargs: object) -> object:
        nonlocal calls
        calls += 1
        error = make_error()
        raise _wrapped(error) if wrapped else error

    failure = await _run_completion(completion)

    assert type(failure) is failure_type
    assert isinstance(failure, ProviderTransportError)
    assert failure.retryable is retryable
    assert calls == attempts


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped", [False, True], ids=["bare", "wrapped"])
async def test_truncation_error_is_a_truncation_failure_with_or_without_the_wrapper(
    wrapped: bool,
) -> None:
    calls = 0

    def completion(**_kwargs: object) -> object:
        nonlocal calls
        calls += 1
        error = IncompleteOutputException()
        raise _wrapped(error) if wrapped else error

    failure = await _run_completion(completion)

    assert isinstance(failure, ProviderTruncationError)
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "make_error",
    [
        lambda: AssertionError("Instructor does not support multiple tool calls"),
        lambda: json.JSONDecodeError("bad", "{", 1),
        lambda: _validation_error(),
    ],
    ids=["assertion", "json", "pydantic"],
)
async def test_wrapper_that_holds_a_parse_failure_is_a_validation_failure(
    make_error: Callable[[], Exception],
) -> None:
    calls = 0

    def completion(**_kwargs: object) -> object:
        nonlocal calls
        calls += 1
        raise _wrapped(make_error())

    failure = await _run_completion(completion)

    assert isinstance(failure, ProviderValidationError)
    assert calls == 3


def _validation_error() -> Exception:
    try:
        Answer.model_validate({"value": "not-a-number"})
    except Exception as error:
        return error
    raise AssertionError("the answer must fail validation")


@pytest.mark.asyncio
async def test_wrapper_that_holds_nothing_stays_a_validation_failure() -> None:
    calls = 0

    def completion(**_kwargs: object) -> object:
        nonlocal calls
        calls += 1
        raise InstructorRetryException(n_attempts=1, total_usage=0)

    failure = await _run_completion(completion)

    assert isinstance(failure, ProviderValidationError)
    assert calls == 3


@pytest.mark.asyncio
async def test_error_is_found_through_the_tenacity_cause_chain() -> None:
    def completion(**_kwargs: object) -> object:
        inner = _status_error(400, code="unsupported_parameter")
        retry_error = RetryError(Future.construct(1, inner, True))
        retry_error.__cause__ = inner
        raise InstructorRetryException(n_attempts=1, total_usage=0) from retry_error

    failure = await _run_completion(completion)

    assert isinstance(failure, ProviderApiError)
    assert failure.details["api_error_code"] == "unsupported_parameter"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("make_error", "expected"),
    [
        (lambda: _status_error(400), ProviderApiError),
        (lambda: _validation_error(), ProviderValidationError),
    ],
    ids=["api-error", "parse-failure"],
)
async def test_nested_wrappers_are_followed_to_the_error(
    make_error: Callable[[], Exception],
    expected: type[Exception],
) -> None:
    def completion(**_kwargs: object) -> object:
        raise _wrapped(_wrapped(make_error()))

    failure = await _run_completion(completion)

    assert isinstance(failure, expected)


@pytest.mark.asyncio
async def test_error_without_an_sdk_origin_carries_no_api_facts() -> None:
    class FakeStatusError(Exception):
        status_code = 500
        body = {"type": "server_error", "code": "x", "param": "y"}

    def completion(**_kwargs: object) -> object:
        raise _wrapped(FakeStatusError("500"))

    failure = await _run_completion(completion, max_attempts=1)

    assert type(failure) is ProviderTransportError
    assert not hasattr(failure, "details")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        (
            {"type": "invalid_request_error", "code": "unsupported_value", "param": "seed"},
            {
                "api_error_type": "invalid_request_error",
                "api_error_code": "unsupported_value",
                "api_error_param": "seed",
            },
        ),
        (
            {"param": "tools[0].function.parameters"},
            {"api_error_param": "tools[0].function.parameters"},
        ),
        ({"code": 400}, {"api_error_code": "400"}),
        ({"code": True, "type": None, "param": None}, {}),
        ({"type": "has spaces", "code": "line\nbreak", "param": "quote'"}, {}),
        ({"code": "c" * 64}, {"api_error_code": "c" * 64}),
        ({"code": "c" * 65}, {}),
        ({"code": ""}, {}),
        ({"type": ["list"], "code": {"a": "b"}}, {}),
    ],
    ids=[
        "identifiers",
        "dotted-param",
        "integer-code",
        "bool-and-null",
        "unsafe-text",
        "longest-value",
        "too-long",
        "empty",
        "not-text",
    ],
)
async def test_api_facts_keep_only_short_identifiers(
    fields: dict[str, object],
    expected: dict[str, str],
) -> None:
    def completion(**_kwargs: object) -> object:
        raise _status_error(400, **fields)

    failure = await _run_completion(completion, max_attempts=1)

    assert isinstance(failure, ProviderApiError)
    assert dict(failure.details) == {"http_status": 400, **expected}
    assert not any(fragment in repr(dict(failure.details)) for fragment in MESSAGE_FRAGMENTS)


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [None, "Bad Request", ["unexpected"]])
async def test_api_facts_hold_only_the_status_when_the_body_is_not_an_object(
    body: object,
) -> None:
    def completion(**_kwargs: object) -> object:
        response = httpx.Response(400, request=_request())
        raise openai.BadRequestError("Error code: 400", response=response, body=body)

    failure = await _run_completion(completion, max_attempts=1)

    assert isinstance(failure, ProviderApiError)
    assert dict(failure.details) == {"http_status": 400}
