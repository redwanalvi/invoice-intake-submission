from __future__ import annotations

from typing import Any

import httpx

from app.config import Settings
from app.models import (
    AccountingInvoiceSummary,
    PartnerRecord,
    TaxCodeRecord,
)


class AccountingAPIError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        code: str,
        status_code: int | None = None,
        details: Any = None,
        retryable: bool = False,
        outcome_uncertain: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.details = details
        self.retryable = retryable
        self.outcome_uncertain = outcome_uncertain


class AccountingClient:
    """Bounded HTTP client for the supplied accounting API contract."""

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout_seconds: float = 5.0,
    ) -> None:
        self._api_key = settings.accounting_api_key
        self._client = httpx.Client(
            base_url=settings.accounting_base_url,
            timeout=httpx.Timeout(timeout_seconds),
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> AccountingClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        authenticated: bool = True,
    ) -> dict[str, Any]:
        method = method.upper()
        is_post = method == "POST"
        headers = {"X-API-Key": self._api_key} if authenticated else None
        try:
            response = self._client.request(
                method, path, json=json_body, headers=headers
            )
        except httpx.TimeoutException as exc:
            raise AccountingAPIError(
                "Accounting API request timed out.",
                code="OUTCOME_UNKNOWN" if is_post else "API_TIMEOUT",
                retryable=not is_post,
                outcome_uncertain=is_post,
            ) from exc
        except httpx.HTTPError as exc:
            raise AccountingAPIError(
                "Accounting API is unavailable.",
                code="OUTCOME_UNKNOWN" if is_post else "API_UNAVAILABLE",
                retryable=not is_post,
                outcome_uncertain=is_post,
            ) from exc

        try:
            envelope = response.json()
        except ValueError as exc:
            raise AccountingAPIError(
                "Accounting API returned invalid JSON.",
                code="INVALID_RESPONSE",
                status_code=response.status_code,
                outcome_uncertain=is_post
                and (response.status_code >= 500 or 200 <= response.status_code < 300),
            ) from exc
        if not isinstance(envelope, dict):
            raise AccountingAPIError(
                "Accounting API returned an invalid response envelope.",
                code="INVALID_RESPONSE",
                status_code=response.status_code,
                outcome_uncertain=is_post
                and (response.status_code >= 500 or 200 <= response.status_code < 300),
            )

        expected_status = 201 if is_post else 200
        if (
            response.status_code != expected_status
            or envelope.get("success") is not True
        ):
            error = envelope.get("error")
            if not isinstance(error, dict):
                error = {}
            code = str(error.get("code") or "INVALID_RESPONSE")
            message = str(error.get("message") or response.reason_phrase)
            server_error = response.status_code >= 500
            unexpected_success_status = 200 <= response.status_code < 300
            raise AccountingAPIError(
                message,
                code=code,
                status_code=response.status_code,
                details=error.get("details"),
                retryable=server_error and not is_post,
                outcome_uncertain=is_post and (server_error or unexpected_success_status),
            )

        data = envelope.get("data")
        if not isinstance(data, dict):
            raise AccountingAPIError(
                "Accounting API success response has no data object.",
                code="INVALID_RESPONSE",
                status_code=response.status_code,
                outcome_uncertain=is_post,
            )
        return data

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/health", authenticated=False)

    def partners(self) -> list[PartnerRecord]:
        data = self._request("GET", "/partners")
        try:
            entries = data["partners"]
            if not isinstance(entries, list):
                raise TypeError("partners must be a list")
            return [PartnerRecord.model_validate(item) for item in entries]
        except (KeyError, TypeError, ValueError) as exc:
            raise AccountingAPIError(
                "Accounting API returned an invalid partner list.",
                code="INVALID_RESPONSE",
            ) from exc

    def tax_codes(self) -> list[TaxCodeRecord]:
        data = self._request("GET", "/tax-codes")
        try:
            entries = data["tax_codes"]
            if not isinstance(entries, list):
                raise TypeError("tax_codes must be a list")
            return [TaxCodeRecord.model_validate(item) for item in entries]
        except (KeyError, TypeError, ValueError) as exc:
            raise AccountingAPIError(
                "Accounting API returned invalid tax codes.",
                code="INVALID_RESPONSE",
            ) from exc

    def invoices(self) -> list[AccountingInvoiceSummary]:
        data = self._request("GET", "/invoices")
        try:
            entries = data["invoices"]
            if not isinstance(entries, list):
                raise TypeError("invoices must be a list")
            return [AccountingInvoiceSummary.model_validate(item) for item in entries]
        except (KeyError, TypeError, ValueError) as exc:
            raise AccountingAPIError(
                "Accounting API returned an invalid invoice list.",
                code="INVALID_RESPONSE",
            ) from exc

    def register_invoice(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = self._request("POST", "/invoices", json_body=payload)
        try:
            summary = AccountingInvoiceSummary.model_validate(data)
        except ValueError as exc:
            raise AccountingAPIError(
                "Accounting API response does not confirm a registration.",
                code="INVALID_RESPONSE",
                status_code=201,
                outcome_uncertain=True,
            ) from exc
        return summary.model_dump()
