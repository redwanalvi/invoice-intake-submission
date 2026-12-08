"""Synthetic structured data used only by offline tests; never invoice extraction output."""

from __future__ import annotations

from app.extraction import PreparedDocument, PreparedPage
from app.models import (
    ExtractedLine,
    ExtractionMetadata,
    InvoiceAnnotation,
    InvoiceExtraction,
    PartnerRecord,
    PrintedTaxTotal,
    SourceField,
    TaxCodeRecord,
)
from app.storage import DocumentStore
from app.validation import verify_invoice


TEST_PARTNERS = [
    PartnerRecord(
        partner_code="P-TEST",
        name="株式会社テスト商事",
        aliases=["テスト商事"],
        registration_no="T1110000000001",
    ),
    PartnerRecord(
        partner_code="P-OTHER",
        name="株式会社別会社",
        aliases=["別会社"],
        registration_no="T2220000000002",
    ),
]
TEST_TAX_CODES = [
    TaxCodeRecord(tax_code="T10", rate=0.10, label="10%"),
    TaxCodeRecord(tax_code="T08", rate=0.08, label="8%"),
]


def source(value: str | None, *, status: str = "present", page: int | None = 1):
    if status not in {"present", "explicit_null"} and value is None:
        page = None
    return SourceField(status=status, value=value, page_number=page, evidence="test-only source label")


def invoice_extraction(
    *,
    invoice_number: str = "INV-TEST-001",
    supplier_name: str = "株式会社テスト商事",
    supplier_registration_number: str | None = "T1110000000001",
    issue_date: str = "令和6年1月15日",
    due_date: str = "2024年2月15日",
    headline_total: str = "17",
    annotations: list[InvoiceAnnotation] | None = None,
    processed_pages: list[int] | None = None,
) -> InvoiceExtraction:
    return InvoiceExtraction(
        schema_version="1",
        processed_pages=processed_pages or [1],
        supplier_name=source(supplier_name),
        supplier_registration_number=(
            source(supplier_registration_number)
            if supplier_registration_number is not None
            else source("", status="missing", page=None)
        ),
        invoice_number=source(invoice_number),
        issue_date=source(issue_date),
        due_date=source(due_date),
        currency=source("JPY"),
        lines=[
            ExtractedLine(
                page_number=1,
                description=source("作業費"),
                quantity=source("3"),
                unit=source("式"),
                unit_price=source("3"),
                amount=source("9"),
                tax_rate=source("10%"),
            ),
            ExtractedLine(
                page_number=1,
                description=source("調整費"),
                quantity=source(None, status="missing", page=None),
                unit=source("式"),
                unit_price=source(None, status="missing", page=None),
                amount=source("9"),
                tax_rate=source("10%"),
            ),
            ExtractedLine(
                page_number=1,
                description=source("値引き"),
                quantity=source("1"),
                unit=source("式"),
                unit_price=source("△1"),
                amount=source("△1"),
                tax_rate=source("8%"),
            ),
        ],
        printed_subtotal=source("17"),
        printed_tax_totals=[
            PrintedTaxTotal(
                page_number=1,
                tax_rate=source("10%"),
                taxable_base=source("18"),
                tax_amount=source("1"),
            ),
            PrintedTaxTotal(
                page_number=1,
                tax_rate=source("8%"),
                taxable_base=source("△1"),
                tax_amount=source("△1"),
            ),
        ],
        printed_tax_amount=source("0"),
        printed_headline_total=source(headline_total),
        printed_footer_total=source("17"),
        annotations=annotations or [],
    )


def verified_fixture(**kwargs):
    extraction = invoice_extraction(**kwargs)
    normalized, verification = verify_invoice(
        extraction,
        TEST_PARTNERS,
        TEST_TAX_CODES,
        expected_page_count=len(extraction.processed_pages),
    )
    return extraction, normalized, verification


def add_test_document(
    store: DocumentStore,
    suffix: bytes = b"one",
    *,
    content_type: str = "application/pdf",
    embedded_text: str | None = "Synthetic test invoice",
) -> str:
    page = PreparedPage(
        page_number=1,
        embedded_text=(embedded_text if content_type == "application/pdf" else None),
        image_bytes=b"test-only-render",
        image_media_type="image/png",
        width=1,
        height=1,
    )
    prepared = PreparedDocument(content_type, (page,))
    extension = ".pdf" if content_type == "application/pdf" else ".jpg"
    document = store.add_document(
        f"synthetic-test{extension}", b"synthetic-" + suffix, prepared
    )
    return document.id


def persist_verified_fixture(
    store: DocumentStore,
    *,
    suffix: bytes = b"one",
    origin: str = "model",
    content_type: str = "application/pdf",
    **kwargs,
) -> tuple[str, InvoiceExtraction]:
    document_id = add_test_document(store, suffix, content_type=content_type)
    extraction, normalized, verification = verified_fixture(**kwargs)
    metadata_kwargs = (
        {"origin": "model", "provider": "offline-test-double", "model": "fixture"}
        if origin == "model"
        else {"origin": origin}
    )
    store.store_extraction(document_id, extraction, ExtractionMetadata(**metadata_kwargs))
    store.store_revision(document_id, normalized, verification)
    return document_id, extraction
