from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator
from pathlib import Path, PurePosixPath

from app.config import Settings
from app.extraction import PreparedDocument
from app.models import (
    DocumentRecord,
    ExtractionMetadata,
    InvoiceCorrection,
    InvoiceExtraction,
    InvoiceRevision,
    NormalizedInvoice,
    VerificationResult,
    VisualAssessment,
)


class DuplicateDocumentError(Exception):
    def __init__(self, document: DocumentRecord):
        super().__init__("This exact file has already been uploaded.")
        self.document = document


def _safe_original_filename(filename: str) -> str:
    basename = PurePosixPath(filename.replace("\\", "/")).name
    cleaned = "".join(character for character in basename if character.isprintable())
    cleaned = cleaned.strip().strip(".")
    return cleaned[:255] or "upload"


def _stored_correction(value: dict[str, object]) -> InvoiceCorrection:
    """Treat pre-Phase-4B unclassified corrections conservatively as disputes."""
    data = dict(value)
    data.setdefault("correction_type", "source_discrepancy")
    return InvoiceCorrection.model_validate(data)


class DocumentStore:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.settings.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.settings.uploads_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.settings.data_dir.chmod(0o700)
        self.settings.uploads_dir.chmod(0o700)
        self._initialize_database()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.settings.database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize_database(self) -> None:
        with self._connection() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS documents (
                    id TEXT PRIMARY KEY,
                    file_hash TEXT NOT NULL UNIQUE,
                    original_filename TEXT NOT NULL,
                    content_type TEXT NOT NULL,
                    storage_name TEXT NOT NULL UNIQUE,
                    byte_size INTEGER NOT NULL CHECK (byte_size > 0),
                    page_count INTEGER NOT NULL CHECK (page_count > 0),
                    embedded_text_page_count INTEGER NOT NULL
                        CHECK (embedded_text_page_count >= 0),
                    state TEXT NOT NULL,
                    processing_error TEXT,
                    created_at TEXT NOT NULL,
                    registration_mode TEXT NOT NULL DEFAULT 'auto',
                    duplicate_of_id TEXT REFERENCES documents(id)
                )
                """
            )
            existing_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(documents)").fetchall()
            }
            if "registration_mode" not in existing_columns:
                connection.execute(
                    "ALTER TABLE documents ADD COLUMN registration_mode "
                    "TEXT NOT NULL DEFAULT 'auto'"
                )
            if "duplicate_of_id" not in existing_columns:
                connection.execute(
                    "ALTER TABLE documents ADD COLUMN duplicate_of_id TEXT "
                    "REFERENCES documents(id)"
                )
            if "processing_error" not in existing_columns:
                connection.execute(
                    "ALTER TABLE documents ADD COLUMN processing_error TEXT"
                )
            if "accounting_reference" not in existing_columns:
                connection.execute("ALTER TABLE documents ADD COLUMN accounting_reference TEXT")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS extractions (
                    document_id TEXT PRIMARY KEY REFERENCES documents(id),
                    extraction_json TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS visual_assessments (
                    document_id TEXT PRIMARY KEY REFERENCES documents(id),
                    assessment_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS invoice_revisions (
                    document_id TEXT NOT NULL REFERENCES documents(id),
                    revision INTEGER NOT NULL,
                    normalized_json TEXT NOT NULL,
                    corrected_json TEXT,
                    verification_json TEXT NOT NULL,
                    partner_code TEXT,
                    invoice_number TEXT,
                    approved INTEGER NOT NULL DEFAULT 0,
                    approval_note TEXT,
                    confirmed INTEGER NOT NULL DEFAULT 0,
                    confirmation_note TEXT,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (document_id, revision)
                );
                CREATE TABLE IF NOT EXISTS business_key_claims (
                    business_key TEXT PRIMARY KEY,
                    document_id TEXT NOT NULL REFERENCES documents(id),
                    state TEXT NOT NULL,
                    payload_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS registration_attempts (
                    id TEXT PRIMARY KEY,
                    document_id TEXT NOT NULL REFERENCES documents(id),
                    revision INTEGER NOT NULL,
                    business_key TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    response_json TEXT,
                    error_code TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (document_id, revision)
                        REFERENCES invoice_revisions(document_id, revision)
                );
                CREATE TABLE IF NOT EXISTS provider_model_quota_blocks (
                    model TEXT PRIMARY KEY,
                    blocked_until TEXT,
                    reason TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            revision_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(invoice_revisions)"
                ).fetchall()
            }
            if "approved_after_visual" not in revision_columns:
                connection.execute(
                    "ALTER TABLE invoice_revisions ADD COLUMN approved_after_visual "
                    "INTEGER NOT NULL DEFAULT 0"
                )
            if "confirmed" not in revision_columns:
                connection.execute(
                    "ALTER TABLE invoice_revisions ADD COLUMN confirmed "
                    "INTEGER NOT NULL DEFAULT 0"
                )
            if "confirmation_note" not in revision_columns:
                connection.execute(
                    "ALTER TABLE invoice_revisions ADD COLUMN confirmation_note TEXT"
                )

    @staticmethod
    def _to_record(row: sqlite3.Row) -> DocumentRecord:
        return DocumentRecord(
            **{
                **dict(row),
                "created_at": row["created_at"],
            }
        )

    def _find_by_hash(self, file_hash: str) -> DocumentRecord | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM documents WHERE file_hash = ?", (file_hash,)
            ).fetchone()
        return self._to_record(row) if row else None

    def add_document(
        self, filename: str, data: bytes, prepared: PreparedDocument
    ) -> DocumentRecord:
        file_hash = hashlib.sha256(data).hexdigest()
        existing = self._find_by_hash(file_hash)
        if existing:
            raise DuplicateDocumentError(existing)

        document_id = uuid.uuid4().hex
        suffix = ".pdf" if prepared.content_type == "application/pdf" else ".jpg"
        storage_name = f"{document_id}{suffix}"
        destination = self.settings.uploads_dir / storage_name
        created_at = datetime.now(timezone.utc).isoformat()
        registration_mode = self.settings.registration_mode

        fd, temporary_name = tempfile.mkstemp(
            prefix=".incoming-", dir=self.settings.uploads_dir
        )
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(fd, "wb") as temporary_file:
                temporary_file.write(data)
                temporary_file.flush()
                os.fsync(temporary_file.fileno())
            os.replace(temporary_path, destination)
            with self._connection() as connection:
                connection.execute(
                    """
                    INSERT INTO documents (
                        id, file_hash, original_filename, content_type,
                        storage_name, byte_size, page_count,
                        embedded_text_page_count, state, created_at, registration_mode
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        document_id,
                        file_hash,
                        _safe_original_filename(filename),
                        prepared.content_type,
                        storage_name,
                        len(data),
                        prepared.page_count,
                        prepared.embedded_text_page_count,
                        "received",
                        created_at,
                        registration_mode,
                    ),
                )
            record = self.get_document(document_id)
            assert record is not None
            return record
        except sqlite3.IntegrityError as exc:
            destination.unlink(missing_ok=True)
            existing = self._find_by_hash(file_hash)
            if existing:
                raise DuplicateDocumentError(existing) from exc
            raise
        except Exception:
            destination.unlink(missing_ok=True)
            raise
        finally:
            temporary_path.unlink(missing_ok=True)

    def get_document(self, document_id: str) -> DocumentRecord | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM documents WHERE id = ?", (document_id,)
            ).fetchone()
        return self._to_record(row) if row else None

    def list_documents(self, limit: int = 50) -> list[DocumentRecord]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM documents ORDER BY created_at DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._to_record(row) for row in rows]

    def store_extraction(
        self,
        document_id: str,
        extraction: InvoiceExtraction,
        metadata: ExtractionMetadata,
    ) -> None:
        timestamp = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            document = connection.execute(
                "SELECT state FROM documents WHERE id = ?", (document_id,)
            ).fetchone()
            if document is None:
                raise KeyError(f"Unknown document: {document_id}")
            existing = connection.execute(
                "SELECT 1 FROM extractions WHERE document_id = ?", (document_id,)
            ).fetchone()
            if existing:
                raise ValueError("The original extraction is immutable once stored.")
            connection.execute(
                """
                INSERT INTO extractions
                    (document_id, extraction_json, metadata_json, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    document_id,
                    extraction.model_dump_json(),
                    metadata.model_dump_json(),
                    timestamp,
                ),
            )
            connection.execute(
                "UPDATE documents SET state = 'extracted', processing_error = NULL WHERE id = ?",
                (document_id,),
            )

    def get_extraction(
        self, document_id: str
    ) -> tuple[InvoiceExtraction, ExtractionMetadata] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT extraction_json, metadata_json FROM extractions "
                "WHERE document_id = ?",
                (document_id,),
            ).fetchone()
        if row is None:
            return None
        return (
            InvoiceExtraction.model_validate_json(row["extraction_json"]),
            ExtractionMetadata.model_validate_json(row["metadata_json"]),
        )

    def get_visual_assessment(self, document_id: str) -> VisualAssessment | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT assessment_json FROM visual_assessments WHERE document_id = ?",
                (document_id,),
            ).fetchone()
        return VisualAssessment.model_validate_json(row["assessment_json"]) if row else None

    def store_visual_assessment(
        self, document_id: str, assessment: VisualAssessment
    ) -> VisualAssessment:
        with self._connection() as connection:
            connection.execute(
                "INSERT INTO visual_assessments VALUES (?, ?, ?) "
                "ON CONFLICT(document_id) DO NOTHING",
                (document_id, assessment.model_dump_json(), datetime.now(timezone.utc).isoformat()),
            )
            row = connection.execute(
                "SELECT assessment_json FROM visual_assessments WHERE document_id = ?",
                (document_id,),
            ).fetchone()
        return VisualAssessment.model_validate_json(row["assessment_json"])

    def store_revision(
        self,
        document_id: str,
        normalized: NormalizedInvoice,
        verification: VerificationResult,
        corrected: list[InvoiceCorrection] | None = None,
    ) -> InvoiceRevision:
        # Revalidate caller-supplied Pydantic objects at the persistence boundary;
        # model_copy(update=...) does not run field validators.
        verification = VerificationResult.model_validate(
            verification.model_dump(mode="python")
        )
        corrected = (
            [InvoiceCorrection.model_validate(item.model_dump(mode="python")) for item in corrected]
            if corrected is not None
            else None
        )
        if self.get_extraction(document_id) is None:
            raise ValueError("An extraction must be stored before normalization.")
        timestamp = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            document = connection.execute(
                "SELECT state, duplicate_of_id FROM documents WHERE id = ?",
                (document_id,),
            ).fetchone()
            if document is None:
                raise KeyError(f"Unknown document: {document_id}")
            if document["duplicate_of_id"] or document["state"] in {
                "posting",
                "uncertain",
                "registered",
                "already_recorded",
                "registered_missing",
            }:
                raise ValueError("A document cannot be revised after registration starts")
            latest = connection.execute(
                "SELECT revision, corrected_json FROM invoice_revisions "
                "WHERE document_id = ? ORDER BY revision DESC LIMIT 1",
                (document_id,),
            ).fetchone()
            prior_discrepancies = []
            if latest and latest["corrected_json"]:
                prior_discrepancies = [
                    _stored_correction(item)
                    for item in json.loads(latest["corrected_json"])
                    if item.get("correction_type", "source_discrepancy")
                    == "source_discrepancy"
                ]
            current_discrepancies = [
                item
                for item in corrected or []
                if item.correction_type == "source_discrepancy"
            ]
            for prior in prior_discrepancies:
                if prior not in current_discrepancies:
                    raise ValueError(
                        "A confirmed source discrepancy cannot be removed without supplier evidence."
                    )
            for discrepancy in current_discrepancies:
                if not any(
                    finding.rule_id == "V6"
                    and finding.severity == "blocking"
                    and finding.field == discrepancy.field_path
                    and finding.page_number == discrepancy.source_page
                    and finding.observed == discrepancy.value
                    for finding in verification.findings
                ):
                    raise ValueError(
                        "A source discrepancy requires a persistent blocking V6 finding."
                    )

            revision = (latest["revision"] if latest else 0) + 1
            connection.execute(
                """
                INSERT INTO invoice_revisions (
                    document_id, revision, normalized_json, corrected_json,
                    verification_json, partner_code, invoice_number, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    document_id,
                    revision,
                    normalized.model_dump_json(),
                    json.dumps(
                        [item.model_dump() for item in corrected], ensure_ascii=False
                    )
                    if corrected is not None
                    else None,
                    verification.model_dump_json(),
                    normalized.partner_code,
                    normalized.invoice_number,
                    timestamp,
                ),
            )
            state = "ready" if verification.eligible else "held"
            connection.execute(
                "UPDATE documents SET state = ?, processing_error = NULL WHERE id = ?",
                (state, document_id),
            )
        return InvoiceRevision(
            document_id=document_id,
            revision=revision,
            normalized=normalized,
            corrected=corrected,
            verification=verification,
            partner_code=normalized.partner_code,
            invoice_number=normalized.invoice_number,
        )

    def get_latest_revision(self, document_id: str) -> InvoiceRevision | None:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT * FROM invoice_revisions
                WHERE document_id = ?
                ORDER BY revision DESC LIMIT 1
                """,
                (document_id,),
            ).fetchone()
        if row is None:
            return None
        return InvoiceRevision(
            document_id=document_id,
            revision=row["revision"],
            normalized=NormalizedInvoice.model_validate_json(row["normalized_json"]),
            corrected=(
                [
                    _stored_correction(item)
                    for item in json.loads(row["corrected_json"])
                ]
                if row["corrected_json"]
                else None
            ),
            verification=VerificationResult.model_validate_json(row["verification_json"]),
            partner_code=row["partner_code"],
            invoice_number=row["invoice_number"],
            approved=bool(row["approved"]),
            approval_note=row["approval_note"],
            approved_after_visual=bool(row["approved_after_visual"]),
            confirmed=bool(row["confirmed"]) if "confirmed" in row.keys() else False,
            confirmation_note=(
                row["confirmation_note"]
                if "confirmation_note" in row.keys()
                else None
            ),
        )

    def approve_revision(self, document_id: str, revision: int, note: str) -> None:
        self._mark_revision(document_id, revision, note, column="approved")

    def confirm_revision(self, document_id: str, revision: int, note: str) -> None:
        self._mark_revision(document_id, revision, note, column="confirmed")

    def _mark_revision(
        self, document_id: str, revision: int, note: str, *, column: str
    ) -> None:
        if not note.strip():
            raise ValueError("An approval or confirmation note is required.")
        if column not in {"approved", "confirmed"}:
            raise ValueError("Unsupported revision marker")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            document = connection.execute(
                "SELECT state FROM documents WHERE id = ?", (document_id,)
            ).fetchone()
            if document is None:
                raise KeyError(f"Unknown document: {document_id}")
            if document["state"] in {
                "posting",
                "uncertain",
                "registered",
                "already_recorded",
                "registered_missing",
            }:
                raise ValueError("A registration-started document cannot be approved")
            latest = connection.execute(
                "SELECT revision, verification_json FROM invoice_revisions "
                "WHERE document_id = ? ORDER BY revision DESC LIMIT 1",
                (document_id,),
            ).fetchone()
            if latest is None or latest["revision"] != revision:
                raise ValueError("Only the current revision can be approved.")
            verification = VerificationResult.model_validate_json(
                latest["verification_json"]
            )
            if not verification.eligible:
                raise ValueError("Unresolved findings prevent registration.")
            note_column = "approval_note" if column == "approved" else "confirmation_note"
            if column == "approved":
                connection.execute(
                    "UPDATE invoice_revisions SET approved_after_visual = EXISTS "
                    "(SELECT 1 FROM visual_assessments WHERE document_id = ?) "
                    "WHERE document_id = ? AND revision = ?",
                    (document_id, document_id, revision),
                )
            connection.execute(
                f"UPDATE invoice_revisions SET {column} = 1, {note_column} = ? "
                "WHERE document_id = ? AND revision = ?",
                (note.strip(), document_id, revision),
            )

    def acquire_business_claim(
        self, business_key: str, document_id: str, payload: dict[str, object]
    ) -> tuple[bool, dict[str, object] | None]:
        timestamp = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            inserted = connection.execute(
                """
                INSERT INTO business_key_claims
                    (business_key, document_id, state, payload_json, created_at, updated_at)
                VALUES (?, ?, 'posting', ?, ?, ?)
                ON CONFLICT(business_key) DO NOTHING
                """,
                (
                    business_key,
                    document_id,
                    json.dumps(payload, ensure_ascii=False),
                    timestamp,
                    timestamp,
                ),
            )
            row = connection.execute(
                "SELECT * FROM business_key_claims WHERE business_key = ?",
                (business_key,),
            ).fetchone()
            claim = dict(row) if row else None
        return inserted.rowcount == 1, claim

    def get_business_claim(self, business_key: str) -> dict[str, object] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM business_key_claims WHERE business_key = ?",
                (business_key,),
            ).fetchone()
        return dict(row) if row else None

    def get_claim_payload(self, document_id: str) -> dict[str, object] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT payload_json FROM business_key_claims WHERE document_id = ? "
                "ORDER BY created_at DESC LIMIT 1",
                (document_id,),
            ).fetchone()
        return json.loads(row["payload_json"]) if row and row["payload_json"] else None

    def update_business_claim(
        self,
        business_key: str,
        state: str,
        payload: dict[str, object] | None = None,
    ) -> None:
        timestamp = datetime.now(timezone.utc).isoformat()
        payload_json = (
            json.dumps(payload, ensure_ascii=False) if payload is not None else None
        )
        with self._connection() as connection:
            connection.execute(
                """
                UPDATE business_key_claims
                SET state = ?, payload_json = COALESCE(?, payload_json), updated_at = ?
                WHERE business_key = ?
                """,
                (state, payload_json, timestamp, business_key),
            )

    def release_rejected_claim(self, business_key: str, document_id: str) -> bool:
        with self._connection() as connection:
            cursor = connection.execute(
                "DELETE FROM business_key_claims WHERE business_key = ? "
                "AND document_id = ? AND state = 'rejected'",
                (business_key, document_id),
            )
        return cursor.rowcount == 1

    def link_business_duplicate(self, document_id: str, owner_document_id: str) -> None:
        if document_id == owner_document_id:
            return
        with self._connection() as connection:
            connection.execute(
                "UPDATE documents SET state = 'held', duplicate_of_id = ? WHERE id = ?",
                (owner_document_id, document_id),
            )

    def update_document_state(
        self, document_id: str, state: str, processing_error: str | None = None
    ) -> None:
        with self._connection() as connection:
            cursor = connection.execute(
                "UPDATE documents SET state = ?, processing_error = ? WHERE id = ?",
                (state, processing_error, document_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Unknown document: {document_id}")

    def set_accounting_reference(self, document_id: str, accounting_id: str) -> None:
        with self._connection() as connection:
            connection.execute(
                "UPDATE documents SET accounting_reference = ? WHERE id = ?",
                (accounting_id, document_id),
            )

    def create_registration_attempt(
        self,
        document_id: str,
        revision: int,
        business_key: str,
        payload: dict[str, object],
    ) -> str:
        attempt_id = uuid.uuid4().hex
        timestamp = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO registration_attempts (
                    id, document_id, revision, business_key, payload_json,
                    outcome, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'posting', ?, ?)
                """,
                (
                    attempt_id,
                    document_id,
                    revision,
                    business_key,
                    json.dumps(payload, ensure_ascii=False),
                    timestamp,
                    timestamp,
                ),
            )
        return attempt_id

    def finish_registration_attempt(
        self,
        attempt_id: str,
        outcome: str,
        response: dict[str, object] | None = None,
        error_code: str | None = None,
    ) -> None:
        timestamp = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute(
                """
                UPDATE registration_attempts
                SET outcome = ?, response_json = ?, error_code = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    outcome,
                    json.dumps(response, ensure_ascii=False) if response is not None else None,
                    error_code,
                    timestamp,
                    attempt_id,
                ),
            )

    def get_registration_attempts(self, document_id: str) -> list[dict[str, object]]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM registration_attempts WHERE document_id = ? "
                "ORDER BY created_at, id",
                (document_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def original_path(self, document: DocumentRecord) -> Path:
        path = (self.settings.uploads_dir / document.storage_name).resolve()
        uploads_dir = self.settings.uploads_dir.resolve()
        if path.parent != uploads_dir:
            raise ValueError("Stored document path is outside the uploads directory.")
        return path

    def set_model_quota_block(
        self, model: str, blocked_until: datetime | None, reason: str
    ) -> None:
        timestamp = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO provider_model_quota_blocks
                    (model, blocked_until, reason, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(model) DO UPDATE SET
                    blocked_until = excluded.blocked_until,
                    reason = excluded.reason,
                    updated_at = excluded.updated_at
                """,
                (
                    model,
                    blocked_until.isoformat() if blocked_until else None,
                    reason,
                    timestamp,
                ),
            )

    def get_model_quota_block(self, model: str) -> dict[str, str | None] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT blocked_until, reason FROM provider_model_quota_blocks "
                "WHERE model = ?",
                (model,),
            ).fetchone()
            if row is None:
                return None
            return {
                "blocked_until": row["blocked_until"],
                "reason": row["reason"],
            }
