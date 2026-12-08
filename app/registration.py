from __future__ import annotations

import json
import math
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

from app.accounting import AccountingAPIError, AccountingClient
from app.models import (
    AccountingInvoiceSummary,
    DocumentRecord,
    InvoiceRevision,
    NormalizedInvoice,
    PartnerRecord,
    TaxCodeRecord,
    VisualAssessment,
)
from app.storage import DocumentStore
from app.validation import (
    apply_source_corrections,
    preserve_review_resolutions,
    verify_invoice,
)


SUMMARY_LIMITATION = (
    "The accounting API exposes invoice summaries without line details; "
    "a summary match cannot prove full invoice equivalence."
)


def needs_visual_assessment(document: DocumentRecord) -> bool:
    return document.registration_mode == "auto" and (
        document.embedded_text_page_count != document.page_count
    )


def visual_status(document: DocumentRecord, assessment: VisualAssessment | None) -> str:
    if assessment is None:
        return "missing" if needs_visual_assessment(document) else "not_required"
    if assessment.result is None:
        return "failed"
    if assessment.result.inspected_pages != list(range(1, document.page_count + 1)):
        return "invalid"
    return assessment.result.outcome


def requires_explicit_approval(
    document: DocumentRecord, assessment: VisualAssessment | None = None
) -> bool:
    return document.registration_mode == "manual" or visual_status(document, assessment) == "failed"


@dataclass(frozen=True)
class RegistrationOutcome:
    state: str
    document_id: str
    revision: int | None = None
    accounting_id: str | None = None
    duplicate_of_id: str | None = None
    error_code: str | None = None
    message: str | None = None


def _await_confirmation(document_id: str, revision: InvoiceRevision) -> RegistrationOutcome:
    return RegistrationOutcome(
        "awaiting_confirmation",
        document_id,
        revision.revision,
        message="Confirm this corrected or resolved revision before registration.",
    )


class RegistrationWorkflow:
    """Single-process registration gate with persistent SQLite claims."""

    def __init__(
        self,
        store: DocumentStore,
        accounting: AccountingClient,
    ) -> None:
        self.store = store
        self.accounting = accounting
        self._lock = threading.RLock()

    @staticmethod
    def business_key(partner_code: str, invoice_number: str) -> str:
        # JSON tuple encoding is unambiguous and preserves case/punctuation exactly.
        return json.dumps(
            [partner_code, invoice_number], ensure_ascii=False, separators=(",", ":")
        )

    def register(
        self,
        document_id: str,
        *,
        assess: Callable[[], VisualAssessment] | None = None,
        approval: tuple[int, str] | None = None,
    ) -> RegistrationOutcome:
        with self._lock:
            document = self.store.get_document(document_id)
            if document is None:
                return RegistrationOutcome("not_found", document_id)
            revision = self.store.get_latest_revision(document_id)
            gate = self._registration_gate(document_id, revision)
            if gate is not None:
                return gate
            assert revision is not None
            if approval and approval[0] != revision.revision:
                return self._held(document_id, revision, "STALE_APPROVAL")

            try:
                health = self.accounting.health()
                if health.get("status") != "ok":
                    return self._held(document_id, revision, "API_UNAVAILABLE")
                partners = self.accounting.partners()
                tax_codes = self.accounting.tax_codes()
                remote_invoices = self.accounting.invoices()
            except AccountingAPIError as exc:
                return self._held(document_id, revision, exc.code)

            try:
                self._revalidate_revision(document_id, revision, partners, tax_codes)
                payload = self._build_payload(revision.normalized, partners, tax_codes)
            except ValueError as exc:
                return self._held(document_id, revision, "INVALID_VERIFIED_PAYLOAD", str(exc))

            key = self.business_key(payload["partner_code"], payload["invoice_number"])
            remote_result = self._inspect_remote(
                document_id, revision, key, payload, remote_invoices
            )
            if remote_result is not None:
                return remote_result

            claim = self.store.get_business_claim(key)
            if claim is not None:
                return self._handle_existing_claim(document_id, revision, key, claim)

            assessment = self.store.get_visual_assessment(document_id)
            if visual_status(document, assessment) == "missing" and assess is not None and not approval:
                # Check duplicates and fresh accounting rules before calling Gemini.
                if self._needs_confirmation(revision) and not revision.confirmed:
                    return _await_confirmation(document_id, revision)
                self.store.store_visual_assessment(document_id, assess())
                return self.register(document_id)
            review_gate = self._review_gate(document, revision, assessment, approval=approval)
            if review_gate is not None:
                return review_gate

            created, claim = self.store.acquire_business_claim(key, document_id, payload)
            if not created:
                assert claim is not None
                return self._handle_existing_claim(document_id, revision, key, claim)
            return self._post(document_id, revision, key, payload)

    def _registration_gate(
        self,
        document_id: str,
        revision: InvoiceRevision | None,
    ) -> RegistrationOutcome | None:
        document = self.store.get_document(document_id)
        if document is None:
            return RegistrationOutcome("not_found", document_id)
        extraction = self.store.get_extraction(document_id)
        if extraction is None:
            return self._held(document_id, revision, "NO_EXTRACTION")
        _, metadata = extraction
        if metadata.origin != "model":
            return self._held(document_id, revision, "NON_MODEL_EXTRACTION")
        if revision is None:
            return self._held(document_id, None, "NO_VERIFIED_REVISION")
        if not revision.verification.eligible:
            return self._held(document_id, revision, "VERIFICATION_BLOCKED")
        rejected_codes = {
            "AMOUNT_MISMATCH",
            "VALIDATION_ERROR",
            "PARTNER_NOT_FOUND",
            "UNKNOWN_TAX_CODE",
            "DUE_DATE_BEFORE_ISSUE_DATE",
        }
        if any(
            attempt["outcome"] == "rejected"
            and attempt["error_code"] in rejected_codes
            and attempt["revision"] == revision.revision
            for attempt in self.store.get_registration_attempts(document_id)
        ):
            return self._held(
                document_id,
                revision,
                "REJECTION_REQUIRES_CORRECTION",
                "Correct and reverify the rejected revision before trying again.",
            )
        if document.duplicate_of_id:
            return RegistrationOutcome(
                "duplicate",
                document_id,
                revision.revision,
                duplicate_of_id=document.duplicate_of_id,
                message="This document is linked to an existing business-key claim.",
            )
        if document.state in {"registered", "already_recorded", "registered_missing"}:
            return RegistrationOutcome(
                document.state,
                document_id,
                revision.revision,
                message="This document has a persistent prior registration outcome.",
            )
        if document.state in {"uncertain", "posting"}:
            return RegistrationOutcome(
                "uncertain",
                document_id,
                revision.revision,
                message="Reconcile the prior attempt before any new registration request.",
            )

        selected_mode = document.registration_mode
        if selected_mode not in {"auto", "manual"}:
            return self._held(document_id, revision, "INVALID_REGISTRATION_MODE")
        return None

    def _review_gate(
        self,
        document: DocumentRecord,
        revision: InvoiceRevision,
        assessment: VisualAssessment | None,
        *,
        approval: tuple[int, str] | None = None,
    ) -> RegistrationOutcome | None:
        document_id = document.id
        status = visual_status(document, assessment)
        if status in {"missing", "invalid", "material", "uncertain"}:
            return self._held(document_id, revision, f"VISUAL_{status.upper()}")
        manual_approval_required = requires_explicit_approval(document, assessment)
        if approval:
            if not manual_approval_required:
                return self._held(document_id, revision, "APPROVAL_NOT_REQUIRED")
            try:
                self.store.approve_revision(document_id, *approval)
            except (KeyError, ValueError) as exc:
                return self._held(document_id, revision, "APPROVAL_REFUSED", str(exc))
        elif manual_approval_required and (
            not revision.approved or (status == "failed" and not revision.approved_after_visual)
        ):
            return RegistrationOutcome(
                "awaiting_approval",
                document_id,
                revision.revision,
                message="Compare the verified values, payment details and any handwritten marks with the original invoice before approving.",
            )
        if not manual_approval_required and self._needs_confirmation(revision) and not revision.confirmed:
            return _await_confirmation(document_id, revision)
        return None

    @staticmethod
    def _needs_confirmation(revision: InvoiceRevision) -> bool:
        return revision.corrected is not None or any(
            finding.resolved for finding in revision.verification.findings
        )

    @staticmethod
    def _build_payload(
        invoice: NormalizedInvoice,
        partners: list[PartnerRecord],
        tax_codes: list[TaxCodeRecord],
    ) -> dict[str, Any]:
        if not invoice.partner_code or not invoice.invoice_number:
            raise ValueError("Supplier and invoice identity are required")
        if not invoice.issue_date or not invoice.due_date:
            raise ValueError("Issue and due dates are required")
        if not invoice.currency or invoice.currency != "JPY":
            raise ValueError("Only verified JPY invoices can be registered")
        if invoice.subtotal is None or invoice.tax_amount is None or invoice.total_amount is None:
            raise ValueError("Verified subtotal, tax and total are required")
        if not invoice.lines:
            raise ValueError("At least one verified line is required")

        try:
            issue = date.fromisoformat(invoice.issue_date)
            due = date.fromisoformat(invoice.due_date)
        except ValueError as exc:
            raise ValueError("Normalized dates must use real YYYY-MM-DD dates") from exc
        if due < issue:
            raise ValueError("Due date precedes issue date")

        if not any(partner.partner_code == invoice.partner_code for partner in partners):
            raise ValueError("Supplier is not present in the current accounting master")
        codes = {item.tax_code: item.rate for item in tax_codes}
        if not codes or len(codes) != len(tax_codes):
            raise ValueError("Tax-code master is empty or contains duplicate codes")

        subtotal = 0
        subtotal_by_code: dict[str, int] = {}
        payload_lines: list[dict[str, Any]] = []
        for index, line in enumerate(invoice.lines):
            if not line.description or not line.description.strip():
                raise ValueError(f"Line {index + 1} has no description")
            if not line.unit or not line.unit.strip():
                raise ValueError(f"Line {index + 1} has no unit")
            if line.amount is None or line.tax_code not in codes:
                raise ValueError(f"Line {index + 1} has no supported amount or tax code")
            if line.quantity is not None and line.unit_price is not None:
                if line.quantity * line.unit_price != line.amount:
                    raise ValueError(f"Line {index + 1} arithmetic does not balance")
            subtotal += line.amount
            subtotal_by_code[line.tax_code] = (
                subtotal_by_code.get(line.tax_code, 0) + line.amount
            )
            payload_lines.append(
                {
                    "description": line.description,
                    "quantity": line.quantity,
                    "unit": line.unit,
                    "unit_price": line.unit_price,
                    "amount": line.amount,
                    "tax_code": line.tax_code,
                }
            )

        tax_amount = sum(
            math.floor(grouped_subtotal * codes[code])
            for code, grouped_subtotal in subtotal_by_code.items()
        )
        total_amount = subtotal + tax_amount
        if (subtotal, tax_amount, total_amount) != (
            invoice.subtotal,
            invoice.tax_amount,
            invoice.total_amount,
        ):
            raise ValueError("Normalized totals differ from independent calculations")

        return {
            "partner_code": invoice.partner_code,
            "invoice_number": invoice.invoice_number,
            "issue_date": issue.isoformat(),
            "due_date": due.isoformat(),
            "currency": "JPY",
            "lines": payload_lines,
            "subtotal": subtotal,
            "tax_amount": tax_amount,
            "total_amount": total_amount,
        }

    def _revalidate_revision(
        self,
        document_id: str,
        revision: InvoiceRevision,
        partners: list[PartnerRecord],
        tax_codes: list[TaxCodeRecord],
    ) -> None:
        document = self.store.get_document(document_id)
        extraction_record = self.store.get_extraction(document_id)
        if document is None or extraction_record is None:
            raise ValueError("Original extraction or document metadata is unavailable")
        extraction, metadata = extraction_record
        if metadata.origin != "model":
            raise ValueError("Registration requires a genuine model extraction")
        corrected_extraction = apply_source_corrections(extraction, revision.corrected)
        source_discrepancies = [
            item
            for item in revision.corrected or []
            if item.correction_type == "source_discrepancy"
        ]
        normalized, fresh_verification = verify_invoice(
            corrected_extraction,
            partners,
            tax_codes,
            expected_page_count=document.page_count,
            source_discrepancies=source_discrepancies,
        )
        fresh_verification = preserve_review_resolutions(
            fresh_verification, revision.verification
        )
        if normalized != revision.normalized:
            raise ValueError("Stored normalized values do not match fresh verification")
        if fresh_verification != revision.verification:
            raise ValueError("Stored findings do not match fresh verification")

    def _inspect_remote(
        self,
        document_id: str,
        revision: InvoiceRevision,
        business_key: str,
        payload: dict[str, Any],
        invoices: list[AccountingInvoiceSummary],
    ) -> RegistrationOutcome | None:
        identity = [
            item
            for item in invoices
            if item.partner_code == payload["partner_code"]
            and item.invoice_number == payload["invoice_number"]
        ]
        if not identity:
            return None
        claim = self.store.get_business_claim(business_key)
        owner_id = str(claim["document_id"]) if claim else document_id
        claim_payload = payload
        if claim is not None:
            try:
                parsed_payload = json.loads(str(claim.get("payload_json") or ""))
            except (TypeError, json.JSONDecodeError):
                parsed_payload = None
            if (
                not isinstance(parsed_payload, dict)
                or not {
                    "partner_code",
                    "invoice_number",
                    "issue_date",
                    "due_date",
                    "subtotal",
                    "tax_amount",
                    "total_amount",
                    "lines",
                }.issubset(parsed_payload)
                or not isinstance(parsed_payload.get("lines"), list)
                or parsed_payload.get("partner_code") != payload["partner_code"]
                or parsed_payload.get("invoice_number") != payload["invoice_number"]
            ):
                self.store.update_business_claim(business_key, "conflict")
                if self.store.get_document(owner_id) is not None:
                    self.store.update_document_state(owner_id, "held")
                if owner_id != document_id:
                    self.store.link_business_duplicate(document_id, owner_id)
                else:
                    self.store.update_document_state(document_id, "held")
                return RegistrationOutcome(
                    "conflict",
                    document_id,
                    revision.revision,
                    duplicate_of_id=owner_id if owner_id != document_id else None,
                    error_code="INVALID_CLAIM_PAYLOAD",
                    message="The persisted business-key claim cannot be reconciled safely.",
                )
            claim_payload = parsed_payload

        claim_matches = [
            item for item in identity if self._summary_matches(item, claim_payload)
        ]
        if len(identity) == 1 and len(claim_matches) == 1:
            if claim is None:
                self.store.acquire_business_claim(business_key, owner_id, payload)
            # Preserve the original claim snapshot; incoming duplicate documents
            # may share identity while carrying different financial values.
            self.store.update_business_claim(business_key, "already_recorded")
            owner = self.store.get_document(owner_id)
            if owner is not None and owner.state not in {"registered", "already_recorded"}:
                self.store.update_document_state(owner_id, "already_recorded")
            if owner_id != document_id:
                self.store.link_business_duplicate(document_id, owner_id)
                if not self._summary_matches(identity[0], payload):
                    return RegistrationOutcome(
                        "conflict",
                        document_id,
                        revision.revision,
                        duplicate_of_id=owner_id,
                        error_code="CONFLICTING_SUMMARY",
                        message="The existing record matches the original claim but conflicts with this document.",
                    )
                return RegistrationOutcome(
                    "duplicate",
                    document_id,
                    revision.revision,
                    accounting_id=identity[0].accounting_id,
                    duplicate_of_id=owner_id,
                    message=SUMMARY_LIMITATION,
                )
            self.store.update_document_state(document_id, "already_recorded")
            return RegistrationOutcome(
                "already_recorded",
                document_id,
                revision.revision,
                accounting_id=identity[0].accounting_id,
                message=SUMMARY_LIMITATION,
            )

        if claim is not None:
            self.store.update_business_claim(business_key, "conflict")
            if self.store.get_document(owner_id) is not None:
                self.store.update_document_state(owner_id, "held")
        if claim is not None and owner_id != document_id:
            self.store.link_business_duplicate(document_id, owner_id)
        else:
            self.store.update_document_state(document_id, "held")
        return RegistrationOutcome(
            "conflict",
            document_id,
            revision.revision,
            duplicate_of_id=owner_id if owner_id != document_id else None,
            accounting_id=identity[0].accounting_id if len(identity) == 1 else None,
            error_code="CONFLICTING_SUMMARY",
            message=(
                "Accounting has the same supplier and invoice number with a conflicting summary. "
                "Investigate before proceeding."
            ),
        )

    @staticmethod
    def _summary_matches(
        summary: AccountingInvoiceSummary, payload: dict[str, Any]
    ) -> bool:
        return all(
            getattr(summary, field) == payload[field]
            for field in (
                "partner_code",
                "invoice_number",
                "issue_date",
                "due_date",
                "subtotal",
                "tax_amount",
                "total_amount",
            )
        ) and summary.line_count == len(payload["lines"])

    def _handle_existing_claim(
        self,
        document_id: str,
        revision: InvoiceRevision,
        business_key: str,
        claim: dict[str, object],
    ) -> RegistrationOutcome:
        owner_id = str(claim["document_id"])
        state = str(claim["state"])
        if owner_id != document_id:
            self.store.link_business_duplicate(document_id, owner_id)
            return RegistrationOutcome(
                "duplicate",
                document_id,
                revision.revision,
                duplicate_of_id=owner_id,
                message=f"Business key is already claimed by document {owner_id} ({state}).",
            )
        if state in {"registered", "already_recorded"}:
            self.store.update_document_state(document_id, "registered_missing")
            return RegistrationOutcome(
                "registered_missing",
                document_id,
                revision.revision,
                message="A prior local registration is missing from the accounting API list; replay is blocked.",
            )
        if state == "rejected":
            self.store.release_rejected_claim(business_key, document_id)
            return RegistrationOutcome(
                "rejected",
                document_id,
                revision.revision,
                error_code="PRIOR_REJECTION",
                message="A prior definitive rejection must be reviewed before a new attempt.",
            )
        if state == "conflict":
            return RegistrationOutcome("conflict", document_id, revision.revision)
        if state in {"posting", "uncertain"}:
            self.store.update_business_claim(business_key, "uncertain")
            self.store.update_document_state(document_id, "uncertain")
            return RegistrationOutcome(
                "uncertain",
                document_id,
                revision.revision,
                message="Reconcile the persistent claim; do not submit it again.",
            )
        return RegistrationOutcome(
            "held", document_id, revision.revision, error_code="UNKNOWN_CLAIM_STATE"
        )

    def _post(
        self,
        document_id: str,
        revision: InvoiceRevision,
        business_key: str,
        payload: dict[str, Any],
        *,
        retry_note: str | None = None,
    ) -> RegistrationOutcome:
        if retry_note is not None:
            audit_id = self.store.create_registration_attempt(
                document_id, revision.revision, business_key, payload
            )
            self.store.finish_registration_attempt(
                audit_id,
                "retry_authorized",
                response={
                    "operator_note": retry_note.strip(),
                    "pre_retry_reconciliation": "no matching accounting record",
                },
            )
        self.store.update_business_claim(business_key, "posting", payload)
        self.store.update_document_state(document_id, "posting")
        attempt_id = self.store.create_registration_attempt(
            document_id, revision.revision, business_key, payload
        )
        try:
            response = self.accounting.register_invoice(payload)
            summary = AccountingInvoiceSummary.model_validate(response)
            if not self._summary_matches(summary, payload):
                raise AccountingAPIError(
                    "Accounting API success summary does not match the submitted invoice.",
                    code="SUCCESS_SUMMARY_MISMATCH",
                    status_code=201,
                    outcome_uncertain=True,
                )
        except AccountingAPIError as exc:
            if exc.code == "DUPLICATE_INVOICE" and exc.status_code == 409:
                self.store.finish_registration_attempt(
                    attempt_id, "duplicate_response", error_code=exc.code
                )
                return self._reconcile_claim(document_id, revision, business_key)
            if exc.outcome_uncertain:
                self.store.finish_registration_attempt(
                    attempt_id, "uncertain", error_code=exc.code
                )
                self.store.update_business_claim(business_key, "uncertain", payload)
                self.store.update_document_state(document_id, "uncertain")
                return RegistrationOutcome(
                    "uncertain",
                    document_id,
                    revision.revision,
                    error_code=exc.code,
                    message="POST outcome is uncertain. Reconcile before any retry.",
                )
            rejected_status = exc.status_code in {400, 422}
            outcome = "rejected" if rejected_status else "blocked"
            self.store.finish_registration_attempt(
                attempt_id, outcome, error_code=exc.code
            )
            self.store.update_business_claim(business_key, "rejected", payload)
            self.store.update_document_state(document_id, "held")
            self.store.release_rejected_claim(business_key, document_id)
            return RegistrationOutcome(
                outcome,
                document_id,
                revision.revision,
                error_code=exc.code,
                message=(
                    "The API rejected this revision; correct and reverify it before another attempt."
                    if rejected_status
                    else "The API did not accept the registration. Restore API configuration before retrying."
                ),
            )
        except Exception:
            self.store.finish_registration_attempt(
                attempt_id, "uncertain", error_code="CLIENT_OR_RESPONSE_FAILURE"
            )
            self.store.update_business_claim(business_key, "uncertain", payload)
            self.store.update_document_state(document_id, "uncertain")
            return RegistrationOutcome(
                "uncertain",
                document_id,
                revision.revision,
                error_code="CLIENT_OR_RESPONSE_FAILURE",
                message="The POST response could not be confirmed. Reconcile before retrying.",
            )

        self.store.finish_registration_attempt(
            attempt_id, "registered", response=summary.model_dump()
        )
        self.store.update_business_claim(business_key, "registered", payload)
        self.store.update_document_state(document_id, "registered")
        return RegistrationOutcome(
            "registered",
            document_id,
            revision.revision,
            accounting_id=summary.accounting_id,
        )

    def reconcile(self, document_id: str) -> RegistrationOutcome:
        with self._lock:
            document = self.store.get_document(document_id)
            if document is None:
                return RegistrationOutcome("not_found", document_id)
            revision = self.store.get_latest_revision(document_id)
            extraction = self.store.get_extraction(document_id)
            if revision is None or extraction is None:
                return self._held(document_id, revision, "NO_VERIFIED_REVISION")
            payload = self._payload_snapshot_for(document_id, revision)
            if payload is None:
                return self._held(document_id, revision, "NO_PERSISTED_CLAIM")
            key = self.business_key(payload["partner_code"], payload["invoice_number"])
            claim = self.store.get_business_claim(key)
            if claim is None or str(claim["document_id"]) != document_id:
                return self._held(document_id, revision, "NO_OWNED_CLAIM")
            return self._reconcile_claim(document_id, revision, key)

    def _payload_snapshot_for(
        self, document_id: str, revision: InvoiceRevision
    ) -> dict[str, Any] | None:
        return self.store.get_claim_payload(document_id)

    def _reconcile_claim(
        self,
        document_id: str,
        revision: InvoiceRevision,
        business_key: str,
    ) -> RegistrationOutcome:
        claim = self.store.get_business_claim(business_key)
        if claim is None:
            return self._held(document_id, revision, "NO_PERSISTED_CLAIM")
        payload = json.loads(claim["payload_json"] or "{}")
        check_id = self.store.create_registration_attempt(
            document_id, revision.revision, business_key, payload
        )
        self.store.finish_registration_attempt(check_id, "reconciling")
        try:
            invoices = self.accounting.invoices()
        except AccountingAPIError as exc:
            self.store.finish_registration_attempt(
                check_id, "reconciliation_unavailable", error_code=exc.code
            )
            if str(claim["state"]) in {"posting", "uncertain"}:
                self.store.update_business_claim(business_key, "uncertain")
                self.store.update_document_state(document_id, "uncertain")
            return RegistrationOutcome(
                "uncertain",
                document_id,
                revision.revision,
                error_code=exc.code,
                message="Accounting list is unavailable; persistent claim remains locked.",
            )

        identity = [
            item
            for item in invoices
            if item.partner_code == payload.get("partner_code")
            and item.invoice_number == payload.get("invoice_number")
        ]
        if identity:
            exact = [item for item in identity if self._summary_matches(item, payload)]
            if len(identity) == 1 and len(exact) == 1:
                self.store.update_business_claim(business_key, "already_recorded")
                self.store.update_document_state(document_id, "already_recorded")
                self.store.finish_registration_attempt(
                    check_id,
                    "already_recorded",
                    response=exact[0].model_dump(),
                )
                return RegistrationOutcome(
                    "already_recorded",
                    document_id,
                    revision.revision,
                    accounting_id=exact[0].accounting_id,
                    message=SUMMARY_LIMITATION,
                )
            self.store.update_business_claim(business_key, "conflict")
            self.store.update_document_state(document_id, "held")
            self.store.finish_registration_attempt(
                check_id, "conflict", error_code="CONFLICTING_SUMMARY"
            )
            return RegistrationOutcome(
                "conflict",
                document_id,
                revision.revision,
                error_code="CONFLICTING_SUMMARY",
                message="The accounting API has a conflicting summary for this business key.",
            )

        prior_state = str(claim["state"])
        if prior_state in {"registered", "already_recorded"}:
            self.store.update_document_state(document_id, "registered_missing")
            state = "registered_missing"
            message = "Local success exists but the API list no longer contains the invoice; replay remains blocked."
        else:
            self.store.update_business_claim(business_key, "uncertain")
            self.store.update_document_state(document_id, "uncertain")
            state = "uncertain"
            message = "No matching summary is visible. Absence does not authorize automatic retry."
        self.store.finish_registration_attempt(
            check_id,
            "still_uncertain" if state == "uncertain" else state,
            response={"matching_records": 0},
        )
        return RegistrationOutcome(state, document_id, revision.revision, message=message)

    def retry_after_reconciliation(
        self, document_id: str, *, operator_note: str
    ) -> RegistrationOutcome:
        """Retry only after an operator records that the earlier request has ended."""
        if not operator_note.strip():
            return RegistrationOutcome(
                "held", document_id, error_code="RETRY_NOTE_REQUIRED"
            )
        with self._lock:
            document = self.store.get_document(document_id)
            if document is None:
                return RegistrationOutcome("not_found", document_id)
            revision = self.store.get_latest_revision(document_id)
            gate = self._registration_gate(document_id, revision)
            if gate is not None and gate.state not in {"uncertain"}:
                return gate
            if revision is None:
                return self._held(document_id, None, "NO_VERIFIED_REVISION")
            review_gate = self._review_gate(
                document, revision, self.store.get_visual_assessment(document_id)
            )
            if review_gate is not None:
                return review_gate
            payload = self._payload_snapshot_for(document_id, revision)
            if payload is None:
                return self._held(document_id, revision, "NO_PERSISTED_CLAIM")
            key = self.business_key(payload["partner_code"], payload["invoice_number"])
            claim = self.store.get_business_claim(key)
            if (
                claim is None
                or str(claim["document_id"]) != document_id
                or str(claim["state"]) != "uncertain"
            ):
                return self._held(document_id, revision, "RETRY_NOT_AUTHORIZED_FOR_STATE")

            try:
                if self.accounting.health().get("status") != "ok":
                    return RegistrationOutcome("uncertain", document_id, revision.revision)
                partners = self.accounting.partners()
                tax_codes = self.accounting.tax_codes()
                current = self.accounting.invoices()
                self._revalidate_revision(document_id, revision, partners, tax_codes)
                refreshed_payload = self._build_payload(
                    revision.normalized, partners, tax_codes
                )
                if refreshed_payload != payload:
                    return RegistrationOutcome(
                        "held",
                        document_id,
                        revision.revision,
                        error_code="PAYLOAD_CHANGED",
                        message="Current masters produce a different payload; no retry was sent.",
                    )
            except AccountingAPIError as exc:
                return RegistrationOutcome(
                    "uncertain",
                    document_id,
                    revision.revision,
                    error_code=exc.code,
                    message="Reconciliation failed; no retry was sent.",
                )
            except ValueError as exc:
                return RegistrationOutcome(
                    "uncertain",
                    document_id,
                    revision.revision,
                    error_code="RETRY_REVALIDATION_FAILED",
                    message=f"Retry validation failed; no retry was sent: {exc}",
                )
            found = [
                item
                for item in current
                if item.partner_code == payload["partner_code"]
                and item.invoice_number == payload["invoice_number"]
            ]
            if found:
                return self._reconcile_claim(document_id, revision, key)
            # Explicit evidence is captured durably before the one authorized POST.
            return self._post(
                document_id,
                revision,
                key,
                payload,
                retry_note=operator_note,
            )

    def _held(
        self,
        document_id: str,
        revision: InvoiceRevision | None,
        code: str,
        message: str | None = None,
    ) -> RegistrationOutcome:
        return RegistrationOutcome(
            "held",
            document_id,
            revision.revision if revision else None,
            error_code=code,
            message=message,
        )
