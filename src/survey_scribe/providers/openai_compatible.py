"""Lazy Instructor-backed adapter for OpenAI-compatible structured endpoints."""

from __future__ import annotations

import asyncio
import copy
import inspect
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from enum import StrEnum
from importlib import import_module
from json import JSONDecodeError
from types import MappingProxyType
from typing import Any, Literal, TypeVar, cast
from urllib.parse import parse_qsl, urlsplit

from pydantic import BaseModel, ValidationError, create_model

from survey_scribe.config import GenerationConfig, RetryConfig
from survey_scribe.errors import is_sensitive_query_key
from survey_scribe.providers.base import (
    ConcurrencyLimiter,
    NormalizedUsage,
    ProviderAuthenticationError,
    ProviderCapabilityError,
    ProviderDependencyError,
    ProviderMessage,
    ProviderRateLimitError,
    ProviderResponse,
    ProviderTransportError,
    ProviderTruncationError,
    ProviderValidationError,
    SchemaDescriptor,
)
from survey_scribe.providers.capabilities import ModelCapabilities

T = TypeVar("T", bound=BaseModel)
Completion = Callable[..., object | Awaitable[object]]

_PRESET_BASE_URLS = {
    "openai": "https://api.openai.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "vercel": "https://ai-gateway.vercel.sh/v1",
}
_ALLOWED_DEFAULT_HEADERS = frozenset({"http-referer", "x-title"})
_SDK_MODULES = frozenset({"openai", "anthropic"})
_RETRY_WRAPPERS = frozenset(
    {("instructor", "InstructorRetryException"), ("tenacity", "RetryError")}
)
_INSTRUCTOR_PARSE_ERRORS = frozenset(
    {("instructor", "ValidationError"), ("instructor", "AsyncValidationError")}
)
_MAX_WRAPPER_DEPTH = 4
_API_FACT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\[\]-]{0,63}")


class OpenAICompatiblePreset(StrEnum):
    """Reviewed endpoint presets plus an explicit custom gateway mode."""

    openai = "openai"
    openrouter = "openrouter"
    vercel = "vercel"
    custom = "custom"


class ProviderApiError(ProviderTransportError):
    """A transport failure that the provider API reported.

    The details hold the HTTP status and the API error type, code and param. They never
    hold the message text, the request body, a key or a header.
    """

    def __init__(self, *, retryable: bool, details: Mapping[str, str | int]) -> None:
        super().__init__(retryable=retryable)
        self.details: Mapping[str, str | int] = MappingProxyType(dict(details))


class InstructorOpenAIProvider:
    """Structured OpenAI-compatible provider with Instructor kept internal."""

    def __init__(
        self,
        *,
        model: str,
        api_key: str | None = None,
        base_url: str | None = None,
        capabilities: ModelCapabilities,
        completion: Completion | None = None,
        default_headers: Mapping[str, str] | None = None,
    ) -> None:
        if not model.strip():
            raise ValueError("provider model must not be empty")
        if capabilities.model != model:
            raise ValueError("capability row model must match the configured model")
        validated_base_url = base_url
        if base_url is not None:
            validation_message: str | None = None
            try:
                validated_base_url = _validate_provider_base_url(
                    base_url,
                    label="provider base_url",
                )
            except ValueError as error:
                validation_message = str(error)
            if validation_message is not None:
                api_key = None
                base_url = None
                validated_base_url = None
                raise ValueError(validation_message) from None
        self._model = model
        self._api_key = api_key
        self._base_url = validated_base_url
        self._default_headers = _validate_default_headers(default_headers)
        self.capabilities = capabilities
        self._completion = completion
        self._client: object | None = None

    @classmethod
    def from_preset(
        cls,
        preset: OpenAICompatiblePreset,
        *,
        model: str,
        capabilities: ModelCapabilities,
        api_key: str | None = None,
        base_url: str | None = None,
        default_headers: Mapping[str, str] | None = None,
        completion: Completion | None = None,
    ) -> InstructorOpenAIProvider:
        """Construct a reviewed named endpoint or an explicit custom gateway."""
        selected = OpenAICompatiblePreset(preset)
        if selected is OpenAICompatiblePreset.custom:
            if base_url is None:
                raise ValueError("custom provider preset requires base_url")
            resolved_base_url = base_url
        else:
            if base_url is not None:
                raise ValueError("named provider presets do not accept a custom base_url")
            resolved_base_url = _PRESET_BASE_URLS[selected.value]
        if capabilities.provider != selected.value:
            raise ValueError("capability row provider must match the selected preset")
        return cls(
            model=model,
            api_key=api_key,
            base_url=resolved_base_url,
            capabilities=capabilities,
            completion=completion,
            default_headers=default_headers,
        )

    @property
    def adapter_identity(self) -> str:
        return "survey-scribe/instructor-openai-compatible/v1"

    @property
    def provider_name(self) -> str:
        return self.capabilities.provider

    @property
    def model(self) -> str:
        return self._model

    @property
    def max_input_tokens(self) -> int:
        return self.capabilities.max_input_tokens

    @property
    def base_url(self) -> str | None:
        """Return the configured non-secret endpoint."""
        return self._base_url

    def inspect_schema(self, response_model: type[T]) -> SchemaDescriptor:
        return self.capabilities.inspect_schema(response_model)

    def estimate_tokens(self, messages: Sequence[ProviderMessage]) -> int:
        return self.capabilities.estimate_messages(tuple(messages))

    async def generate(
        self,
        *,
        messages: Sequence[ProviderMessage],
        response_model: type[T],
        generation: GenerationConfig,
        retry: RetryConfig,
        limiter: ConcurrencyLimiter,
    ) -> ProviderResponse[T]:
        descriptor = self.inspect_schema(response_model)
        self.capabilities.validate_generation(generation)
        if generation.reasoning_effort is not None and generation.seed is not None:
            # A reasoning effort sends the call to the Responses API, which has no seed.
            raise ProviderCapabilityError("setting")
        completion = self._completion
        if completion is None:
            dependency_missing = False
            setup_failed = False
            setup_control: Literal["cancelled", "keyboard", "system-exit"] | None = None
            try:
                completion = self._load_sdk_completion()
            except asyncio.CancelledError:
                setup_control = "cancelled"
            except KeyboardInterrupt:
                setup_control = "keyboard"
            except SystemExit:
                setup_control = "system-exit"
            except ImportError:
                dependency_missing = True
            except Exception:
                setup_failed = True
            if setup_control == "cancelled":
                raise asyncio.CancelledError() from None
            if setup_control == "keyboard":
                raise KeyboardInterrupt() from None
            if setup_control == "system-exit":
                raise SystemExit(1) from None
            if dependency_missing:
                raise ProviderDependencyError(self._dependency_extra) from None
            if setup_failed or completion is None:
                raise ProviderTransportError(retryable=False) from None
            self._completion = completion
        materialized_messages = tuple(messages)
        transport_attempts = 0
        validation_attempts = 0
        while transport_attempts < retry.max_attempts:
            transport_attempts += 1
            request_headers: Mapping[str, str] | None = None
            failure: BaseException | None = None
            retry_attempt: int | None = None
            control_failure: Literal["cancelled", "keyboard", "system-exit"] | None = None
            try:
                async with limiter.slot():
                    request_headers = self._request_extra_headers()
                    if request_headers:
                        result = completion(
                            model=self.model,
                            messages=materialized_messages,
                            response_model=response_model,
                            request_schema=descriptor.request_schema,
                            generation=generation,
                            extra_headers=dict(request_headers),
                        )
                    else:
                        result = completion(
                            model=self.model,
                            messages=materialized_messages,
                            response_model=response_model,
                            request_schema=descriptor.request_schema,
                            generation=generation,
                        )
                    if inspect.isawaitable(result):
                        result = await cast(Awaitable[object], result)
            except asyncio.CancelledError:
                request_headers = None
                result = None
                control_failure = "cancelled"
            except KeyboardInterrupt:
                request_headers = None
                result = None
                control_failure = "keyboard"
            except SystemExit:
                request_headers = None
                result = None
                control_failure = "system-exit"
            except ProviderTransportError as error:
                request_headers = None
                result = None
                if error.retryable and transport_attempts < retry.max_attempts:
                    retry_attempt = transport_attempts
                else:
                    failure = _fresh_transport_error(error)
            except Exception as error:
                request_headers = None
                result = None
                # Instructor wraps the SDK error. Python deletes this name when the clause
                # ends, so the frame keeps no reference to the raw error.
                error = _unwrap_retry_wrapper(error)
                if _is_provider_truncation_error(error):
                    failure = ProviderTruncationError()
                elif _is_provider_validation_error(error):
                    validation_attempts += 1
                    if (
                        validation_attempts >= retry.max_attempts
                        or transport_attempts >= retry.max_attempts
                    ):
                        failure = ProviderValidationError()
                    else:
                        retry_attempt = validation_attempts
                else:
                    normalized = _classify_transport_error(error)
                    if normalized.retryable and transport_attempts < retry.max_attempts:
                        retry_attempt = transport_attempts
                    else:
                        failure = normalized

            request_headers = None
            if control_failure == "cancelled":
                raise asyncio.CancelledError() from None
            if control_failure == "keyboard":
                raise KeyboardInterrupt() from None
            if control_failure == "system-exit":
                raise SystemExit(1) from None
            if failure is not None:
                raise failure from None
            if retry_attempt is not None:
                await _retry_delay(retry, retry_attempt)
                continue

            output_value, metadata = _split_result(result)
            validation_attempts += 1
            try:
                output = response_model.model_validate(output_value)
            except ValidationError:
                if (
                    validation_attempts >= retry.max_attempts
                    or transport_attempts >= retry.max_attempts
                ):
                    raise ProviderValidationError() from None
                await _retry_delay(retry, validation_attempts)
                continue
            response = ProviderResponse(
                output=output,
                usage=_usage(metadata),
                finish_reason=_metadata_value(metadata, "finish_reason"),
                provider=self.provider_name,
                model=self.model,
                response_id=_metadata_value(metadata, "response_id"),
                transport_attempts=transport_attempts,
                validation_attempts=validation_attempts,
            )
            return response.require_complete()
        raise ProviderTransportError(retryable=False)

    async def aclose(self) -> None:
        """Close a lazily created SDK client when the adapter owns one."""
        client, self._client = self._client, None
        if client is None:
            return
        close = getattr(client, "aclose", None) or getattr(client, "close", None)
        if not callable(close):
            return
        outcome = close()
        if inspect.isawaitable(outcome):
            await outcome

    def _request_extra_headers(self) -> Mapping[str, str] | None:
        return None

    def _load_sdk_completion(self) -> Completion:
        openai = import_module("openai")
        instructor = import_module("instructor")
        client_kwargs: dict[str, object] = {}
        if self._api_key is not None:
            client_kwargs["api_key"] = self._api_key
        if self._base_url is not None:
            client_kwargs["base_url"] = self._base_url
        if self._default_headers:
            client_kwargs["default_headers"] = dict(self._default_headers)
        client_kwargs["max_retries"] = 0
        client = openai.AsyncOpenAI(**client_kwargs)
        self._client = client
        patched = instructor.from_openai(client, mode=instructor.Mode.TOOLS_STRICT)

        async def complete(**kwargs: object) -> object:
            generation = cast(GenerationConfig, kwargs["generation"])
            messages = cast(tuple[ProviderMessage, ...], kwargs["messages"])
            response_model = cast(type[BaseModel], kwargs["response_model"])
            request_schema = cast(Mapping[str, object], kwargs["request_schema"])
            if generation.reasoning_effort is not None:
                return await _complete_with_responses(
                    client, kwargs, openai.lib._pydantic.to_strict_json_schema
                )
            request: dict[str, object] = {
                "model": kwargs["model"],
                "messages": [
                    {"role": message.role, "content": message.content} for message in messages
                ],
                "response_model": _strict_wire_response_model(
                    response_model,
                    request_schema,
                ),
                "max_retries": 0,
                "temperature": generation.temperature,
                "max_completion_tokens": generation.max_output_tokens,
            }
            if generation.seed is not None:
                request["seed"] = generation.seed
            output, completion_response = await patched.chat.completions.create_with_completion(
                **request
            )
            choice = completion_response.choices[0] if completion_response.choices else None
            usage = getattr(completion_response, "usage", None)
            return _normalize_wire_output(output, response_model), {
                "finish_reason": getattr(choice, "finish_reason", None),
                "response_id": getattr(completion_response, "id", None),
                "usage": {
                    "input_tokens": getattr(usage, "prompt_tokens", 0),
                    "output_tokens": getattr(usage, "completion_tokens", 0),
                    "total_tokens": getattr(usage, "total_tokens", 0),
                }
                if usage is not None
                else None,
            }

        return complete

    @property
    def _dependency_extra(self) -> Literal["openai", "anthropic"]:
        return "openai"


async def _complete_with_responses(
    client: Any, kwargs: Mapping[str, object], strict_schema: Any
) -> object:
    """Call the Responses API, which takes a reasoning effort together with function tools.

    This path calls the OpenAI SDK directly and not through Instructor. Instructor drops
    "strict" from the tool, and its retry code fails on the reasoning item that comes
    before the function call. generate() validates the answer and retries a bad answer,
    as on the chat path. The Responses API has no seed parameter, so the request sends
    none. The Responses API stores a response by default, so the request sends store=False.
    """
    generation = cast(GenerationConfig, kwargs["generation"])
    messages = cast(tuple[ProviderMessage, ...], kwargs["messages"])
    response_model = cast(type[BaseModel], kwargs["response_model"])
    wire_model = _strict_wire_response_model(
        response_model, cast(Mapping[str, object], kwargs["request_schema"])
    )
    tool_name = wire_model.__name__
    response = await client.responses.create(
        model=kwargs["model"],
        input=[{"role": message.role, "content": message.content} for message in messages],
        tools=[
            {
                "type": "function",
                "name": tool_name,
                # The SDK step makes the schema strict-ready, the same as the chat path.
                "parameters": strict_schema(wire_model),
                "strict": True,
            }
        ],
        tool_choice={"type": "function", "name": tool_name},
        temperature=generation.temperature,
        max_output_tokens=generation.max_output_tokens,
        reasoning={"effort": generation.reasoning_effort},
        store=False,
    )
    finish_reason = _responses_finish_reason(response)
    if finish_reason == "length":
        raise ProviderTruncationError()
    # A reasoning model puts reasoning items before the function call, so search the
    # whole output. An answer that is missing or does not fit goes back as None.
    # generate() then counts a validation failure and asks again.
    output: BaseModel | None = None
    for item in getattr(response, "output", None) or ():
        arguments = getattr(item, "arguments", None)
        if getattr(item, "type", None) == "function_call" and isinstance(arguments, str):
            try:
                output = response_model.model_validate_json(arguments)
            except ValidationError:
                output = None
            break
    usage = getattr(response, "usage", None)
    return output, {
        "finish_reason": finish_reason,
        "response_id": getattr(response, "id", None),
        "usage": {
            "input_tokens": getattr(usage, "input_tokens", 0),
            "output_tokens": getattr(usage, "output_tokens", 0),
            "total_tokens": getattr(usage, "total_tokens", 0),
        }
        if usage is not None
        else None,
    }


def _responses_finish_reason(response: object) -> str | None:
    """Map a Responses API status to the finish reason that Chat Completions uses."""
    status = getattr(response, "status", None)
    if status == "completed":
        return "stop"
    if status == "incomplete":
        reason = getattr(getattr(response, "incomplete_details", None), "reason", None)
        return "length" if reason == "max_output_tokens" else reason
    return status if isinstance(status, str) else None


def _strict_wire_response_model(
    response_model: type[T],
    request_schema: Mapping[str, object],
) -> type[T]:
    wire_model = create_model(
        f"{response_model.__name__}StrictWire",
        __base__=response_model,
    )

    def model_json_schema(
        cls: type[BaseModel], *_args: object, **_kwargs: object
    ) -> dict[str, object]:
        schema = copy.deepcopy(dict(request_schema))
        schema["title"] = cls.__name__
        return schema

    wire_model.model_json_schema = classmethod(model_json_schema)  # type: ignore[method-assign]
    return cast(type[T], wire_model)


def _normalize_wire_output(output: object, response_model: type[T]) -> T:
    if isinstance(output, response_model):
        return cast(T, output)
    return response_model.model_validate(output)


def _fresh_transport_error(error: ProviderTransportError) -> ProviderTransportError:
    if isinstance(error, ProviderAuthenticationError):
        return ProviderAuthenticationError()
    if isinstance(error, ProviderRateLimitError):
        return ProviderRateLimitError()
    return ProviderTransportError(retryable=error.retryable)


def _split_result(result: object) -> tuple[object, object]:
    if isinstance(result, tuple) and len(result) == 2:
        return result
    return result, {}


def _metadata_value(metadata: object, name: str) -> str | None:
    value = metadata.get(name) if isinstance(metadata, Mapping) else getattr(metadata, name, None)
    return value if isinstance(value, str) else None


def _usage(metadata: object) -> NormalizedUsage | None:
    raw = (
        metadata.get("usage") if isinstance(metadata, Mapping) else getattr(metadata, "usage", None)
    )
    if raw is None:
        return None

    def value(name: str) -> int:
        item = raw.get(name, 0) if isinstance(raw, Mapping) else getattr(raw, name, 0)
        return item if isinstance(item, int) and not isinstance(item, bool) and item >= 0 else 0

    input_tokens = value("input_tokens")
    output_tokens = value("output_tokens")
    total_tokens = value("total_tokens") or input_tokens + output_tokens
    total_tokens = max(total_tokens, input_tokens + output_tokens)
    return NormalizedUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
    )


def _classify_transport_error(error: Exception) -> ProviderTransportError:
    status = getattr(error, "status_code", None)
    if not isinstance(status, int):
        text = str(error)
        status = next(
            (code for code in (401, 403, 408, 429, 500, 502, 503, 504) if str(code) in text), None
        )
    if status in {401, 403}:
        return ProviderAuthenticationError()
    if status == 429:
        return ProviderRateLimitError()
    retryable = (
        isinstance(error, TimeoutError | ConnectionError)
        or _is_sdk_connection_error(error)
        or (isinstance(status, int) and (status == 408 or status >= 500))
    )
    details = _api_error_details(error)
    if details:
        return ProviderApiError(retryable=retryable, details=details)
    return ProviderTransportError(retryable=retryable)


def _api_error_details(error: Exception) -> dict[str, str | int]:
    """Return the HTTP status and the API error type, code and param of an SDK error.

    The function does not read the message, the headers or the request. It keeps a
    value only if the value is a short identifier.
    """
    status = getattr(error, "status_code", None)
    module, _name = _exception_identity(error)
    if module not in _SDK_MODULES or not isinstance(status, int) or isinstance(status, bool):
        return {}
    body = getattr(error, "body", None)
    fields = body if isinstance(body, Mapping) else {}
    details: dict[str, str | int] = {"http_status": status}
    for key, field in (
        ("api_error_type", "type"),
        ("api_error_code", "code"),
        ("api_error_param", "param"),
    ):
        value = _safe_api_fact(fields.get(field))
        if value is not None:
            details[key] = value
    return details


def _safe_api_fact(value: object) -> str | None:
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if isinstance(value, str) and _API_FACT.fullmatch(value):
        return value
    return None


def _unwrap_retry_wrapper(error: Exception) -> Exception:
    """Return the error that a retry wrapper holds, unless that error is a parse failure.

    Instructor wraps every error of the SDK call in InstructorRetryException. It does
    this even when it makes no retry. The caller must classify the SDK error and not the
    wrapper. A parse failure keeps the wrapper, because it is a validation failure.
    """
    current = error
    for _ in range(_MAX_WRAPPER_DEPTH):
        if _exception_identity(current) not in _RETRY_WRAPPERS:
            return current
        held = _held_error(current)
        if held is None or _is_parse_failure(held):
            return error
        current = held
    return error


def _held_error(wrapper: Exception) -> Exception | None:
    held = wrapper.args[0] if wrapper.args else None
    if not isinstance(held, Exception):
        held = wrapper.__cause__
    return held if isinstance(held, Exception) else None


def _is_parse_failure(error: Exception) -> bool:
    """Return whether the model answered but the answer does not fit the response model.

    Instructor uses assert statements to reject an answer that has no usable tool call.
    """
    return isinstance(error, ValidationError | JSONDecodeError | AssertionError) or (
        _exception_identity(error) in _INSTRUCTOR_PARSE_ERRORS
    )


def _exception_identity(error: BaseException) -> tuple[str, str]:
    error_type = type(error)
    return error_type.__module__.split(".", maxsplit=1)[0], error_type.__name__


def _is_sdk_connection_error(error: BaseException) -> bool:
    module, name = _exception_identity(error)
    return module in _SDK_MODULES and name in {
        "APIConnectionError",
        "APITimeoutError",
    }


def _is_provider_validation_error(error: BaseException) -> bool:
    identity = _exception_identity(error)
    return identity in _RETRY_WRAPPERS or identity == ("instructor", "ValidationError")


def _is_provider_truncation_error(error: BaseException) -> bool:
    if isinstance(error, ProviderTruncationError):
        return True
    module, name = _exception_identity(error)
    return module == "instructor" and name == "IncompleteOutputException"


async def _retry_delay(retry: RetryConfig, attempt: int) -> None:
    delay = min(
        retry.max_delay_seconds,
        retry.initial_delay_seconds * (2 ** max(0, attempt - 1)),
    )
    if delay:
        await asyncio.sleep(delay)


def _validate_default_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    if headers is None:
        return {}
    validated: dict[str, str] = {}
    for name, value in headers.items():
        if name.casefold() not in _ALLOWED_DEFAULT_HEADERS:
            raise ValueError("custom provider header is not in the allowlist")
        if not isinstance(value, str) or not value.strip():
            raise ValueError("custom provider header values must not be empty")
        validated[name] = value
    return validated


def _validate_provider_base_url(value: str, *, label: str) -> str:
    try:
        parsed = urlsplit(value)
        if parsed.scheme.casefold() != "https":
            raise ValueError(f"{label} must use HTTPS")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError(f"{label} must not contain user information")
        if parsed.fragment:
            raise ValueError(f"{label} must not contain a fragment")
        if any(
            is_sensitive_query_key(key)
            for key, _item in parse_qsl(parsed.query, keep_blank_values=True)
        ):
            raise ValueError(f"{label} must not contain sensitive query parameters")
    except ValueError as error:
        message = str(error)
    else:
        return value
    raise ValueError(message) from None


__all__ = ["InstructorOpenAIProvider", "OpenAICompatiblePreset"]
