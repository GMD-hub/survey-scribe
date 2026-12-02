"""The diagnostic of a failed block shows why the provider refused a request.

A provider can refuse a request with a 400. For example, a model can reject the max_tokens
setting. The adapter keeps the HTTP status and the API error type, code and param on its
error. The pipeline copies these facts to the provider_failed diagnostic.
"""

from __future__ import annotations

from datetime import date

import pytest

from survey_scribe.pipeline import ExtractedMetadata, ExtractionPipeline
from survey_scribe.providers.capabilities import CapabilityEvidence, ModelCapabilities
from survey_scribe.providers.openai_compatible import ProviderApiError
from survey_scribe.providers.testing import DeterministicFakeProvider, FakeRequest
from survey_scribe.results import DiagnosticCode, ResultStatus
from survey_scribe.sources.base import SourceBlock, SourceDocument, SourceProvenance

MAX_TOKENS_REFUSAL = {
    "http_status": 400,
    "api_error_type": "invalid_request_error",
    "api_error_code": "unsupported_parameter",
    "api_error_param": "max_tokens",
}


def _capabilities() -> ModelCapabilities:
    return ModelCapabilities(
        provider="fake",
        model="api-error-fake-v1",
        structured_output=True,
        strict_schema=True,
        max_input_tokens=200_000,
        max_output_tokens=8_192,
        supported_generation_settings=frozenset({"temperature", "max_output_tokens", "seed"}),
        evidence=CapabilityEvidence.verified,
        tested_sdk_version="fake-1",
    )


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


@pytest.mark.asyncio
async def test_refused_request_shows_the_api_error_facts_in_the_diagnostic() -> None:
    async def respond(request: FakeRequest) -> object:
        if request.response_model is ExtractedMetadata:
            return ExtractedMetadata(
                survey_id="TST_2026_SYN",
                country_code="TST",
                year=2026,
                survey_name="Synthetic Survey",
            )
        raise ProviderApiError(retryable=False, details=MAX_TOKENS_REFUSAL)

    result = await ExtractionPipeline(
        DeterministicFakeProvider(capabilities=_capabilities(), responder=respond),
        extraction_date=date(2026, 9, 3),
    ).extract(_document())

    assert result.status is ResultStatus.failed
    [failed_block] = result.failed_blocks
    [diagnostic] = [
        item for item in result.diagnostics if item.code is DiagnosticCode.provider_failed
    ]
    assert diagnostic.details["retryable"] is False
    assert dict(diagnostic.details) == {
        "block_id": failed_block.block_id,
        "reason": "PROVIDER_TRANSPORT_FAILED",
        "retryable": False,
        **MAX_TOKENS_REFUSAL,
    }
