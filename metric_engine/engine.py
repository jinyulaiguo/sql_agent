"""指标计算引擎

按 DAG 拓扑序逐期计算 base / derived / operator 三类指标，
结果幂等写入统一纵表 metric_result（先删后写，支持滚动回刷）。
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime

from loguru import logger

from metric_engine.dag import topological_order
from metric_engine.loader import Metric, MetricRegistry

ALL = ""  # dept 维度值为空串表示全院

RESULT_DDL = """
CREATE TABLE IF NOT EXISTS metric_result (
    metric_code  TEXT NOT NULL,
    version      TEXT NOT NULL,
    grain        TEXT NOT NULL DEFAULT 'month',
    period       TEXT NOT NULL,
    dept         TEXT NOT NULL DEFAULT '',
    value        REAL,
    numerator    REAL,
    denominator  REAL,
    status       TEXT NOT NULL DEFAULT 'OK',
    batch_id     TEXT NOT NULL,
    computed_at  TEXT NOT NULL,
    PRIMARY KEY (metric_code, version, grain, period, dept)
)
"""

# 时间序列算子注册表：名称 -> (基期偏移月数, 计算函数)
def _pct_change(cur: float, base: float) -> float | None:
    if base == 0:
        return None
    return (cur - base) / base * 100


OPERATORS = {
    "yoy_pct": (12, _pct_change),  # 同比增幅
    "mom_pct": (1, _pct_change),   # 环比增幅
}


def shift_month(period: str, offset: int) -> str:
    """period 形如 'YYYY-MM'，返回向前 offset 个月的期间"""
    y, m = map(int, period.split("-"))
    total = y * 12 + (m - 1) - offset
    return f"{total // 12:04d}-{total % 12 + 1:02d}"


class MetricEngine:
    def __init__(
        self,
        registry: MetricRegistry,
        source_conn: sqlite3.Connection,
        result_conn: sqlite3.Connection,
    ):
        self.registry = registry
        self.source = source_conn
        self.result = result_conn
        self.result.execute(RESULT_DDL)
        self.order = topological_order(registry)

    # ---------- 对外入口 ----------

    def compute_range(self, periods: list[str]) -> str:
        """重算指定期间范围内的全部指标（幂等：先删后写），返回批次号"""
        batch_id = uuid.uuid4().hex[:12]
        placeholders = ",".join("?" * len(periods))
        self.result.execute(
            f"DELETE FROM metric_result WHERE version = ? AND period IN ({placeholders})",
            [self.registry.version, *periods],
        )
        for period in sorted(periods):  # 升序保证算子指标能取到同批次基期值
            for code in self.order:
                self._compute_one(self.registry.get(code), period, batch_id)
        self.result.commit()
        logger.info(f"批次 {batch_id} 完成：{len(periods)} 个期间 × {len(self.order)} 个指标")
        return batch_id

    def get_value(self, code: str, period: str, dept: str = ALL) -> float | None:
        row = self.result.execute(
            "SELECT value FROM metric_result "
            "WHERE metric_code=? AND version=? AND period=? AND dept=?",
            (code, self.registry.version, period, dept),
        ).fetchone()
        return row[0] if row else None

    def explain(self, code: str, period: str, dept: str = ALL) -> str:
        """血缘解释：这个数是怎么算出来的（口径、公式、操作数取值、来源 SQL）"""
        m = self.registry.get(code)
        dept_label = dept or "全院"
        lines = [
            f"指标: {m.name}（{code}" + (f"，国考指标{m.biz_code}" if m.biz_code else "") + "）",
            f"期间: {period}  维度: {dept_label}  口径版本: {self.registry.version}",
            f"取值: {self._fmt(self.get_value(code, period, dept), m)}",
            f"官方口径: {m.definition.strip()}",
        ]
        if m.kind == "base":
            lines.append(f"数据来源: {m.data_source}，抽取 SQL:\n{m.source_sql.strip()}")
        elif m.kind == "derived":
            lines.append(f"计算公式: {m.formula}")
            for dep_code in m.depends_on():
                dep = self.registry.get(dep_code)
                v = self.get_value(dep_code, period, dept if "dept" in dep.dims else ALL)
                lines.append(f"  - {dep.name}({dep_code}) = {self._fmt(v, dep)}")
        else:
            offset, _ = OPERATORS[m.operator]
            base_period = shift_month(period, offset)
            operand = self.registry.get(m.operand)
            lines.append(
                f"算子: {m.operator}（本期 {period} vs 基期 {base_period}）\n"
                f"  - 本期 {operand.name} = {self._fmt(self.get_value(m.operand, period, dept), operand)}\n"
                f"  - 基期 {operand.name} = {self._fmt(self.get_value(m.operand, base_period, dept), operand)}"
            )
        return "\n".join(lines)

    # ---------- 计算实现 ----------

    def _compute_one(self, m: Metric, period: str, batch_id: str) -> None:
        if m.kind == "base":
            rows = self._compute_base(m, period)
        elif m.kind == "derived":
            rows = self._compute_derived(m, period)
        else:
            rows = self._compute_operator(m, period)

        now = datetime.now().isoformat(timespec="seconds")
        self.result.executemany(
            "INSERT OR REPLACE INTO metric_result "
            "(metric_code, version, grain, period, dept, value, numerator, denominator, "
            " status, batch_id, computed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                (m.code, self.registry.version, "month", period, dept,
                 self._round(value, m), num, den, status, batch_id, now)
                for dept, value, num, den, status in rows
            ],
        )

    def _compute_base(self, m: Metric, period: str):
        """基础指标：执行抽取 SQL；带维度时同时产出各维度值与全院值（可加则求和）"""
        sql = m.source_sql.replace(":period", "?")
        cur = self.source.execute(sql, (period,))
        rows = []
        if m.dims:
            dept_values = [(r[0], r[1] or 0) for r in cur.fetchall()]
            rows.extend((dept, float(v), None, None, "OK") for dept, v in dept_values)
            total = float(sum(v for _, v in dept_values)) if m.additive else None
            if total is not None:
                rows.append((ALL, total, None, None, "OK"))
        else:
            r = cur.fetchone()
            value = float(r[0]) if r and r[0] is not None else None
            rows.append((ALL, value, None, None, "OK" if value is not None else "NO_DATA"))
        return rows

    def _compute_derived(self, m: Metric, period: str):
        rows = []
        for dept in self._dim_values(m, period):
            operands = {}
            for dep_code in m.depends_on():
                dep = self.registry.get(dep_code)
                # 操作数带 dept 维度时取对应科室值，否则取全院值（校验已保证 dims 子集关系）
                operands[dep_code] = self.get_value(
                    dep_code, period, dept if "dept" in dep.dims else ALL
                )
            num = operands.get(m.trace.get("numerator"))
            den = operands.get(m.trace.get("denominator"))
            if any(v is None for v in operands.values()):
                rows.append((dept, None, num, den, "NO_DATA"))
                continue
            try:
                value = eval(m.formula, {"__builtins__": {}}, operands)  # noqa: S307 配置受控
                rows.append((dept, float(value), num, den, "OK"))
            except ZeroDivisionError:
                rows.append((dept, None, num, den, "DIV0"))
        return rows

    def _compute_operator(self, m: Metric, period: str):
        offset, fn = OPERATORS[m.operator]
        base_period = shift_month(period, offset)
        rows = []
        for dept in self._dim_values(m, period):
            cur_v = self.get_value(m.operand, period, dept)
            base_v = self.get_value(m.operand, base_period, dept)
            if cur_v is None or base_v is None:
                rows.append((dept, None, cur_v, base_v, "NO_DATA"))
                continue
            value = fn(cur_v, base_v)
            rows.append((dept, value, cur_v, base_v, "OK" if value is not None else "DIV0"))
        return rows

    def _dim_values(self, m: Metric, period: str) -> list[str]:
        """指标需要计算的维度取值：全院 + （声明 dept 维度时）本期各操作数都有值的科室"""
        if "dept" not in m.dims:
            return [ALL]
        dept_sets = []
        for dep_code in m.depends_on():
            rows = self.result.execute(
                "SELECT DISTINCT dept FROM metric_result "
                "WHERE metric_code=? AND version=? AND period=? AND dept != ''",
                (dep_code, self.registry.version, period),
            ).fetchall()
            dept_sets.append({r[0] for r in rows})
        depts = set.intersection(*dept_sets) if dept_sets else set()
        return [ALL, *sorted(depts)]

    # ---------- 格式化 ----------

    @staticmethod
    def _round(value: float | None, m: Metric) -> float | None:
        return None if value is None else round(value, m.decimals)

    @staticmethod
    def _fmt(value: float | None, m: Metric) -> str:
        if value is None:
            return "—"
        if m.decimals == 0:
            return f"{value:,.0f} {m.unit}"
        return f"{value:,.{m.decimals}f} {m.unit}"
