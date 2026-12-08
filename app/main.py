from __future__ import annotations

import asyncio
import hmac
import secrets
from hashlib import sha256
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from fastapi.templating import Jinja2Templates

from app.accounting import AccountingAPIError, AccountingClient
from app.config import Settings, get_settings
from app.extraction import DocumentPreparationError, prepare_document
from app.gemini import GeminiExtractionError, GeminiExtractor
from app.registration import (
    RegistrationOutcome,
    RegistrationWorkflow,
    requires_explicit_approval,
    visual_status,
)
from app.models import InvoiceCorrection, InvoiceRevision, SourceField, VerificationResult
from app.presentation import FINDING_TITLES, document_view, finding_action, visual_reason
from app.storage import DocumentStore, DuplicateDocumentError
from app.validation import (
    apply_source_corrections,
    resolve_review_finding,
    verify_invoice,
)


templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


templates.env.globals.update(
    finding_titles=FINDING_TITLES, finding_action=finding_action, visual_reason=visual_reason
)


def _document_views(store: DocumentStore) -> list[dict[str, object]]:
    return [
        document_view(
            store, document, store.get_latest_revision(document.id),
            store.get_visual_assessment(document.id), store.get_registration_attempts(document.id),
        )
        for document in store.list_documents()
    ]


def _field_row(
    label: str, path: str, raw: SourceField, current: SourceField, fallback_page: int
) -> dict[str, object]:
    return {
        "label": label,
        "path": path,
        "value": current.value or "",
        "original_value": raw.value or "",
        "status": raw.status,
        "page": raw.page_number or fallback_page,
    }


def _preserve_matching_resolutions(
    fresh: VerificationResult, recorded: VerificationResult | None
) -> VerificationResult:
    """Carry only prior evidence onto an unchanged, still-present review finding."""
    if recorded is None:
        return fresh

    def signature(item):
        return (
            item.rule_id,
            item.severity,
            item.message,
            item.field,
            item.page_number,
            item.observed,
            item.expected,
        )

    result = fresh
    for previous in recorded.findings:
        if not previous.resolved or previous.field == "bank_annotations":
            continue
        for index, current in enumerate(result.findings):
            if signature(current) == signature(previous):
                result = resolve_review_finding(
                    result,
                    index=index,
                    note=previous.resolution_note or "",
                    evidence=previous.resolution_evidence or "",
                    page_number=previous.resolution_page_number or 0,
                )
                break
    return result


def _outcome_message(outcome: RegistrationOutcome) -> str:
    if outcome.accounting_id and not outcome.error_code:
        return f"Accounting ID {outcome.accounting_id}."
    if outcome.error_code and outcome.error_code.startswith("VISUAL_"):
        return visual_reason(outcome.error_code.removeprefix("VISUAL_").lower()) or ""
    return "" if outcome.state in {"awaiting_approval", "awaiting_confirmation"} else (outcome.message or "")


def _persist_outcome(store: DocumentStore, outcome: RegistrationOutcome) -> None:
    if outcome.accounting_id:
        store.set_accounting_reference(outcome.document_id, outcome.accounting_id)
    if outcome.error_code:
        detail = outcome.message or outcome.error_code
        store.update_document_state(
            outcome.document_id,
            outcome.state if outcome.state in {"held", "uncertain", "registered_missing"} else "held",
            f"{outcome.error_code}: {detail}",
        )


def create_app(
    settings: Settings | None = None,
    store: DocumentStore | None = None,
    extractor: GeminiExtractor | None = None,
) -> FastAPI:
    application_settings = settings or get_settings()
    document_store = store or DocumentStore(application_settings)
    model_extractor = extractor or GeminiExtractor(
        application_settings, quota_store=document_store
    )

    application = FastAPI(title="Invoice intake", version="0.2.0")
    application.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
    workflow_lock = asyncio.Lock()
    approval_key = secrets.token_bytes(32)

    async def serialize_workflow():
        async with workflow_lock:
            yield

    mutation = [Depends(serialize_workflow)]

    def approval_token(document_id: str, revision_number: int) -> str:
        return hmac.digest(approval_key, f"{document_id}/{revision_number}".encode(), sha256).hex()

    application.state.settings = application_settings
    application.state.document_store = document_store
    application.state.extractor = model_extractor

    def render_index(request: Request, message: str | None = None, status_code: int = 200):
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "documents": _document_views(document_store),
                "message": message,
                "registration_mode": application_settings.registration_mode,
                "max_upload_mb": application_settings.max_upload_bytes // (1024 * 1024),
            },
            status_code=status_code,
        )

    def accounting_reference_data():
        with AccountingClient(application_settings) as accounting:
            health = accounting.health()
            if health.get("status") != "ok":
                raise AccountingAPIError(
                    "Accounting API health check failed.", code="API_UNAVAILABLE"
                )
            return accounting.partners(), accounting.tax_codes(), accounting.invoices()

    def build_review_revision(
        document_id: str,
        extraction,
        corrections: list[InvoiceCorrection] | None,
        previous: InvoiceRevision | None,
    ) -> InvoiceRevision:
        document = document_store.get_document(document_id)
        if document is None:
            raise KeyError("Document not found")
        partners, tax_codes, existing = accounting_reference_data()
        corrected_extraction = apply_source_corrections(extraction, corrections)
        discrepancies = [
            item for item in corrections or []
            if item.correction_type == "source_discrepancy"
        ]
        normalized, verification = verify_invoice(
            corrected_extraction,
            partners,
            tax_codes,
            expected_page_count=document.page_count,
            existing_invoices=[item.model_dump() for item in existing],
            source_discrepancies=discrepancies,
        )
        verification = _preserve_matching_resolutions(
            verification, previous.verification if previous else None
        )
        return document_store.store_revision(
            document_id, normalized, verification, corrected=corrections
        )

    def render_review(
        request: Request,
        document_id: str,
        message: str | None = None,
        status_code: int = 200,
    ):
        document = document_store.get_document(document_id)
        if document is None:
            raise HTTPException(status_code=404, detail="Document not found.")
        extraction_record = document_store.get_extraction(document_id)
        revision = document_store.get_latest_revision(document_id)
        original = extraction_record[0] if extraction_record else None
        current = (
            apply_source_corrections(original, revision.corrected)
            if original and revision
            else original
        )
        assessment = document_store.get_visual_assessment(document_id)
        partners = []
        tax_codes = []
        existing = []
        master_error = None
        if original and document.state not in {"registered", "already_recorded"}:
            try:
                partners, tax_codes, existing = accounting_reference_data()
            except AccountingAPIError:
                master_error = "The accounting master is unavailable. Try again when the service is available."

        header_fields = []
        if original and current:
            for label, field_path in (
                ("Supplier name · 取引先名", "supplier_name"),
                ("Tax registration number · 登録番号", "supplier_registration_number"),
                ("Invoice number · 請求書番号", "invoice_number"),
                ("Issue date · 発行日", "issue_date"),
                ("Due date · お支払期日", "due_date"),
                ("Currency · 通貨", "currency"),
                ("Printed subtotal · 小計", "printed_subtotal"),
                ("Printed consumption tax · 消費税", "printed_tax_amount"),
                ("Printed total · 御請求金額", "printed_headline_total"),
                ("Printed footer total · 合計", "printed_footer_total"),
            ):
                header_fields.append(
                    _field_row(
                        label,
                        field_path,
                        getattr(original, field_path),
                        getattr(current, field_path),
                        original.processed_pages[0],
                    )
                )
        line_rows = []
        tax_total_rows = []
        annotation_rows = []
        if original and current:
            for index, (raw_line, current_line) in enumerate(zip(original.lines, current.lines)):
                fields = [
                    _field_row(
                        label,
                        f"lines.{index}.{field_path}",
                        getattr(raw_line, field_path),
                        getattr(current_line, field_path),
                        raw_line.page_number,
                    )
                    for label, field_path in (
                        ("Description · 品名・摘要", "description"),
                        ("Quantity · 数量", "quantity"),
                        ("Unit · 単位", "unit"),
                        ("Unit price · 単価", "unit_price"),
                        ("Amount · 金額", "amount"),
                        ("Printed tax rate · 税率", "tax_rate"),
                    )
                ]
                normalized_line = (
                    revision.normalized.lines[index]
                    if revision and index < len(revision.normalized.lines)
                    else None
                )
                line_rows.append(
                    {
                        "index": index,
                        "page": raw_line.page_number,
                        "fields": fields,
                        "tax_code": normalized_line.tax_code if normalized_line else None,
                    }
                )
            for index, (raw_tax, current_tax) in enumerate(
                zip(original.printed_tax_totals, current.printed_tax_totals)
            ):
                page = raw_tax.page_number or raw_tax.tax_rate.page_number or original.processed_pages[0]
                tax_total_rows.append(
                    {
                        "index": index,
                        "page": page,
                        "fields": [
                            _field_row(
                                label,
                                f"printed_tax_totals.{index}.{field_path}",
                                getattr(raw_tax, field_path),
                                getattr(current_tax, field_path),
                                page,
                            )
                            for label, field_path in (
                                ("Tax rate · 税率", "tax_rate"),
                                ("Taxable amount · 課税対象額", "taxable_base"),
                                ("Consumption tax · 消費税", "tax_amount"),
                            )
                        ],
                    }
                )
            annotation_rows = [
                {
                    "page": item.page_number,
                    "category": item.category,
                    "affected_fields": [
                        field for field in item.affected_fields if not any(char.isdigit() for char in field)
                    ],
                }
                for item in original.annotations
            ]
        attempts = document_store.get_registration_attempts(document_id)
        known_accounting_id = None
        known_document_id = None
        if revision and revision.partner_code and revision.invoice_number and document.state != "registered":
            identity = revision.partner_code, revision.invoice_number
            for invoice in existing:
                if (invoice.partner_code, invoice.invoice_number) == identity:
                    known_accounting_id = invoice.accounting_id
                    break
            key = RegistrationWorkflow.business_key(*identity)
            claim = document_store.get_business_claim(key)
            if claim and claim["document_id"] != document_id:
                known_document_id = claim["document_id"]
        view = document_view(
            document_store, document, revision, assessment, attempts,
            known_accounting_id=known_accounting_id, known_document_id=known_document_id,
        )
        readonly = document.state in {
            "posting", "uncertain", "registered", "already_recorded", "registered_missing"
        } or bool(document.duplicate_of_id)
        return templates.TemplateResponse(
            request=request,
            name="review.html",
            context={
                "document": document,
                "original": original,
                "extraction_metadata": extraction_record[1] if extraction_record else None,
                "current": current,
                "revision": revision,
                "header_fields": header_fields,
                "line_rows": line_rows,
                "tax_total_rows": tax_total_rows,
                "annotation_rows": annotation_rows,
                "partners": partners,
                "tax_codes": tax_codes,
                "selected_partner": revision.partner_code if revision else None,
                "findings": revision.verification.findings if revision else [],
                "attempts": attempts,
                "view": view,
                "assessment": assessment,
                "master_error": master_error,
                "message": message,
                "approval_required": requires_explicit_approval(document, assessment),
                "approval_token": approval_token(document_id, revision.revision) if revision else None,
                "readonly": readonly,
                "can_edit": bool(original and not readonly),
                "can_resolve": bool(revision and not readonly),
                "source_url": f"/documents/{document_id}/source",
            },
            status_code=status_code,
        )

    def process_document(document_id: str, prepared) -> str:
        document_store.update_document_state(document_id, "processing")
        stored = document_store.get_extraction(document_id)
        if stored is None:
            try:
                extraction, metadata = model_extractor.extract(prepared)
            except GeminiExtractionError as exc:
                document_store.update_document_state(
                    document_id, "extraction_failed", f"{exc.code}: {exc}"
                )
                return ""
            document_store.store_extraction(document_id, extraction, metadata)
        else:
            extraction, metadata = stored
        document = document_store.get_document(document_id)
        assert document is not None
        try:
            with AccountingClient(application_settings) as accounting:
                health = accounting.health()
                if health.get("status") != "ok":
                    document_store.update_document_state(
                        document_id, "verification_failed", "API_UNAVAILABLE"
                    )
                    return ""
                partners = accounting.partners()
                tax_codes = accounting.tax_codes()
                previous = document_store.get_latest_revision(document_id)
                corrections = previous.corrected if previous else None
                normalized, verification = verify_invoice(
                    apply_source_corrections(extraction, corrections),
                    partners,
                    tax_codes,
                    expected_page_count=document.page_count,
                    source_discrepancies=[
                        item for item in corrections or [] if item.correction_type == "source_discrepancy"
                    ],
                )
                verification = _preserve_matching_resolutions(
                    verification, previous.verification if previous else None
                )
                revision = document_store.store_revision(
                    document_id, normalized, verification, corrected=corrections
                )
                if not revision.verification.eligible:
                    return ""
                outcome = RegistrationWorkflow(document_store, accounting).register(
                    document_id, assess=lambda: model_extractor.assess_visual_risk(prepared, metadata)
                )
                _persist_outcome(document_store, outcome)
                return _outcome_message(outcome)
        except AccountingAPIError as exc:
            document_store.update_document_state(
                document_id, "verification_failed", f"{exc.code}: {exc}"
            )
            return ""

    @application.get("/health")
    async def health() -> dict[str, object]:
        provider_ready = (
            application_settings.llm_provider.casefold() == "gemini"
            and bool(application_settings.llm_api_key)
        )
        accounting_ready = bool(application_settings.accounting_api_key)
        return {
            "status": "ok",
            "llm_configured": provider_ready,
            "registration_mode": application_settings.registration_mode,
            "registration_ready": provider_ready and accounting_ready,
            "registration_blocked_reason": (
                None
                if provider_ready and accounting_ready
                else "Configure Gemini and accounting API credentials to process invoices."
            ),
        }

    @application.get("/", response_class=HTMLResponse)
    async def index(request: Request, message: str | None = None) -> HTMLResponse:
        return render_index(request, message)

    @application.get("/documents/{document_id}/source")
    async def document_source(document_id: str) -> FileResponse:
        document = document_store.get_document(document_id)
        if document is None:
            raise HTTPException(status_code=404, detail="Document not found.")
        path = document_store.original_path(document)
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Stored source document is unavailable.")
        return FileResponse(
            path,
            media_type=document.content_type,
            filename=document.original_filename,
            content_disposition_type="inline",
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )

    @application.get("/documents/{document_id}/review", response_class=HTMLResponse)
    def review_document(
        request: Request, document_id: str, message: str | None = None
    ) -> HTMLResponse:
        return render_review(request, document_id, message)

    def check_revision_submission(document_id: str, revision_number: int) -> str | None:
        document = document_store.get_document(document_id)
        if document is None:
            return "Document not found."
        if document.duplicate_of_id or document.state in {
            "posting", "uncertain", "registered", "already_recorded", "registered_missing"
        }:
            return "This document is read-only because registration has started or it is a duplicate."
        latest = document_store.get_latest_revision(document_id)
        expected = latest.revision if latest else 0
        if revision_number != expected:
            return "The invoice changed; reload before saving this review action."
        return None

    def commit_review_revision(
        request: Request,
        document_id: str,
        extraction,
        corrections: list[InvoiceCorrection] | None,
        previous: InvoiceRevision | None,
        *,
        allow_automatic_registration: bool,
    ):
        try:
            revision = build_review_revision(
                document_id, extraction, corrections, previous
            )
        except AccountingAPIError as exc:
            document_store.update_document_state(
                document_id, "verification_failed", f"{exc.code}: {exc}"
            )
            return render_review(
                request,
                document_id,
                f"Verification could not run ({exc.code}): {exc}",
                503,
            )
        except (ValueError, KeyError) as exc:
            return render_review(
                request, document_id, f"Review could not be saved: {exc}", 400
            )
        if not revision.verification.eligible:
            return render_review(
                request,
                document_id,
                "Revision saved. Blocking findings remain; registration is unavailable.",
            )
        if (
            allow_automatic_registration
            and not requires_explicit_approval(
                document_store.get_document(document_id), document_store.get_visual_assessment(document_id)
            )
            and revision.corrected is None
            and not any(item.resolved for item in revision.verification.findings)
        ):
            with AccountingClient(application_settings) as accounting:
                outcome = RegistrationWorkflow(document_store, accounting).register(document_id)
            _persist_outcome(document_store, outcome)
            return render_review(request, document_id, _outcome_message(outcome))
        return render_review(
            request,
            document_id,
            "Revision saved and verified. Review the current status for the next registration step.",
        )

    @application.post(
        "/documents/{document_id}/reverify", response_class=HTMLResponse, dependencies=mutation
    )
    async def reverify_document(request: Request, document_id: str) -> HTMLResponse:
        form = await request.form()
        try:
            revision_number = int(str(form.get("revision_number", "-1")))
        except ValueError:
            revision_number = -1
        error = check_revision_submission(document_id, revision_number)
        if error:
            return render_review(request, document_id, error, 409)
        extraction_record = document_store.get_extraction(document_id)
        if extraction_record is None:
            return render_review(request, document_id, "Retry extraction before verification.", 409)
        previous = document_store.get_latest_revision(document_id)
        return commit_review_revision(
            request,
            document_id,
            extraction_record[0],
            previous.corrected if previous else None,
            previous,
            allow_automatic_registration=True,
        )

    @application.post(
        "/documents/{document_id}/corrections", response_class=HTMLResponse, dependencies=mutation
    )
    async def save_corrections(request: Request, document_id: str) -> HTMLResponse:
        form = await request.form()
        try:
            revision_number = int(str(form.get("revision_number", "-1")))
        except ValueError:
            revision_number = -1
        error = check_revision_submission(document_id, revision_number)
        if error:
            return render_review(request, document_id, error, 409)
        extraction_record = document_store.get_extraction(document_id)
        if extraction_record is None:
            return render_review(request, document_id, "Retry extraction before correcting fields.", 409)
        document = document_store.get_document(document_id)
        assert document is not None
        previous = document_store.get_latest_revision(document_id)
        prior = list(previous.corrected or []) if previous else []
        corrections_by_path = {item.field_path: item for item in prior}
        try:
            partners, tax_codes, _ = accounting_reference_data()
        except AccountingAPIError as exc:
            return render_review(
                request, document_id, "The accounting master is unavailable. Try again when the service is available.", 503
            )

        raw = extraction_record[0]
        kind = str(form.get("correction_type", "transcription_error"))
        if kind not in {"transcription_error", "source_discrepancy"}:
            return render_review(request, document_id, "Choose a supported correction type.", 400)
        reason = str(form.get("reason", "")).strip()
        evidence = str(form.get("evidence", "")).strip()
        changes: list[tuple[str, SourceField, str, int]] = []
        discrepancy_field = str(form.get("discrepancy_field", ""))
        locked_fields: list[str] = []

        def collect(path: str, source: SourceField, submitted: str, page: int) -> None:
            target = submitted.strip()
            existing = corrections_by_path.get(path)
            if existing and existing.correction_type == "source_discrepancy":
                if target and target != (source.value or ""):
                    locked_fields.append(path)
                return
            current_value = (
                existing.value
                if existing and existing.correction_type == "transcription_error"
                else source.value or ""
            )
            if kind == "source_discrepancy" and discrepancy_field:
                if path == discrepancy_field and not any(change[0] == path for change in changes):
                    changes.append((path, source, source.value or "[Unclear source value]", page))
                return
            if target == current_value:
                return
            raw_value = source.value or ""
            if target == raw_value or not target:
                if existing and existing.correction_type == "transcription_error":
                    corrections_by_path.pop(path, None)
                return
            changes.append((path, source, target, page))

        for field_path in (
            "supplier_name", "supplier_registration_number", "invoice_number",
            "issue_date", "due_date", "currency", "printed_subtotal",
            "printed_tax_amount", "printed_headline_total", "printed_footer_total",
        ):
            source = getattr(raw, field_path)
            submitted = str(form.get(field_path, source.value or ""))
            try:
                page = int(str(form.get(f"page__{field_path}", source.page_number or raw.processed_pages[0])))
            except ValueError:
                page = 0
            collect(field_path, source, submitted, page)

        selected_partner_code = str(form.get("partner_code", "")).strip()
        selected_partner = next(
            (item for item in partners if item.partner_code == selected_partner_code), None
        )
        if selected_partner_code and selected_partner is None:
            return render_review(request, document_id, "Select a supplier from the current accounting master.", 400)
        current_partner_code = previous.normalized.partner_code if previous else None
        if selected_partner and selected_partner.partner_code != current_partner_code:
            for field_path, value in (
                ("supplier_name", selected_partner.name),
                ("supplier_registration_number", selected_partner.registration_no),
            ):
                source = getattr(raw, field_path)
                collect(
                    field_path,
                    source,
                    value,
                    source.page_number or raw.processed_pages[0],
                )

        for index, line in enumerate(raw.lines):
            for field_path in (
                "description", "quantity", "unit", "unit_price", "amount", "tax_rate"
            ):
                source = getattr(line, field_path)
                path = f"lines.{index}.{field_path}"
                submitted = str(form.get(path, source.value or ""))
                collect(path, source, submitted, line.page_number)
            selected_code = str(form.get(f"tax_code__{index}", "")).strip()
            tax_record = next((item for item in tax_codes if item.tax_code == selected_code), None)
            if selected_code and tax_record is None:
                return render_review(request, document_id, "Select a tax code from the current accounting master.", 400)
            current_code = (
                previous.normalized.lines[index].tax_code
                if previous and index < len(previous.normalized.lines)
                else None
            )
            if tax_record and tax_record.tax_code != current_code:
                rate = f"{tax_record.rate * 100:g}%"
                collect(
                    f"lines.{index}.tax_rate",
                    line.tax_rate,
                    rate,
                    line.page_number,
                )

        for index, row in enumerate(raw.printed_tax_totals):
            for field_path in ("tax_rate", "taxable_base", "tax_amount"):
                source = getattr(row, field_path)
                path = f"printed_tax_totals.{index}.{field_path}"
                submitted = str(form.get(path, source.value or ""))
                collect(
                    path,
                    source,
                    submitted,
                    source.page_number or row.page_number or raw.processed_pages[0],
                )

        if locked_fields:
            return render_review(
                request, document_id,
                "A recorded discrepancy in the original cannot be changed through transcription. Ask the supplier for a corrected invoice.",
                409,
            )
        if discrepancy_field and not changes:
            return render_review(request, document_id, "Select an affected field that has not already been recorded.", 400)
        if changes and (not reason or not evidence):
            return render_review(
                request,
                document_id,
                "Add a correction reason and cite visible source evidence before saving edits.",
                400,
            )
        for path, source, target, page in changes:
            correction = InvoiceCorrection(
                field_path=path,
                value=target,
                correction_type=kind,
                source_page=page,
                reason=reason,
                evidence=evidence,
            )
            prior_correction = corrections_by_path.get(path)
            if prior_correction and prior_correction.correction_type == "source_discrepancy":
                if prior_correction != correction:
                    raise HTTPException(
                        status_code=409,
                        detail="Confirmed source discrepancies cannot be changed through this form.",
                    )
            corrections_by_path[path] = correction
        corrections = list(corrections_by_path.values()) or None
        return commit_review_revision(
            request,
            document_id,
            raw,
            corrections,
            previous,
            allow_automatic_registration=False,
        )

    @application.post(
        "/documents/{document_id}/resolve", response_class=HTMLResponse, dependencies=mutation
    )
    async def resolve_review(request: Request, document_id: str) -> HTMLResponse:
        form = await request.form()
        try:
            revision_number = int(str(form.get("revision_number", "-1")))
            finding_index = int(str(form.get("finding_index", "-1")))
            page_number = int(str(form.get("page_number", "0")))
        except ValueError:
            return render_review(request, document_id, "Invalid review resolution fields.", 400)
        error = check_revision_submission(document_id, revision_number)
        if error:
            return render_review(request, document_id, error, 409)
        record = document_store.get_extraction(document_id)
        previous = document_store.get_latest_revision(document_id)
        if record is None or previous is None:
            return render_review(request, document_id, "Run verification before resolving findings.", 409)
        try:
            partners, tax_codes, existing = accounting_reference_data()
            corrected = apply_source_corrections(record[0], previous.corrected)
            discrepancies = [
                item for item in previous.corrected or []
                if item.correction_type == "source_discrepancy"
            ]
            normalized, fresh = verify_invoice(
                corrected,
                partners,
                tax_codes,
                expected_page_count=document_store.get_document(document_id).page_count,
                existing_invoices=[item.model_dump() for item in existing],
                source_discrepancies=discrepancies,
            )
            if finding_index < 0 or finding_index >= len(previous.verification.findings):
                raise IndexError("Finding index is out of range")
            selected_finding = previous.verification.findings[finding_index]
            if selected_finding.resolved:
                raise ValueError("This finding has already been resolved")

            def same_finding(item) -> bool:
                return all(
                    getattr(item, key) == getattr(selected_finding, key)
                    for key in (
                        "rule_id", "severity", "message", "field", "page_number",
                        "observed", "expected",
                    )
                )

            matching_indexes = [
                index for index, item in enumerate(fresh.findings) if same_finding(item)
            ]
            if len(matching_indexes) != 1:
                raise ValueError("The selected finding changed; review the current revision again")
            fresh = _preserve_matching_resolutions(fresh, previous.verification)
            fresh = resolve_review_finding(
                fresh,
                index=matching_indexes[0],
                note=str(form.get("note", "")),
                evidence=str(form.get("evidence", "")),
                page_number=page_number,
            )
            revision = document_store.store_revision(
                document_id, normalized, fresh, corrected=previous.corrected
            )
        except AccountingAPIError as exc:
            return render_review(request, document_id, f"Accounting verification failed ({exc.code}): {exc}", 503)
        except (ValueError, IndexError) as exc:
            return render_review(request, document_id, f"Finding could not be resolved: {exc}", 400)
        return render_review(
            request,
            document_id,
            "Review evidence saved and the invoice checked again.",
        )

    @application.post(
        "/documents/{document_id}/confirm", response_class=HTMLResponse, dependencies=mutation
    )
    async def confirm_revision(request: Request, document_id: str) -> HTMLResponse:
        form = await request.form()
        try:
            revision_number = int(str(form.get("revision_number", "-1")))
        except ValueError:
            revision_number = -1
        error = check_revision_submission(document_id, revision_number)
        if error:
            return render_review(request, document_id, error, 409)
        document = document_store.get_document(document_id)
        revision = document_store.get_latest_revision(document_id)
        if document is None or revision is None or requires_explicit_approval(
            document, document_store.get_visual_assessment(document_id)
        ):
            return render_review(request, document_id, "Confirmation is only used for an eligible automatic-mode revision.", 409)
        if visual_status(document, document_store.get_visual_assessment(document_id)) in {"material", "uncertain", "invalid"}:
            return render_review(request, document_id, "Unresolved visual findings prevent registration.", 409)
        try:
            document_store.confirm_revision(
                document_id, revision_number, str(form.get("note", ""))
            )
        except (ValueError, KeyError) as exc:
            return render_review(request, document_id, f"Confirmation was not accepted: {exc}", 409)
        with AccountingClient(application_settings) as accounting:
            outcome = RegistrationWorkflow(document_store, accounting).register(document_id)
        _persist_outcome(document_store, outcome)
        return render_review(request, document_id, _outcome_message(outcome))

    def upload_result(request: Request, document_id: str, message: str, *, repeated: bool = False):
        code = 200 if repeated else 201
        if request.headers.get("accept") != "application/json":
            return render_index(request, message, code)
        document = document_store.get_document(document_id)
        view = document_view(
            document_store, document, document_store.get_latest_revision(document_id),
            document_store.get_visual_assessment(document_id), document_store.get_registration_attempts(document_id),
        )
        return JSONResponse(
            {
                "status": view["status"], "reason": view["reason"], "tone": view["tone"],
                "accounting_id": view["accounting_id"], "review_url": view["review_url"],
                "already_received": repeated,
                "documents_html": templates.env.get_template("documents.html").render(
                    documents=_document_views(document_store)
                ),
            },
            status_code=code,
        )

    @application.post("/documents", response_class=HTMLResponse, dependencies=mutation)
    async def upload_document(
        request: Request, file: UploadFile = File(...)
    ) -> HTMLResponse:
        filename = file.filename or ""
        chunks: list[bytes] = []
        total_bytes = 0
        while chunk := await file.read(64 * 1024):
            total_bytes += len(chunk)
            if total_bytes > application_settings.max_upload_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=(
                        "The upload exceeds the configured "
                        f"{application_settings.max_upload_bytes}-byte limit."
                    ),
                )
            chunks.append(chunk)
        data = b"".join(chunks)
        if not data:
            raise HTTPException(status_code=400, detail="The uploaded file is empty.")

        try:
            prepared = prepare_document(filename, data, application_settings)
        except DocumentPreparationError as exc:
            raise HTTPException(
                status_code=415 if exc.code == "unsupported_file_type" else 400,
                detail={"code": exc.code, "message": exc.message},
            ) from exc

        try:
            document = document_store.add_document(filename, data, prepared)
        except DuplicateDocumentError as exc:
            document = exc.document
            return upload_result(
                request, document.id, "This exact file was already received.", repeated=True
            )

        message = await run_in_threadpool(process_document, document.id, prepared)
        return upload_result(request, document.id, message)

    @application.post("/documents/{document_id}/approve", response_class=HTMLResponse, dependencies=mutation)
    def approve_document(
        request: Request,
        document_id: str,
        revision_number: int = Form(...),
        note: str = Form(...),
        review_token: str = Form(""),
    ) -> HTMLResponse:
        if not hmac.compare_digest(review_token.encode(), approval_token(document_id, revision_number).encode()):
            return render_index(request, "Open the invoice review screen before approving.", 409)
        error = check_revision_submission(document_id, revision_number)
        if error:
            return render_review(request, document_id, error, 409)
        document = document_store.get_document(document_id)
        revision = document_store.get_latest_revision(document_id)
        assessment = document_store.get_visual_assessment(document_id)
        if not revision or not revision.verification.eligible:
            return render_review(request, document_id, "Unresolved findings prevent registration.", 409)
        if not requires_explicit_approval(document, assessment):
            return render_review(request, document_id, "This invoice cannot be approved in its current state.", 409)
        if not note.strip():
            return render_review(request, document_id, "Add an approval note before registering.", 409)
        with AccountingClient(application_settings) as accounting:
            outcome = RegistrationWorkflow(document_store, accounting).register(
                document_id, approval=(revision_number, note)
            )
        _persist_outcome(document_store, outcome)
        return render_review(request, document_id, _outcome_message(outcome), 409 if outcome.error_code else 200)

    @application.post("/documents/{document_id}/retry", response_class=HTMLResponse, dependencies=mutation)
    async def retry_processing(request: Request, document_id: str) -> HTMLResponse:
        document = document_store.get_document(document_id)
        if document is None:
            raise HTTPException(status_code=404, detail="Document not found.")
        revision = document_store.get_latest_revision(document_id)
        missing_visual = (
            revision is not None and revision.verification.eligible
            and visual_status(document, document_store.get_visual_assessment(document_id)) == "missing"
            and (document.state == "ready" or (document.processing_error or "").startswith("VISUAL_MISSING"))
        )
        if document.state not in {"extraction_failed", "verification_failed"} and not missing_visual:
            return render_index(request, "This document is not in a retryable failure state.", 409)
        try:
            original = document_store.original_path(document).read_bytes()
            prepared = prepare_document(
                document.original_filename, original, application_settings
            )
        except (OSError, DocumentPreparationError) as exc:
            document_store.update_document_state(
                document_id, "verification_failed", "STORED_DOCUMENT_UNAVAILABLE"
            )
            return render_index(request, f"The stored document could not be prepared: {exc}", 409)
        def retry():
            if missing_visual:
                _, metadata = document_store.get_extraction(document_id)
                with AccountingClient(application_settings) as accounting:
                    outcome = RegistrationWorkflow(document_store, accounting).register(
                        document_id, assess=lambda: model_extractor.assess_visual_risk(prepared, metadata)
                    )
                _persist_outcome(document_store, outcome)
                if outcome.state == "awaiting_approval":
                    document_store.update_document_state(document_id, "ready")
                return _outcome_message(outcome)
            return process_document(document_id, prepared)

        message = await run_in_threadpool(retry)
        return render_review(request, document_id, message)

    return application


app = create_app()
