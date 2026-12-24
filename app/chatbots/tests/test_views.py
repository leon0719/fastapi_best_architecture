"""Chatbot endpoints: reads need login, writes need admin (system_prompt controls LLM behavior)."""

import pytest

pytestmark = pytest.mark.unit

URL = "/api/v1/chatbots"


@pytest.mark.parametrize(
    ("method", "path"),
    [("get", URL), ("post", URL), ("get", f"{URL}/1"), ("put", f"{URL}/1"), ("delete", f"{URL}/1")],
)
def test_requires_login(client, method, path):
    resp = client.request(method, path, json={"name": "x"})

    assert resp.status_code == 401
    assert resp.json()["error"]["reason"] == "unauthenticated"


@pytest.mark.parametrize(("method", "path"), [("post", URL), ("put", f"{URL}/1"), ("delete", f"{URL}/1")])
def test_writes_require_admin_role(client, make_user, method, path):
    _, headers = make_user("user")

    resp = client.request(method, path, json={"name": "x"}, headers=headers)

    assert resp.status_code == 403


def test_logged_in_user_can_read(client, make_user, admin_headers):
    bot_id = client.post(URL, json={"name": "bot"}, headers=admin_headers).json()["data"]["id"]
    _, headers = make_user("user")

    assert client.get(URL, headers=headers).json()["data"][0]["name"] == "bot"
    assert client.get(f"{URL}/{bot_id}", headers=headers).json()["data"]["name"] == "bot"


def test_admin_writes_are_audited(client, make_user, db_session):
    from app.audit.models import AuditLog
    from app.users.models import Role

    admin, headers = make_user(Role.ADMIN, name="admin")

    resp = client.post(URL, json={"name": "bot", "system_prompt": "a"}, headers=headers)
    assert resp.status_code == 201
    bot_id = resp.json()["data"]["id"]
    client.put(f"{URL}/{bot_id}", json={"system_prompt": "b"}, headers=headers)
    client.delete(f"{URL}/{bot_id}", headers=headers)

    logs = db_session.query(AuditLog).filter(AuditLog.target_type == "Chatbot").order_by(AuditLog.id).all()
    assert [(log.action, log.actor, log.target_id) for log in logs] == [
        ("create", f"user:{admin.id}", str(bot_id)),
        ("update", f"user:{admin.id}", str(bot_id)),
        ("delete", f"user:{admin.id}", str(bot_id)),
    ]
    assert logs[1].changes["system_prompt"] == ["a", "b"]


def test_update_from_stale_page_is_rejected(client, admin_headers, db_session):
    from datetime import UTC, datetime

    from app.chatbots.models import Chatbot

    bot = client.post(URL, json={"name": "bot", "system_prompt": "a"}, headers=admin_headers).json()["data"]
    url = f"{URL}/{bot['id']}"
    # 別人在這之後改過(直接寫入時間:SQLite 的 CURRENT_TIMESTAMP 只有秒,連續兩次更新分不出來)
    db_session.query(Chatbot).update({"system_prompt": "b", "updated_at": datetime(2030, 1, 1, 0, 0, 0, 123456, UTC)})
    db_session.commit()

    stale = client.put(
        url, json={"system_prompt": "c", "expected_updated_at": bot["updated_at"]}, headers=admin_headers
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["reason"] == "stale_update"
    assert client.get(url, headers=admin_headers).json()["data"]["system_prompt"] == "b"

    # 重新載入後可以存;毫秒精度(JavaScript Date)也算同一個版本
    fresh = client.put(
        url, json={"system_prompt": "c", "expected_updated_at": "2030-01-01T00:00:00.123Z"}, headers=admin_headers
    )
    assert fresh.status_code == 200
    # 沒帶就不檢查
    assert client.put(url, json={"system_prompt": "d"}, headers=admin_headers).status_code == 200
