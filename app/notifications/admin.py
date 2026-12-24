"""Admin view for outbox notifications:查寄送狀態、重新寄送已放棄的;不可新增或修改。"""

from typing import cast

from sqladmin import Flash, action
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response

from app.audit.admin import ADMIN_ACTOR
from app.audit.models import AuditSource
from app.common.core.admin import SafeExportView, from_admin_page
from app.common.core.request_context import client_ip
from app.common.exceptions import AppException
from app.notifications.models import OutboxNotification
from app.notifications.services import NotificationService


class OutboxNotificationAdmin(SafeExportView, model=OutboxNotification):
    name = "Notification"
    name_plural = "Notifications"
    icon = "fa-solid fa-paper-plane"

    column_list = [
        OutboxNotification.id,
        OutboxNotification.channel,
        OutboxNotification.recipient,
        OutboxNotification.retry_count,
        OutboxNotification.sent_at,
        OutboxNotification.abandoned_at,
        OutboxNotification.created_at,
    ]
    column_details_list = [*column_list, OutboxNotification.last_error, OutboxNotification.next_attempt_at]
    column_searchable_list = [OutboxNotification.recipient]
    column_default_sort = [(OutboxNotification.id, True)]

    can_create = False
    can_edit = False
    can_delete = True
    can_view_details = True

    @action(name="resend", label="重新寄送", confirmation_message="確定要重新寄送選取的通知嗎?只有已放棄的會重寄。")
    async def resend(self, request: Request) -> Response:
        if not from_admin_page(request):
            return PlainTextResponse("不接受這個來源的請求", status_code=403)
        ip = client_ip(request)
        done = 0
        for pk in request.query_params.get("pks", "").split(","):
            if not pk.isdecimal():
                continue
            try:
                await run_in_threadpool(self._resend, int(pk), ip)
            except AppException as e:
                Flash.error(request, f"#{pk}:{e.message}")
                continue
            done += 1
        if done:
            Flash.success(request, f"已重新排入 {done} 則,由排程寄出")
        return RedirectResponse(str(request.url_for("admin:list", identity=self.identity)), status_code=302)

    def _resend(self, notification_id: int, ip: str | None) -> None:
        with cast("sessionmaker[Session]", self.session_maker)() as db:
            NotificationService(db).resend(notification_id, actor=ADMIN_ACTOR, source=AuditSource.ADMIN, ip=ip)
