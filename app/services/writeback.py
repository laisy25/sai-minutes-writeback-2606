"""写回执行器。

一条链路：闸门 → 预览 → 逐项写 CRM（能批量就一次）→ 逐项落日志 → 汇总状态。
每一步都先 commit 再打下一次 CRM 调用，所以：
- 某项失败时，前面已成功的项已经落库，不会回滚；
- 进程在中间挂掉，重进同一 preview_id 会从没有成功日志的条目继续（断点续写），
  已有成功日志的条目不会再写一次；
- 同一 preview_id 的执行段套了一层 PostgreSQL advisory lock：并发重复提交直接
  409 WRITEBACK_IN_PROGRESS，不会把同一组条目再写一遍。
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import clock
from app.config import get_settings
from app.errors import (
    BusinessError,
    NotFound,
    NothingToRetry,
    PreviewAlreadyUndone,
    ValidationFailed,
    WritebackBusy,
)
from app.models import SaiMinutesPreview, SaiMinutesTask, SaiWritebackLog, SaiWritebackRun
from app.services import review
from app.services.crm_client import CrmCall, CrmWriteClient
from app.services.preview import get_preview, get_task, normalize_excluded, normalize_items

FINAL_RUN_STATUSES = {"written_back", "partially_written", "undone", "undone_with_conflicts"}
# 撤销是终态：同一 preview_id 不能再写回，要重新生成预览
UNDONE_STATUSES = {"undone", "undone_with_conflicts"}
TARGET_TYPES = {
    "create_visit": "visit",
    "update_requirement": "requirement",
    "create_task": "task",
    "update_contact_role": "contact",
}


def target_type(operation: str) -> str:
    return TARGET_TYPES.get(operation, "unknown")


def latest_logs(session: Session, run_id: str) -> tuple[list[SaiWritebackLog], dict[str, SaiWritebackLog]]:
    rows = list(
        session.scalars(
            select(SaiWritebackLog)
            .where(SaiWritebackLog.run_id == run_id)
            .order_by(SaiWritebackLog.item_index, SaiWritebackLog.attempt)
        )
    )
    latest: dict[str, SaiWritebackLog] = {}
    for row in rows:
        # 后出现的 attempt 覆盖前一次：重试成功后该项最终状态就是 succeeded
        latest[row.item_key] = row
    return rows, latest


def build_body(session: Session, run: SaiWritebackRun, task: SaiMinutesTask) -> dict:
    """响应体只从库里读，重放与首次的结果因此天然一致。"""
    settings = get_settings()
    _, latest = latest_logs(session, run.id)
    ordered = sorted(latest.values(), key=lambda r: r.item_index)
    written = [
        {
            "item_key": log.item_key,
            "operation": log.operation,
            "target_type": log.target_type,
            "target_id": log.target_id,
            "version": (log.after or {}).get("version"),
        }
        for log in ordered
        if log.status == "succeeded"
    ]
    failed = [
        {
            "item_key": log.item_key,
            "operation": log.operation,
            "code": log.error_code,
            "message": log.error_message,
        }
        for log in ordered
        if log.status == "failed"
    ]
    excluded = [log.item_key for log in ordered if log.status == "excluded"]
    return {
        "preview_id": run.preview_id,
        "run_id": run.id,
        "task_id": run.task_id,
        "visit_id": run.visit_id,
        "status": run.status,
        "task_status": task.status,
        "crm_mode": run.batch_mode,
        "attempts": run.attempts,
        "written": written,
        "failed": failed,
        "excluded": excluded,
        "counts": {
            "written": len(written),
            "failed": len(failed),
            "excluded": len(excluded),
            "total": run.total_items,
        },
        "completed_at": clock.iso(run.completed_at),
        "undo_deadline": clock.iso(run.undo_deadline),
        "undo_window_hours": settings.undo_window_hours,
    }


def _call_for(item: dict, *, preview_id: str, actor: str, org_id: str, site_id: str) -> CrmCall:
    return CrmCall(
        item_key=item["item_key"],
        operation=item["operation"],
        payload=item.get("payload") or {},
        target_id=item.get("target_id"),
        # 去重键跨重试稳定：同一 preview 的同一待办永远只建一条
        dedupe_key=item.get("dedupe_key") or f"sai:{preview_id}:{item['item_key']}",
        actor_id=actor,
        org_id=org_id,
        site_id=site_id,
    )


def _new_log(run: SaiWritebackRun, item: dict, attempt: int) -> SaiWritebackLog:
    return SaiWritebackLog(
        run_id=run.id,
        preview_id=run.preview_id,
        task_id=run.task_id,
        item_key=item["item_key"],
        item_index=item["item_index"],
        operation=item["operation"],
        target_type=target_type(item["operation"]),
        target_id=item.get("target_id"),
        before=item.get("before"),
        status="pending",
        attempt=attempt,
        created_by="system",
    )


def _record(session: Session, run: SaiWritebackRun, item: dict, result: dict, attempt: int) -> SaiWritebackLog:
    log = _new_log(run, item, attempt)
    if result.get("ok"):
        data = result.get("data") or {}
        log.status = "succeeded"
        log.target_id = data.get("id") or log.target_id
        log.after = {
            "version": data.get("version"),
            "fields": data.get("fields"),
            "deduped": data.get("deduped"),
        }
        log.created_object = item["operation"].startswith("create_")
    else:
        error = result.get("error") or {}
        log.status = "failed"
        log.error_code = str(error.get("code") or "CRM_ERROR")
        log.error_message = str(error.get("message") or "CRM 写失败")[:500]
    session.add(log)
    session.commit()
    return log


def _finalize(session: Session, run: SaiWritebackRun, task: SaiMinutesTask) -> dict:
    _, latest = latest_logs(session, run.id)
    written = [log for log in latest.values() if log.status == "succeeded"]
    failed = [log for log in latest.values() if log.status == "failed"]
    run.status = "written_back" if not failed else "partially_written"
    run.succeeded_items = len(written)
    run.failed_items = len(failed)
    run.completed_at = clock.now()
    run.undo_deadline = run.completed_at + timedelta(hours=get_settings().undo_window_hours)
    task.status = run.status
    task.preview_id = run.preview_id
    task.updated_at = clock.now()
    session.flush()
    body = build_body(session, run, task)
    run.response = body
    session.commit()
    return body


LOCK_NAMESPACE = "sai-writeback"


@contextmanager
def preview_execution_lock(session: Session, preview_id: str):
    """同一 preview_id 的执行互斥（PostgreSQL advisory lock）。

    只有唯一索引挡不住并发：两个请求同时进来，先到的那个先插入执行记录再调 CRM，
    后到的那个会看到 status=writing 的记录，被当成「上次进程崩了、继续写」，
    于是把同一组条目再写一遍（多建一条拜访、需求 version 多 bump 一次）。
    这层锁让后到的请求直接 409 WRITEBACK_IN_PROGRESS；它不碰业务表，也不阻塞读。

    锁挂在一条独立连接上：Session 每次 commit 都会把连接还给连接池，会话级 advisory lock
    会跟着连接漂走，挂在 Session 上既解不开也容易误伤。进程崩溃时连接断开、锁自动释放，
    所以「断点续写」仍然拿得到锁。
    """
    engine = session.get_bind()
    conn = engine.connect()
    params = {"ns": LOCK_NAMESPACE, "key": preview_id}
    try:
        acquired = conn.execute(
            text("select pg_try_advisory_lock(hashtext(:ns), hashtext(:key))"), params
        ).scalar()
        if not acquired:
            raise WritebackBusy("同一预览正在写回中，请稍后重试", detail={"preview_id": preview_id})
        try:
            yield
        finally:
            try:
                conn.execute(text("select pg_advisory_unlock(hashtext(:ns), hashtext(:key))"), params)
                conn.commit()
            except Exception:
                # 连接已经坏了：丢掉它，锁随连接关闭一起释放；不要盖住业务异常
                conn.invalidate()
    finally:
        conn.close()


def guard_writeback_allowed(run: SaiWritebackRun) -> None:
    """撤销之后同一 preview_id 不能再写回：需重新生成预览。

    撤销已经把本次新建的对象软删、把 update 回退到旧值，再「重放」只会返回一份
    早已失效的结果，所以这里直接 409，而不是假装成功。
    """
    if run.status in UNDONE_STATUSES:
        raise PreviewAlreadyUndone(
            "该预览已撤销，不能再次写回；请重新生成预览",
            detail={"preview_id": run.preview_id, "run_id": run.id, "status": run.status},
        )


def execute_writeback(
    session: Session,
    *,
    visit_id: str,
    task_id: str,
    preview_id: str,
    excluded_items: list | None,
    actor: str,
    client: CrmWriteClient | None = None,
) -> tuple[dict, bool]:
    """返回 (响应体, 是否为幂等重放)。"""
    task = get_task(session, visit_id, task_id)
    preview = get_preview(session, task.id, preview_id)
    review.ensure_approved(session, preview)

    items = normalize_items(preview)
    excluded = normalize_excluded(excluded_items, items)
    client = client or CrmWriteClient()

    with preview_execution_lock(session, preview.id):
        return _execute_locked(
            session,
            task=task,
            preview=preview,
            visit_id=visit_id,
            items=items,
            excluded=excluded,
            actor=actor,
            client=client,
        )


def _execute_locked(
    session: Session,
    *,
    task: SaiMinutesTask,
    preview: SaiMinutesPreview,
    visit_id: str,
    items: list[dict],
    excluded: list[str],
    actor: str,
    client: CrmWriteClient,
) -> tuple[dict, bool]:
    run = session.scalar(select(SaiWritebackRun).where(SaiWritebackRun.preview_id == preview.id))

    if run is not None:
        guard_writeback_allowed(run)
        if run.status in FINAL_RUN_STATUSES:
            # 同一 preview_id 重复提交：直接回放首次结果，不再碰 CRM
            return {**build_body(session, run, task), "replayed": True}, True

    if run is None:
        run = SaiWritebackRun(
            preview_id=preview.id,
            task_id=task.id,
            visit_id=visit_id,
            status="writing",
            attempts=1,
            total_items=len(items) - len(excluded),
            excluded_items=len(excluded),
            batch_mode=client.mode,
            created_by=actor,
        )
        session.add(run)
        try:
            session.commit()
        except IntegrityError:
            # 并发下另一个请求先落库：唯一索引把它挡住，这里按重放处理
            session.rollback()
            run = session.scalar(select(SaiWritebackRun).where(SaiWritebackRun.preview_id == preview.id))
            if run is None or run.status not in FINAL_RUN_STATUSES:
                raise WritebackBusy(
                    "同一预览正在写回中，请稍后重试",
                    detail={"preview_id": preview.id},
                ) from None
            guard_writeback_allowed(run)
            return {**build_body(session, run, task), "replayed": True}, True
    else:
        # 上次执行中断（进程挂了/CRM 超时）：续写没有成功日志的条目
        run.attempts += 1
        run.status = "writing"
        session.commit()

    attempt = run.attempts
    existing_rows, latest = latest_logs(session, run.id)

    if not existing_rows:
        # 取消勾选的条目也留痕：审计时能看出"预览有、写回没有"是有意为之
        for item in items:
            if item["item_key"] not in excluded:
                continue
            log = _new_log(run, item, attempt)
            log.status = "excluded"
            session.add(log)
        session.commit()
        done: set[str] = set()
    else:
        done = {key for key, log in latest.items() if log.status in {"succeeded", "excluded"}}

    pending = [item for item in items if item["item_key"] not in excluded and item["item_key"] not in done]
    calls = [_call_for(item, preview_id=preview.id, actor=actor, org_id=run.org_id, site_id=run.site_id)
             for item in pending]
    results = client.write(calls)
    for item, result in zip(pending, results):
        _record(session, run, item, result, attempt)

    body = _finalize(session, run, task)
    return body, False


def retry_failed_items(
    session: Session,
    *,
    visit_id: str,
    task_id: str,
    preview_id: str,
    item_keys: list[str],
    actor: str,
    client: CrmWriteClient | None = None,
) -> dict:
    task = get_task(session, visit_id, task_id)
    preview = get_preview(session, task.id, preview_id)
    review.ensure_approved(session, preview)

    run = session.scalar(select(SaiWritebackRun).where(SaiWritebackRun.preview_id == preview.id))
    if run is None:
        raise NotFound("该预览还没有写回记录", detail={"preview_id": preview_id})
    if run.status in {"undone", "undone_with_conflicts"}:
        raise BusinessError("已撤销的写回不能再重试", detail={"status": run.status}, status_code=409)

    items = {item["item_key"]: item for item in normalize_items(preview)}
    missing = [key for key in item_keys if key not in items]
    if missing:
        raise ValidationFailed("条目不在预览里", detail={"unknown": missing})

    _, latest = latest_logs(session, run.id)
    failed_keys = {key for key, log in latest.items() if log.status == "failed"}
    not_failed = [key for key in item_keys if key not in failed_keys]
    if not_failed:
        if not failed_keys:
            raise NothingToRetry("没有失败项可重试", detail={"status": run.status})
        raise ValidationFailed(
            "这些条目不是失败项", detail={"not_failed": not_failed, "failed_item_keys": sorted(failed_keys)}
        )

    run.attempts += 1
    attempt = run.attempts
    session.commit()

    pending = [items[key] for key in item_keys]
    client = client or CrmWriteClient()
    calls = [_call_for(item, preview_id=preview.id, actor=actor, org_id=run.org_id, site_id=run.site_id)
             for item in pending]
    results = client.write(calls)
    for item, result in zip(pending, results):
        _record(session, run, item, result, attempt)

    body = _finalize(session, run, task)
    return {**body, "retried": list(item_keys)}
