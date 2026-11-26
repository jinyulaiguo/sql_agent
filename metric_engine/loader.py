"""指标元数据加载与校验"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

FORMULA_REF_RE = re.compile(r"\b[A-Z][A-Z0-9_]{2,}\b")


@dataclass
class Metric:
    code: str
    name: str
    kind: str  # base | derived | operator
    unit: str
    decimals: int = 2
    biz_code: str | None = None
    national: bool = False
    direction: str = "monitor"  # up | down | monitor
    dims: list[str] = field(default_factory=list)
    additive: bool = False
    data_source: str = ""
    definition: str = ""
    source_sql: str | None = None
    formula: str | None = None
    trace: dict[str, str] = field(default_factory=dict)
    operator: str | None = None
    operand: str | None = None

    def depends_on(self) -> list[str]:
        """返回该指标直接依赖的指标编码（DAG 的入边）"""
        if self.kind == "base":
            return []
        if self.kind == "operator":
            return [self.operand]
        return sorted(set(FORMULA_REF_RE.findall(self.formula or "")))


@dataclass
class MetricRegistry:
    version: str
    effective_from: str
    metrics: dict[str, Metric]

    def get(self, code: str) -> Metric:
        return self.metrics[code]


def load_registry(path: str | Path | None = None) -> MetricRegistry:
    path = Path(path) if path else Path(__file__).parent / "indicators.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))

    metrics: dict[str, Metric] = {}
    for item in raw["metrics"]:
        source = item.pop("source", None)
        m = Metric(
            source_sql=source["sql"] if source else None,
            **{k: v for k, v in item.items()},
        )
        if m.code in metrics:
            raise ValueError(f"指标编码重复: {m.code}")
        metrics[m.code] = m

    registry = MetricRegistry(
        version=raw["version"],
        effective_from=raw["effective_from"],
        metrics=metrics,
    )
    _validate(registry)
    return registry


def _validate(registry: MetricRegistry) -> None:
    for m in registry.metrics.values():
        if m.kind == "base":
            if not m.source_sql:
                raise ValueError(f"[{m.code}] base 指标缺少 source.sql")
            continue

        if m.kind == "derived" and not m.formula:
            raise ValueError(f"[{m.code}] derived 指标缺少 formula")
        if m.kind == "operator" and (not m.operator or not m.operand):
            raise ValueError(f"[{m.code}] operator 指标缺少 operator/operand")

        for dep_code in m.depends_on():
            dep = registry.metrics.get(dep_code)
            if dep is None:
                raise ValueError(f"[{m.code}] 引用了不存在的指标: {dep_code}")
            # 粒度校验：派生/算子指标的维度必须是每个操作数维度的子集，禁止跨粒度混算
            if not set(m.dims).issubset(set(dep.dims)):
                raise ValueError(
                    f"[{m.code}] dims={m.dims} 不是操作数 {dep_code} dims={dep.dims} 的子集，"
                    f"禁止跨粒度计算"
                )
        for role, ref in m.trace.items():
            if ref not in registry.metrics:
                raise ValueError(f"[{m.code}] trace.{role} 引用了不存在的指标: {ref}")
