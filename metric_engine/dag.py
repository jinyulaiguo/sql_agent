"""指标依赖 DAG：拓扑排序与环检测"""

from __future__ import annotations

from graphlib import CycleError, TopologicalSorter

from metric_engine.loader import MetricRegistry


def topological_order(registry: MetricRegistry) -> list[str]:
    """返回可安全计算的指标顺序（被依赖者在前），存在循环依赖时报错"""
    graph = {code: set(m.depends_on()) for code, m in registry.metrics.items()}
    try:
        return list(TopologicalSorter(graph).static_order())
    except CycleError as e:
        raise ValueError(f"指标存在循环依赖: {e.args[1]}") from e
