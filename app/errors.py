"""业务错误。统一映射成 {"code": ..., "message": ..., "detail": ...} 的 JSON。"""
from __future__ import annotations

from typing import Any


class BusinessError(Exception):
    status_code = 400
    code = "BUSINESS_ERROR"

    def __init__(self, message: str, *, detail: Any = None, status_code: int | None = None):
        super().__init__(message)
        self.message = message
        self.detail = detail
        if status_code is not None:
            self.status_code = status_code

    def payload(self) -> dict:
        body: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.detail is not None:
            body["detail"] = self.detail
        return body


class NotFound(BusinessError):
    status_code = 404
    code = "NOT_FOUND"


class ValidationFailed(BusinessError):
    status_code = 422
    code = "VALIDATION_FAILED"


class ReviewRequired(BusinessError):
    status_code = 409
    code = "REVIEW_REQUIRED"


class UndoWindowExpired(BusinessError):
    status_code = 409
    code = "UNDO_WINDOW_EXPIRED"


class AlreadyUndone(BusinessError):
    status_code = 409
    code = "ALREADY_UNDONE"


class NothingToUndo(BusinessError):
    status_code = 409
    code = "NOTHING_TO_UNDO"


class NothingToRetry(BusinessError):
    status_code = 409
    code = "NOTHING_TO_RETRY"


class WritebackBusy(BusinessError):
    status_code = 409
    code = "WRITEBACK_IN_PROGRESS"


class PreviewAlreadyUndone(BusinessError):
    """撤销过的预览不能再写回：要重新生成预览（否则会对着已软删的对象重放）。"""

    status_code = 409
    code = "PREVIEW_ALREADY_UNDONE"


class CrmUnavailable(BusinessError):
    status_code = 502
    code = "CRM_UNAVAILABLE"
