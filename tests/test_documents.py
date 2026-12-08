from __future__ import annotations

import io
from dataclasses import replace
from pathlib import Path

import fitz
import pytest
from PIL import Image

from app.extraction import DocumentPreparationError, prepare_document


SAMPLES = Path(__file__).resolve().parents[1] / "take-home (1)" / "invoices"


@pytest.mark.parametrize(
    ("filename", "expected_pages", "has_embedded_text"),
    [
        ("invoice_01.pdf", 1, True),
        ("invoice_02.pdf", 2, True),
        ("invoice_03.pdf", 1, True),
        ("invoice_04.jpg", 1, False),
        ("invoice_05.jpg", 1, False),
        ("invoice_06.jpg", 1, False),
        ("invoice_07.jpg", 1, False),
        ("invoice_08.jpg", 1, False),
        ("invoice_09.pdf", 1, False),
        ("invoice_10.jpg", 1, False),
        ("invoice_11.jpg", 1, False),
        ("invoice_12.jpg", 1, False),
    ],
)
def test_prepare_supplied_invoice(
    settings, filename: str, expected_pages: int, has_embedded_text: bool
) -> None:
    data = (SAMPLES / filename).read_bytes()
    prepared = prepare_document(filename, data, settings)

    assert prepared.page_count == expected_pages
    assert prepared.embedded_text_page_count == (
        expected_pages if has_embedded_text else 0
    )
    assert [page.page_number for page in prepared.pages] == list(
        range(1, expected_pages + 1)
    )
    for page in prepared.pages:
        assert page.image_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        assert page.width > 0
        assert page.height > 0
        if has_embedded_text:
            assert page.embedded_text


def test_pdf_pages_keep_order_and_page_text(settings) -> None:
    document = fitz.open()
    for value in ("first-page-marker", "second-page-marker"):
        page = document.new_page()
        page.insert_text((72, 72), value)
    data = document.tobytes()
    document.close()

    prepared = prepare_document("ordered.pdf", data, settings)

    assert [page.page_number for page in prepared.pages] == [1, 2]
    assert "first-page-marker" in prepared.pages[0].embedded_text
    assert "second-page-marker" in prepared.pages[1].embedded_text


def test_standalone_jpeg_is_normalized_to_png(settings) -> None:
    output = io.BytesIO()
    Image.new("RGB", (32, 24), color="white").save(output, format="JPEG")

    prepared = prepare_document("photo.jpg", output.getvalue(), settings)
    rendered = Image.open(io.BytesIO(prepared.pages[0].image_bytes))

    assert prepared.page_count == 1
    assert prepared.embedded_text_page_count == 0
    assert rendered.format == "PNG"
    assert rendered.size == (32, 24)


def test_standalone_image_is_bounded_by_render_edge(settings) -> None:
    settings = replace(settings, render_max_edge=16)
    output = io.BytesIO()
    Image.new("RGB", (32, 24), color="white").save(output, format="JPEG")

    prepared = prepare_document("large-photo.jpg", output.getvalue(), settings)

    assert (prepared.pages[0].width, prepared.pages[0].height) == (16, 12)


@pytest.mark.parametrize(
    ("filename", "data", "error_code"),
    [
        ("empty.pdf", b"", "empty_document"),
        ("invoice.pdf", b"not a pdf", "file_type_mismatch"),
        ("invoice.txt", b"content", "unsupported_file_type"),
        ("photo.jpg", b"not a jpeg", "file_type_mismatch"),
    ],
)
def test_reject_invalid_files(settings, filename, data, error_code) -> None:
    with pytest.raises(DocumentPreparationError) as error:
        prepare_document(filename, data, settings)
    assert error.value.code == error_code


def test_reject_pdf_over_page_limit(settings) -> None:
    settings = replace(settings, max_document_pages=1)
    document = fitz.open()
    document.new_page()
    document.new_page()
    data = document.tobytes()
    document.close()

    with pytest.raises(DocumentPreparationError) as error:
        prepare_document("too-many.pdf", data, settings)

    assert error.value.code == "too_many_pages"


def test_reject_image_over_pixel_limit(settings) -> None:
    settings = replace(settings, max_image_pixels=100)
    output = io.BytesIO()
    Image.new("RGB", (20, 20)).save(output, format="JPEG")

    with pytest.raises(DocumentPreparationError) as error:
        prepare_document("too-large.jpg", output.getvalue(), settings)

    assert error.value.code == "image_too_large"
