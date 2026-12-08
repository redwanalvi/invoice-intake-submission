from __future__ import annotations

import hashlib
from dataclasses import replace
import io
import json
import sqlite3
from pathlib import Path

import fitz
import httpx
from tests.conftest import InProcessClient
from PIL import Image

from app.main import create_app
from app.gemini import GeminiExtractor
from app.storage import DocumentStore
from app.registration import needs_visual_assessment
from tests.factories import TEST_PARTNERS, TEST_TAX_CODES, invoice_extraction


SAMPLES = Path(__file__).resolve().parents[1] / "take-home (1)" / "invoices"


def _pdf_bytes() -> bytes:
    document = fitz.open()
    page = document.new_page()
    page.insert_text((72, 72), "Invoice test")
    data = document.tobytes()
    document.close()
    return data


def _jpeg_bytes() -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (40, 30), color="white").save(output, format="JPEG")
    return output.getvalue()


def test_app_starts_without_llm_key_and_blocks_registration(settings) -> None:
    client = InProcessClient(create_app(settings))

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["llm_configured"] is False
    assert response.json()["registration_mode"] == "auto"
    assert response.json()["registration_ready"] is False
    assert client.get("/").status_code == 200
    assert client.post("/invoices", json={}).status_code == 404


def test_upload_persists_original_and_metadata(settings) -> None:
    client = InProcessClient(create_app(settings))
    data = _pdf_bytes()

    response = client.post(
        "/documents",
        files={"file": ("../../unsafe.pdf", data, "application/pdf")},
    )

    assert response.status_code == 201
    records = DocumentStore(settings).list_documents()
    assert len(records) == 1
    record = records[0]
    assert record.original_filename == "unsafe.pdf"
    assert record.file_hash == hashlib.sha256(data).hexdigest()
    assert record.page_count == 1
    assert record.embedded_text_page_count == 1
    assert record.state == "extraction_failed"
    assert "MISSING_PROVIDER_KEY" in (record.processing_error or "")
    assert DocumentStore(settings).original_path(record).read_bytes() == data


def test_identical_upload_reuses_existing_record(settings) -> None:
    client = InProcessClient(create_app(settings))
    data = (SAMPLES / "invoice_04.jpg").read_bytes()
    upload = {"file": ("invoice_04.jpg", data, "image/jpeg")}

    first = client.post("/documents", files=upload)
    second = client.post("/documents", files=upload)

    assert first.status_code == 201
    assert second.status_code == 200
    assert "already received" in second.text
    assert len(DocumentStore(settings).list_documents()) == 1


def test_bad_upload_and_size_limit_are_rejected(settings) -> None:
    client = InProcessClient(create_app(settings))

    invalid = client.post(
        "/documents",
        files={"file": ("invoice.pdf", b"not a pdf", "application/pdf")},
    )
    assert invalid.status_code == 400

    settings = replace(settings, max_upload_bytes=5)
    client = InProcessClient(create_app(settings))
    oversized = client.post(
        "/documents",
        files={"file": ("invoice.jpg", _jpeg_bytes(), "image/jpeg")},
    )
    assert oversized.status_code == 413
    assert DocumentStore(settings).list_documents() == []


def test_metadata_persists_after_store_reinitialization(settings) -> None:
    client = InProcessClient(create_app(settings))
    data = _pdf_bytes()
    client.post(
        "/documents",
        files={"file": ("invoice.pdf", data, "application/pdf")},
    )

    reopened_store = DocumentStore(settings)

    assert len(reopened_store.list_documents()) == 1
    with sqlite3.connect(settings.database_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1


def test_upload_extension_must_match_file_content(settings) -> None:
    client = InProcessClient(create_app(settings))

    response = client.post(
        "/documents",
        files={"file": ("invoice.jpg", _pdf_bytes(), "image/jpeg")},
    )

    assert response.status_code == 400
    assert DocumentStore(settings).list_documents() == []


def test_pdf_with_image_only_page_is_eligible_for_visual_assessment(settings) -> None:
    source = fitz.open()
    first = source.new_page()
    first.insert_text((72, 72), "Text layer on page one")
    source.new_page()
    data = source.tobytes()
    source.close()
    client = InProcessClient(create_app(settings))

    response = client.post(
        "/documents", files={"file": ("mixed-pages.pdf", data, "application/pdf")}
    )
    document = DocumentStore(settings).list_documents()[0]

    assert response.status_code == 201
    assert document.page_count == 2
    assert document.embedded_text_page_count == 1
    assert document.registration_mode == "auto"
    assert needs_visual_assessment(document)


def test_all_supplied_invoices_through_upload_and_persistence(settings) -> None:
    client = InProcessClient(create_app(settings))
    expected = {
        "invoice_01.pdf": (1, 1),
        "invoice_02.pdf": (2, 2),
        "invoice_03.pdf": (1, 1),
        "invoice_04.jpg": (1, 0),
        "invoice_05.jpg": (1, 0),
        "invoice_06.jpg": (1, 0),
        "invoice_07.jpg": (1, 0),
        "invoice_08.jpg": (1, 0),
        "invoice_09.pdf": (1, 0),
        "invoice_10.jpg": (1, 0),
        "invoice_11.jpg": (1, 0),
        "invoice_12.jpg": (1, 0),
    }

    for filename, (page_count, text_page_count) in expected.items():
        original = (SAMPLES / filename).read_bytes()
        content_type = "application/pdf" if filename.endswith(".pdf") else "image/jpeg"
        response = client.post(
            "/documents",
            files={"file": (filename, original, content_type)},
        )
        assert response.status_code == 201, filename

    documents = DocumentStore(settings).list_documents(limit=50)
    by_hash = {document.file_hash: document for document in documents}
    assert len(documents) == len(expected)

    for filename, (page_count, text_page_count) in expected.items():
        original = (SAMPLES / filename).read_bytes()
        digest = hashlib.sha256(original).hexdigest()
        document = by_hash[digest]
        assert document.page_count == page_count, filename
        assert document.embedded_text_page_count == text_page_count, filename
        assert document.registration_mode == "auto", filename
        assert needs_visual_assessment(document) == (text_page_count != page_count), filename
        assert document.byte_size == len(original), filename
        assert document.state == "extraction_failed", filename
        assert "MISSING_PROVIDER_KEY" in (document.processing_error or ""), filename
        assert DocumentStore(settings).original_path(document).read_bytes() == original

    page = client.get("/")
    assert "Automatic registration is on" in page.text
    assert "multiple required" in page.text
    assert "invoice reading service needs a valid API key" in page.text


def test_verification_block_does_not_trigger_model_fallback(settings, monkeypatch) -> None:
    settings = replace(settings, llm_api_key="fixture-only")
    fixture = invoice_extraction(headline_total="999")
    requested_models: list[str] = []

    def model_response(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requested_models.append(payload["model"])
        return httpx.Response(200, json={"output_text": fixture.model_dump_json()})

    class AccountingStub:
        def __init__(self, _settings):
            pass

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

        def register_invoice(self, _payload):
            raise AssertionError("A blocking verification must prevent registration")

    monkeypatch.setattr("app.main.AccountingClient", AccountingStub)
    extractor = GeminiExtractor(
        settings, transport=httpx.MockTransport(model_response)
    )
    client = InProcessClient(create_app(settings, extractor=extractor))
    original = (SAMPLES / "invoice_04.jpg").read_bytes()
    response = client.post(
        "/documents",
        files={"file": ("fixture-only.jpg", original, "image/jpeg")},
    )

    document = DocumentStore(settings).list_documents()[0]
    revision = DocumentStore(settings).get_latest_revision(document.id)
    assert response.status_code == 201
    assert requested_models == ["gemini-4-hydrogen"]
    assert revision is not None and not revision.verification.eligible
    assert any(item.rule_id == "V6" for item in revision.verification.findings)
