from __future__ import annotations

import math
import re
import unicodedata
from collections import defaultdict, deque
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from app.models import (
    ExtractedLine,
    InvoiceExtraction,
    InvoiceCorrection,
    NormalizedInvoice,
    NormalizedLine,
    PartnerRecord,
    SourceField,
    TaxCodeRecord,
    VerificationFinding,
    VerificationResult,
)


ERA_STARTS = {
    "令和": date(2019, 5, 1),
    "平成": date(1989, 1, 8),
    "昭和": date(1926, 12, 25),
}
ERA_ENDS = {
    "令和": None,
    "平成": ERA_STARTS["令和"],
    "昭和": ERA_STARTS["平成"],
}


def normalize_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def normalize_registration_number(value: str) -> str:
    return "".join(unicodedata.normalize("NFKC", value).split()).upper()


def parse_japanese_date(value: str) -> date:
    text = unicodedata.normalize("NFKC", value).strip()
    era_match = re.fullmatch(
        r"(令和|平成|昭和)\s*(元|\d+)年\s*(\d{1,2})月\s*(\d{1,2})日?",
        text,
    )
    if era_match:
        era, year_text, month_text, day_text = era_match.groups()
        era_year = 1 if year_text == "元" else int(year_text)
        start = ERA_STARTS[era]
        result = date(start.year + era_year - 1, int(month_text), int(day_text))
        if result < start:
            raise ValueError(f"Date is before the {era} era")
        era_end = ERA_ENDS[era]
        if era_end is not None and result >= era_end:
            raise ValueError(f"Date is outside the {era} era")
        return result

    gregorian_japanese = re.fullmatch(
        r"(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日?", text
    )
    if gregorian_japanese:
        year_text, month_text, day_text = gregorian_japanese.groups()
        return date(int(year_text), int(month_text), int(day_text))

    normalized = text.replace("/", "-").replace(".", "-")
    parts = normalized.split("-")
    if len(parts) == 3:
        return date(int(parts[0]), int(parts[1]), int(parts[2]))
    raise ValueError("Date format is not recognized")


def parse_yen(value: str) -> int:
    text = unicodedata.normalize("NFKC", value).strip()
    negative = False
    if text.startswith(("△", "▲", "−", "－")):
        negative = True
        text = text[1:].strip()
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()
    text = text.replace(",", "").replace("，", "")
    text = text.replace("円", "").replace("￥", "").replace("¥", "")
    text = re.sub(r"\s+", "", text)
    if text.startswith("-"):
        negative = True
        text = text[1:]
    elif text.startswith("+"):
        text = text[1:]
    if not re.fullmatch(r"\d+(?:\.\d+)?", text):
        raise ValueError("Amount must be an integer number of yen")
    try:
        decimal_amount = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError("Amount must be an integer number of yen") from exc
    if decimal_amount != decimal_amount.to_integral_value():
        raise ValueError("Amount must be an integer number of yen")
    amount = int(decimal_amount)
    return -amount if negative else amount


def _source_value(
    field: SourceField,
    name: str,
    findings: list[VerificationFinding],
    *,
    required: bool = True,
) -> str | None:
    if field.status == "present" and field.value and field.value.strip():
        return field.value
    if field.status == "explicit_null" and not required:
        return None
    if not required and field.status in {
        "missing",
        "explicit_null",
        "unreadable",
        "uncertain",
    }:
        return None
    severity = (
        "review"
        if field.status == "uncertain" and required
        else "blocking"
        if required
        else "info"
    )
    findings.append(
        VerificationFinding(
            rule_id="V1",
            severity=severity,
            message=f"{name} is {field.status} and cannot be used.",
            field=name,
            page_number=field.page_number,
        )
    )
    return None


def _parse_integer_field(
    field: SourceField,
    name: str,
    findings: list[VerificationFinding],
    *,
    required: bool,
) -> int | None:
    value = _source_value(field, name, findings, required=required)
    if value is None:
        return None
    try:
        return parse_yen(value)
    except ValueError as exc:
        findings.append(
            VerificationFinding(
                rule_id="V5",
                severity="blocking",
                message=str(exc),
                field=name,
                page_number=field.page_number,
                observed=value,
            )
        )
        return None


def _parse_quantity_or_price(
    field: SourceField,
    name: str,
    findings: list[VerificationFinding],
) -> int | None:
    value = _source_value(field, name, findings, required=False)
    if value is None:
        if field.status in {"unreadable", "uncertain"}:
            findings.append(
                VerificationFinding(
                    rule_id="V5",
                    severity="info",
                    message=f"{name} is unreadable or uncertain.",
                    field=name,
                    page_number=field.page_number,
                )
            )
        return None
    try:
        return parse_yen(value)
    except ValueError as exc:
        findings.append(
            VerificationFinding(
                rule_id="V5",
                severity="blocking",
                message=f"{name}: {exc}",
                field=name,
                page_number=field.page_number,
                observed=value,
            )
        )
        return None


def _parse_date_field(
    field: SourceField, name: str, findings: list[VerificationFinding]
) -> str | None:
    value = _source_value(field, name, findings, required=True)
    if value is None:
        return None
    try:
        return parse_japanese_date(value).isoformat()
    except ValueError as exc:
        findings.append(
            VerificationFinding(
                rule_id="V4",
                severity="blocking",
                message=f"{name}: {exc}",
                field=name,
                page_number=field.page_number,
                observed=value,
            )
        )
        return None


def _rate_number(value: str) -> float:
    normalized = unicodedata.normalize("NFKC", value).strip().replace("％", "%")
    if normalized.endswith("%"):
        return float(normalized[:-1]) / 100
    number = float(normalized)
    return number / 100 if number > 1 else number


def _select_supplier(
    supplier_name: str | None,
    registration_number: str | None,
    extracted_number_status: str,
    partners: list[PartnerRecord],
    findings: list[VerificationFinding],
    supplier_page: int | None,
) -> PartnerRecord | None:
    if registration_number is not None:
        normalized_number = normalize_registration_number(registration_number)
        matches = [
            partner
            for partner in partners
            if normalize_registration_number(partner.registration_no)
            == normalized_number
        ]
        if len(matches) != 1:
            findings.append(
                VerificationFinding(
                    rule_id="V2",
                    severity="blocking",
                    message="Supplier registration number is unknown or ambiguous.",
                    field="supplier_registration_number",
                    page_number=supplier_page,
                    observed=registration_number,
                )
            )
            return None
        partner = matches[0]
        if supplier_name and normalize_text(supplier_name) not in {
            normalize_text(partner.name),
            *(normalize_text(alias) for alias in partner.aliases),
        }:
            findings.append(
                VerificationFinding(
                    rule_id="V2",
                    severity="review",
                    message="Supplier name conflicts with the matched registration number.",
                    field="supplier_name",
                    page_number=supplier_page,
                    observed=supplier_name,
                    expected=partner.name,
                )
            )
        return partner

    if extracted_number_status in {"unreadable", "uncertain"}:
        findings.append(
            VerificationFinding(
                rule_id="V2",
                severity="review",
                message="A printed supplier registration number is unreadable or uncertain.",
                field="supplier_registration_number",
                page_number=supplier_page,
            )
        )
        return None
    if supplier_name is None:
        return None

    normalized_name = normalize_text(supplier_name)
    name_matches = [
        partner for partner in partners
        if normalize_text(partner.name) == normalized_name
    ]
    if not name_matches:
        name_matches = [
            partner for partner in partners
            if normalized_name in {normalize_text(alias) for alias in partner.aliases}
        ]
    if len(name_matches) != 1:
        findings.append(
            VerificationFinding(
                rule_id="V2",
                severity="review" if name_matches else "blocking",
                message="Supplier name did not uniquely match the supplier master.",
                field="supplier_name",
                page_number=supplier_page,
                observed=supplier_name,
            )
        )
        return None
    return name_matches[0]


def verify_invoice(
    extraction: InvoiceExtraction,
    partners: Iterable[PartnerRecord | dict[str, Any]],
    tax_codes: Iterable[TaxCodeRecord | dict[str, Any]],
    *,
    expected_page_count: int,
    existing_invoices: Iterable[dict[str, Any]] = (),
    source_discrepancies: Iterable[InvoiceCorrection] = (),
) -> tuple[NormalizedInvoice, VerificationResult]:
    findings: list[VerificationFinding] = []
    partner_records = [
        item if isinstance(item, PartnerRecord) else PartnerRecord.model_validate(item)
        for item in partners
    ]
    tax_records = [
        item if isinstance(item, TaxCodeRecord) else TaxCodeRecord.model_validate(item)
        for item in tax_codes
    ]

    expected_pages = set(range(1, expected_page_count + 1))
    if set(extraction.processed_pages) != expected_pages:
        findings.append(
            VerificationFinding(
                rule_id="V1",
                severity="blocking",
                message="Extraction does not cover every document page.",
                observed=",".join(map(str, extraction.processed_pages)),
                expected=",".join(map(str, sorted(expected_pages))),
            )
        )
    if not extraction.lines:
        findings.append(
            VerificationFinding(
                rule_id="V1",
                severity="blocking",
                message="At least one invoice line is required.",
                field="lines",
            )
        )

    supplier_name = _source_value(
        extraction.supplier_name, "supplier_name", findings, required=True
    )
    registration_number = _source_value(
        extraction.supplier_registration_number,
        "supplier_registration_number",
        findings,
        required=False,
    )
    invoice_number = _source_value(
        extraction.invoice_number, "invoice_number", findings, required=True
    )
    issue_date = _parse_date_field(extraction.issue_date, "issue_date", findings)
    due_date = _parse_date_field(extraction.due_date, "due_date", findings)
    if issue_date and due_date and due_date < issue_date:
        findings.append(
            VerificationFinding(
                rule_id="V4",
                severity="blocking",
                message="Due date precedes issue date.",
                field="due_date",
                observed=due_date,
                expected=f"on or after {issue_date}",
            )
        )

    partner = _select_supplier(
        supplier_name,
        registration_number,
        extraction.supplier_registration_number.status,
        partner_records,
        findings,
        extraction.supplier_name.page_number
        or extraction.supplier_registration_number.page_number,
    )

    currency_field = extraction.currency
    if (
        currency_field.status == "missing"
        and not (currency_field.value and currency_field.value.strip())
        and not currency_field.alternatives
    ):
        # The supplied accounting API accepts only JPY and defaults an omitted
        # currency to JPY. Preserve the source status; record this demo-only
        # assumption as an informational finding rather than source evidence.
        currency_value = None
        currency = "jpy"
        findings.append(
            VerificationFinding(
                rule_id="V5",
                severity="info",
                message=(
                    "Source currency is absent; JPY is assumed for this JPY-only "
                    "demo and accounting API."
                ),
                field="currency",
                page_number=currency_field.page_number,
            )
        )
    else:
        currency_value = _source_value(
            currency_field, "currency", findings, required=True
        )
        currency = normalize_text(currency_value) if currency_value else None
    if currency and currency not in {"jpy", "¥", "円", "日本円"}:
        findings.append(
            VerificationFinding(
                rule_id="V5",
                severity="blocking",
                message="Only JPY is supported by the accounting API.",
                field="currency",
                observed=currency_value,
                expected="JPY",
            )
        )

    single_printed_rate: float | None = None
    printed_rates: set[float] = set()
    for row in extraction.printed_tax_totals:
        raw_rate = _source_value(row.tax_rate, "printed_tax_rate", findings)
        if raw_rate is not None:
            try:
                printed_rates.add(_rate_number(raw_rate))
            except ValueError:
                findings.append(
                    VerificationFinding(
                        rule_id="V5",
                        severity="blocking",
                        message="Printed tax rate is not numeric.",
                        field="printed_tax_rate",
                        page_number=row.tax_rate.page_number,
                        observed=raw_rate,
                    )
                )
    if len(printed_rates) == 1:
        single_printed_rate = next(iter(printed_rates))

    normalized_lines: list[NormalizedLine] = []
    amount_by_tax_code: dict[str, int] = {}
    tax_rate_by_code: dict[str, float] = {}
    for index, line in enumerate(extraction.lines):
        description = _source_value(
            line.description, f"lines[{index}].description", findings
        )
        unit = _source_value(line.unit, f"lines[{index}].unit", findings)
        quantity = _parse_quantity_or_price(
            line.quantity, f"lines[{index}].quantity", findings
        )
        unit_price = _parse_quantity_or_price(
            line.unit_price, f"lines[{index}].unit_price", findings
        )
        amount = _parse_integer_field(
            line.amount, f"lines[{index}].amount", findings, required=True
        )
        if quantity is not None and unit_price is not None and amount is not None:
            if quantity * unit_price != amount:
                findings.append(
                    VerificationFinding(
                        rule_id="V5",
                        severity="blocking",
                        message="Quantity multiplied by unit price does not equal line amount.",
                        field=f"lines[{index}].amount",
                        page_number=line.amount.page_number,
                        observed=amount,
                        expected=quantity * unit_price,
                    )
                )

        rate_text: str | None = None
        rate: float | None = None
        if line.tax_rate.status == "present":
            rate_text = _source_value(
                line.tax_rate, f"lines[{index}].tax_rate", findings
            )
            try:
                if rate_text is not None:
                    rate = _rate_number(rate_text)
            except ValueError:
                findings.append(
                    VerificationFinding(
                        rule_id="V5",
                        severity="blocking",
                        message="Line tax rate is not numeric.",
                        field=f"lines[{index}].tax_rate",
                        page_number=line.tax_rate.page_number,
                        observed=rate_text,
                    )
                )
        elif line.tax_rate.status in {"missing", "explicit_null"}:
            if single_printed_rate is not None:
                rate = single_printed_rate
            elif len(tax_records) == 1:
                rate = tax_records[0].rate
        else:
            findings.append(
                VerificationFinding(
                    rule_id="V5",
                    severity="blocking",
                    message="Line tax rate is explicitly uncertain or unreadable; no fallback was applied.",
                    field=f"lines[{index}].tax_rate",
                    page_number=line.tax_rate.page_number,
                    observed=line.tax_rate.value,
                )
            )
        if rate is None and line.tax_rate.status in {"missing", "explicit_null"}:
            findings.append(
                VerificationFinding(
                    rule_id="V5",
                    severity="blocking",
                    message="Line tax rate is missing or ambiguous.",
                    field=f"lines[{index}].tax_rate",
                    page_number=line.tax_rate.page_number,
                )
            )

        tax_code: str | None = None
        if rate is not None:
            matching_codes = [
                item for item in tax_records if math.isclose(item.rate, rate, abs_tol=1e-9)
            ]
            if len(matching_codes) != 1:
                findings.append(
                    VerificationFinding(
                        rule_id="V5",
                        severity="blocking",
                        message="Line tax rate is unsupported or ambiguous.",
                        field=f"lines[{index}].tax_rate",
                        page_number=line.tax_rate.page_number,
                        observed=rate_text or str(rate),
                    )
                )
            else:
                tax_code = matching_codes[0].tax_code
                tax_rate_by_code[tax_code] = matching_codes[0].rate
                if amount is not None:
                    amount_by_tax_code[tax_code] = (
                        amount_by_tax_code.get(tax_code, 0) + amount
                    )
        normalized_lines.append(
            NormalizedLine(
                description=description,
                quantity=quantity,
                unit=unit,
                unit_price=unit_price,
                amount=amount,
                tax_code=tax_code,
                source_page=line.page_number,
            )
        )

    subtotal = sum(
        line.amount for line in normalized_lines if line.amount is not None
    ) if all(line.amount is not None for line in normalized_lines) else None
    tax_amount = None
    if len(amount_by_tax_code) == len(tax_rate_by_code) and tax_rate_by_code:
        tax_amount = sum(
            math.floor(amount_by_tax_code[code] * tax_rate_by_code[code])
            for code in tax_rate_by_code
        )
    total_amount = (
        subtotal + tax_amount
        if subtotal is not None and tax_amount is not None
        else None
    )

    def printed_amount(
        field: SourceField, name: str, *, required: bool = False
    ) -> int | None:
        if field.status in {"unreadable", "uncertain"}:
            findings.append(
                VerificationFinding(
                    rule_id="V6",
                    severity="review",
                    message=f"{name} is unreadable or uncertain.",
                    field=name,
                    page_number=field.page_number,
                )
            )
            return None
        return _parse_integer_field(field, name, findings, required=required)

    printed_subtotal = printed_amount(extraction.printed_subtotal, "printed_subtotal")
    printed_tax_amount = printed_amount(
        extraction.printed_tax_amount, "printed_tax_amount"
    )
    headline_total = printed_amount(
        extraction.printed_headline_total, "printed_headline_total"
    )
    footer_total = printed_amount(extraction.printed_footer_total, "printed_footer_total")

    if subtotal is not None and printed_subtotal is not None and subtotal != printed_subtotal:
        findings.append(
            VerificationFinding(
                rule_id="V6",
                severity="blocking",
                message="Printed subtotal differs from the sum of line amounts.",
                field="printed_subtotal",
                observed=printed_subtotal,
                expected=subtotal,
                page_number=extraction.printed_subtotal.page_number,
            )
        )
    if tax_amount is not None and printed_tax_amount is not None and tax_amount != printed_tax_amount:
        findings.append(
            VerificationFinding(
                rule_id="V6",
                severity="blocking",
                message="Printed tax total differs from grouped tax calculation.",
                field="printed_tax_amount",
                observed=printed_tax_amount,
                expected=tax_amount,
                page_number=extraction.printed_tax_amount.page_number,
            )
        )

    if headline_total is None and footer_total is None:
        findings.append(
            VerificationFinding(
                rule_id="V6",
                severity="blocking",
                message="No printed payable total is available.",
                field="printed_total",
            )
        )
    for label, printed in (
        ("printed_headline_total", headline_total),
        ("printed_footer_total", footer_total),
    ):
        if printed is not None and total_amount is not None and printed != total_amount:
            source_field = (
                extraction.printed_headline_total
                if label == "printed_headline_total"
                else extraction.printed_footer_total
            )
            findings.append(
                VerificationFinding(
                    rule_id="V6",
                    severity="blocking",
                    message=f"{label} differs from the calculated total.",
                    field=label,
                    observed=printed,
                    expected=total_amount,
                    page_number=source_field.page_number,
                )
            )
    if headline_total is not None and footer_total is not None and headline_total != footer_total:
        findings.append(
            VerificationFinding(
                rule_id="V6",
                severity="blocking",
                message="The invoice headline and footer totals conflict.",
                field="printed_total",
                observed=headline_total,
                expected=footer_total,
            )
        )

    printed_group_codes: set[str] = set()
    for row_index, tax_row in enumerate(extraction.printed_tax_totals):
        rate_text = _source_value(
            tax_row.tax_rate, f"printed_tax_totals[{row_index}].tax_rate", findings
        )
        if rate_text is None:
            continue
        try:
            row_rate = _rate_number(rate_text)
        except ValueError:
            continue
        matching_codes = [
            item for item in tax_records if math.isclose(item.rate, row_rate, abs_tol=1e-9)
        ]
        if len(matching_codes) != 1:
            findings.append(
                VerificationFinding(
                    rule_id="V5",
                    severity="blocking",
                    message="Printed tax breakdown uses an unsupported or ambiguous rate.",
                    field=f"printed_tax_totals[{row_index}].tax_rate",
                    observed=rate_text,
                    page_number=tax_row.page_number or tax_row.tax_rate.page_number,
                )
            )
            continue
        code = matching_codes[0].tax_code
        if code in printed_group_codes:
            findings.append(
                VerificationFinding(
                    rule_id="V6",
                    severity="blocking",
                    message="Printed tax breakdown contains duplicate entries for one tax group.",
                    field=f"printed_tax_totals[{row_index}].tax_rate",
                    observed=code,
                    page_number=tax_row.page_number or tax_row.tax_rate.page_number,
                )
            )
        printed_group_codes.add(code)
        expected_base = amount_by_tax_code.get(code)
        if expected_base is None:
            findings.append(
                VerificationFinding(
                    rule_id="V6",
                    severity="blocking",
                    message="Printed tax breakdown has no corresponding extracted line-item group.",
                    field=f"printed_tax_totals[{row_index}].tax_rate",
                    observed=code,
                    page_number=tax_row.page_number or tax_row.tax_rate.page_number,
                )
            )
        expected_tax = (
            math.floor(expected_base * matching_codes[0].rate)
            if expected_base is not None
            else None
        )
        printed_base = printed_amount(
            tax_row.taxable_base,
            f"printed_tax_totals[{row_index}].taxable_base",
            required=True,
        )
        printed_row_tax = printed_amount(
            tax_row.tax_amount,
            f"printed_tax_totals[{row_index}].tax_amount",
            required=True,
        )
        if printed_base is not None and expected_base is not None and printed_base != expected_base:
            findings.append(
                VerificationFinding(
                    rule_id="V6",
                    severity="blocking",
                    message="Printed taxable base differs from grouped line amounts.",
                    field=f"printed_tax_totals[{row_index}].taxable_base",
                    observed=printed_base,
                    expected=expected_base,
                    page_number=tax_row.page_number,
                )
            )
        if printed_row_tax is not None and expected_tax is not None and printed_row_tax != expected_tax:
            findings.append(
                VerificationFinding(
                    rule_id="V6",
                    severity="blocking",
                    message="Printed tax row differs from the API rounding calculation.",
                    field=f"printed_tax_totals[{row_index}].tax_amount",
                    observed=printed_row_tax,
                    expected=expected_tax,
                    page_number=tax_row.page_number,
                )
            )

    if printed_group_codes:
        for missing_code in sorted(set(amount_by_tax_code) - printed_group_codes):
            findings.append(
                VerificationFinding(
                    rule_id="V6",
                    severity="blocking",
                    message="Extracted line-item tax group is missing from the printed tax breakdown.",
                    field="printed_tax_totals",
                    observed=missing_code,
                )
            )

    for discrepancy in source_discrepancies:
        if discrepancy.correction_type != "source_discrepancy":
            raise ValueError("Only confirmed source discrepancies can be persisted as V6 blockers")
        findings.append(
            VerificationFinding(
                rule_id="V6",
                severity="blocking",
                message="Confirmed source-document discrepancy remains held pending appropriate supplier evidence.",
                field=discrepancy.field_path,
                page_number=discrepancy.source_page,
                observed=discrepancy.value,
            )
        )

    financial_annotation_terms = {
        "amount", "price", "quantity", "subtotal", "tax", "total", "supplier",
        "invoice", "bank", "account", "金額", "単価", "数量", "税", "合計",
        "小計", "支払", "振込", "銀行", "口座", "取引先", "請求番号",
    }
    bank_annotation_terms = {
        "bank", "account", "銀行", "口座", "振込", "金融機関", "支店", "預金"
    }
    for annotation in extraction.annotations:
        annotation_context = " ".join(
            [
                *annotation.affected_fields,
                annotation.text.value or "",
                annotation.original_reading.value or "",
                annotation.amended_reading.value or "",
            ]
        ).casefold()
        potentially_financial = any(
            term in annotation_context for term in financial_annotation_terms
        )
        bank_change = any(term in annotation_context for term in bank_annotation_terms)
        if annotation.category in {"financial", "unclear"} or potentially_financial:
            findings.append(
                VerificationFinding(
                    rule_id="V7",
                    severity="review",
                    message="A potentially material handwritten amendment requires review.",
                    field="bank_annotations" if bank_change else "annotations",
                    page_number=annotation.page_number,
                    observed=annotation.text.value,
                )
            )
        else:
            findings.append(
                VerificationFinding(
                    rule_id="V7",
                    severity="info",
                    message="Administrative annotation recorded.",
                    field="annotations",
                    page_number=annotation.page_number,
                )
            )

    if partner and invoice_number:
        for existing in existing_invoices:
            if (
                existing.get("partner_code") == partner.partner_code
                and existing.get("invoice_number") == invoice_number
            ):
                findings.append(
                    VerificationFinding(
                        rule_id="V3",
                        severity="blocking",
                        message="This supplier and invoice number already exist in accounting.",
                        field="invoice_number",
                        observed=invoice_number,
                        expected=existing.get("accounting_id"),
                    )
                )
                break

    normalized = NormalizedInvoice(
        partner_code=partner.partner_code if partner else None,
        supplier_name=supplier_name,
        supplier_registration_number=registration_number,
        invoice_number=invoice_number,
        issue_date=issue_date,
        due_date=due_date,
        currency="JPY" if currency in {"jpy", "¥", "円", "日本円"} else currency,
        lines=normalized_lines,
        subtotal=subtotal,
        tax_amount=tax_amount,
        total_amount=total_amount,
        source_totals={
            "printed_subtotal": printed_subtotal,
            "printed_tax_amount": printed_tax_amount,
            "printed_headline_total": headline_total,
            "printed_footer_total": footer_total,
        },
    )
    result = VerificationResult(
        findings=findings,
        eligible=not any(item.blocks_registration for item in findings),
    )
    return normalized, result


def resolve_review_finding(
    verification: VerificationResult,
    *,
    index: int,
    note: str,
    evidence: str,
    page_number: int,
) -> VerificationResult:
    """Record evidence for a review finding; blockers require corrected revalidation."""
    if not note.strip() or not evidence.strip():
        raise ValueError("A resolution note and source evidence are required")
    if index < 0 or index >= len(verification.findings):
        raise IndexError("Finding index is out of range")
    target = verification.findings[index]
    if (
        target.severity != "review"
        or target.rule_id not in {"V2", "V7"}
        or target.field == "bank_annotations"
    ):
        raise ValueError("This finding must be corrected and reverified")
    if target.resolved:
        raise ValueError("This review finding is already resolved")
    if target.page_number is None or page_number != target.page_number:
        raise ValueError("Resolution evidence must point to the finding's source page")
    resolved = VerificationFinding(
        **{
            **target.model_dump(),
            "resolved": True,
            "resolution_note": note.strip(),
            "resolution_evidence": evidence.strip(),
            "resolution_page_number": page_number,
        }
    )
    findings = list(verification.findings)
    findings[index] = resolved
    return VerificationResult(
        findings=findings,
        eligible=not any(item.blocks_registration for item in findings),
    )


_HEADER_CORRECTION_FIELDS = {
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
}
_LINE_CORRECTION_FIELDS = {
    "description",
    "quantity",
    "unit",
    "unit_price",
    "amount",
    "tax_rate",
}
_TAX_ROW_CORRECTION_FIELDS = {"tax_rate", "taxable_base", "tax_amount"}


def apply_source_corrections(
    extraction: InvoiceExtraction,
    corrections: list[InvoiceCorrection] | None,
) -> InvoiceExtraction:
    """Apply reviewed source transcriptions to a copy, retaining the raw extraction."""
    if not corrections:
        return extraction
    data = extraction.model_dump(mode="python")
    seen: set[str] = set()
    processed = set(extraction.processed_pages)
    for correction in corrections:
        path = correction.field_path.split(".")
        if correction.field_path in seen:
            raise ValueError(f"Duplicate correction path: {correction.field_path}")
        seen.add(correction.field_path)
        if correction.source_page not in processed:
            raise ValueError("Correction page is outside the processed document")
        if len(path) == 1 and path[0] in _HEADER_CORRECTION_FIELDS:
            field_data = data[path[0]]
        elif (
            len(path) == 3
            and path[0] == "lines"
            and path[1].isdigit()
            and path[2] in _LINE_CORRECTION_FIELDS
        ):
            index = int(path[1])
            if index >= len(data["lines"]):
                raise ValueError("Correction line index is outside the extraction")
            if correction.source_page != data["lines"][index]["page_number"]:
                raise ValueError("Line correction must cite the line's source page")
            field_data = data["lines"][index][path[2]]
        elif (
            len(path) == 3
            and path[0] == "printed_tax_totals"
            and path[1].isdigit()
            and path[2] in _TAX_ROW_CORRECTION_FIELDS
        ):
            index = int(path[1])
            if index >= len(data["printed_tax_totals"]):
                raise ValueError("Correction tax-row index is outside the extraction")
            field_data = data["printed_tax_totals"][index][path[2]]
        else:
            raise ValueError(f"Unsupported source correction path: {correction.field_path}")

        if field_data["page_number"] is not None and field_data["page_number"] != correction.source_page:
            raise ValueError("Correction evidence must match the original field's source page")
        if correction.correction_type == "source_discrepancy":
            # A note cannot prove that a conflicting source value is accurate.
            # Keep the original extraction and let verification preserve a blocker.
            continue
        replacement = SourceField(
            status="present",
            value=correction.value,
            page_number=correction.source_page,
            evidence=correction.evidence,
        )
        if len(path) == 1:
            data[path[0]] = replacement.model_dump(mode="python")
        elif path[0] == "lines":
            data["lines"][int(path[1])][path[2]] = replacement.model_dump(mode="python")
        else:
            data["printed_tax_totals"][int(path[1])][path[2]] = replacement.model_dump(
                mode="python"
            )
    return InvoiceExtraction.model_validate(data)


def preserve_review_resolutions(
    fresh: VerificationResult,
    recorded: VerificationResult,
) -> VerificationResult:
    """Carry only evidence-backed V2/V7 resolutions onto an identical fresh finding."""
    def key(item: VerificationFinding) -> tuple[object, ...]:
        return (
            item.rule_id,
            item.severity,
            item.message,
            item.field,
            item.page_number,
            item.observed,
            item.expected,
        )

    saved: dict[tuple[object, ...], deque[VerificationFinding]] = defaultdict(deque)
    for finding in recorded.findings:
        saved[key(finding)].append(finding)
    findings: list[VerificationFinding] = []
    for finding in fresh.findings:
        candidates = saved.get(key(finding))
        if not candidates:
            raise ValueError("Recorded findings do not match fresh verification")
        previous = candidates.popleft()
        if previous.resolved:
            if previous.rule_id not in {"V2", "V7"}:
                raise ValueError("This rule cannot be cleared by human resolution")
            if previous.field == "bank_annotations":
                raise ValueError("Bank-account amendments require independent confirmation")
            findings.append(
                VerificationFinding(
                    **{
                        **finding.model_dump(),
                        "resolved": True,
                        "resolution_note": previous.resolution_note,
                        "resolution_evidence": previous.resolution_evidence,
                        "resolution_page_number": previous.resolution_page_number,
                    }
                )
            )
        else:
            findings.append(finding)
    if any(queue for queue in saved.values()):
        raise ValueError("Recorded findings do not match fresh verification")
    return VerificationResult(
        findings=findings,
        eligible=not any(item.blocks_registration for item in findings),
    )
