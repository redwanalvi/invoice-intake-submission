from __future__ import annotations

from dataclasses import replace
import json
import re
from pathlib import Path
from threading import get_ident

import httpx
import pytest

from tests.conftest import InProcessClient
from tests.factories import (
    TEST_PARTNERS,
    TEST_TAX_CODES,
    invoice_extraction,
    persist_verified_fixture,
)

import app.main as main_module
from app.main import create_app
from app.gemini import GeminiExtractor
from app.storage import DocumentStore
from app.models import VisualAssessment


class FakeAccountingClient:
    registrations: list[dict[str, object]] = []

    def __init__(self, settings):
        self.settings = settings

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def health(self):
        return {"status": "ok"}

    def partners(self):
        return TEST_PARTNERS

    def tax_codes(self):
        return TEST_TAX_CODES

    def invoices(self):
        return []

    def register_invoice(self, payload):
        type(self).registrations.append(payload)
        return {
            "accounting_id": "ACC-REVIEW-1",
            "partner_code": payload["partner_code"],
            "invoice_number": payload["invoice_number"],
            "issue_date": payload["issue_date"],
            "due_date": payload["due_date"],
            "subtotal": payload["subtotal"],
            "tax_amount": payload["tax_amount"],
            "total_amount": payload["total_amount"],
            "line_count": len(payload["lines"]),
        }


class NoCallExtractor:
    calls = 0

    def extract(self, _prepared):
        type(self).calls += 1
        raise AssertionError("Review must reuse the persisted extraction")


def _app_client(
    settings,
    monkeypatch,
    *,
    headline_total: str = "17",
    registration_mode: str = "auto",
    content_type: str = "application/pdf",
):
    settings = replace(
        settings, accounting_api_key="test-key", registration_mode=registration_mode
    )
    store = DocumentStore(settings)
    document_id, original = persist_verified_fixture(
        store,
        suffix=f"review-{headline_total}-{content_type}".encode(),
        headline_total=headline_total,
        content_type=content_type,
    )
    FakeAccountingClient.registrations = []
    NoCallExtractor.calls = 0
    monkeypatch.setattr(main_module, "AccountingClient", FakeAccountingClient)
    client = InProcessClient(create_app(settings, store, NoCallExtractor()))
    return client, store, document_id, original


def test_review_displays_original_source_and_actual_master_choices(settings, monkeypatch) -> None:
    client, store, document_id, _ = _app_client(settings, monkeypatch)
    document = store.get_document(document_id)
    original_bytes = store.original_path(document).read_bytes()

    page = client.get(f"/documents/{document_id}/review")
    source = client.get(f"/documents/{document_id}/source")

    assert page.status_code == 200
    assert "Extraction and verification" in page.text
    assert "株式会社テスト商事" in page.text
    assert "P-TEST" in page.text and "T10" in page.text and "T08" in page.text
    assert source.status_code == 200
    assert source.content == original_bytes


def test_corrections_are_reverified_without_model_and_require_confirmation(
    settings, monkeypatch
) -> None:
    client, store, document_id, original = _app_client(settings, monkeypatch)
    response = client.post(
        f"/documents/{document_id}/corrections",
        data={
            "revision_number": "1",
            "invoice_number": "INV-CORRECTED",
            "correction_type": "transcription_error",
            "reason": "The source number was misread.",
            "evidence": "Invoice number in the upper right of page 1.",
        },
    )

    revision = store.get_latest_revision(document_id)
    assert response.status_code == 200
    assert revision is not None and revision.revision == 2
    assert revision.verification.eligible
    assert revision.normalized.invoice_number == "INV-CORRECTED"
    assert revision.corrected and revision.corrected[0].field_path == "invoice_number"
    assert store.get_extraction(document_id)[0] == original
    assert NoCallExtractor.calls == 0
    assert FakeAccountingClient.registrations == []

    confirmed = client.post(
        f"/documents/{document_id}/confirm",
        data={"revision_number": "2", "note": "Checked against page 1."},
    )
    latest = store.get_latest_revision(document_id)
    assert confirmed.status_code == 200
    assert latest is not None and latest.confirmed
    assert latest.confirmation_note == "Checked against page 1."
    assert len(FakeAccountingClient.registrations) == 1
    assert FakeAccountingClient.registrations[0]["invoice_number"] == "INV-CORRECTED"
    assert "ACC-REVIEW-1" in confirmed.text
    assert NoCallExtractor.calls == 0


def test_blocking_findings_cannot_be_confirmed_or_registered(settings, monkeypatch) -> None:
    client, store, document_id, _ = _app_client(
        settings, monkeypatch, headline_total="999"
    )
    response = client.post(
        f"/documents/{document_id}/confirm",
        data={"revision_number": "1", "note": "Try to register anyway."},
    )
    revision = store.get_latest_revision(document_id)

    assert response.status_code == 409
    assert "Unresolved findings prevent registration" in response.text
    assert revision is not None and not revision.confirmed
    assert FakeAccountingClient.registrations == []


def test_supplier_and_tax_master_choices_create_a_reverified_revision(
    settings, monkeypatch
) -> None:
    client, store, document_id, _ = _app_client(settings, monkeypatch)
    response = client.post(
        f"/documents/{document_id}/corrections",
        data={
            "revision_number": "1",
            "partner_code": "P-OTHER",
            "tax_code__0": "T08",
            "correction_type": "transcription_error",
            "reason": "Selections were checked against the source.",
            "evidence": "Supplier block and tax marker visible on page 1.",
        },
    )
    revision = store.get_latest_revision(document_id)

    assert response.status_code == 200
    assert revision is not None
    assert revision.normalized.partner_code == "P-OTHER"
    assert revision.normalized.lines[0].tax_code == "T08"
    assert revision.corrected is not None
    assert {item.field_path for item in revision.corrected} >= {
        "supplier_name",
        "supplier_registration_number",
        "lines.0.tax_rate",
    }
    assert not revision.verification.eligible
    assert FakeAccountingClient.registrations == []


def test_later_source_discrepancy_does_not_reclassify_prior_transcription_fix(
    settings, monkeypatch
) -> None:
    client, store, document_id, _ = _app_client(settings, monkeypatch)
    client.post(
        f"/documents/{document_id}/corrections",
        data={
            "revision_number": "1",
            "invoice_number": "INV-CORRECTED",
            "correction_type": "transcription_error",
            "reason": "The source number was misread.",
            "evidence": "Invoice number in the top margin of page 1.",
        },
    )
    client.post(
        f"/documents/{document_id}/corrections",
        data={
            "revision_number": "2",
            "invoice_number": "INV-CORRECTED",
            "printed_footer_total": "18",
            "correction_type": "source_discrepancy",
            "reason": "The printed value is inconsistent with calculation.",
            "evidence": "Footer shows 18 while extracted lines total 17 on page 1.",
        },
    )

    revision = store.get_latest_revision(document_id)
    assert revision is not None and revision.revision == 3
    corrections = {item.field_path: item.correction_type for item in revision.corrected or []}
    assert corrections["invoice_number"] == "transcription_error"
    assert corrections["printed_footer_total"] == "source_discrepancy"
    assert not revision.verification.eligible
    assert FakeAccountingClient.registrations == []


def test_manual_mode_requires_approval_note_after_correction(settings, monkeypatch) -> None:
    client, store, document_id, _ = _app_client(
        settings, monkeypatch, registration_mode="manual"
    )
    client.post(
        f"/documents/{document_id}/corrections",
        data={
            "revision_number": "1",
            "invoice_number": "INV-CORRECTED",
            "correction_type": "transcription_error",
            "reason": "Source transcription checked.",
            "evidence": "Invoice number on page 1.",
        },
    )
    revision = store.get_latest_revision(document_id)
    assert revision is not None and revision.verification.eligible

    direct = client.post(
        f"/documents/{document_id}/approve",
        data={"revision_number": str(revision.revision), "note": "Direct approval."},
    )
    assert direct.status_code == 409
    page = client.get(f"/documents/{document_id}/review")
    token = re.search(r'name="review_token" value="([^"]+)"', page.text)[1]
    assert "/approve" not in client.get("/").text
    refused = client.post(
        f"/documents/{document_id}/approve",
        data={"revision_number": str(revision.revision), "note": "", "review_token": token},
    )
    assert refused.status_code == 409
    assert FakeAccountingClient.registrations == []

    approved = client.post(
        f"/documents/{document_id}/approve",
        data={"revision_number": str(revision.revision), "note": "Approved after source review.", "review_token": token},
    )
    latest = store.get_latest_revision(document_id)
    assert approved.status_code == 200
    assert latest is not None and latest.approved
    assert latest.approval_note == "Approved after source review."
    assert len(FakeAccountingClient.registrations) == 1


def test_failed_visual_assessment_requires_fresh_approval_on_review(settings, monkeypatch) -> None:
    client, store, document_id, _original_extraction = _app_client(
        settings, monkeypatch, content_type="image/jpeg"
    )
    document = store.get_document(document_id)
    extraction = store.get_extraction(document_id)[0]
    original_bytes = store.original_path(document).read_bytes()

    assert document.registration_mode == "auto"
    missing = client.get(f"/documents/{document_id}/review")
    assert "Run visual assessment" in missing.text
    assert "Approve and register" not in missing.text
    store.approve_revision(document_id, 1, "Legacy approval before assessment.")
    store.store_visual_assessment(
        document_id, VisualAssessment(model="gemini-4-hydrogen", error_code="PROVIDER_TIMEOUT")
    )
    page = client.get(f"/documents/{document_id}/review")
    token = re.search(r'name="review_token" value="([^"]+)"', page.text)[1]
    assert "The visual assessment could not finish" in page.text
    assert "The models can miss handwriting and amendments" in page.text
    assert "Approve and register" in page.text
    assert "Confirm revision and register" not in page.text

    bypass = client.post(
        f"/documents/{document_id}/confirm",
        data={"revision_number": "1", "note": "Try auto confirmation."},
    )
    assert bypass.status_code == 409
    assert FakeAccountingClient.registrations == []

    approved = client.post(
        f"/documents/{document_id}/approve",
        data={"revision_number": "1", "note": "Reviewed the original image.", "review_token": token},
    )
    revision = store.get_latest_revision(document_id)
    assert approved.status_code == 200
    assert "ACC-REVIEW-1" in approved.text
    assert revision.approved_after_visual and revision.approval_note == "Reviewed the original image."
    assert len(FakeAccountingClient.registrations) == 1
    assert store.get_extraction(document_id)[0] == extraction
    assert store.original_path(document).read_bytes() == original_bytes


def test_stale_review_revision_is_rejected(settings, monkeypatch) -> None:
    client, _store, document_id, _ = _app_client(settings, monkeypatch)
    response = client.post(
        f"/documents/{document_id}/corrections",
        data={"revision_number": "0", "invoice_number": "INV-OTHER"},
    )
    assert response.status_code == 409
    assert "reload before saving" in response.text


@pytest.mark.parametrize("assessment_recovers", [True, False])
def test_fallback_visual_retries_preserve_verification_and_registration_gates(
    settings, monkeypatch, assessment_recovers
) -> None:
    settings = replace(settings, accounting_api_key="test-key", llm_api_key="fixture-key")
    FakeAccountingClient.registrations = []
    monkeypatch.setattr(main_module, "AccountingClient", FakeAccountingClient)
    fixture = invoice_extraction()
    calls: list[str] = []
    waits: list[float] = []
    request_thread = get_ident()

    def record_wait(seconds):
        assert get_ident() != request_thread
        waits.append(seconds)

    monkeypatch.setattr("app.gemini.sleep", record_wait)
    monkeypatch.setattr("app.gemini.uniform", lambda _low, _high: 1.0)

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        model = payload["model"]
        calls.append(model)
        if model == "gemini-4-hydrogen":
            return httpx.Response(503, json={"error": {"status": "UNAVAILABLE", "message": "busy"}})
        if "inspected_pages" in payload["response_format"]["schema"]["properties"]:
            if not waits or not assessment_recovers:
                return httpx.Response(503)
            return httpx.Response(200, json={"output_text": '{"outcome":"clear","inspected_pages":[1],"observations":[]}'})
        return httpx.Response(200, json={"output_text": fixture.model_dump_json()})

    extractor = GeminiExtractor(
        settings, transport=httpx.MockTransport(respond)
    )
    client = InProcessClient(create_app(settings, extractor=extractor))
    sample = Path(__file__).resolve().parents[1] / "take-home (1)" / "invoices" / "invoice_04.jpg"
    upload = sample.read_bytes()
    result = client.post(
        "/documents", files={"file": ("fallback-fixture.jpg", upload, "image/jpeg")}
    )
    documents = DocumentStore(settings).list_documents()
    extraction_record = DocumentStore(settings).get_extraction(documents[0].id)
    revision = DocumentStore(settings).get_latest_revision(documents[0].id)

    assert result.status_code == 201
    assert calls == ["gemini-4-hydrogen", *(["gemini-3.5-flash-lite"] * (3 if assessment_recovers else 6))]
    assert extraction_record is not None
    assert extraction_record[1].model == "gemini-3.5-flash-lite"
    assert extraction_record[1].fallback_reason
    assert revision is not None and revision.verification.eligible
    assessment = DocumentStore(settings).get_visual_assessment(documents[0].id)
    assert assessment.model == "gemini-3.5-flash-lite"
    assert documents[0].registration_mode == "auto"
    if assessment_recovers:
        assert waits == [3]
        assert assessment.result.outcome == "clear"
        assert documents[0].state == "registered"
        assert len(FakeAccountingClient.registrations) == 1
    else:
        assert waits == [3, 6, 12, 24]
        assert assessment.result is None
        assert assessment.error_code == "FALLBACK_UNAVAILABLE"
        assert "Awaiting human approval" in result.text
        assert FakeAccountingClient.registrations == []


@pytest.mark.parametrize(
    ("case", "expected_status", "risk"),
    [
        ("text", "Registered", None),
        ("stamp", "Registered", "clear"),
        ("amendment", "Registration blocked", "material"),
        ("unreadable", "Registration blocked", "uncertain"),
        ("malformed", "Awaiting human approval", "INVALID_MODEL_OUTPUT"),
        ("failed", "Awaiting human approval", "PROVIDER_TIMEOUT"),
    ],
)
def test_upload_status_and_visual_risk_gate(settings, monkeypatch, case, expected_status, risk):
    from tests.test_intake import _jpeg_bytes, _pdf_bytes

    settings = replace(settings, accounting_api_key="test-key", llm_api_key="fixture-key")
    FakeAccountingClient.registrations = []
    monkeypatch.setattr(main_module, "AccountingClient", FakeAccountingClient)
    fixture = invoice_extraction()
    visual_calls = []

    def respond(request):
        payload = json.loads(request.content)
        if "inspected_pages" not in payload["response_format"]["schema"]["properties"]:
            return httpx.Response(200, json={"output_text": fixture.model_dump_json()})
        visual_calls.append(payload)
        if case == "failed":
            raise httpx.ReadTimeout("fixture timeout", request=request)
        field, mark, impact = {
            "stamp": ("administrative note", "administrative stamp", "administrative"),
            "amendment": ("bank or payment details", "handwritten addition", "potentially material"),
            "unreadable": ("amounts", "unreadable region", "uncertain"),
            "malformed": ("amounts", "overwritten", "potentially material"),
        }[case]
        result = {
            "outcome": risk if case != "malformed" else "clear",
            "inspected_pages": [1],
            "observations": [{"page": 1, "field": field, "mark": mark, "region": "bottom", "impact": impact}],
        }
        return httpx.Response(200, json={"output_text": json.dumps(result)})

    store = DocumentStore(settings)
    extractor = GeminiExtractor(settings, transport=httpx.MockTransport(respond))
    client = InProcessClient(create_app(settings, store, extractor))
    if case == "text":
        # The next request can succeed even after one file failed validation.
        invalid = client.post("/documents", files={"file": ("bad.pdf", b"bad", "application/pdf")})
        assert invalid.status_code == 400
    upload = ("invoice.pdf", _pdf_bytes(), "application/pdf") if case == "text" else (
        "invoice.jpg", _jpeg_bytes(), "image/jpeg",
    )
    response = client.post("/documents", files={"file": upload}, headers={"Accept": "application/json"})
    assert response.status_code == 201
    result = response.json()
    assert result["status"] == expected_status
    document = store.list_documents()[0]
    review = client.get(result["review_url"])
    assessment = store.get_visual_assessment(document.id)
    assert len(visual_calls) == (case != "text")
    if risk is None:
        assert assessment is None
    else:
        assert (assessment.result.outcome if assessment.result else assessment.error_code) == risk
    assert store.get_extraction(document.id)[0] == fixture
    if expected_status == "Registered":
        assert len(FakeAccountingClient.registrations) == 1
        assert result["accounting_id"] == "ACC-REVIEW-1"
        assert "請求書番号" in review.text and "株式会社テスト商事" in review.text
        assert "/corrections" not in review.text and "/approve" not in review.text
    else:
        assert FakeAccountingClient.registrations == []
        assert result["accounting_id"] is None
    if case in ("amendment", "unreadable"):
        assert "/approve" not in review.text
        assert "/confirm" not in review.text
        client.post(f"/documents/{document.id}/reverify", data={"revision_number": "1"})
        assert store.get_visual_assessment(document.id) == assessment
        assert len(visual_calls) == 1
        assert FakeAccountingClient.registrations == []
