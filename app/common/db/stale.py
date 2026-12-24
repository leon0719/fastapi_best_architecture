"""舊畫面覆寫防護:更新請求帶著畫面載入時的 updated_at,資料在那之後被改過就拒絕。"""

from datetime import UTC, datetime

from app.common.exceptions import ConflictException, ErrorCode


def _comparable(value: datetime) -> datetime:
    # 只比到毫秒:JavaScript 的 Date 沒有微秒,前端轉過一次就會少掉。SQLite(測試)讀出來沒有時區,視為 UTC。
    value = value if value.tzinfo else value.replace(tzinfo=UTC)
    return value.replace(microsecond=value.microsecond // 1000 * 1000)


def ensure_not_stale(updated_at: datetime, expected: datetime | None) -> None:
    """expected 是 None 就不檢查。呼叫前要先鎖住該列(with_for_update),否則兩個同時的更新都會通過。"""
    if expected is not None and _comparable(updated_at) != _comparable(expected):
        raise ConflictException(
            "This record was changed after you loaded it. Reload and try again.", reason=ErrorCode.STALE_UPDATE
        )
