"""FastAPI 后端入口

负责应用装配、生命周期管理、中间件注册、路由挂载与健康检查。
"""

from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from loguru import logger

from agent.tracing import configure_trace_exporter, shutdown_tracing
from config.logging import setup_logging, shutdown_logging
from config.settings import get_settings
from db.engine import engine
from db.permission_init import ensure_permission_schema_and_seed
from db.session_store import session_store
from routers.auth import router as auth_router
from routers.chat import router as chat_router
from routers.sessions import router as sessions_router

_settings = get_settings()
setup_logging(
    level=_settings.log_level,
    log_to_file=_settings.log_to_file,
    log_dir=_settings.log_dir,
    log_rotation=_settings.log_rotation,
    log_retention=_settings.log_retention,
    audit_retention=_settings.audit_retention,
    log_compression=_settings.log_compression,
    log_json=_settings.log_json,
)
configure_trace_exporter(
    log_dir=_settings.log_dir,
    enabled=_settings.log_to_file,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """管理应用启动与优雅停机资源释放。"""
    ensure_permission_schema_and_seed()
    logger.info("Text-to-SQL Agent API 启动完成")
    try:
        yield
    finally:
        await session_store.aclose()
        engine.dispose()
        logger.info("Text-to-SQL Agent API 已关闭，数据库连接池与异步 Redis 客户端已释放")
        shutdown_tracing()
        shutdown_logging()


app = FastAPI(title="Text-to-SQL Agent API", version="2.0.0", lifespan=lifespan)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    logger.error(f"参数验证失败: {exc.errors()}")
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={"detail": exc.errors(), "body": exc.body},
    )


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router)
app.include_router(sessions_router)
app.include_router(chat_router)


@app.get("/health")
async def health_check():
    """健康检查接口"""
    return {"status": "ok"}


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
