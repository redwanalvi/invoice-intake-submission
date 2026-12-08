from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _integer(name: str, default: int, minimum: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    return value


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    max_upload_bytes: int
    max_document_pages: int
    max_image_pixels: int
    render_dpi: int
    render_max_edge: int
    registration_mode: str
    llm_provider: str
    llm_model: str
    llm_fallback_model: str
    llm_api_key: str
    accounting_base_url: str
    accounting_api_key: str

    @property
    def database_path(self) -> Path:
        return self.data_dir / "invoice_intake.sqlite3"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    data_dir = Path(os.getenv("DATA_DIR", str(PROJECT_ROOT / "data"))).expanduser()
    mode = os.getenv("REGISTRATION_MODE", "auto").strip().lower()
    if mode not in {"auto", "manual"}:
        raise ValueError("REGISTRATION_MODE must be 'auto' or 'manual'")

    return Settings(
        data_dir=data_dir,
        max_upload_bytes=_integer("MAX_UPLOAD_BYTES", 10 * 1024 * 1024, 1),
        max_document_pages=_integer("MAX_DOCUMENT_PAGES", 10, 1),
        max_image_pixels=_integer("MAX_IMAGE_PIXELS", 20_000_000, 1),
        render_dpi=_integer("RENDER_DPI", 180, 72),
        render_max_edge=_integer("RENDER_MAX_EDGE", 2200, 256),
        registration_mode=mode,
        llm_provider=os.getenv("LLM_PROVIDER", "gemini").strip(),
        llm_model=os.getenv("LLM_MODEL", "gemini-4-hydrogen").strip(),
        llm_fallback_model=os.getenv(
            "LLM_FALLBACK_MODEL", "gemini-3.5-flash-lite"
        ).strip(),
        llm_api_key=os.getenv("LLM_API_KEY", "").strip(),
        accounting_base_url=os.getenv(
            "ACCOUNTING_BASE_URL", "http://localhost:8080"
        ).rstrip("/"),
        accounting_api_key=os.getenv("ACCOUNTING_API_KEY", "").strip(),
    )
