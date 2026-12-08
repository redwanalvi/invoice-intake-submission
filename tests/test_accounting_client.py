from __future__ import annotations

import httpx
import pytest

from app.accounting import AccountingAPIError, AccountingClient


def envelope(data, *, success=True, error=None):
    return {"success": success, "data": data if success else None, "error": error}


def test_client_auth_health_masters_summaries_and_registration(settings) -> None:
    requests = []
    summary = {
        "accounting_id": "ACC-0001",
        "partner_code": "P-TEST",
        "invoice_number": "INV-001",
        "issue_date": "2024-01-01",
        "due_date": "2024-02-01",
        "subtotal": 100,
        "tax_amount": 10,
        "total_amount": 110,
        "line_count": 1,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/health":
            return httpx.Response(200, json=envelope({"status": "ok"}))
        assert request.headers.get("X-API-Key") == settings.accounting_api_key
        if request.url.path == "/partners":
            return httpx.Response(
                200,
                json=envelope(
                    {
                        "partners": [
                            {
                                "partner_code": "P-TEST",
                                "name": "株式会社テスト商事",
                                "aliases": ["テスト商事"],
                                "registration_no": "T1110000000001",
                            }
                        ]
                    }
                ),
            )
        if request.url.path == "/tax-codes":
            return httpx.Response(
                200,
                json=envelope({"tax_codes": [{"tax_code": "T10", "rate": 0.1}]}),
            )
        if request.method == "GET" and request.url.path == "/invoices":
            return httpx.Response(200, json=envelope({"invoices": [summary]}))
        if request.method == "POST" and request.url.path == "/invoices":
            return httpx.Response(201, json=envelope(summary))
        return httpx.Response(404, json=envelope(None, success=False))

    settings = settings.__class__(**{**settings.__dict__, "accounting_api_key": "unit-test-key"})
    client = AccountingClient(settings, transport=httpx.MockTransport(handler))
    try:
        assert client.health()["status"] == "ok"
        assert client.partners()[0].partner_code == "P-TEST"
        assert client.tax_codes()[0].tax_code == "T10"
        assert client.invoices()[0].accounting_id == "ACC-0001"
        result = client.register_invoice({"partner_code": "P-TEST"})
        assert result["accounting_id"] == "ACC-0001"
        assert requests[0].headers.get("X-API-Key") is None
        assert all(
            request.headers.get("X-API-Key") == "unit-test-key"
            for request in requests[1:]
        )
    finally:
        client.close()


def test_401_preserves_api_error_classification(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json=envelope(
                None,
                success=False,
                error={"code": "UNAUTHORIZED", "message": "Missing key"},
            ),
        )

    client = AccountingClient(settings, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(AccountingAPIError) as error:
            client.partners()
    finally:
        client.close()
    assert error.value.code == "UNAUTHORIZED"
    assert error.value.status_code == 401
    assert not error.value.outcome_uncertain


def test_definitive_validation_error_keeps_details(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json=envelope(
                None,
                success=False,
                error={
                    "code": "AMOUNT_MISMATCH",
                    "message": "subtotal does not match",
                    "details": {"expected_subtotal": 12},
                },
            ),
        )

    client = AccountingClient(settings, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(AccountingAPIError) as error:
            client.register_invoice({})
    finally:
        client.close()
    assert error.value.code == "AMOUNT_MISMATCH"
    assert error.value.details == {"expected_subtotal": 12}
    assert error.value.status_code == 422
    assert not error.value.outcome_uncertain


def test_post_timeout_and_server_error_are_uncertain(settings) -> None:
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("response was lost", request=request)

    client = AccountingClient(settings, transport=httpx.MockTransport(timeout_handler))
    try:
        with pytest.raises(AccountingAPIError) as error:
            client.register_invoice({})
    finally:
        client.close()
    assert error.value.code == "OUTCOME_UNKNOWN"
    assert error.value.outcome_uncertain

    server_client = AccountingClient(
        settings,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(500, json={"error": "temporary"})
        ),
    )
    try:
        with pytest.raises(AccountingAPIError) as server_error:
            server_client.register_invoice({})
    finally:
        server_client.close()
    assert server_error.value.status_code == 500
    assert server_error.value.outcome_uncertain


def test_unexpected_success_status_and_malformed_post_success_are_uncertain(settings) -> None:
    wrong_status = AccountingClient(
        settings,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=envelope({"accepted": True}))
        ),
    )
    try:
        with pytest.raises(AccountingAPIError) as error:
            wrong_status.register_invoice({})
    finally:
        wrong_status.close()
    assert error.value.outcome_uncertain

    malformed = AccountingClient(
        settings,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(201, json=envelope({"accepted": True}))
        ),
    )
    try:
        with pytest.raises(AccountingAPIError) as invalid:
            malformed.register_invoice({})
    finally:
        malformed.close()
    assert invalid.value.code == "INVALID_RESPONSE"
    assert invalid.value.outcome_uncertain


def test_get_timeout_is_retryable_but_not_post_uncertain(settings) -> None:
    client = AccountingClient(
        settings,
        transport=httpx.MockTransport(
            lambda request: (_ for _ in ()).throw(
                httpx.ConnectTimeout("connect timeout", request=request)
            )
        ),
    )
    try:
        with pytest.raises(AccountingAPIError) as error:
            client.invoices()
    finally:
        client.close()
    assert error.value.retryable
    assert not error.value.outcome_uncertain


def test_invalid_tax_and_invoice_schemas_are_rejected(settings) -> None:
    tax_client = AccountingClient(
        settings,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, json=envelope({"tax_codes": [{"tax_code": "T10", "rate": 1.5}]})
            )
        ),
    )
    try:
        with pytest.raises(AccountingAPIError, match="invalid tax codes"):
            tax_client.tax_codes()
    finally:
        tax_client.close()

    invoice_client = AccountingClient(
        settings,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, json=envelope({"invoices": [{"accounting_id": "ACC-1"}]})
            )
        ),
    )
    try:
        with pytest.raises(AccountingAPIError, match="invalid invoice list"):
            invoice_client.invoices()
    finally:
        invoice_client.close()
