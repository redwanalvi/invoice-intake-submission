from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from sys import float_info

import httpx
import pytest

from app.extraction import PreparedDocument, PreparedPage
from app.gemini import (
    DEFAULT_FALLBACK_MODEL,
    DEFAULT_MODEL,
    ENDPOINT,
    GeminiExtractionError,
    GeminiExtractor,
    _retry_delay_from_text,
)
from app.storage import DocumentStore
from tests.factories import invoice_extraction


@pytest.fixture
def retry_clock(monkeypatch):
    now = 0.0
    waits = []

    def advance(seconds):
        nonlocal now
        now += seconds

    def sleep(seconds):
        waits.append(seconds)
        advance(seconds)

    monkeypatch.setattr("app.gemini.monotonic", lambda: now)
    monkeypatch.setattr("app.gemini.sleep", sleep)
    monkeypatch.setattr("app.gemini.uniform", lambda _low, _high: 1.0)
    return waits, advance


def prepared_page() -> PreparedDocument:
    return PreparedDocument(
        content_type="application/pdf",
        pages=(
            PreparedPage(
                page_number=1,
                embedded_text="補足テキスト",
                image_bytes=b"\x89PNG\r\n\x1a\nfixture-image",
                image_media_type="image/png",
                width=10,
                height=10,
            ),
        ),
    )


def test_gemini_uses_phase5_format_and_validates_schema(settings) -> None:
    fixture = invoice_extraction()
    observed: dict[str, object] = {}
    models: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        observed["url"] = str(request.url)
        observed["api_key_header_present"] = bool(request.headers.get("x-goog-api-key"))
        observed["payload"] = json.loads(request.content)
        models.append(str(observed["payload"]["model"]))
        return httpx.Response(
            200,
            headers={"x-request-id": "test-request"},
            json={"output_text": fixture.model_dump_json()},
        )

    extractor = GeminiExtractor(
        replace(settings, llm_api_key="fixture-key", llm_model=""),
        transport=httpx.MockTransport(respond),
    )

    extraction, metadata = extractor.extract(prepared_page())

    assert extraction == fixture
    assert metadata.provider == "gemini"
    assert metadata.model == DEFAULT_MODEL
    assert metadata.fallback_reason is None
    assert models == [DEFAULT_MODEL]
    assert metadata.request_id == "test-request"
    assert observed["url"] == ENDPOINT
    assert observed["api_key_header_present"] is True
    payload = observed["payload"]
    assert isinstance(payload, dict)
    assert payload["store"] is False
    assert payload["model"] == DEFAULT_MODEL
    assert payload["input"][1]["text"].startswith("[Page 1]")
    assert payload["input"][2]["type"] == "image"
    assert payload["response_format"]["mime_type"] == "application/json"


@pytest.mark.parametrize(
    ("status", "expected_code"),
    [
        (429, "FALLBACK_RATE_LIMITED"),
        (503, "FALLBACK_UNAVAILABLE"),
        (403, "PROVIDER_AUTH"),
    ],
)
def test_gemini_http_failures_include_safe_provider_error_details(
    settings, retry_clock, caplog, status: int, expected_code: str
) -> None:
    secret = "fixture-key"
    extractor = GeminiExtractor(
        replace(settings, llm_api_key=secret),
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                status,
                json={
                    "error": {
                        "status": "UNAVAILABLE",
                        "message": f"temporary issue, key {secret}",
                    }
                },
            )
        ),
    )

    with pytest.raises(GeminiExtractionError) as error:
        extractor.extract(prepared_page())

    assert error.value.code == expected_code
    assert "UNAVAILABLE" in str(error.value)
    assert "temporary issue" in str(error.value)
    assert secret not in str(error.value)
    assert "[redacted]" in str(error.value)
    assert secret not in (error.value.provider_detail or "")
    assert secret not in caplog.text
    assert "temporary issue" not in caplog.text


def test_gemini_invalid_output_never_becomes_extraction(settings) -> None:
    extractor = GeminiExtractor(
        replace(settings, llm_api_key="fixture-key"),
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"output_text": "not-json"})
        ),
    )

    with pytest.raises(GeminiExtractionError) as error:
        extractor.extract(prepared_page())

    assert error.value.code == "INVALID_MODEL_OUTPUT"


def test_hydrogen_503_falls_back_once_and_records_model_and_reason(settings) -> None:
    fixture = invoice_extraction()
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        calls.append(model)
        if model == DEFAULT_MODEL:
            return httpx.Response(503, json={"error": {"status": "UNAVAILABLE", "message": "busy"}})
        return httpx.Response(200, json={"output_text": fixture.model_dump_json()})

    extractor = GeminiExtractor(
        replace(settings, llm_api_key="fixture-key"),
        transport=httpx.MockTransport(respond),
    )
    extraction, metadata = extractor.extract(prepared_page())

    assert extraction == fixture
    assert calls == [DEFAULT_MODEL, "gemini-3.5-flash-lite"]
    assert metadata.model == "gemini-3.5-flash-lite"
    assert metadata.fallback_error_code == "HTTP_503"
    assert "HTTP 503" in (metadata.fallback_reason or "")
    assert metadata.fallback_error_detail and "busy" in metadata.fallback_error_detail


def test_temporary_hydrogen_503_does_not_block_next_invoice(settings) -> None:
    fixture = invoice_extraction()
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        calls.append(model)
        if model == DEFAULT_MODEL and calls.count(DEFAULT_MODEL) == 1:
            return httpx.Response(503, json={"error": {"status": "UNAVAILABLE", "message": "busy"}})
        return httpx.Response(200, json={"output_text": fixture.model_dump_json()})

    extractor = GeminiExtractor(
        replace(settings, llm_api_key="fixture-key"),
        transport=httpx.MockTransport(respond),
    )
    first = extractor.extract(prepared_page())[1]
    second = extractor.extract(prepared_page())[1]

    assert first.model == "gemini-3.5-flash-lite"
    assert second.model == DEFAULT_MODEL
    assert calls == [DEFAULT_MODEL, "gemini-3.5-flash-lite", DEFAULT_MODEL]


@pytest.mark.parametrize("status", [429, 503])
def test_primary_throttle_immediately_uses_fallback_without_retry(
    settings, retry_clock, status: int
) -> None:
    fixture = invoice_extraction()
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        calls.append(model)
        if model == DEFAULT_MODEL:
            return httpx.Response(status, headers={"Retry-After": "60"})
        return httpx.Response(200, json={"output_text": fixture.model_dump_json()})

    extractor = GeminiExtractor(
        replace(settings, llm_api_key="fixture-key"),
        transport=httpx.MockTransport(respond),
    )
    _, metadata = extractor.extract(prepared_page())

    assert calls == [DEFAULT_MODEL, "gemini-3.5-flash-lite"]
    assert metadata.model == "gemini-3.5-flash-lite"
    assert retry_clock[0] == []


class MemoryQuotaStore:
    def __init__(self) -> None:
        self.blocks: dict[str, dict[str, str | None]] = {}

    def get_model_quota_block(self, model: str):
        return self.blocks.get(model)

    def set_model_quota_block(self, model: str, blocked_until, reason: str) -> None:
        self.blocks[model] = {
            "blocked_until": blocked_until.isoformat() if blocked_until else None,
            "reason": reason,
        }


def test_daily_quota_bypasses_primary_until_provider_reset(settings) -> None:
    fixture = invoice_extraction()
    quota_store = MemoryQuotaStore()
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        calls.append(model)
        if model == DEFAULT_MODEL and len(calls) == 1:
            return httpx.Response(
                429,
                json={"error": {"status": "RESOURCE_EXHAUSTED", "message": "limit reached: 20 requests per day; retry in 60s"}},
            )
        return httpx.Response(200, json={"output_text": fixture.model_dump_json()})

    extractor = GeminiExtractor(
        replace(settings, llm_api_key="fixture-key"),
        transport=httpx.MockTransport(respond),
        quota_store=quota_store,
    )
    _, first = extractor.extract(prepared_page())
    _, second = extractor.extract(prepared_page())
    assert first.model == second.model == "gemini-3.5-flash-lite"
    assert first.fallback_reason and "daily quota" in first.fallback_reason
    assert calls == [DEFAULT_MODEL, "gemini-3.5-flash-lite", "gemini-3.5-flash-lite"]

    quota_store.set_model_quota_block(
        DEFAULT_MODEL, datetime.now(timezone.utc) - timedelta(seconds=1), "reset"
    )
    _, after_reset = extractor.extract(prepared_page())
    assert after_reset.model == DEFAULT_MODEL
    assert calls[-1] == DEFAULT_MODEL


@pytest.mark.parametrize(
    ("status", "expected"), [(429, "FALLBACK_RATE_LIMITED"), (503, "FALLBACK_UNAVAILABLE")]
)
def test_fallback_throttle_stops_after_five_attempts(
    settings, retry_clock, status: int, expected: str
) -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        calls.append(model)
        return httpx.Response(status, json={"error": {"status": "BUSY", "message": "try later"}})

    extractor = GeminiExtractor(
        replace(settings, llm_api_key="fixture-key"),
        transport=httpx.MockTransport(respond),
    )
    with pytest.raises(GeminiExtractionError) as error:
        extractor.extract(prepared_page())
    assert error.value.code == expected
    assert calls == [DEFAULT_MODEL, *([DEFAULT_FALLBACK_MODEL] * 5)]
    assert retry_clock[0] == [3, 6, 12, 24]


def test_both_known_daily_quotas_stop_before_provider_request(settings) -> None:
    quota_store = MemoryQuotaStore()
    expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    quota_store.set_model_quota_block(DEFAULT_MODEL, expiry, "daily limit")
    quota_store.set_model_quota_block("gemini-3.5-flash-lite", expiry, "daily limit")
    calls: list[str] = []

    extractor = GeminiExtractor(
        replace(settings, llm_api_key="fixture-key"),
        transport=httpx.MockTransport(lambda request: calls.append("called") or httpx.Response(500)),
        quota_store=quota_store,
    )
    with pytest.raises(GeminiExtractionError) as error:
        extractor.extract(prepared_page())
    assert error.value.code == "ALL_MODELS_QUOTA_EXHAUSTED"
    assert calls == []


def test_legacy_quota_error_finds_numeric_reset_after_generic_retry_phrase() -> None:
    detail = (
        "Gemini rate limit reached; retry after the provider reset. Provider response: "
        "limit reached (20 requests per day). Please retry in 10h27m31s."
    )
    assert _retry_delay_from_text(detail) == 10 * 3600 + 27 * 60 + 31


@pytest.mark.parametrize("status", [429, 503])
def test_temporary_fallback_failure_recovers_without_persisting_a_block(
    settings, retry_clock, status
) -> None:
    fixture = invoice_extraction()
    quota_store = MemoryQuotaStore()
    calls = []

    def respond(request):
        calls.append(json.loads(request.content)["model"])
        if len(calls) == 1:
            return httpx.Response(503)
        if len(calls) == 2:
            return httpx.Response(status, json={"error": {
                "status": "RESOURCE_EXHAUSTED",
                "message": "Quota exhausted",
                "details": [{
                    "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                    "violations": [{"quotaId": "GenerateRequestsPerMinutePerProject"}],
                }],
            }})
        return httpx.Response(200, json={"output_text": fixture.model_dump_json()})

    extractor = GeminiExtractor(
        replace(settings, llm_api_key="fixture-key"),
        transport=httpx.MockTransport(respond),
        quota_store=quota_store,
    )
    assert extractor.extract(prepared_page())[0] == fixture
    assert calls == [DEFAULT_MODEL, DEFAULT_FALLBACK_MODEL, DEFAULT_FALLBACK_MODEL]
    assert retry_clock[0] == [3]
    assert quota_store.blocks == {}


@pytest.mark.parametrize(
    ("header", "rpc", "message", "expected"),
    [
        ("17", "11s", "Retry in 8s", 17),
        ("7", "19.25s", "Retry in 8s", 19.25),
        ("7", "11s", "Retry in 25s", 25),
        ("date", None, "", 45),
        ("-2", "-20s", "Retry in -25s", 3),
        ("NaN", "Infinitys", "Retry in 7seconds", 3),
        ("Infinity", "bogus", "Retry in 8s", 8),
        ("1_000", None, "Retry in 8s", 8),
        ("not a date", ["bad"], "", 3),
    ],
)
def test_fallback_uses_longest_valid_provider_delay(
    settings, retry_clock, monkeypatch, header, rpc, message, expected
) -> None:
    fixed_now = datetime(2026, 12, 9, tzinfo=timezone.utc)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now

    monkeypatch.setattr("app.gemini.datetime", FixedDatetime)
    if header == "date":
        header = format_datetime(fixed_now + timedelta(seconds=45), usegmt=True)
    responses = iter([
        httpx.Response(503),
        httpx.Response(503, headers={"Retry-After": header}, json={"error": {
            "message": message,
            "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": rpc}],
        }}),
        httpx.Response(200, json={"output_text": invoice_extraction().model_dump_json()}),
    ])
    extractor = GeminiExtractor(
        replace(settings, llm_api_key="fixture-key"),
        transport=httpx.MockTransport(lambda _request: next(responses)),
    )

    extractor.extract(prepared_page())

    assert retry_clock[0] == [expected]


@pytest.mark.parametrize(
    ("hints", "expected_waits"),
    [(["9" * 400], []), (["60", "31"], [60]), (["60", "30"], [60])],
)
def test_retry_delay_that_would_exhaust_wait_budget_preserves_failure(
    settings, retry_clock, hints, expected_waits
) -> None:
    failures = [
        httpx.Response(503, headers={"Retry-After": hint}, json={"error": {"message": "Try again later"}})
        for hint in hints
    ]
    responses = iter([httpx.Response(429), *failures])
    extractor = GeminiExtractor(
        replace(settings, llm_api_key="fixture-key"),
        transport=httpx.MockTransport(lambda _request: next(responses)),
    )

    with pytest.raises(GeminiExtractionError) as error:
        extractor.extract(prepared_page())

    assert error.value.code == "FALLBACK_UNAVAILABLE"
    assert error.value.retry_after_seconds == min(float(hints[-1]), float_info.max)
    assert "Try again later" in str(error.value)
    assert retry_clock[0] == expected_waits


def test_provider_durations_reduce_retry_window_and_phase_timeouts(settings, retry_clock) -> None:
    waits, advance = retry_clock
    timeouts = []

    def respond(request):
        timeouts.append(request.extensions["timeout"])
        advance({1: 100, 2: 110, 3: 62}[len(timeouts)])
        return httpx.Response(503)

    extractor = GeminiExtractor(
        replace(settings, llm_api_key="fixture-key"),
        transport=httpx.MockTransport(respond),
    )
    with pytest.raises(GeminiExtractionError) as error:
        extractor.extract(prepared_page())

    assert error.value.code == "FALLBACK_UNAVAILABLE"
    assert waits == [3]
    assert [timeout["read"] for timeout in timeouts] == [120, 120, 67]
    assert timeouts[-1] == {"connect": 10, "read": 67, "write": 67, "pool": 67}


@pytest.mark.parametrize(
    ("retry_hint", "has_expiry"), [(None, False), ("3600", True), ("9" * 400, False)],
    ids=["no-reset", "provider-reset", "unrepresentable-reset"],
)
def test_structured_fallback_daily_quota_stops_and_persists(
    settings, retry_clock, retry_hint, has_expiry
) -> None:
    settings = replace(settings, llm_api_key="fixture-key")
    store = DocumentStore(settings)
    responses = iter([
        httpx.Response(429, json={"error": {"message": "Daily quota exceeded"}}),
        httpx.Response(429, headers={"Retry-After": retry_hint} if retry_hint else {}, json={"error": {
            "status": "RESOURCE_EXHAUSTED",
            "message": "Quota exhausted",
            "details": [{
                "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel"}],
            }],
        }}),
    ])
    transport = httpx.MockTransport(lambda _request: next(responses))
    extractor = GeminiExtractor(settings, transport=transport, quota_store=store)

    with pytest.raises(GeminiExtractionError) as error:
        extractor.extract(prepared_page())
    assert error.value.code == "FALLBACK_RATE_LIMITED"
    assert error.value.daily_quota_exhausted
    assert retry_clock[0] == []

    reopened = DocumentStore(settings)
    block = reopened.get_model_quota_block(DEFAULT_FALLBACK_MODEL)
    assert block is not None
    assert bool(block["blocked_until"]) is has_expiry
    if has_expiry:
        assert datetime.fromisoformat(block["blocked_until"]) > datetime.now(timezone.utc)
    with pytest.raises(GeminiExtractionError) as error:
        GeminiExtractor(settings, transport=transport, quota_store=reopened).extract(prepared_page())
    assert error.value.code == "ALL_MODELS_QUOTA_EXHAUSTED"


def test_old_generic_quota_block_does_not_bypass_primary(settings, retry_clock) -> None:
    store = MemoryQuotaStore()
    store.set_model_quota_block(
        DEFAULT_MODEL, None, "RESOURCE_EXHAUSTED — Quota exhausted"
    )
    extractor = GeminiExtractor(
        replace(settings, llm_api_key="fixture-key"), quota_store=store,
        transport=httpx.MockTransport(lambda _request: httpx.Response(
            200, json={"output_text": invoice_extraction().model_dump_json()},
        )),
    )
    assert extractor.extract(prepared_page())[1].model == DEFAULT_MODEL
    assert retry_clock[0] == []


@pytest.mark.parametrize("use_fallback", [False, True])
@pytest.mark.parametrize(
    ("status", "expected"),
    [(400, "PROVIDER_REJECTED"), (401, "PROVIDER_AUTH"), (403, "PROVIDER_AUTH"),
     (404, "PROVIDER_REJECTED"), (200, "INVALID_MODEL_OUTPUT")],
)
def test_credentials_requests_and_invalid_output_never_retry(
    settings, retry_clock, use_fallback, status, expected
) -> None:
    calls = []

    def respond(request):
        model = json.loads(request.content)["model"]
        calls.append(model)
        if use_fallback and model == DEFAULT_MODEL:
            return httpx.Response(503)
        return httpx.Response(status, json={"output_text": "not-json"})

    extractor = GeminiExtractor(
        replace(settings, llm_api_key="fixture-key"), transport=httpx.MockTransport(respond)
    )
    with pytest.raises(GeminiExtractionError) as error:
        extractor.extract(prepared_page())
    assert error.value.code == (f"FALLBACK_{expected}" if use_fallback else expected)
    assert calls == ([DEFAULT_MODEL, DEFAULT_FALLBACK_MODEL] if use_fallback else [DEFAULT_MODEL])
    assert retry_clock[0] == []
