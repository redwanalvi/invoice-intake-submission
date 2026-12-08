from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    field_validator,
    model_validator,
)


class DocumentRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    file_hash: str
    original_filename: str
    content_type: str
    storage_name: str
    byte_size: int
    page_count: int
    embedded_text_page_count: int
    state: str
    processing_error: str | None = None
    created_at: datetime
    registration_mode: str = "auto"
    duplicate_of_id: str | None = None
    accounting_reference: str | None = None

class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


FieldStatus = Literal[
    "present", "missing", "unreadable", "explicit_null", "uncertain"
]


class SourceField(StrictModel):
    status: FieldStatus
    value: str | None = None
    page_number: StrictInt | None = Field(default=None, ge=1)
    evidence: str | None = None
    alternatives: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def source_status_matches_value(self):
        if self.status in {"present", "explicit_null"} and not (
            self.value and self.value.strip()
        ):
            raise ValueError(f"{self.status} source fields must retain their literal value")
        if self.status in {"present", "explicit_null"} and self.page_number is None:
            raise ValueError(f"{self.status} source fields require a page reference")
        return self


class ExtractedLine(StrictModel):
    page_number: StrictInt = Field(ge=1)
    description: SourceField
    quantity: SourceField
    unit: SourceField
    unit_price: SourceField
    amount: SourceField
    tax_rate: SourceField


class PrintedTaxTotal(StrictModel):
    page_number: StrictInt | None = Field(default=None, ge=1)
    tax_rate: SourceField
    taxable_base: SourceField
    tax_amount: SourceField


class InvoiceAnnotation(StrictModel):
    page_number: StrictInt = Field(ge=1)
    category: Literal["administrative", "financial", "unclear"]
    text: SourceField
    affected_fields: list[str] = Field(default_factory=list)
    original_reading: SourceField
    amended_reading: SourceField


class InvoiceExtraction(StrictModel):
    schema_version: Literal["1"]
    processed_pages: list[StrictInt] = Field(min_length=1)
    supplier_name: SourceField
    supplier_registration_number: SourceField
    invoice_number: SourceField
    issue_date: SourceField
    due_date: SourceField
    currency: SourceField
    lines: list[ExtractedLine]
    printed_subtotal: SourceField
    printed_tax_totals: list[PrintedTaxTotal] = Field(default_factory=list)
    printed_tax_amount: SourceField
    printed_headline_total: SourceField
    printed_footer_total: SourceField
    annotations: list[InvoiceAnnotation] = Field(default_factory=list)

    @field_validator("processed_pages")
    @classmethod
    def pages_are_in_document_order(cls, pages: list[int]) -> list[int]:
        if pages != list(range(1, len(pages) + 1)):
            raise ValueError("processed_pages must list every page in document order")
        return pages

    @model_validator(mode="after")
    def page_references_are_processed(self):
        processed = set(self.processed_pages)
        if len(processed) != len(self.processed_pages):
            raise ValueError("processed_pages must not contain duplicates")
        referenced_pages = []
        for field_name in (
            "supplier_name",
            "supplier_registration_number",
            "invoice_number",
            "issue_date",
            "due_date",
            "currency",
            "printed_subtotal",
            "printed_tax_amount",
            "printed_headline_total",
            "printed_footer_total",
        ):
            field = getattr(self, field_name)
            if field.page_number is not None:
                referenced_pages.append(field.page_number)
        for line in self.lines:
            referenced_pages.append(line.page_number)
            for field_name in (
                "description",
                "quantity",
                "unit",
                "unit_price",
                "amount",
                "tax_rate",
            ):
                page_number = getattr(line, field_name).page_number
                if page_number is not None:
                    referenced_pages.append(page_number)
        for annotation in self.annotations:
            referenced_pages.append(annotation.page_number)
            for field_name in ("text", "original_reading", "amended_reading"):
                page_number = getattr(annotation, field_name).page_number
                if page_number is not None:
                    referenced_pages.append(page_number)
        for tax_row in self.printed_tax_totals:
            if tax_row.page_number is not None:
                referenced_pages.append(tax_row.page_number)
            for field_name in ("tax_rate", "taxable_base", "tax_amount"):
                page_number = getattr(tax_row, field_name).page_number
                if page_number is not None:
                    referenced_pages.append(page_number)
        for page_number in referenced_pages:
            if page_number not in processed:
                raise ValueError(
                    f"Page reference {page_number} is outside processed_pages"
                )
        return self


class InvoiceCorrection(StrictModel):
    """Typed source reading decision; the original extraction is untouched."""

    field_path: str
    value: str
    correction_type: Literal["transcription_error", "source_discrepancy"]
    source_page: StrictInt = Field(ge=1)
    reason: str
    evidence: str

    @field_validator("field_path", "value", "reason", "evidence")
    @classmethod
    def required_text_is_nonempty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Correction paths, values, reasons and evidence are required")
        return value


class ExtractionMetadata(StrictModel):
    origin: Literal["model", "human", "test_fixture"]
    provider: str | None = None
    model: str | None = None
    request_id: str | None = None
    fallback_reason: str | None = None
    fallback_error_code: str | None = None
    fallback_error_detail: str | None = None

    @model_validator(mode="after")
    def model_origin_has_provider_metadata(self):
        if self.origin == "model" and not (self.provider and self.model):
            raise ValueError("Model extraction requires provider and model metadata")
        return self


class VisualObservation(StrictModel):
    page: StrictInt = Field(ge=1)
    field: Literal[
        "bank or payment details", "supplier identity", "invoice number", "dates",
        "amounts", "quantities", "tax information", "line items", "administrative note",
        "other material information",
    ]
    mark: Literal[
        "handwritten addition", "crossed out", "overwritten", "conflicting readings",
        "unreadable region", "administrative stamp", "administrative note",
    ]
    region: Literal["top", "middle", "bottom"]
    impact: Literal["administrative", "potentially material", "uncertain"]


class VisualRiskResult(StrictModel):
    outcome: Literal["clear", "material", "uncertain"]
    inspected_pages: list[StrictInt]
    observations: list[VisualObservation]

    @model_validator(mode="after")
    def observations_support_outcome(self):
        impacts = {item.impact for item in self.observations}
        expected = (
            "material" if "potentially material" in impacts
            else "uncertain" if "uncertain" in impacts
            else "clear"
        )
        if self.outcome != expected or any(
            item.page not in self.inspected_pages
            or (item.impact == "administrative") != (item.field == "administrative note")
            or (item.mark == "unreadable region" and item.impact != "uncertain")
            for item in self.observations
        ):
            raise ValueError("Visual observations contradict the reported outcome")
        return self


class VisualAssessment(StrictModel):
    result: VisualRiskResult | None = None
    provider: Literal["gemini"] = "gemini"
    model: str | None = None
    request_id: str | None = None
    fallback_reason: str | None = None
    error_code: str | None = None

    @model_validator(mode="after")
    def result_or_failure(self):
        if self.result is not None:
            if not self.model or self.error_code:
                raise ValueError("A visual result requires model provenance")
        elif not self.error_code:
            raise ValueError("A failed visual assessment requires an error code")
        return self


class NormalizedLine(StrictModel):
    description: str | None
    quantity: StrictInt | None
    unit: str | None
    unit_price: StrictInt | None
    amount: StrictInt | None
    tax_code: str | None
    source_page: int = Field(ge=1, strict=True)


class NormalizedInvoice(StrictModel):
    partner_code: str | None
    supplier_name: str | None
    supplier_registration_number: str | None
    invoice_number: str | None
    issue_date: str | None
    due_date: str | None
    currency: str | None
    lines: list[NormalizedLine]
    subtotal: StrictInt | None
    tax_amount: StrictInt | None
    total_amount: StrictInt | None
    source_totals: dict[str, int | None] = Field(default_factory=dict)


class VerificationFinding(StrictModel):
    rule_id: str
    severity: Literal["blocking", "review", "info"]
    message: str
    field: str | None = None
    page_number: StrictInt | None = None
    observed: str | int | None = None
    expected: str | int | None = None
    resolved: bool = False
    resolution_note: str | None = None
    resolution_evidence: str | None = None
    resolution_page_number: StrictInt | None = Field(default=None, ge=1)

    @property
    def blocks_registration(self) -> bool:
        return self.severity in {"blocking", "review"} and not self.resolved

    @model_validator(mode="after")
    def resolution_is_explicit(self):
        if self.severity == "blocking" and self.resolved:
            raise ValueError("Blocking findings must be corrected and reverified")
        if self.resolved:
            if self.severity != "review":
                raise ValueError("Only review findings can be resolved")
            if self.field == "bank_annotations":
                raise ValueError("Bank-account amendments require independent confirmation")
            if not (self.resolution_note and self.resolution_note.strip()):
                raise ValueError("A resolved review finding requires a resolution note")
            if not (self.resolution_evidence and self.resolution_evidence.strip()):
                raise ValueError("A resolved review finding requires evidence")
            if self.resolution_page_number is None:
                raise ValueError("A resolved review finding requires an evidence page")
        return self


class VerificationResult(StrictModel):
    findings: list[VerificationFinding]
    eligible: bool

    @model_validator(mode="after")
    def eligibility_matches_findings(self):
        expected = not any(item.blocks_registration for item in self.findings)
        if self.eligible != expected:
            raise ValueError("eligible must reflect unresolved findings")
        return self


class PartnerRecord(StrictModel):
    partner_code: str
    name: str
    aliases: list[str] = Field(default_factory=list)
    registration_no: str


class TaxCodeRecord(StrictModel):
    tax_code: str
    rate: float = Field(ge=0, le=1)
    label: str | None = None


class AccountingInvoiceSummary(StrictModel):
    accounting_id: str
    partner_code: str
    invoice_number: str
    issue_date: str
    due_date: str
    subtotal: int = Field(strict=True)
    tax_amount: int = Field(strict=True)
    total_amount: int = Field(strict=True)
    line_count: int = Field(ge=1, strict=True)


class InvoiceRevision(StrictModel):
    document_id: str
    revision: int
    normalized: NormalizedInvoice
    corrected: list[InvoiceCorrection] | None = None
    verification: VerificationResult
    partner_code: str | None
    invoice_number: str | None
    approved: bool = False
    approval_note: str | None = None
    approved_after_visual: bool = False
    confirmed: bool = False
    confirmation_note: str | None = None

    @model_validator(mode="after")
    def identity_matches_normalized_values(self):
        if self.partner_code != self.normalized.partner_code:
            raise ValueError("Revision supplier code must match normalized data")
        if self.invoice_number != self.normalized.invoice_number:
            raise ValueError("Revision invoice number must match normalized data")
        return self
