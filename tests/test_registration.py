from __future__ import annotations

import json
import math
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from app.accounting import AccountingClient
from app.models import (
    DocumentRecord,
    ExtractionMetadata,
    InvoiceAnnotation,
    InvoiceCorrection,
    SourceField,
    VisualAssessment,
    VisualRiskResult,
)
from app.registration import RegistrationWorkflow, needs_visual_assessment
from app.storage import DocumentStore
from app.validation import apply_source_corrections, verify_invoice
from tests.factories import (
    TEST_PARTNERS,
    TEST_TAX_CODES,
    add_test_document,
    invoice_extraction,
    persist_verified_fixture,
    source,
    verified_fixture,
)


def api_harness(settings):
    settings = replace(settings, accounting_api_key="offline-test-key")
    state = {"records": [], "posts": [], "post_action": "success"}

    def envelope(data, *, success=True, error=None):
        return {"success": success, "data": data if success else None, "error": error}

    def make_summary(payload):
        return {
            "accounting_id": f"ACC-{len(state['records']) + 1:04d}",
            "partner_code": payload["partner_code"],
            "invoice_number": payload["invoice_number"],
            "issue_date": payload["issue_date"],
            "due_date": payload["due_date"],
            "subtotal": payload["subtotal"],
            "tax_amount": payload["tax_amount"],
            "total_amount": payload["total_amount"],
            "line_count": len(payload["lines"]),
        }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json=envelope({"status": "ok", "registered_invoices": len(state["records"])}))
        assert request.headers.get("X-API-Key") == "offline-test-key"
        if request.url.path == "/partners":
            return httpx.Response(
                200,
                json=envelope(
                    {
                        "partners": [
                            {
                                "partner_code": "P-TEST",
                                "name": "株式会社テスト商事",
                                "aliases": ["テスト商事"],
                                "registration_no": "T1110000000001",
                            },
                            {
                                "partner_code": "P-OTHER",
                                "name": "株式会社別会社",
                                "aliases": ["別会社"],
                                "registration_no": "T2220000000002",
                            },
                        ]
                    }
                ),
            )
        if request.url.path == "/tax-codes":
            return httpx.Response(
                200,
                json=envelope(
                    {
                        "tax_codes": [
                            {"tax_code": "T10", "rate": 0.1},
                            {"tax_code": "T08", "rate": 0.08},
                        ]
                    }
                ),
            )
        if request.method == "GET" and request.url.path == "/invoices":
            return httpx.Response(200, json=envelope({"invoices": list(state["records"])}))
        if request.method == "POST" and request.url.path == "/invoices":
            payload = request.read()
            import json

            body = json.loads(payload)
            state["posts"].append(body)
            if body["subtotal"] != sum(item["amount"] for item in body["lines"]):
                return httpx.Response(
                    422,
                    json=envelope(
                        None,
                        success=False,
                        error={"code": "AMOUNT_MISMATCH", "message": "bad subtotal"},
                    ),
                )
            expected_tax = math.floor(sum(
                item["amount"] for item in body["lines"] if item["tax_code"] == "T10"
            ) * 0.10) + math.floor(sum(
                item["amount"] for item in body["lines"] if item["tax_code"] == "T08"
            ) * 0.08)
            if body["tax_amount"] != expected_tax:
                return httpx.Response(
                    422,
                    json=envelope(
                        None,
                        success=False,
                        error={"code": "AMOUNT_MISMATCH", "message": "bad tax"},
                    ),
                )
            action = state["post_action"]
            if action == "reject":
                state["post_action"] = "success"
                return httpx.Response(
                    422,
                    json=envelope(
                        None,
                        success=False,
                        error={"code": "AMOUNT_MISMATCH", "message": "rejected"},
                    ),
                )
            summary = make_summary(body)
            if action in {"success", "timeout-after", "duplicate", "malformed-success"}:
                state["records"].append(dict(summary))
            if action == "timeout-after":
                raise httpx.ReadTimeout("lost after commit", request=request)
            if action == "timeout-absent":
                state["post_action"] = "success"
                raise httpx.ReadTimeout("lost before commit", request=request)
            if action == "duplicate":
                return httpx.Response(
                    409,
                    json=envelope(
                        None,
                        success=False,
                        error={"code": "DUPLICATE_INVOICE", "message": "duplicate"},
                    ),
                )
            if action == "malformed-success":
                summary["total_amount"] += 1
            return httpx.Response(201, json=envelope(summary))
        return httpx.Response(404, json=envelope(None, success=False))

    client = AccountingClient(settings, transport=httpx.MockTransport(handler))
    return settings, state, client


def workflow_for(settings, *, mode=None):
    if mode is not None:
        settings = replace(settings, registration_mode=mode)
    settings, state, client = api_harness(settings)
    store = DocumentStore(settings)
    workflow = RegistrationWorkflow(store, client)
    return store, workflow, state, client


def test_auto_registration_requires_model_extraction_and_verified_revision(settings) -> None:
    store, workflow, state, client = workflow_for(settings)
    try:
        empty_document_id = add_test_document(store, b"empty")
        assert workflow.register(empty_document_id).error_code == "NO_EXTRACTION"

        fixture_document_id, _ = persist_verified_fixture(
            store, suffix=b"fixture", origin="test_fixture"
        )
        fixture_result = workflow.register(fixture_document_id)
        assert fixture_result.error_code == "NON_MODEL_EXTRACTION"

        blocked_document_id, _ = persist_verified_fixture(
            store, suffix=b"blocked", headline_total="99"
        )
        blocked_result = workflow.register(blocked_document_id)
        assert blocked_result.error_code == "VERIFICATION_BLOCKED"
        assert state["posts"] == []
    finally:
        client.close()


def test_default_auto_mode_posts_verified_payload_once(settings) -> None:
    store, workflow, state, client = workflow_for(settings)
    try:
        document_id, _ = persist_verified_fixture(store)
        text_document = store.get_document(document_id)
        assert text_document.page_count == text_document.embedded_text_page_count
        assert text_document.registration_mode == "auto"
        outcome = workflow.register(document_id)
        again = workflow.register(document_id)

        assert outcome.state == "registered"
        assert outcome.accounting_id == "ACC-0001"
        assert again.state == "registered"
        assert len(state["posts"]) == 1
        assert state["posts"][0]["subtotal"] == 17
        assert state["posts"][0]["tax_amount"] == 0
        assert state["posts"][0]["lines"][1]["quantity"] is None
        assert state["posts"][0]["lines"][1]["unit_price"] is None
        assert store.get_document(document_id).state == "registered"
        assert store.get_registration_attempts(document_id)[0]["outcome"] == "registered"
    finally:
        client.close()


def test_manual_mode_waits_for_current_revision_approval(settings) -> None:
    store, workflow, state, client = workflow_for(settings, mode="manual")
    try:
        document_id, _ = persist_verified_fixture(store)
        pending = workflow.register(document_id)
        assert pending.state == "awaiting_approval"
        assert not state["posts"]
        revision = store.get_latest_revision(document_id)
        store.approve_revision(document_id, revision.revision, "Checked document and findings")
        posted = workflow.register(document_id)
        assert posted.state == "registered"
        assert len(state["posts"]) == 1
    finally:
        client.close()


def test_direct_registration_requires_complete_visual_result_even_with_legacy_approval(settings) -> None:
    store, workflow, state, client = workflow_for(settings)
    try:
        document_id, _ = persist_verified_fixture(
            store, suffix=b"scanned-eligible", content_type="image/jpeg", annotations=[]
        )
        document = store.get_document(document_id)
        assert document.registration_mode == "auto"
        assert document.embedded_text_page_count == 0

        revision = store.get_latest_revision(document_id)
        store.approve_revision(document_id, revision.revision, "Legacy approval.")
        assert workflow.register(document_id).error_code == "VISUAL_MISSING"
        assert not state["posts"]
        assessment = VisualAssessment(
            model="gemini-4-hydrogen",
            result=VisualRiskResult(outcome="clear", inspected_pages=[1], observations=[]),
        )
        posted = workflow.register(document_id, assess=lambda: assessment)

        assert posted.state == "registered"
        assert posted.accounting_id == "ACC-0001"
        assert len(state["posts"]) == 1
        assert DocumentStore(settings).get_visual_assessment(document_id) == assessment
    finally:
        client.close()


def test_scanned_blocking_findings_still_cannot_be_approved(settings) -> None:
    store, workflow, state, client = workflow_for(settings)
    try:
        document_id, _ = persist_verified_fixture(
            store,
            suffix=b"scanned-blocked",
            content_type="image/jpeg",
            headline_total="99",
        )
        document = store.get_document(document_id)
        assert needs_visual_assessment(document)
        assert workflow.register(document_id).error_code == "VERIFICATION_BLOCKED"
        revision = store.get_latest_revision(document_id)
        with pytest.raises(ValueError, match="Unresolved findings"):
            store.approve_revision(document_id, revision.revision, "Attempted approval")
        assert not state["posts"]
    finally:
        client.close()


def test_phase8_invoice08_has_historical_registration_and_scan_metadata() -> None:
    evidence_path = Path(__file__).resolve().parents[1] / "docs" / "phase8-app-final.json"
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    invoice = next(item for item in evidence["records"] if item["filename"] == "invoice_08.jpg")

    assert invoice["model"] == "gemini-3.5-flash-lite"
    assert invoice["verification"]["eligible"] is True
    assert invoice["state"] == "registered"
    assert invoice["registration_attempts"][0]["accounting_id"] == "ACC-0007"
    historical_metadata = DocumentRecord.model_construct(
        registration_mode="auto",
        page_count=invoice["page_count"],
        embedded_text_page_count=invoice["embedded_text_page_count"],
    )
    assert needs_visual_assessment(historical_metadata)


def test_automatic_mode_requires_confirmation_after_correction(settings) -> None:
    store, workflow, state, client = workflow_for(settings)
    try:
        document_id, _ = persist_verified_fixture(store)
        original, normalized, _ = verified_fixture()
        correction = InvoiceCorrection(
            field_path="invoice_number",
            value="INV-CORRECTED-1",
            correction_type="transcription_error",
            source_page=1,
            reason="Confirmed source transcription.",
            evidence="Invoice number at the top of page 1.",
        )
        normalized_extraction = apply_source_corrections(original, [correction])
        normalized, verification = verify_invoice(
            normalized_extraction,
            TEST_PARTNERS,
            TEST_TAX_CODES,
            expected_page_count=1,
        )
        revision = store.store_revision(
            document_id,
            normalized,
            verification,
            corrected=[correction],
        )
        assert workflow.register(document_id).state == "awaiting_confirmation"
        assert not state["posts"]
        store.confirm_revision(revision.document_id, revision.revision, "Confirmed corrected revision")
        registered = workflow.register(document_id)
        assert registered.state == "registered"
        assert state["posts"][0]["invoice_number"] == "INV-CORRECTED-1"
        assert store.get_extraction(document_id)[0].invoice_number.value == "INV-TEST-001"
        assert len(state["posts"]) == 1
    finally:
        client.close()


def test_remote_business_key_duplicate_links_cross_format_document(settings) -> None:
    store, workflow, state, client = workflow_for(settings)
    try:
        first_id, _ = persist_verified_fixture(store, suffix=b"one")
        second_id, _ = persist_verified_fixture(
            store, suffix=b"two", content_type="image/jpeg"
        )
        assert workflow.register(first_id).state == "registered"

        def unexpected_assessment():
            pytest.fail("A known duplicate must skip the extra visual assessment")

        duplicate = workflow.register(second_id, assess=unexpected_assessment)

        assert duplicate.state == "duplicate"
        assert duplicate.duplicate_of_id == first_id
        assert store.get_document(second_id).duplicate_of_id == first_id
        assert len(state["posts"]) == 1
        assert "without line details" in duplicate.message
    finally:
        client.close()


def test_local_claim_prevents_second_document_post_when_remote_is_empty(settings) -> None:
    store, workflow, state, client = workflow_for(settings)
    try:
        first_id, _ = persist_verified_fixture(store, suffix=b"one")
        second_id, _ = persist_verified_fixture(store, suffix=b"two")
        state["post_action"] = "timeout-absent"
        assert workflow.register(first_id).state == "uncertain"
        assert len(state["posts"]) == 1

        duplicate = workflow.register(second_id)

        assert duplicate.state == "duplicate"
        assert duplicate.duplicate_of_id == first_id
        assert len(state["posts"]) == 1
    finally:
        client.close()


def test_conflicting_remote_summary_blocks_without_post(settings) -> None:
    store, workflow, state, client = workflow_for(settings)
    try:
        document_id, _ = persist_verified_fixture(store)
        state["records"].append(
            {
                "accounting_id": "ACC-REMOTE",
                "partner_code": "P-TEST",
                "invoice_number": "INV-TEST-001",
                "issue_date": "2024-01-15",
                "due_date": "2024-02-15",
                "subtotal": 999,
                "tax_amount": 0,
                "total_amount": 999,
                "line_count": 3,
            }
        )

        result = workflow.register(document_id)

        assert result.state == "conflict"
        assert result.error_code == "CONFLICTING_SUMMARY"
        assert result.accounting_id == "ACC-REMOTE"
        assert state["posts"] == []
        assert store.get_document(document_id).state == "held"
    finally:
        client.close()


def test_uncertain_post_is_reconciled_without_reposting(settings) -> None:
    store, workflow, state, client = workflow_for(settings)
    try:
        document_id, _ = persist_verified_fixture(store)
        state["post_action"] = "timeout-after"

        first = workflow.register(document_id)
        repeated = workflow.register(document_id)
        reconciled = workflow.reconcile(document_id)

        assert first.state == "uncertain"
        assert repeated.state == "uncertain"
        assert reconciled.state == "already_recorded"
        assert reconciled.accounting_id == "ACC-0001"
        assert len(state["posts"]) == 1
        assert any(
            attempt["outcome"] == "uncertain"
            for attempt in store.get_registration_attempts(document_id)
        )
    finally:
        client.close()


def test_mismatched_success_summary_is_uncertain_and_reconciled(settings) -> None:
    store, workflow, state, client = workflow_for(settings)
    try:
        document_id, _ = persist_verified_fixture(store)
        state["post_action"] = "malformed-success"

        outcome = workflow.register(document_id)
        reconciled = workflow.reconcile(document_id)

        assert outcome.state == "uncertain"
        assert outcome.error_code == "SUCCESS_SUMMARY_MISMATCH"
        assert reconciled.state == "already_recorded"
        assert len(state["posts"]) == 1
    finally:
        client.close()


def test_uncertain_absence_stays_locked_until_explicit_retry_authorization(settings) -> None:
    store, workflow, state, client = workflow_for(settings)
    try:
        document_id, _ = persist_verified_fixture(store)
        state["post_action"] = "timeout-absent"
        assert workflow.register(document_id).state == "uncertain"
        assert workflow.reconcile(document_id).state == "uncertain"
        assert workflow.register(document_id).state == "uncertain"
        assert len(state["posts"]) == 1

        missing_note = workflow.retry_after_reconciliation(document_id, operator_note=" ")
        assert missing_note.error_code == "RETRY_NOTE_REQUIRED"
        retried = workflow.retry_after_reconciliation(
            document_id,
            operator_note="The earlier request is confirmed closed and no record exists.",
        )

        assert retried.state == "registered"
        assert len(state["posts"]) == 2
        outcomes = [item["outcome"] for item in store.get_registration_attempts(document_id)]
        assert "retry_authorized" in outcomes
        assert "registered" in outcomes
    finally:
        client.close()


def test_retry_validation_failure_keeps_uncertain_claim_and_does_not_post(
    settings, monkeypatch
) -> None:
    store, workflow, state, client = workflow_for(settings)
    try:
        document_id, _ = persist_verified_fixture(store)
        state["post_action"] = "timeout-absent"
        assert workflow.register(document_id).state == "uncertain"
        key = workflow.business_key("P-TEST", "INV-TEST-001")
        original_claim = store.get_business_claim(key)
        original_payload = original_claim["payload_json"]

        def fail_revalidation(*args, **kwargs):
            raise ValueError("stored values failed revalidation")

        monkeypatch.setattr(workflow, "_revalidate_revision", fail_revalidation)
        outcome = workflow.retry_after_reconciliation(
            document_id, operator_note="Prior request is closed and absent."
        )

        assert outcome.state == "uncertain"
        assert outcome.error_code == "RETRY_REVALIDATION_FAILED"
        assert "no retry was sent" in outcome.message
        assert store.get_business_claim(key)["state"] == "uncertain"
        assert store.get_business_claim(key)["payload_json"] == original_payload
        assert len(state["posts"]) == 1
    finally:
        client.close()


@pytest.mark.parametrize(
    ("remote_matches", "expected_claim_state"),
    [("incoming", "conflict"), ("original", "already_recorded")],
)
def test_reconciliation_preserves_prior_uncertain_claim_payload(
    settings, remote_matches, expected_claim_state
) -> None:
    store, workflow, state, client = workflow_for(settings)
    try:
        first_id, _ = persist_verified_fixture(store, suffix=b"claim-owner")
        state["post_action"] = "timeout-absent"
        assert workflow.register(first_id).state == "uncertain"
        key = workflow.business_key("P-TEST", "INV-TEST-001")
        original_claim = store.get_business_claim(key)
        original_payload_json = original_claim["payload_json"]
        original_payload = json.loads(original_payload_json)

        second_id = add_test_document(store, b"same-key-different-amount")
        second_extraction = invoice_extraction()
        second_extraction.lines[0].unit_price = source("6")
        second_extraction.lines[0].amount = source("18")
        second_extraction.printed_subtotal = source("26")
        second_extraction.printed_tax_totals[0].taxable_base = source("27")
        second_extraction.printed_tax_totals[0].tax_amount = source("2")
        second_extraction.printed_tax_amount = source("1")
        second_extraction.printed_headline_total = source("27")
        second_extraction.printed_footer_total = source("27")
        second_normalized, second_verification = verify_invoice(
            second_extraction,
            TEST_PARTNERS,
            TEST_TAX_CODES,
            expected_page_count=1,
        )
        assert second_verification.eligible
        store.store_extraction(
            second_id,
            second_extraction,
            ExtractionMetadata(
                origin="model", provider="offline-test-double", model="fixture"
            ),
        )
        store.store_revision(second_id, second_normalized, second_verification)
        incoming_payload = workflow._build_payload(
            second_normalized, TEST_PARTNERS, TEST_TAX_CODES
        )
        remote_payload = (
            original_payload if remote_matches == "original" else incoming_payload
        )
        state["records"].append(
            {
                "accounting_id": "ACC-REMOTE",
                "partner_code": remote_payload["partner_code"],
                "invoice_number": remote_payload["invoice_number"],
                "issue_date": remote_payload["issue_date"],
                "due_date": remote_payload["due_date"],
                "subtotal": remote_payload["subtotal"],
                "tax_amount": remote_payload["tax_amount"],
                "total_amount": remote_payload["total_amount"],
                "line_count": len(remote_payload["lines"]),
            }
        )

        outcome = workflow.register(second_id)

        assert outcome.state == "conflict"
        assert outcome.duplicate_of_id == first_id
        claim_after = store.get_business_claim(key)
        assert claim_after["payload_json"] == original_payload_json
        assert claim_after["state"] == expected_claim_state
        assert store.get_document(second_id).duplicate_of_id == first_id
        assert len(state["posts"]) == 1
    finally:
        client.close()


def test_source_discrepancy_blocks_registration_even_with_candidate_total(settings) -> None:
    store, workflow, state, client = workflow_for(settings)
    try:
        document_id, extraction = persist_verified_fixture(
            store, suffix=b"source-mismatch", headline_total="18"
        )
        discrepancy = InvoiceCorrection(
            field_path="printed_headline_total",
            value="17",
            correction_type="source_discrepancy",
            source_page=1,
            reason="The printed total conflicts with the calculated total.",
            evidence="The displayed total remains 18.",
        )
        corrected = apply_source_corrections(extraction, [discrepancy])
        normalized, verification = verify_invoice(
            corrected,
            TEST_PARTNERS,
            TEST_TAX_CODES,
            expected_page_count=1,
            source_discrepancies=[discrepancy],
        )
        store.store_revision(
            document_id,
            normalized,
            verification,
            corrected=[discrepancy],
        )

        outcome = workflow.register(document_id)

        assert outcome.error_code == "VERIFICATION_BLOCKED"
        assert store.get_latest_revision(document_id).verification.eligible is False
        assert state["posts"] == []
    finally:
        client.close()


def test_definitive_rejection_requires_a_corrected_revision(settings) -> None:
    store, workflow, state, client = workflow_for(settings)
    try:
        document_id, _ = persist_verified_fixture(store)
        state["post_action"] = "reject"
        first = workflow.register(document_id)
        repeated = workflow.register(document_id)
        assert first.state == "rejected"
        assert repeated.error_code == "REJECTION_REQUIRES_CORRECTION"
        assert len(state["posts"]) == 1

        original, _, _ = verified_fixture()
        correction = InvoiceCorrection(
            field_path="issue_date",
            value="令和6年1月15日",
            correction_type="transcription_error",
            source_page=1,
            reason="Reviewed the printed issue date.",
            evidence="Date printed in the invoice header on page 1.",
        )
        normalized_extraction = apply_source_corrections(original, [correction])
        normalized, verification = verify_invoice(
            normalized_extraction,
            TEST_PARTNERS,
            TEST_TAX_CODES,
            expected_page_count=1,
        )
        revised = store.store_revision(
            document_id,
            normalized,
            verification,
            corrected=[correction],
        )
        store.confirm_revision(document_id, revised.revision, "Corrected and reverified")
        posted = workflow.register(document_id)
        assert posted.state == "registered"
        assert len(state["posts"]) == 2
    finally:
        client.close()


def test_409_duplicate_response_reconciles_instead_of_reposting(settings) -> None:
    store, workflow, state, client = workflow_for(settings)
    try:
        document_id, _ = persist_verified_fixture(store)
        state["post_action"] = "duplicate"

        result = workflow.register(document_id)

        assert result.state == "already_recorded"
        assert len(state["posts"]) == 1
        assert len(state["records"]) == 1
    finally:
        client.close()


def test_business_key_encoding_preserves_unambiguous_pair() -> None:
    left = RegistrationWorkflow.business_key("A:B", "C")
    right = RegistrationWorkflow.business_key("A", "B:C")
    assert left != right


def test_registration_payload_requires_successful_verification(settings) -> None:
    store, workflow, state, client = workflow_for(settings)
    try:
        document_id, _ = persist_verified_fixture(
            store, headline_total="not-the-calculated-total"
        )
        result = workflow.register(document_id)
        assert result.error_code == "VERIFICATION_BLOCKED"
        assert not state["posts"]
    finally:
        client.close()


def test_review_resolution_is_rechecked_and_confirmed_before_auto_post(settings) -> None:
    store, workflow, state, client = workflow_for(settings)
    try:
        annotation = InvoiceAnnotation(
            page_number=1,
            category="financial",
            text=SourceField(status="present", value="金額修正", page_number=1),
            affected_fields=["total"],
            original_reading=SourceField(status="present", value="17", page_number=1),
            amended_reading=SourceField(status="present", value="17", page_number=1),
        )
        document_id, _ = persist_verified_fixture(
            store, suffix=b"annotation", annotations=[annotation]
        )
        pending = workflow.register(document_id)
        assert pending.error_code == "VERIFICATION_BLOCKED"
        assert not state["posts"]

        # Keep the source annotation; a reviewed revision records evidence-backed V7 resolution.
        from app.validation import resolve_review_finding

        original, normalized, verification = verified_fixture(annotations=[annotation])
        index = next(i for i, item in enumerate(verification.findings) if item.rule_id == "V7")
        resolved = resolve_review_finding(
            verification,
            index=index,
            note="Supplier confirmed the annotated total.",
            evidence="The handwritten amount was confirmed against the source page.",
            page_number=1,
        )
        revised = store.store_revision(document_id, normalized, resolved)
        assert workflow.register(document_id).state == "awaiting_confirmation"
        store.confirm_revision(document_id, revised.revision, "Confirmed resolved revision")

        assert workflow.register(document_id).state == "registered"
        assert len(state["posts"]) == 1
        assert store.get_extraction(document_id)[0] == original
    finally:
        client.close()


def test_forged_normalized_revision_fails_fresh_reverification(settings) -> None:
    store, workflow, state, client = workflow_for(settings)
    try:
        document_id, _ = persist_verified_fixture(store)
        revision = store.get_latest_revision(document_id)
        tampered = revision.normalized.model_copy(update={"total_amount": 999})
        store.store_revision(document_id, tampered, revision.verification)

        result = workflow.register(document_id)

        assert result.error_code == "INVALID_VERIFIED_PAYLOAD"
        assert state["posts"] == []
    finally:
        client.close()
