from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.models import (
    ExtractionMetadata,
    InvoiceAnnotation,
    InvoiceCorrection,
    SourceField,
)
from app.storage import DocumentStore
from app.validation import apply_source_corrections, verify_invoice
from tests.factories import (
    TEST_PARTNERS,
    TEST_TAX_CODES,
    add_test_document,
    persist_verified_fixture,
    verified_fixture,
)


def test_original_extraction_is_immutable_and_separate_from_revision(settings) -> None:
    store = DocumentStore(settings)
    document_id, original = persist_verified_fixture(store)
    before = store.get_extraction(document_id)
    assert before is not None
    extraction, metadata = before
    assert extraction.supplier_name.value == "株式会社テスト商事"
    assert metadata.origin == "model"
    assert metadata.provider == "offline-test-double"

    correction = InvoiceCorrection(
        field_path="invoice_number",
        value="INV-CORRECTED",
        correction_type="transcription_error",
        source_page=1,
        reason="The original field was misread.",
        evidence="Invoice number printed at the top of page 1.",
    )
    corrected_extraction = apply_source_corrections(extraction, [correction])
    normalized, verification = verify_invoice(
        corrected_extraction,
        TEST_PARTNERS,
        TEST_TAX_CODES,
        expected_page_count=1,
    )
    store.store_revision(
        document_id,
        normalized,
        verification,
        corrected=[correction],
    )
    latest = store.get_latest_revision(document_id)
    assert latest is not None
    assert latest.corrected[0].value == "INV-CORRECTED"
    assert latest.normalized.invoice_number == "INV-CORRECTED"
    assert store.get_extraction(document_id)[0] == original

    with pytest.raises(ValueError, match="immutable"):
        store.store_extraction(
            document_id,
            original,
            ExtractionMetadata(origin="test_fixture"),
        )
    assert store.get_extraction(document_id)[0].invoice_number.value == "INV-TEST-001"


def test_revisions_persist_approval_and_confirmation_separately(settings) -> None:
    store = DocumentStore(settings)
    document_id, _ = persist_verified_fixture(store)
    normalized, verification = verified_fixture()[1:]

    first = store.get_latest_revision(document_id)
    assert first is not None and first.revision == 1 and not first.approved
    store.approve_revision(document_id, first.revision, "Reviewed source page 1")
    store.confirm_revision(document_id, first.revision, "Confirmed current revision")
    marked = store.get_latest_revision(document_id)
    assert marked is not None
    assert marked.approved and marked.confirmed
    assert marked.approval_note == "Reviewed source page 1"
    assert marked.confirmation_note == "Confirmed current revision"

    second = store.store_revision(document_id, normalized, verification)
    assert second.revision == 2
    latest = store.get_latest_revision(document_id)
    assert latest is not None
    assert not latest.approved and not latest.confirmed
    with pytest.raises(ValueError, match="current revision"):
        store.approve_revision(document_id, 1, "Stale approval")


def test_provider_daily_quota_block_persists_until_its_reset(settings) -> None:
    store = DocumentStore(settings)
    reset = datetime.now(timezone.utc) + timedelta(minutes=20)
    store.set_model_quota_block("gemini-4-hydrogen", reset, "provider daily quota")

    reopened = DocumentStore(settings)
    block = reopened.get_model_quota_block("gemini-4-hydrogen")

    assert block is not None
    assert datetime.fromisoformat(block["blocked_until"]) == reset
    assert block["reason"] == "provider daily quota"


def test_held_revision_cannot_be_approved(settings) -> None:
    store = DocumentStore(settings)
    document_id = add_test_document(store)
    extraction, normalized, verification = verified_fixture(headline_total="999")
    store.store_extraction(
        document_id,
        extraction,
        ExtractionMetadata(
            origin="model", provider="offline-test-double", model="fixture"
        ),
    )
    revision = store.store_revision(document_id, normalized, verification)
    assert not revision.verification.eligible
    with pytest.raises(ValueError, match="Unresolved findings"):
        store.approve_revision(document_id, revision.revision, "Try to bypass")


def test_source_discrepancy_stays_attached_to_later_revisions(settings) -> None:
    store = DocumentStore(settings)
    document_id, extraction = persist_verified_fixture(
        store, suffix=b"source-discrepancy", headline_total="18"
    )
    discrepancy = InvoiceCorrection(
        field_path="printed_headline_total",
        value="17",
        correction_type="source_discrepancy",
        source_page=1,
        reason="Printed total conflicts with the calculated amount.",
        evidence="The printed value remains 18 on page 1.",
    )
    unchanged = apply_source_corrections(extraction, [discrepancy])
    normalized, verification = verify_invoice(
        unchanged,
        TEST_PARTNERS,
        TEST_TAX_CODES,
        expected_page_count=1,
        source_discrepancies=[discrepancy],
    )
    revision = store.store_revision(
        document_id, normalized, verification, corrected=[discrepancy]
    )
    assert not revision.verification.eligible

    with pytest.raises(ValueError, match="cannot be removed"):
        store.store_revision(document_id, normalized, verification)


def test_legacy_unclassified_correction_loads_as_source_discrepancy(settings) -> None:
    store = DocumentStore(settings)
    document_id, extraction = persist_verified_fixture(
        store, suffix=b"legacy-correction"
    )
    correction = InvoiceCorrection(
        field_path="issue_date",
        value="令和6年1月15日",
        correction_type="transcription_error",
        source_page=1,
        reason="Reviewed the printed date.",
        evidence="Date in the invoice header.",
    )
    corrected_extraction = apply_source_corrections(extraction, [correction])
    normalized, verification = verify_invoice(
        corrected_extraction,
        TEST_PARTNERS,
        TEST_TAX_CODES,
        expected_page_count=1,
    )
    revision = store.store_revision(
        document_id, normalized, verification, corrected=[correction]
    )

    legacy_correction = correction.model_dump()
    legacy_correction.pop("correction_type")
    with sqlite3.connect(settings.database_path) as connection:
        connection.execute(
            "UPDATE invoice_revisions SET corrected_json = ? "
            "WHERE document_id = ? AND revision = ?",
            (
                json.dumps([legacy_correction], ensure_ascii=False),
                document_id,
                revision.revision,
            ),
        )

    loaded = store.get_latest_revision(document_id)
    assert loaded is not None and loaded.corrected is not None
    assert loaded.corrected[0].correction_type == "source_discrepancy"


def test_bank_amendment_cannot_be_persisted_as_resolved_via_model_copy(settings) -> None:
    annotation = InvoiceAnnotation(
        page_number=1,
        category="financial",
        text=SourceField(status="present", value="口座番号変更", page_number=1),
        affected_fields=["bank account"],
        original_reading=SourceField(status="present", value="old", page_number=1),
        amended_reading=SourceField(status="present", value="new", page_number=1),
    )
    store = DocumentStore(settings)
    document_id = add_test_document(store, b"bank-annotation")
    extraction, normalized, verification = verified_fixture(annotations=[annotation])
    store.store_extraction(
        document_id,
        extraction,
        ExtractionMetadata(
            origin="model", provider="offline-test-double", model="fixture"
        ),
    )
    store.store_revision(document_id, normalized, verification)
    bank_index = next(
        index
        for index, finding in enumerate(verification.findings)
        if finding.field == "bank_annotations"
    )
    forged = verification.findings[bank_index].model_copy(
        update={
            "resolved": True,
            "resolution_note": "Supplier confirmed.",
            "resolution_evidence": "Invoice annotation.",
            "resolution_page_number": 1,
        }
    )
    forged_result = verification.model_copy(
        update={
            "findings": [
                forged if index == bank_index else finding
                for index, finding in enumerate(verification.findings)
            ],
            "eligible": True,
        }
    )

    with pytest.raises(ValidationError, match="independent confirmation"):
        store.store_revision(document_id, normalized, forged_result)


def test_intake_captures_registration_mode_and_business_claim_is_unique(settings) -> None:
    manual_settings = replace(settings, registration_mode="manual")
    store = DocumentStore(manual_settings)
    document_id = add_test_document(store)
    document = store.get_document(document_id)
    assert document is not None and document.registration_mode == "manual"

    business_key = '["P-TEST","INV-TEST-001"]'
    created, first = store.acquire_business_claim(business_key, document_id, {"x": 1})
    assert created and first["document_id"] == document_id
    second_created, second = store.acquire_business_claim(
        business_key, document_id, {"x": 2}
    )
    assert not second_created
    assert second["payload_json"] == '{"x": 1}'


def test_registration_started_document_cannot_be_revised_or_approved(settings) -> None:
    store = DocumentStore(settings)
    document_id, _ = persist_verified_fixture(store)
    revision = store.get_latest_revision(document_id)
    assert revision is not None
    store.update_document_state(document_id, "uncertain")

    with pytest.raises(ValueError, match="cannot be revised"):
        store.store_revision(document_id, revision.normalized, revision.verification)
    with pytest.raises(ValueError, match="cannot be approved"):
        store.approve_revision(document_id, revision.revision, "late approval")


def test_sqlite_upgrade_adds_phase_four_columns(settings) -> None:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(settings.database_path) as connection:
        connection.execute(
            """
            CREATE TABLE documents (
                id TEXT PRIMARY KEY, file_hash TEXT NOT NULL UNIQUE,
                original_filename TEXT NOT NULL, content_type TEXT NOT NULL,
                storage_name TEXT NOT NULL UNIQUE, byte_size INTEGER NOT NULL,
                page_count INTEGER NOT NULL, embedded_text_page_count INTEGER NOT NULL,
                state TEXT NOT NULL, created_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE invoice_revisions (
                document_id TEXT NOT NULL, revision INTEGER NOT NULL,
                normalized_json TEXT NOT NULL, corrected_json TEXT,
                verification_json TEXT NOT NULL, partner_code TEXT,
                invoice_number TEXT, approved INTEGER NOT NULL DEFAULT 0,
                approval_note TEXT, created_at TEXT NOT NULL,
                PRIMARY KEY (document_id, revision)
            )
            """
        )

    DocumentStore(settings)
    with sqlite3.connect(settings.database_path) as connection:
        documents = {row[1] for row in connection.execute("PRAGMA table_info(documents)")}
        revisions = {
            row[1] for row in connection.execute("PRAGMA table_info(invoice_revisions)")
        }
    assert {"registration_mode", "duplicate_of_id", "accounting_reference"} <= documents
    assert {"confirmed", "confirmation_note", "approved_after_visual"} <= revisions
