"""应用装配。"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.api import crm, sai
from app.config import get_settings
from app.db import create_all
from app.errors import BusinessError


@asynccontextmanager
async def lifespan(_app: FastAPI):
    settings = get_settings()
    # 演示/测试环境自动建表；生产用 alembic upgrade head
    if settings.database_url:
        create_all()
    yield


def create_app() -> FastAPI:
    app = FastAPI(title="会员空间平台 · 纪要写回服务", version="1.0.0", lifespan=lifespan)
    app.include_router(sai.router)
    app.include_router(crm.router)

    @app.exception_handler(BusinessError)
    async def _business_error(_request: Request, exc: BusinessError):
        return JSONResponse(status_code=exc.status_code, content=exc.payload())

    @app.get("/healthz")
    def healthz():
        return {"status": "ok", "service": "sai-minutes-writeback"}

    return app


app = create_app()
