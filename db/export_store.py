"""会话级 CSV 导出存储与分页预览工具

所有导出的 CSV 数据均在写入前已完成 RBAC 校验与敏感字段脱敏，
并按 session_id 隔离存放；读取与下载前强制校验会话归属权与文件名合法性。
"""

from __future__ import annotations

import math
from pathlib import Path
import re
from typing import Any
import uuid

import pandas as pd

from agent.contracts import CsvExportMeta
from config.settings import get_settings

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _validate_safe_id(value: str, label: str) -> str:
    cleaned = (value or "").strip()
    if not _SAFE_ID_RE.match(cleaned):
        raise ValueError(f"非法的 {label}: {value!r}")
    return cleaned


def _resolve_export_dir(session_id: str, export_root: Path | None = None) -> Path:
    safe_sid = _validate_safe_id(session_id, "session_id")
    root = export_root if export_root is not None else (Path(get_settings().sessions_dir) / "exports")
    return (root / safe_sid).resolve()


def save_export_csv(
    session_id: str,
    df: pd.DataFrame,
    is_capped: bool = False,
    export_root: Path | None = None,
) -> dict[str, Any]:
    """将脱敏后的 DataFrame 写入会话导出目录并返回 CsvExportMeta 字典。"""
    export_dir = _resolve_export_dir(session_id, export_root=export_root)
    export_dir.mkdir(parents=True, exist_ok=True)

    file_id = uuid.uuid4().hex[:12]
    target = (export_dir / f"{file_id}.csv").resolve()
    if target.parent != export_dir:
        raise ValueError("非法的导出文件路径")

    df.to_csv(target, index=False, encoding="utf-8-sig")
    meta = CsvExportMeta(
        file_id=file_id,
        row_count=len(df),
        columns=[str(c) for c in df.columns],
        is_capped=is_capped,
    )
    return meta.model_dump()


def get_export_csv_path(
    session_id: str,
    file_id: str,
    export_root: Path | None = None,
) -> Path | None:
    """校验路径安全性并返回 CSV 文件路径，不存在时返回 None。"""
    export_dir = _resolve_export_dir(session_id, export_root=export_root)
    safe_fid = _validate_safe_id(file_id, "file_id")
    target = (export_dir / f"{safe_fid}.csv").resolve()
    if target.parent != export_dir:
        raise ValueError("非法的文件路径")
    if not target.is_file():
        return None
    return target


def read_export_csv_page(
    session_id: str,
    file_id: str,
    page: int = 1,
    page_size: int = 20,
    export_root: Path | None = None,
) -> dict[str, Any] | None:
    """分页读取已导出的 CSV 文件用于前端在线查看更多。"""
    target = get_export_csv_path(session_id, file_id, export_root=export_root)
    if target is None:
        return None

    df = pd.read_csv(target, encoding="utf-8-sig")
    total_rows = len(df)
    safe_size = max(1, min(int(page_size), 100))
    total_pages = max(1, math.ceil(total_rows / safe_size))
    safe_page = max(1, min(int(page), total_pages))

    start = (safe_page - 1) * safe_size
    end = start + safe_size
    page_df = df.iloc[start:end]
    from db.executor import df_to_json_records

    records = df_to_json_records(page_df)

    return {
        "file_id": file_id,
        "columns": [str(c) for c in df.columns],
        "rows": records,
        "total_rows": total_rows,
        "page": safe_page,
        "page_size": safe_size,
        "total_pages": total_pages,
    }
