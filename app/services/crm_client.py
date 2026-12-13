"""CRM 写接口客户端：优先批量事务接口，没有就逐项提交。

两种传输只在这层分叉，写回执行器的逻辑一份：
- InProcessCrmTransport：进程内直连同一份桩实现（本单默认，测试与单机演示用）
- HttpCrmTransport：真发 HTTP，指向 SAI_CRM_BASE_URL（对接真实 CRM 时只改环境变量）
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

import httpx

from app.config import get_settings
from app.db import get_session_factory
from app.errors import CrmUnavailable
from app.services import crm_stub

OP_PATHS = {
    "create_visit": ("POST", "/api/crm/visits"),
    "update_requirement": ("PATCH", "/api/crm/requirements/{target_id}"),
    "create_task": ("POST", "/api/crm/tasks"),
    "update_contact_role": ("PATCH", "/api/crm/contacts/{target_id}"),
}


@dataclass
class CrmCall:
    item_key: str
    operation: str
    payload: dict[str, Any] = field(default_factory=dict)
    target_id: str | None = None
    dedupe_key: str | None = None
    actor_id: str = "system"
    org_id: str = "org-demo"
    site_id: str = "site-demo"

    def as_item(self) -> dict:
        return asdict(self)


class CrmTransport(Protocol):
    supports_batch: bool

    def submit_batch(self, calls: list[CrmCall]) -> list[dict]: ...

    def submit_single(self, call: CrmCall) -> dict: ...


class InProcessCrmTransport:
    def __init__(self, session_factory=None, *, supports_batch: bool = True):
        self._session_factory = session_factory or get_session_factory()
        self.supports_batch = supports_batch

    def submit_batch(self, calls: list[CrmCall]) -> list[dict]:
        with self._session_factory() as session:
            out = crm_stub.handle_batch(session, [c.as_item() for c in calls])
        return out["results"]

    def submit_single(self, call: CrmCall) -> dict:
        with self._session_factory() as session:
            out = crm_stub.handle_single(session, call.as_item(), path=OP_PATHS[call.operation][1])
        return out["results"][0]


class HttpCrmTransport:
    def __init__(self, base_url: str, *, timeout: float = 10.0, supports_batch: bool = True):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.supports_batch = supports_batch

    def _request(self, method: str, path: str, body: dict) -> httpx.Response:
        try:
            with httpx.Client(base_url=self.base_url, timeout=self.timeout, trust_env=False) as client:
                return client.request(method, path, json=body)
        except httpx.HTTPError as exc:
            raise CrmUnavailable(f"CRM 不可达：{exc.__class__.__name__}") from exc

    def submit_batch(self, calls: list[CrmCall]) -> list[dict]:
        resp = self._request("POST", "/api/crm/batch", {"items": [c.as_item() for c in calls]})
        if resp.status_code >= 500:
            raise CrmUnavailable(f"CRM 批量接口 {resp.status_code}")
        return resp.json()["results"]

    def submit_single(self, call: CrmCall) -> dict:
        method, path = OP_PATHS[call.operation]
        body = {
            "item_key": call.item_key,
            "payload": call.payload,
            "dedupe_key": call.dedupe_key,
            "actor_id": call.actor_id,
            # 与进程内传输保持一致：租户列一起带过去
            "org_id": call.org_id,
            "site_id": call.site_id,
        }
        resp = self._request(method, path.format(target_id=call.target_id), body)
        if resp.status_code >= 500:
            raise CrmUnavailable(f"CRM 单项接口 {resp.status_code}")
        data = resp.json()
        if resp.status_code >= 400:
            return {"item_key": call.item_key, "ok": False,
                    "error": {"code": data.get("code", "CRM_ERROR"), "message": data.get("message", "")}}
        return {"item_key": call.item_key, "ok": True, "data": data}


def build_transport() -> CrmTransport:
    settings = get_settings()
    if settings.crm_base_url:
        return HttpCrmTransport(
            settings.crm_base_url,
            timeout=settings.crm_timeout_seconds,
            supports_batch=settings.crm_batch_enabled,
        )
    return InProcessCrmTransport(supports_batch=settings.crm_batch_enabled)


class CrmWriteClient:
    """把一组写操作交给 CRM：能批量就一次，否则逐项。"""

    def __init__(self, transport: CrmTransport | None = None):
        self.transport = transport or build_transport()

    @property
    def mode(self) -> str:
        return "batch" if self.transport.supports_batch else "single"

    def write(self, calls: list[CrmCall]) -> list[dict]:
        if not calls:
            return []
        if self.transport.supports_batch:
            results = self.transport.submit_batch(calls)
            by_key = {r.get("item_key"): r for r in results}
            # 桩一定会回每一项；缺项按失败处理，避免"静默成功"
            return [
                by_key.get(c.item_key)
                or {"item_key": c.item_key, "ok": False,
                    "error": {"code": "CRM_RESULT_MISSING", "message": "CRM 未返回该项结果"}}
                for c in calls
            ]
        return [self.transport.submit_single(c) for c in calls]
