"""端到端演示：生成模拟数据 → 清洗层四级手术打标 → DAG 计算 24 个月指标 → 报表与血缘解释

运行: .venv/bin/python -m metric_engine.run_demo
"""

from __future__ import annotations

import sqlite3

from metric_engine.dag import topological_order
from metric_engine.engine import ALL, MetricEngine
from metric_engine.level4 import default_catalog_path, load_catalog, tag_level4
from metric_engine.loader import load_registry
from metric_engine.mis_catalog import load_mis_catalog, tag_minimally_invasive
from metric_engine.seed_demo import DEPTS, periods_24m, seed

LATEST = "2025-12"


def main() -> None:
    registry = load_registry()
    print(f"口径版本: {registry.version}（{len(registry.metrics)} 个指标）")
    print(f"DAG 计算顺序: {' -> '.join(topological_order(registry))}\n")

    source = sqlite3.connect(":memory:")
    result = sqlite3.connect(":memory:")
    seed(source)

    # 清洗层：按四级手术目录（含条件四级规则）与微创手术目录打标
    catalog = load_catalog()
    n_l4 = tag_level4(source, catalog)
    cond_n = sum(1 for e in catalog.values() if e.level_type == "条件四级")
    print(f"清洗层四级打标：{n_l4} 人次"
          f"（目录 {default_catalog_path().name}：{len(catalog)} 条，其中条件四级 {cond_n} 条）")

    mis_codes = load_mis_catalog()
    n_mis = tag_minimally_invasive(source, mis_codes)
    dual = source.execute(
        "SELECT COUNT(*) FROM inpatient_record WHERE is_level4 = 1 AND is_minimally_invasive = 1"
    ).fetchone()[0]
    print(f"清洗层微创打标：{n_mis} 人次（微创目录第2版：{len(mis_codes)} 条），"
          f"其中微创且四级 {dual} 人次\n")

    engine = MetricEngine(registry, source, result)
    batch = engine.compute_range(periods_24m())
    total = result.execute("SELECT COUNT(*) FROM metric_result").fetchone()[0]
    print(f"计算完成，批次 {batch}，结果表共 {total} 行\n")

    # ---- 全院月报（最新月 + 同比） ----
    print(f"====== 全院指标月报 {LATEST} ======")
    print(f"{'指标':<24}{'本期':>16}{'同比':>12}")
    for code, m in registry.metrics.items():
        if m.kind == "base":
            continue
        v = engine.get_value(code, LATEST)
        prior = engine.get_value(code, "2024-12")
        yoy = ""
        if m.kind != "operator" and v is not None and prior:
            yoy = f"{(v - prior) / prior * 100:+.1f}%"
        flag = "▲" if m.national else " "
        name = f"{flag}{m.name}"
        val = "—" if v is None else f"{v:,.{m.decimals}f} {m.unit}"
        print(f"{name:<24}{val:>16}{yoy:>12}")

    # ---- 科室下钻（国考指标4/5/6） ----
    print(f"\n====== 手术类国考指标科室下钻 {LATEST} ======")
    codes = ["HP004", "HP005", "HP006"]
    header = "".join(f"{registry.get(c).name[-7:]:>14}" for c in codes)
    print(f"{'科室':<10}{header}")
    for dept in [ALL, *DEPTS]:
        vals = "".join(
            f"{(engine.get_value(c, LATEST, dept) or 0):>13.2f}%" for c in codes
        )
        print(f"{dept or '全院':<10}{vals}")

    # ---- 条件四级判定验证（全期间累计） ----
    print("\n====== 条件四级判定验证（清洗层打标结果，24个月累计） ======")
    cases = [
        ("全髋关节置换 81.5100（无条件四级）", "s.op_code = '81.5100'"),
        ("甲状腺切除 06.2x02（仅恶性C计入）", "s.op_code = '06.2x02'"),
        ("脑室-腹腔分流 02.3400x002（仅<6岁计入）", "s.op_code = '02.3400x002'"),
        ("乳腺改良根治 85.4301（需同日重建+恶性）", "s.op_code = '85.4301'"),
        ("听神经瘤切除 04.0100（仅特定诊断计入）", "s.op_code = '04.0100'"),
    ]
    for label, cond in cases:
        total_n = source.execute(
            f"SELECT COUNT(DISTINCT s.record_id) FROM surgery_record s WHERE {cond}"
        ).fetchone()[0]
        l4_n = source.execute(
            f"SELECT COUNT(DISTINCT s.record_id) FROM surgery_record s "
            f"JOIN inpatient_record r ON r.id = s.record_id WHERE {cond} AND r.is_level4 = 1"
        ).fetchone()[0]
        print(f"{label:<40} 总台次 {total_n:>5}   计入四级 {l4_n:>5}")

    # ---- 血缘解释：这个数是怎么来的 ----
    print("\n====== 血缘解释示例 ======")
    print(engine.explain("HP006", LATEST, "神经外科"))
    print()
    print(engine.explain("HP040", LATEST))


if __name__ == "__main__":
    main()
