"""後台通知:重新寄送動作(來源檢查、稽核)與 CSV 匯出的公式防護。"""

from datetime import UTC, datetime

import pytest

from app.audit.models import AuditLog
from app.common.core.admin import SafeExportView, csv_safe
from app.common.core.config import config
from app.notifications.admin import OutboxNotificationAdmin
from app.notifications.models import OutboxNotification

pytestmark = pytest.mark.unit

RESEND = "/admin/outbox-notification/action/resend"


@pytest.fixture()
def admin_client(client, session_factory, monkeypatch):
    monkeypatch.setattr(OutboxNotificationAdmin, "session_maker", session_factory)
    client.post("/admin/login", data={"username": config.admin_username, "password": config.admin_password})
    return client


@pytest.fixture()
def abandoned(db_session):
    now = datetime.now(UTC)
    row = OutboxNotification(channel="email", recipient="=1+1", payload={}, next_attempt_at=now, abandoned_at=now)
    db_session.add(row)
    db_session.commit()
    return row


def _resend(client, pk, site):
    return client.get(f"{RESEND}?pks={pk}", headers={"sec-fetch-site": site}, follow_redirects=False)


def test_resend_from_admin_page(admin_client, abandoned, db_session):
    assert _resend(admin_client, abandoned.id, "same-origin").status_code == 302

    db_session.refresh(abandoned)
    assert abandoned.abandoned_at is None
    assert db_session.query(AuditLog).one().source == "admin"


def test_resend_refuses_cross_site_request(admin_client, abandoned, db_session):
    assert _resend(admin_client, abandoned.id, "cross-site").status_code == 403
    assert admin_client.get(f"{RESEND}?pks={abandoned.id}").status_code == 403  # 沒帶標頭

    db_session.refresh(abandoned)
    assert abandoned.abandoned_at is not None


def test_resend_requires_login(client, abandoned, db_session):
    _resend(client, abandoned.id, "same-origin")

    db_session.refresh(abandoned)
    assert abandoned.abandoned_at is not None


def test_csv_export_neutralises_formulas(admin_client, abandoned):
    body = admin_client.get("/admin/outbox-notification/export/csv").text

    assert "'=1+1" in body
    assert ",=1+1" not in body


def test_csv_safe():
    assert [csv_safe(v) for v in ("=A1", "@x", "\tx", "-5", "+1.5", "abc", "")] == [
        "'=A1", "'@x", "'\tx", "-5", "+1.5", "abc", "",
    ]  # fmt: skip


def test_every_admin_view_uses_safe_export():
    from sqladmin import ModelView

    import app.main  # noqa: F401  # 匯入後所有 ModelView 都已定義

    assert [v for v in ModelView.__subclasses__() if v is not SafeExportView] == []
