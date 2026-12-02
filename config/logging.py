"""日志配置模块

统一配置 loguru 日志格式、多通道输出（终端 / 应用文件 / 审计专线）、
自动 trace_id 注入、异步非阻塞写盘（enqueue=True）与优雅停机刷盘回收。
"""

from __future__ import annotations

from pathlib import Path
import sys

from loguru import logger

from agent.budget import get_current_trace_id

_AUDIT_PREFIXES = ("SQL_AUDIT |", "TRACE_SUMMARY |", "INTENT_ROUTE |")


def _inject_trace_context(record: dict) -> None:
    """自动将当前请求上下文的 trace_id 注入到每条日志的 extra 字段中。"""
    current_tid = get_current_trace_id()
    if current_tid:
        record["extra"]["trace_id"] = current_tid
    elif not record["extra"].get("trace_id"):
        record["extra"]["trace_id"] = "-"


def _is_audit_record(record: dict) -> bool:
    """筛选业务审计与全链路汇总日志，路由至审计专线文件。"""
    if record["extra"].get("audit") is True:
        return True
    msg = record.get("message") or ""
    return any(msg.startswith(prefix) for prefix in _AUDIT_PREFIXES)


def setup_logging(
    level: str = "INFO",
    *,
    log_to_file: bool = True,
    log_dir: str | Path = "logs",
    log_rotation: str = "00:00",
    log_retention: str = "30 days",
    audit_retention: str = "90 days",
    log_compression: str = "zip",
    log_json: bool = False,
) -> None:
    """配置全局日志与异步落盘通道。"""
    logger.remove()
    logger.configure(
        extra={"trace_id": "-"},
        patcher=_inject_trace_context,
    )

    console_format = (
        "<green>{time:HH:mm:ss}</green> | "
        "<level>{level: <8}</level> | "
        "<magenta>{extra[trace_id]}</magenta> | "
        "<cyan>{name}</cyan>:<cyan>{function}</cyan> - "
        "<level>{message}</level>"
    )
    logger.add(
        sys.stderr,
        level=level,
        format=console_format,
        serialize=log_json,
        diagnose=False,
    )

    if log_to_file:
        target_dir = Path(log_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        file_format = (
            "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | "
            "{extra[trace_id]} | {name}:{function}:{line} - {message}"
        )
        # 应用运行日志（全量 INFO+，异步线程安全写盘，diagnose=False 防敏感变量泄漏）
        logger.add(
            str(target_dir / "app_{time:YYYY-MM-DD}.log"),
            level=level,
            format=file_format,
            rotation=log_rotation,
            retention=log_retention,
            compression=log_compression,
            enqueue=True,
            backtrace=True,
            diagnose=False,
            serialize=log_json,
            encoding="utf-8",
        )
        # 审计专线日志（SQL_AUDIT / TRACE_SUMMARY / INTENT_ROUTE，独立长周期保留）
        logger.add(
            str(target_dir / "audit_{time:YYYY-MM-DD}.log"),
            level="INFO",
            format=file_format,
            filter=_is_audit_record,
            rotation=log_rotation,
            retention=audit_retention,
            compression=log_compression,
            enqueue=True,
            backtrace=False,
            diagnose=False,
            serialize=log_json,
            encoding="utf-8",
        )


def shutdown_logging() -> None:
    """优雅停机：等待后台异步日志队列刷盘完成并释放所有句柄与工作线程。"""
    try:
        logger.complete()
    finally:
        logger.remove()
