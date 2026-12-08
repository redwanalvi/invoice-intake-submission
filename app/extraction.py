"""Provider-independent PDF and JPEG page preparation."""

from __future__ import annotations

import io
import warnings
from dataclasses import dataclass
from typing import Literal

import fitz
from PIL import Image, ImageOps, UnidentifiedImageError

from app.config import Settings


@dataclass(frozen=True)
class PreparedPage:
    page_number: int
    embedded_text: str | None
    image_bytes: bytes
    image_media_type: Literal["image/png"]
    width: int
    height: int


@dataclass(frozen=True)
class PreparedDocument:
    content_type: Literal["application/pdf", "image/jpeg"]
    pages: tuple[PreparedPage, ...]

    @property
    def page_count(self) -> int:
        return len(self.pages)

    @property
    def embedded_text_page_count(self) -> int:
        return sum(bool(page.embedded_text) for page in self.pages)


class DocumentPreparationError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _render_scale(width_points: float, height_points: float, settings: Settings) -> float:
    requested_scale = settings.render_dpi / 72
    longest_points = max(width_points, height_points)
    return min(requested_scale, settings.render_max_edge / longest_points)


def _prepare_pdf(data: bytes, settings: Settings) -> PreparedDocument:
    try:
        document = fitz.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise DocumentPreparationError("invalid_pdf", "The PDF could not be opened.") from exc

    try:
        if document.needs_pass:
            raise DocumentPreparationError(
                "encrypted_pdf", "Password-protected PDFs are not supported."
            )
        if document.page_count < 1:
            raise DocumentPreparationError("empty_document", "The document has no pages.")
        if document.page_count > settings.max_document_pages:
            raise DocumentPreparationError(
                "too_many_pages",
                f"The document has {document.page_count} pages. "
                f"The limit is {settings.max_document_pages}.",
            )

        pages: list[PreparedPage] = []
        for index in range(document.page_count):
            page = document.load_page(index)
            try:
                rect = page.rect
                scale = _render_scale(rect.width, rect.height, settings)
                pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
                rendered = pixmap.tobytes("png")
                text = page.get_text("text").strip() or None
            except Exception as exc:
                raise DocumentPreparationError(
                    "unreadable_page", f"Page {index + 1} could not be prepared."
                ) from exc
            pages.append(
                PreparedPage(
                    page_number=index + 1,
                    embedded_text=text,
                    image_bytes=rendered,
                    image_media_type="image/png",
                    width=pixmap.width,
                    height=pixmap.height,
                )
            )
        return PreparedDocument("application/pdf", tuple(pages))
    finally:
        document.close()


def _prepare_jpeg(data: bytes, settings: Settings) -> PreparedDocument:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as source:
                if source.format != "JPEG":
                    raise DocumentPreparationError(
                        "unsupported_image", "Only JPEG images are supported."
                    )
                width, height = source.size
                if width < 1 or height < 1:
                    raise DocumentPreparationError(
                        "empty_document", "The image has no pixels."
                    )
                if width * height > settings.max_image_pixels:
                    raise DocumentPreparationError(
                        "image_too_large",
                        f"The image exceeds the {settings.max_image_pixels:,}-pixel limit.",
                    )
                source.load()
                image = ImageOps.exif_transpose(source).convert("RGB")
                if max(image.size) > settings.render_max_edge:
                    image.thumbnail(
                        (settings.render_max_edge, settings.render_max_edge),
                        Image.Resampling.LANCZOS,
                    )
    except DocumentPreparationError:
        raise
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError,
            Image.DecompressionBombWarning) as exc:
        raise DocumentPreparationError(
            "invalid_image", "The JPEG image could not be decoded safely."
        ) from exc

    output = io.BytesIO()
    image.save(output, format="PNG", optimize=False)
    return PreparedDocument(
        "image/jpeg",
        (
            PreparedPage(
                page_number=1,
                embedded_text=None,
                image_bytes=output.getvalue(),
                image_media_type="image/png",
                width=image.width,
                height=image.height,
            ),
        ),
    )


def prepare_document(
    filename: str, data: bytes, settings: Settings
) -> PreparedDocument:
    if not data:
        raise DocumentPreparationError("empty_document", "The uploaded file is empty.")

    lowered = filename.lower()
    if lowered.endswith(".pdf"):
        if not data.startswith(b"%PDF-"):
            raise DocumentPreparationError(
                "file_type_mismatch", "The .pdf filename does not contain a PDF file."
            )
        return _prepare_pdf(data, settings)

    if lowered.endswith((".jpg", ".jpeg")):
        if not data.startswith(b"\xff\xd8\xff"):
            raise DocumentPreparationError(
                "file_type_mismatch", "The JPEG filename does not contain a JPEG image."
            )
        return _prepare_jpeg(data, settings)

    raise DocumentPreparationError(
        "unsupported_file_type", "Only PDF and JPEG files are supported."
    )
