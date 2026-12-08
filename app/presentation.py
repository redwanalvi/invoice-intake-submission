from __future__ import annotations

import json

from app.registration import requires_explicit_approval, visual_status


FINDING_TITLES = {
    "V1": "Invoice information",
    "V2": "Supplier match",
    "V3": "Duplicate invoice",
    "V4": "Invoice dates",
    "V5": "Line items and tax rates",
    "V6": "Amounts and tax totals",
    "V7": "Handwriting and annotations",
}


def finding_action(finding):
    if finding.rule_id == "V2":
        return "Compare the supplier with the original and the accounting master. Ask the accounting team to resolve any unmatched supplier."
    if finding.rule_id == "V3":
        return "Check the existing accounting record before taking any further action."
    if finding.field == "bank_annotations":
        return "Have authorized staff independently confirm the payment instructions and obtain a corrected invoice."
    if finding.rule_id == "V6" and finding.severity == "blocking":
        return "Compare the printed amounts with the original. Correct any transcription error. If the source itself differs, ask the supplier for a corrected invoice."
    return "Compare the affected information with the original invoice and record source evidence for any correction."


def visual_reason(status):
    return {
        "missing": "Run the visual assessment before this scan can register automatically.",
        "invalid": "The saved visual assessment does not cover every page. Contact the operator before registering.",
        "failed": "The visual assessment could not finish. Review every page for unreadable details, handwritten changes and payment amendments before approving.",
        "material": "The visual assessment found a possible material change or discrepancy. Registration is blocked. Confirm the affected information with authorized staff and obtain a corrected invoice.",
        "uncertain": "The visual assessment found material information it could not read confidently. Obtain a clear or corrected invoice before registering.",
    }.get(status)


def _accounting_reference(document, attempts):
    if document.accounting_reference:
        return document.accounting_reference
    for attempt in reversed(attempts):
        if attempt.get("response_json"):
            result = json.loads(attempt["response_json"])
            if isinstance(result, dict) and result.get("accounting_id"):
                return result["accounting_id"]
    return None


def document_view(
    store, document, revision, assessment, attempts,
    *, known_accounting_id=None, known_document_id=None,
):
    findings = revision.verification.findings if revision else []
    blocking = [item for item in findings if item.blocks_registration]
    duplicate = next((item for item in blocking if item.rule_id == "V3"), None)
    reference = _accounting_reference(document, attempts)
    duplicate_document_id = document.duplicate_of_id or known_document_id
    if duplicate_document_id and not reference:
        owner = store.get_document(duplicate_document_id)
        if owner:
            reference = _accounting_reference(owner, store.get_registration_attempts(owner.id))

    state = document.state
    risk = visual_status(document, assessment)
    approval = requires_explicit_approval(document, assessment)
    retry = False
    registered = state == "registered" or (state == "already_recorded" and bool(attempts))
    remote_duplicate = (state == "already_recorded" and not attempts) or (
        document.processing_error or ""
    ).startswith("CONFLICTING_SUMMARY")
    if registered:
        status, tone = "Registered", "success"
        reason = "Recorded in accounting." if state == "registered" else "A matching invoice summary is already recorded in accounting."
        action = "Inspect the saved invoice and registration record."
    elif duplicate_document_id or duplicate or known_accounting_id or remote_duplicate:
        status, tone = "Duplicate invoice", "warning"
        reason = "This supplier and invoice number already appear in the accounting records or local registration history."
        action = "Check the existing record before taking any further action."
        reference = reference or known_accounting_id or (duplicate.expected if duplicate else None)
        if (document.processing_error or "").startswith("CONFLICTING_SUMMARY"):
            reason = "Accounting has this supplier and invoice number with different invoice details."
    elif state in {"posting", "uncertain", "registered_missing"}:
        status, tone = ("Processing", "neutral") if state == "posting" else ("Registration blocked", "danger")
        reason = "Sending the invoice to accounting." if state == "posting" else "The accounting record could not be confirmed."
        action = "Check the accounting record before taking any further action."
    elif state in {"extraction_failed", "verification_failed"}:
        status, tone, retry = "Processing failed", "danger", True
        error = (document.processing_error or "").partition(":")[0]
        if state == "verification_failed":
            reason = "The accounting checks could not finish."
        elif "QUOTA" in error or "RATE_LIMIT" in error:
            reason = "The invoice reading service has reached a usage limit."
        elif error in {"MISSING_PROVIDER_KEY", "PROVIDER_AUTH", "FALLBACK_PROVIDER_AUTH"}:
            reason = "The invoice reading service needs a valid API key."
        elif "INVALID" in error:
            reason = "The invoice reading service returned incomplete or unreadable data."
        else:
            reason = "The invoice reading service could not complete the request."
        action = "Retry after the service is available or its configuration has been corrected."
    elif blocking:
        status, tone = "Registration blocked", "danger"
        reason = (
            "The invoice shows a possible bank-account amendment."
            if blocking[0].field == "bank_annotations" else blocking[0].message
        )
        action = finding_action(blocking[0])
    elif risk in {"material", "uncertain", "invalid"}:
        status, tone = "Registration blocked", "danger"
        reason = visual_reason(risk)
        action = "Open the review screen for the affected pages and details."
    elif state == "processing" or not revision:
        status, tone = ("Waiting", "neutral") if state == "received" else ("Processing", "neutral")
        reason = "The invoice is waiting for its checks to finish."
        action = ""
    elif risk == "missing" and (
        state == "ready" or (document.processing_error or "").startswith("VISUAL_MISSING")
    ):
        status, tone = "Registration blocked", "warning"
        reason, action, retry = visual_reason(risk), "Open the review screen to continue processing.", True
    elif state == "held":
        status, tone = "Registration blocked", "danger"
        reason = "Registration could not complete. The accounting service may have found a conflict or rejected the invoice."
        action = "Review the registration details and verify the invoice before continuing."
    elif approval or revision.corrected is not None or any(item.resolved for item in findings):
        status, tone = "Awaiting human approval", "warning"
        reason = visual_reason(risk) or (
            "This invoice is in manual registration mode." if approval else "This revision contains corrections or recorded review evidence."
        )
        action = "Compare the original invoice with the current values and findings before recording your approval or confirmation."
    else:
        status, tone = "Ready to register", "neutral"
        reason = "The invoice checks passed."
        action = "Open the review screen to check registration."

    return {
        "record": document,
        "status": status,
        "tone": tone,
        "reason": reason,
        "action": action,
        "findings": blocking,
        "accounting_id": reference,
        "review_url": f"/documents/{document.id}/review",
        "retry": retry,
        "visual_status": risk,
        "registered": registered,
        "duplicate_document_id": duplicate_document_id,
    }
