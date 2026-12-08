from __future__ import annotations

import errno
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest
from pathlib import Path


def _assert_healthy_api() -> None:
    with urllib.request.urlopen(
        "http://127.0.0.1:8080/health", timeout=0.5
    ) as response:
        assert response.status == 200
        payload = json.load(response)
        assert payload["success"] is True
        assert payload["data"]["status"] == "ok"


def test_supplied_accounting_api_health() -> None:
    try:
        _assert_healthy_api()
        return
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, OSError) and exc.reason.errno == errno.EPERM:
            pytest.skip("The execution environment blocks loopback network access.")
    except TimeoutError:
        pass

    api_source = Path(__file__).resolve().parents[1] / "accounting_api.py"
    process = subprocess.Popen(
        [sys.executable, str(api_source)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 5
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                _assert_healthy_api()
                assert process.poll() is None
                return
            except urllib.error.URLError as exc:
                if isinstance(exc.reason, OSError) and exc.reason.errno == errno.EPERM:
                    pytest.skip("The execution environment blocks loopback network access.")
                last_error = exc
                if process.poll() is not None:
                    break
                time.sleep(0.1)
            except TimeoutError as exc:
                last_error = exc
                if process.poll() is not None:
                    break
                time.sleep(0.1)
        raise AssertionError(f"Accounting API health check failed: {last_error}")
    finally:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)
