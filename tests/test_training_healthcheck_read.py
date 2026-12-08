
from types import SimpleNamespace
from urllib.parse import unquote

import pytest
import requests
from google.auth.credentials import AnonymousCredentials
from gspread import Client
from gspread.exceptions import APIError

from lib.google_sheets import healthcheck


def install_transport(monkeypatch, result):
    client = Client(AnonymousCredentials())
    calls = []
    def request(method, url, params):
        calls.append((method, unquote(url), params))
        if isinstance(result, Exception):
            raise result
        return SimpleNamespace(json=lambda: result)
    monkeypatch.setattr(getattr(client, "http_client", client), "request", request)
    monkeypatch.setattr(healthcheck, "get_gspread_client", lambda: client)
    return calls


def test_direct_healthcheck_uses_one_fresh_formatted_read(monkeypatch):
    row = [" a ", "b", "", "0%"]
    payload = {"range": f"'{healthcheck.HEALTHCHECK_WORKSHEET}'!A1:F1000",
               "values": [healthcheck.HEALTHCHECK_HEADERS, row, [], row]}
    calls = install_transport(monkeypatch, payload)
    monkeypatch.setattr(healthcheck, "read_healthcheck_rows", lambda: pytest.fail("unexpected legacy fetch"))
    assert healthcheck.read_training_healthcheck_rows() == healthcheck._parse_rows(payload["values"])
    row[0] = "changed"
    assert healthcheck.read_training_healthcheck_rows()[0]["name"] == "changed"
    assert len(calls) == 2
    assert calls[0][0] == "get" and calls[0][1].endswith(f"/values/'{healthcheck.HEALTHCHECK_WORKSHEET}'!A1:F")
    assert calls[0][2]["valueRenderOption"] == "FORMATTED_VALUE"


@pytest.mark.parametrize("failure", ["wrong_shape", "wrong_range", 400, 403, 404])
def test_direct_healthcheck_defers_missing_and_malformed_reads_to_existing_reader(monkeypatch, failure):
    if isinstance(failure, int):
        response = requests.Response()
        response.status_code = failure
        response._content = b'{"error":{"code":400,"message":"synthetic","status":"INVALID_ARGUMENT"}}'
        result = APIError(response)
    else:
        result = {"values": "bad"} if failure == "wrong_shape" else {"range": "'another'!A1:F", "values": []}
    install_transport(monkeypatch, result)
    monkeypatch.setattr(healthcheck, "read_healthcheck_rows", lambda: ["legacy"])
    assert healthcheck.read_training_healthcheck_rows() == ["legacy"]


def test_malformed_header_is_still_rejected(monkeypatch):
    install_transport(monkeypatch, {"range": f"{healthcheck.HEALTHCHECK_WORKSHEET}!A1:F", "values": [["wrong"]]})
    monkeypatch.setattr(healthcheck, "read_healthcheck_rows", lambda: pytest.fail("bad headers must fail closed"))
    with pytest.raises(ValueError):
        healthcheck.read_training_healthcheck_rows()

