"""受限 Python 计算沙箱模块

采用“AST 静态门禁 + 独立隔离子进程 (python -I) + 受限命名空间 + 硬超时强杀”
四层防御，专用于同比、环比、占比、多表关联等精确表格二次计算。
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from typing import Any

from pydantic import BaseModel, Field

ALLOWED_IMPORTS = frozenset({"pandas", "numpy", "math"})
FORBIDDEN_NAMES = frozenset(
    {
        "open",
        "eval",
        "exec",
        "compile",
        "__import__",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
        "dir",
        "breakpoint",
        "input",
        "exit",
        "quit",
        "help",
        "memoryview",
        "object",
        "type",
    }
)

_SANDBOX_RUNNER_SCRIPT = r"""
import json
import math
import sys
import numpy as np
import pandas as pd

SAFE_BUILTINS = {
    "len": len,
    "range": range,
    "sum": sum,
    "min": min,
    "max": max,
    "abs": abs,
    "round": round,
    "sorted": sorted,
    "enumerate": enumerate,
    "zip": zip,
    "list": list,
    "dict": dict,
    "set": set,
    "tuple": tuple,
    "int": int,
    "float": float,
    "str": str,
    "bool": bool,
    "isinstance": isinstance,
    "any": any,
    "all": all,
    "print": lambda *args, **kwargs: None,
}

def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    root = (name or "").split(".")[0]
    if root == "pandas":
        return pd
    if root == "numpy":
        return np
    if root == "math":
        return math
    raise ImportError(f"沙箱禁止导入模块: {name}")

SAFE_BUILTINS["__import__"] = _safe_import

def main():
    raw = sys.stdin.read()
    payload = json.loads(raw)
    datasets = payload.get("datasets") or {}
    code = payload.get("code") or ""
    max_rows = int(payload.get("max_rows") or 200)

    env_globals = {
        "__builtins__": SAFE_BUILTINS,
        "pd": pd,
        "np": np,
        "math": math,
    }
    for ds_id, rows in datasets.items():
        env_globals[ds_id] = pd.DataFrame(rows or [])

    try:
        exec(compile(code, "<sandbox>", "exec"), env_globals, env_globals)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return

    if "result_df" not in env_globals:
        print(json.dumps({"ok": False, "error": "计算代码未定义 result_df 变量，请将最终结果赋值给 result_df。"}, ensure_ascii=False))
        return

    res = env_globals["result_df"]
    if isinstance(res, pd.Series):
        res = res.reset_index()
    elif isinstance(res, (list, dict)):
        res = pd.DataFrame(res)
    elif not isinstance(res, pd.DataFrame):
        print(json.dumps({"ok": False, "error": f"result_df 必须为 DataFrame，当前为 {type(res).__name__}。"}, ensure_ascii=False))
        return

    total_rows = len(res)
    is_truncated = total_rows > max_rows
    trimmed = res.head(max_rows).copy()
    trimmed.columns = [str(c) for c in trimmed.columns]
    records = json.loads(trimmed.to_json(orient="records", date_format="iso"))
    print(
        json.dumps(
            {
                "ok": True,
                "columns": list(trimmed.columns),
                "rows": records,
                "row_count": total_rows,
                "is_truncated": is_truncated,
            },
            ensure_ascii=False,
        )
    )

if __name__ == "__main__":
    main()
"""


class SandboxResult(BaseModel):
    """沙箱执行结果"""

    ok: bool
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    is_truncated: bool = False
    error: str = ""
    error_type: str = ""  # syntax / security / timeout / runtime


def validate_sandbox_code(code: str) -> str | None:
    """AST 静态安全检查，通过返回 None，否则返回错误原因。"""
    text = (code or "").strip()
    if not text:
        return "Python 计算代码不能为空。"

    try:
        tree = ast.parse(text, mode="exec")
    except SyntaxError as exc:
        return f"SyntaxError: 第 {exc.lineno} 行语法错误: {exc.msg}"

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root not in ALLOWED_IMPORTS:
                    return f"安全拦截: 禁止导入模块 '{alias.name}'，仅允许 pandas / numpy / math。"
        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or "").split(".")[0]
            if mod not in ALLOWED_IMPORTS:
                return f"安全拦截: 禁止从模块 '{node.module}' 导入，仅允许 pandas / numpy / math。"
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                return f"安全拦截: 禁止访问内部/魔术属性 '{node.attr}'。"
        elif isinstance(node, ast.Name):
            if node.id in FORBIDDEN_NAMES or (node.id.startswith("__") and node.id.endswith("__")):
                return f"安全拦截: 禁止使用受限内置标识符 '{node.id}'。"

    return None


def run_sandbox_code(
    code: str,
    datasets: dict[str, list[dict[str, Any]]],
    timeout_seconds: float = 5.0,
    max_rows: int = 200,
) -> SandboxResult:
    """在独立受限子进程中执行 Python 数据分析代码。"""
    sec_err = validate_sandbox_code(code)
    if sec_err is not None:
        err_type = "syntax" if sec_err.startswith("SyntaxError:") else "security"
        return SandboxResult(ok=False, error=sec_err, error_type=err_type)

    clean_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
    }
    stdin_payload = json.dumps(
        {"datasets": datasets, "code": code, "max_rows": max_rows},
        ensure_ascii=False,
        default=str,
    )

    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", _SANDBOX_RUNNER_SCRIPT],
            input=stdin_payload,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            env=clean_env,
        )
    except subprocess.TimeoutExpired:
        return SandboxResult(
            ok=False,
            error=f"沙箱执行超时（超过 {timeout_seconds} 秒），已强行终止，请简化计算逻辑。",
            error_type="timeout",
        )
    except Exception as exc:
        return SandboxResult(
            ok=False,
            error=f"沙箱子进程启动失败: {exc}",
            error_type="runtime",
        )

    stdout = (proc.stdout or "").strip()
    if not stdout:
        stderr = (proc.stderr or "").strip()[:500]
        return SandboxResult(
            ok=False,
            error=f"沙箱无输出 (exit={proc.returncode}): {stderr or '未知错误'}",
            error_type="runtime",
        )

    if len(stdout) > 2 * 1024 * 1024:
        return SandboxResult(
            ok=False,
            error="沙箱输出体积超过 2MB 上限，请缩减结果规模。",
            error_type="runtime",
        )

    try:
        last_line = stdout.splitlines()[-1]
        data = json.loads(last_line)
    except Exception:
        return SandboxResult(
            ok=False,
            error=f"沙箱输出解析失败: {stdout[:300]}",
            error_type="runtime",
        )

    if not data.get("ok"):
        return SandboxResult(
            ok=False,
            error=str(data.get("error") or "沙箱执行失败"),
            error_type="runtime",
        )

    return SandboxResult(
        ok=True,
        columns=list(data.get("columns") or []),
        rows=list(data.get("rows") or []),
        row_count=int(data.get("row_count") or 0),
        is_truncated=bool(data.get("is_truncated", False)),
    )
