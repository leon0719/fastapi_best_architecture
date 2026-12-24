"""框架層錯誤(未知路由、錯誤 method)也必須回 BaseResponse,前端才能用同一套 axiosService 處理。"""

import pytest

pytestmark = pytest.mark.unit


def test_unknown_route_returns_base_response_404(client):
    resp = client.get("/api/v1/does-not-exist")

    assert resp.status_code == 404
    assert resp.json() == {"data": None, "error": {"code": 404, "message": "Not Found", "reason": "not_found"}}


def test_wrong_method_returns_base_response_405_with_allow_header(client):
    resp = client.patch("/api/v1/users")

    assert resp.status_code == 405
    assert resp.json()["error"]["code"] == 405
    assert "allow" in resp.headers


def _users_failing_with(client, monkeypatch, orig):
    from sqlalchemy.exc import DataError

    from app.users.services import UserService

    def fail(*args, **kwargs):
        raise DataError("INSERT …", None, orig)

    monkeypatch.setattr(UserService, "list_users", fail)
    client._transport.raise_server_exceptions = False
    return client.get("/api/v1/users")


def _nul_errors():
    """psycopg 對文字參數丟的真實例外,以及 Postgres 對 JSON 欄位回的錯誤訊息。"""
    import psycopg
    from psycopg.types.string import StrDumper

    with pytest.raises(psycopg.DataError) as text_error:
        StrDumper(str).dump("a\x00b")
    json_error = psycopg.DataError("unsupported Unicode escape sequence\nDETAIL:  \\u0000 cannot be converted to text.")
    return [text_error.value, json_error]


def test_nul_character_is_422(client, admin_headers, monkeypatch):
    client.headers.update(admin_headers)
    for orig in _nul_errors():
        resp = _users_failing_with(client, monkeypatch, orig)

        assert resp.status_code == 422
        assert resp.json()["error"]["reason"] == "validation_error"


def test_other_data_errors_stay_500(client, admin_headers, monkeypatch):
    client.headers.update(admin_headers)

    assert _users_failing_with(client, monkeypatch, ValueError("integer out of range")).status_code == 500
