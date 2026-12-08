from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.models import (
    InvoiceAnnotation,
    InvoiceCorrection,
    SourceField,
    VerificationFinding,
    VerificationResult,
)
from app.validation import (
    apply_source_corrections,
    parse_japanese_date,
    parse_yen,
    preserve_review_resolutions,
    resolve_review_finding,
    verify_invoice,
)
from tests.factories import TEST_PARTNERS, TEST_TAX_CODES, invoice_extraction


def verify(extraction, *, partners=None, existing=()):
    return verify_invoice(
        extraction,
        TEST_PARTNERS if partners is None else partners,
        TEST_TAX_CODES,
        expected_page_count=len(extraction.processed_pages),
        existing_invoices=existing,
    )


def test_signed_yen_is_exact_for_width_variants_grouping_and_large_values() -> None:
    assert parse_yen("￥９，０００") == 9000
    assert parse_yen("△1,200円") == -1200
    assert parse_yen("(1,200)") == -1200
    assert parse_yen("9007199254740993") == 9007199254740993
    with pytest.raises(ValueError):
        parse_yen("1.25")


@pytest.mark.parametrize("source_value", [None, ""])
def test_missing_currency_uses_jpy_demo_assumption_without_changing_source(
    source_value: str | None,
) -> None:
    extraction = invoice_extraction()
    extraction.currency = SourceField(status="missing", value=source_value)

    normalized, result = verify(extraction)

    assert normalized.currency == "JPY"
    assert result.eligible
    assert extraction.currency.status == "missing"
    assert extraction.currency.value == source_value
    assert any(
        item.rule_id == "V5"
        and item.severity == "info"
        and item.field == "currency"
        and "JPY is assumed" in item.message
        for item in result.findings
    )


@pytest.mark.parametrize(
    ("status", "value", "alternatives"),
    [
        ("uncertain", "JPY or USD", ["JPY", "USD"]),
        ("unreadable", None, []),
        ("explicit_null", "N/A", []),
        ("present", "USD", []),
        ("missing", None, ["USD"]),
    ],
)
def test_currency_evidence_other_than_unambiguous_absence_is_not_overridden(
    status: str, value: str | None, alternatives: list[str]
) -> None:
    extraction = invoice_extraction()
    page = 1 if status in {"present", "explicit_null", "uncertain"} else None
    extraction.currency = SourceField(
        status=status,
        value=value,
        page_number=page,
        alternatives=alternatives,
    )

    normalized, result = verify(extraction)

    assert normalized.currency != "JPY"
    assert not result.eligible
    assert any(
        item.field == "currency" and item.severity in {"blocking", "review"}
        for item in result.findings
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("令和元年5月1日", "2019-05-01"),
        ("令和6年1月15日", "2024-01-15"),
        ("平成元年1月8日", "1989-01-08"),
        ("昭和64年1月7日", "1989-01-07"),
        ("2024/02/29", "2024-02-29"),
    ],
)
def test_japanese_and_gregorian_dates(source: str, expected: str) -> None:
    assert parse_japanese_date(source).isoformat() == expected


@pytest.mark.parametrize("source", ["平成元年1月7日", "令和元年4月30日", "2023-02-29"])
def test_dates_outside_era_or_calendar_are_rejected(source: str) -> None:
    with pytest.raises(ValueError):
        parse_japanese_date(source)


def test_mixed_tax_groups_and_negative_group_use_api_flooring() -> None:
    extraction = invoice_extraction()
    normalized, verification = verify(extraction)

    assert normalized.subtotal == 17
    # floor(18 * .10) + floor(-1 * .08) == 1 - 1.
    assert normalized.tax_amount == 0
    assert normalized.total_amount == 17
    assert verification.eligible
    assert normalized.lines[1].quantity is None
    assert normalized.lines[1].unit_price is None
    assert normalized.lines[2].amount == -1


def test_unknown_supplier_registration_number_blocks_name_fallback() -> None:
    extraction = invoice_extraction(supplier_registration_number="T9990000000009")

    normalized, result = verify(extraction)

    assert normalized.partner_code is None
    assert not result.eligible
    assert any(
        finding.rule_id == "V2" and finding.severity == "blocking"
        for finding in result.findings
    )


def test_name_and_registration_conflict_requires_review() -> None:
    extraction = invoice_extraction(supplier_name="株式会社別会社")

    normalized, result = verify(extraction)

    assert normalized.partner_code == "P-TEST"
    conflict = next(item for item in result.findings if item.rule_id == "V2")
    assert conflict.severity == "review"
    assert not result.eligible
    resolved = resolve_review_finding(
        result,
        index=result.findings.index(conflict),
        note="Checked the displayed registration number against the source page.",
        evidence="The number printed below the supplier name matches the master.",
        page_number=1,
    )
    assert resolved.eligible
    assert resolved.findings[result.findings.index(conflict)].resolved


def test_unknown_supplier_name_and_unreadable_registration_are_held() -> None:
    extraction = invoice_extraction(
        supplier_name="未登録事業者",
        supplier_registration_number=None,
    )
    _, result = verify(extraction)
    assert not result.eligible
    assert any(item.rule_id == "V2" and item.severity == "blocking" for item in result.findings)


def test_ambiguous_exact_supplier_match_is_not_guessed() -> None:
    ambiguous = [TEST_PARTNERS[0], TEST_PARTNERS[0].model_copy(update={"partner_code": "P-DUP"})]

    normalized, result = verify(invoice_extraction(supplier_registration_number=None), partners=ambiguous)

    assert normalized.partner_code is None
    assert not result.eligible
    assert any(item.rule_id == "V2" and item.severity == "review" for item in result.findings)


def test_line_arithmetic_and_printed_total_discrepancies_block() -> None:
    extraction = invoice_extraction(headline_total="99")
    extraction.lines[0].amount = SourceField(status="present", value="10", page_number=1)

    normalized, result = verify(extraction)

    assert not result.eligible
    assert any(item.rule_id == "V5" for item in result.findings)
    assert any(item.rule_id == "V6" for item in result.findings)
    assert normalized.source_totals["printed_headline_total"] == 99


def test_uncertain_payable_total_and_missing_printed_tax_row_are_held() -> None:
    uncertain_total = invoice_extraction()
    uncertain_total.printed_headline_total = SourceField(
        status="uncertain", value="17 or 18", page_number=1
    )
    _, uncertain_result = verify(uncertain_total)
    assert not uncertain_result.eligible
    assert any(
        item.rule_id == "V6" and item.severity == "review"
        for item in uncertain_result.findings
    )

    missing_tax = invoice_extraction()
    missing_tax.printed_tax_totals[0].tax_amount = SourceField(
        status="missing", value=None, page_number=None
    )
    _, missing_result = verify(missing_tax)
    assert not missing_result.eligible
    assert any(
        item.field == "printed_tax_totals[0].tax_amount"
        and item.severity == "blocking"
        for item in missing_result.findings
    )


def test_unsupported_printed_tax_breakdown_rate_is_blocking() -> None:
    extraction = invoice_extraction()
    extraction.printed_tax_totals[0].tax_rate = SourceField(
        status="present", value="9%", page_number=1
    )
    _, result = verify(extraction)
    assert not result.eligible
    assert any(
        item.field == "printed_tax_totals[0].tax_rate"
        and item.severity == "blocking"
        for item in result.findings
    )


def test_tax_breakdown_flags_orphan_duplicate_and_omitted_groups() -> None:
    orphan = invoice_extraction()
    orphan.lines.pop()  # T08 still appears in the printed breakdown.
    _, orphan_result = verify(orphan)
    assert any(
        item.rule_id == "V6" and "no corresponding extracted" in item.message
        for item in orphan_result.findings
    )

    duplicate = invoice_extraction()
    duplicate.printed_tax_totals.append(duplicate.printed_tax_totals[0].model_copy())
    _, duplicate_result = verify(duplicate)
    assert any(
        item.rule_id == "V6" and "duplicate entries" in item.message
        for item in duplicate_result.findings
    )

    omitted = invoice_extraction()
    omitted.printed_tax_totals.pop()
    _, omitted_result = verify(omitted)
    assert any(
        item.rule_id == "V6" and "missing from the printed tax breakdown" in item.message
        for item in omitted_result.findings
    )


@pytest.mark.parametrize("status", ["uncertain", "unreadable"])
def test_uncertain_line_tax_does_not_fall_back_to_document_rate(status: str) -> None:
    extraction = invoice_extraction()
    extraction.lines[0].tax_rate = SourceField(
        status=status,
        value="10% or 8%" if status == "uncertain" else None,
        page_number=1 if status == "uncertain" else None,
    )

    normalized, result = verify(extraction)

    assert normalized.lines[0].tax_code is None
    assert not result.eligible
    assert any(
        item.field == "lines[0].tax_rate"
        and item.severity == "blocking"
        and "no fallback" in item.message
        for item in result.findings
    )


def test_missing_line_tax_can_still_use_one_printed_invoice_rate() -> None:
    extraction = invoice_extraction()
    extraction.lines[0].tax_rate = SourceField(status="missing")
    extraction.lines[2].tax_rate = SourceField(
        status="present", value="10%", page_number=1
    )
    extraction.printed_tax_totals = [
        extraction.printed_tax_totals[0].model_copy(
            update={
                "taxable_base": SourceField(
                    status="present", value="17", page_number=1
                ),
                "tax_amount": SourceField(
                    status="present", value="1", page_number=1
                ),
            }
        )
    ]
    extraction.printed_tax_amount = SourceField(
        status="present", value="1", page_number=1
    )
    extraction.printed_headline_total = SourceField(
        status="present", value="18", page_number=1
    )
    extraction.printed_footer_total = SourceField(
        status="present", value="18", page_number=1
    )

    normalized, result = verify(extraction)

    assert normalized.lines[0].tax_code == "T10"
    assert result.eligible


def test_source_discrepancy_is_not_applied_or_cleared_by_a_note() -> None:
    extraction = invoice_extraction(headline_total="18")
    discrepancy = InvoiceCorrection(
        field_path="printed_headline_total",
        value="17",
        correction_type="source_discrepancy",
        source_page=1,
        reason="Printed payable amount conflicts with calculated amount.",
        evidence="The printed amount remains 18 on page 1.",
    )

    unchanged = apply_source_corrections(extraction, [discrepancy])
    normalized, result = verify_invoice(
        unchanged,
        TEST_PARTNERS,
        TEST_TAX_CODES,
        expected_page_count=1,
        source_discrepancies=[discrepancy],
    )

    assert unchanged.printed_headline_total.value == "18"
    assert normalized.source_totals["printed_headline_total"] == 18
    assert not result.eligible
    assert any(
        item.rule_id == "V6"
        and item.field == "printed_headline_total"
        and item.severity == "blocking"
        and "supplier evidence" in item.message
        for item in result.findings
    )
def test_due_date_before_issue_and_page_coverage_are_blocking() -> None:
    extraction = invoice_extraction(due_date="2024-01-14")
    _, result = verify_invoice(
        extraction,
        TEST_PARTNERS,
        TEST_TAX_CODES,
        expected_page_count=2,
    )

    assert not result.eligible
    assert any(item.rule_id == "V4" for item in result.findings)
    assert any(item.rule_id == "V1" for item in result.findings)


def test_annotated_financial_change_needs_evidence_resolution() -> None:
    annotation = InvoiceAnnotation(
        page_number=1,
        category="financial",
        text=SourceField(status="present", value="手書き修正", page_number=1),
        affected_fields=["total"],
        original_reading=SourceField(status="present", value="17", page_number=1),
        amended_reading=SourceField(status="present", value="18", page_number=1),
    )
    _, result = verify(invoice_extraction(annotations=[annotation]))

    assert not result.eligible
    index = next(i for i, item in enumerate(result.findings) if item.rule_id == "V7")
    resolved = resolve_review_finding(
        result,
        index=index,
        note="Supplier confirmed the handwritten payable amount.",
        evidence="Call confirmation recorded against the annotation on page 1.",
        page_number=1,
    )
    assert resolved.eligible


def test_administrative_label_does_not_hide_financial_affected_field() -> None:
    annotation = InvoiceAnnotation(
        page_number=1,
        category="administrative",
        text=SourceField(status="present", value="修正", page_number=1),
        affected_fields=["printed total"],
        original_reading=SourceField(status="present", value="17", page_number=1),
        amended_reading=SourceField(status="present", value="18", page_number=1),
    )
    _, result = verify(invoice_extraction(annotations=[annotation]))
    assert not result.eligible
    assert any(item.rule_id == "V7" and item.severity == "review" for item in result.findings)


def test_bank_annotation_stays_held_without_independent_confirmation_flow() -> None:
    annotation = InvoiceAnnotation(
        page_number=1,
        category="financial",
        text=SourceField(status="present", value="口座番号を変更", page_number=1),
        affected_fields=["bank account"],
        original_reading=SourceField(status="present", value="old", page_number=1),
        amended_reading=SourceField(status="present", value="new", page_number=1),
    )
    _, result = verify(invoice_extraction(annotations=[annotation]))
    index = next(i for i, item in enumerate(result.findings) if item.rule_id == "V7")
    assert result.findings[index].field == "bank_annotations"
    with pytest.raises(ValueError):
        resolve_review_finding(
            result,
            index=index,
            note="Confirmed",
            evidence="The same page repeats the note.",
            page_number=1,
        )

    forged = result.findings[index].model_copy(
        update={
            "resolved": True,
            "resolution_note": "Free-text claim of confirmation.",
            "resolution_evidence": "Same invoice page.",
            "resolution_page_number": 1,
        }
    )
    forged_result = result.model_copy(
        update={"findings": [forged if i == index else item for i, item in enumerate(result.findings)], "eligible": True}
    )
    with pytest.raises(ValueError, match="independent confirmation"):
        preserve_review_resolutions(result, forged_result)


def test_blocking_finding_cannot_be_overridden_or_marked_resolved() -> None:
    extraction = invoice_extraction(headline_total="99")
    _, result = verify(extraction)
    blocking_index = next(i for i, item in enumerate(result.findings) if item.severity == "blocking")

    with pytest.raises(ValueError):
        resolve_review_finding(
            result,
            index=blocking_index,
            note="override",
            evidence="test evidence",
            page_number=1,
        )
    with pytest.raises(ValidationError):
        VerificationFinding(
            rule_id="V6",
            severity="blocking",
            message="mismatch",
            resolved=True,
            resolution_note="override",
            resolution_evidence="evidence",
            resolution_page_number=1,
        )


def test_source_schema_preserves_japanese_text_and_rejects_invalid_page_order() -> None:
    extraction = invoice_extraction(supplier_name="  株式会社テスト商事  ")
    assert extraction.supplier_name.value == "  株式会社テスト商事  "

    with pytest.raises(ValidationError):
        invoice_extraction(processed_pages=[2, 1])


def test_accounting_duplicate_identity_blocks_verification() -> None:
    _, result = verify(
        invoice_extraction(),
        existing=[{"partner_code": "P-TEST", "invoice_number": "INV-TEST-001"}],
    )
    assert not result.eligible
    assert any(item.rule_id == "V3" for item in result.findings)


def test_eligibility_cannot_disagree_with_unresolved_findings() -> None:
    with pytest.raises(ValidationError):
        VerificationResult(
            findings=[
                VerificationFinding(
                    rule_id="V4", severity="blocking", message="date invalid"
                )
            ],
            eligible=True,
        )
