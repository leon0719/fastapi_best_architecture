"""FastAPI Admin configuration using SQLAdmin."""

import csv
import io
import secrets
from typing import Any

from sqladmin import Admin, ModelView
from sqladmin.authentication import AuthenticationBackend
from sqladmin.helpers import secure_filename
from starlette.requests import Request
from starlette.responses import StreamingResponse

from app.common.core.config import config

# 試算表把這些字元開頭的儲存格當公式執行
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def csv_safe(value: str) -> str:
    """公式開頭的字串前面加單引號,試算表就當文字顯示。數字(含負數)照原樣,否則會變成文字。"""
    if not value.startswith(_FORMULA_PREFIXES):
        return value
    try:
        float(value)
    except ValueError:
        return "'" + value
    return value


def from_admin_page(request: Request) -> bool:
    """sqladmin 的自訂動作是 GET:外站的連結或圖片也能帶著後台 cookie 觸發(CSRF)。

    只接受瀏覽器標示為 same-origin(後台頁面的按鈕)或 none(直接貼網址)的請求,其他與沒帶標頭的一律拒絕。
    每個 @action 都要先檢查這個。
    """
    return request.headers.get("sec-fetch-site") in ("same-origin", "none")


class SafeExportView(ModelView):
    """所有後台 view 的基底:CSV 匯出的儲存格都經過 csv_safe(sqladmin 原樣輸出,有公式注入風險)。"""

    async def export_data(
        self, data: list[Any], export_type: str = "csv", request: Request | None = None
    ) -> StreamingResponse:
        if export_type != "csv":
            return await super().export_data(data, export_type, request)
        names = self.get_export_columns()
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(names)
        for row in data:
            writer.writerow([csv_safe(str(await self.get_prop_value(row, name))) for name in names])
        filename = secure_filename(self.get_export_name(export_type="csv"))
        return StreamingResponse(
            iter([buf.getvalue()]),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment;filename={filename}"},
        )


class AdminAuth(AuthenticationBackend):
    """Simple authentication backend for admin panel."""

    async def login(self, request: Request) -> bool:
        """Handle login request."""
        form = await request.form()
        username = form.get("username")
        password = form.get("password")

        # 帳密未設定時一律拒絕。少了這道,admin_username/admin_password 的預設值
        # 空字串會讓「送出空白表單」== 設定值而通過驗證(無密碼登入後台)。
        if not config.admin_username or not config.admin_password:
            return False

        # compare_digest 避免以字元比對耗時反推帳密;str 型別檢查是因為
        # form.get() 對檔案欄位會回傳 UploadFile,對缺欄位回傳 None。
        if not isinstance(username, str) or not isinstance(password, str):
            return False

        user_ok = secrets.compare_digest(username, config.admin_username)
        pass_ok = secrets.compare_digest(password, config.admin_password)
        if user_ok and pass_ok:
            request.session.update({"token": "authenticated"})
            return True
        return False

    async def logout(self, request: Request) -> bool:
        """Handle logout request."""
        request.session.clear()
        return True

    async def authenticate(self, request: Request) -> bool:
        """Check if user is authenticated."""
        token = request.session.get("token")
        return token == "authenticated"


def setup_admin(app, engine):
    """Initialize and configure SQLAdmin."""
    authentication_backend = AdminAuth(secret_key=config.admin_secret_key)

    admin = Admin(
        app,
        engine,
        title=f"{config.app_name} - Admin Panel",
        authentication_backend=authentication_backend,
    )

    return admin
