"""通知:先寫 outbox(跟業務資料同一交易),由排程送出、失敗重送、超過次數放棄。

    NotificationService(db).enqueue_email(["a@x.com"], "主旨", "內文")
    db.commit()   # 呼叫端的 commit;資料 rollback 通知也不會送

不要在請求裡直接呼叫 mailer / LINE:第三方慢或掛掉會拖垮請求,失敗也沒有重送。
"""

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from loguru import logger
from sqlalchemy import ColumnElement, delete, or_, select, update
from sqlalchemy.orm import Session

from app.audit.models import AuditSource
from app.audit.services import record_audit, snapshot
from app.common.core.config import config
from app.common.exceptions import (
    BadRequestException,
    ConflictException,
    ErrorCode,
    ExternalAPIException,
    NotFoundException,
    UnauthorizedException,
)
from app.notifications.external_services import LineMessagingClient, SmtpMailer
from app.notifications.models import Channel, OutboxNotification
from app.notifications.utils import subject_for_env, verify_line_signature

_MAX_BACKOFF = timedelta(hours=6)
# 占用期限:期間內別的 worker 不會寄;寄到一半當機,過期後重試。要大於單次寄送最久可能花的時間
_LEASE = timedelta(minutes=5)


class Mailer(Protocol):
    def send(self, to: list[str], subject: str, body: str) -> None: ...


class LinePusher(Protocol):
    def push(self, to: str, messages: list[dict], retry_key: str) -> None: ...


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class _Claimed:
    """占用到的通知。commit 後不再碰 ORM 物件,否則會重新開交易握住連線。"""

    id: int
    channel: str
    payload: dict[str, Any]
    retry_count: int
    lease_until: datetime


class NotificationService:
    def __init__(
        self,
        db: Session,
        mailer: Mailer | None = None,
        line: LinePusher | None = None,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.db = db
        self.mailer = mailer
        self.line = line
        self.now = now

    def enqueue_email(self, to: list[str], subject: str, body: str) -> OutboxNotification:
        """加入 session,不 commit。標題在入列時就決定([DEV] 前綴),重送時不會變。"""
        payload = {"to": to, "subject": subject_for_env(subject, config.is_prod), "body": body}
        return self._enqueue(Channel.EMAIL, ", ".join(to), payload)

    def enqueue_line(self, to: str, text: str) -> OutboxNotification:
        """to 是 LINE userId / groupId。retry_key 入列時產生,重送沿用,LINE 端去重。"""
        payload = {"to": to, "messages": [{"type": "text", "text": text}], "retry_key": str(uuid.uuid4())}
        return self._enqueue(Channel.LINE, to, payload)

    def _enqueue(self, channel: Channel, recipient: str, payload: dict[str, Any]) -> OutboxNotification:
        row = OutboxNotification(
            channel=channel, recipient=recipient[:500], payload=payload, next_attempt_at=self.now()
        )
        self.db.add(row)
        logger.info(f"[Service] Notification enqueued - channel: {channel}")
        return row

    def dispatch_pending(self, limit: int = 50) -> dict[str, int]:
        """送出到期的待送通知(排程呼叫)。逐筆占用 → commit → 寄 → 記結果:寄送時不握交易與連線。"""
        counts = {"sent": 0, "failed": 0, "abandoned": 0}
        for _ in range(limit):
            row = self._claim()
            if row is None:
                break
            counts[self._attempt(row)] += 1
        if any(counts.values()):
            logger.info(f"[Service] Outbox dispatched - {counts}")
        return counts

    def _claim(self) -> _Claimed | None:
        """占用一筆到期的通知(FOR UPDATE SKIP LOCKED + 往後推 next_attempt_at),多 worker 不會重複送。"""
        now = self.now()
        try:
            row = self.db.scalar(
                select(OutboxNotification)
                .where(
                    OutboxNotification.sent_at.is_(None),
                    OutboxNotification.abandoned_at.is_(None),
                    OutboxNotification.next_attempt_at <= now,
                )
                .order_by(OutboxNotification.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            claimed = None
            if row is not None:
                row.next_attempt_at = now + _LEASE
                claimed = _Claimed(row.id, row.channel, row.payload, row.retry_count, row.next_attempt_at)
            self.db.commit()
        except Exception:
            self.db.rollback()
            logger.exception("[Service] Failed to claim outbox notification")
            raise
        return claimed

    def purge_finished(self, days: int) -> int:
        """刪掉已送出或已放棄、且超過保留天數的列(排程呼叫);待送的永遠不刪。days <= 0 = 永久保存。"""
        if days <= 0:
            return 0
        cutoff = self.now() - timedelta(days=days)
        try:
            result = self.db.execute(
                delete(OutboxNotification).where(
                    or_(OutboxNotification.sent_at < cutoff, OutboxNotification.abandoned_at < cutoff)
                )
            )
            self.db.commit()
        except Exception:
            self.db.rollback()
            logger.exception(f"[Service] Failed to purge outbox - retention_days: {days}")
            raise
        deleted = int(getattr(result, "rowcount", 0) or 0)
        logger.info(f"[Service] Purged finished outbox rows - total: {deleted}, retention_days: {days}")
        return deleted

    def resend(
        self, notification_id: int, *, actor: str, source: AuditSource = AuditSource.API, ip: str | None = None
    ) -> None:
        """把已放棄的通知排回待送(重試次數歸零),由排程寄出;稽核與變更同一個交易。"""
        try:
            # 列鎖擋連點兩下:後到的等前一個 commit 完,讀到的已不是放棄狀態
            row = self.db.get(OutboxNotification, notification_id, with_for_update=True, populate_existing=True)
            if row is None:
                raise NotFoundException("找不到這則通知")
            if row.abandoned_at is None:
                raise ConflictException("只有已放棄的通知可以重新寄送")
            before = snapshot(row)
            row.retry_count, row.abandoned_at, row.last_error = 0, None, None
            row.next_attempt_at = self.now()
            record_audit(
                self.db,
                action="resend",
                target_type="OutboxNotification",
                target_id=row.id,
                before=before,
                after=snapshot(row),
                actor=actor,
                source=source,
                ip=ip,
            )
            self.db.commit()
        except Exception:
            self.db.rollback()
            logger.warning(f"[Service] Notification resend rejected or failed - id: {notification_id}")
            raise
        logger.info(f"[Service] Notification requeued - id: {notification_id}, actor: {actor}")

    def _attempt(self, claimed: _Claimed) -> str:
        try:
            self._send(claimed.channel, claimed.payload)
        except ExternalAPIException as e:
            return self._record_failure(claimed, e.message[:1000])
        except Exception as e:  # noqa: BLE001  # 背景寄送:一筆壞資料要記成失敗,不能擋住後面所有通知
            logger.exception(f"[Service] Notification send crashed - id: {claimed.id}")
            return self._record_failure(claimed, type(e).__name__)
        # 已經寄出是事實:就算占用過期也要記,不加 owned 條件
        self._record(claimed.id, sent_at=self.now())
        return "sent"

    def _record_failure(self, claimed: _Claimed, error: str) -> str:
        retry_count = claimed.retry_count + 1
        context = f"id: {claimed.id}, channel: {claimed.channel}, retry_count: {retry_count}"
        # 寄超過占用期限時別的 worker 可能已接手:仍是自己的占用才寫,不蓋掉對方的結果
        owned = (
            OutboxNotification.sent_at.is_(None),
            OutboxNotification.abandoned_at.is_(None),
            OutboxNotification.next_attempt_at == claimed.lease_until,
        )
        values: dict[str, Any] = {"retry_count": retry_count, "last_error": error}
        if retry_count >= config.notification_max_retries:
            if self._record(claimed.id, *owned, abandoned_at=self.now(), **values):
                logger.error(f"[Service] Notification abandoned - {context}")
            return "abandoned"
        backoff = timedelta(seconds=config.notification_retry_interval_seconds * 2 ** (retry_count - 1))
        self._record(claimed.id, *owned, next_attempt_at=self.now() + min(backoff, _MAX_BACKOFF), **values)
        logger.warning(f"[Service] Notification failed, will retry - {context}")
        return "failed"

    def _record(self, notification_id: int, *conditions: ColumnElement[bool], **values: Any) -> bool:
        """寫寄送結果;回傳有沒有更新到。"""
        stmt = update(OutboxNotification).where(OutboxNotification.id == notification_id, *conditions).values(**values)
        try:
            updated = self.db.scalar(stmt.returning(OutboxNotification.id)) is not None
            self.db.commit()
        except Exception:
            self.db.rollback()
            logger.exception(f"[Service] Failed to record notification result - id: {notification_id}")
            raise
        return updated

    def _send(self, channel: str, payload: dict[str, Any]) -> None:
        if channel == Channel.EMAIL:
            (self.mailer or get_mailer()).send(payload["to"], payload["subject"], payload["body"])
        elif channel == Channel.LINE:
            (self.line or get_line_client()).push(payload["to"], payload["messages"], payload["retry_key"])
        else:
            raise ExternalAPIException(f"未知的通知管道: {channel}")


def get_mailer() -> SmtpMailer:
    return SmtpMailer(
        config.smtp_host, config.smtp_port, config.smtp_username, config.smtp_password, config.smtp_from_email
    )


def get_line_client() -> LineMessagingClient:
    return LineMessagingClient(config.line_channel_access_token)


class LineWebhookService:
    """LINE inbound webhook:驗簽後交給 handle_event。"""

    def __init__(self, channel_secret: str) -> None:
        self.channel_secret = channel_secret

    def handle(self, body: bytes, signature: str | None) -> int:
        """驗證 X-Line-Signature(HMAC-SHA256),回傳處理的事件數。簽章不符 → 401。"""
        if not verify_line_signature(body, signature, self.channel_secret):
            logger.warning(
                f"[Service] LINE webhook rejected - reason: invalid signature, secret_configured: "
                f"{bool(self.channel_secret)}"
            )
            raise UnauthorizedException("Invalid LINE signature", reason=ErrorCode.INVALID_SIGNATURE)
        try:
            events = json.loads(body).get("events", [])
        except (ValueError, AttributeError) as e:
            logger.warning("[Service] LINE webhook rejected - reason: malformed body")
            raise BadRequestException("Malformed LINE webhook body") from e
        for event in events:
            self.handle_event(event)
        logger.info(f"[Service] LINE webhook handled - events: {len(events)}")
        return len(events)

    def handle_event(self, event: dict[str, Any]) -> None:
        """依事件類型處理(message / follow / unfollow / postback …)。模板只記錄類型;專案在這裡接業務邏輯。

        不要記錄訊息內容或 userId 以外的個資。LINE 會重送 webhook(deliveryContext.isRedelivery),
        有副作用的處理要以 webhookEventId 去重。
        """
        logger.info(f"[Service] LINE event received - type: {event.get('type')}")
