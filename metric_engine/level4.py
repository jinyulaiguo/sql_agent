"""四级手术目录（2025.3版）解析与判定

目录来源：《新版四级手术目录（2025.3发布）》，基于国临3.0手术操作编码。
手术级别分两类：
- 四级手术：无条件计为四级；
- 条件四级：满足"条件描述"时才计为四级。已识别的条件模式有四种：
    1. 患者年龄 < N 岁（如 硬脑膜外血肿清除术、脑室-腹腔分流术）
    2. 主要诊断编码 ∈ 指定编码集（如 听神经瘤切除术 C72.400/D33.308/D43.300x009）
    3. 主要诊断编码首字母为 C，即恶性肿瘤（如 甲状腺切除、淋巴结清扫）
    4. 同日联合术式 + 恶性诊断（如 乳房切除术 85.43/85.44 与乳房重建术 85.7 同日）

本模块属于数据清洗层（DWD）：解析目录 + 对病案打 is_level4 标记；
计算层（MB_L4_SURG 指标）只聚合标记，不感知规则细节。

完整目录文件请保存为 data/level4_catalog_2025.tsv（制表符分隔，保留原始列结构），
引擎会自动优先加载；未提供时使用内置样例子集 level4_catalog_sample.tsv。
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger

CODE_RE = re.compile(r"^\d{2}\.")

CATALOG_VERSION = "2025.3"


@dataclass
class Level4Entry:
    op_code: str
    op_name: str
    category: str    # 手术 | 介入治疗
    specialty: str
    level_type: str  # 四级手术 | 条件四级
    condition_text: str = ""
    remark: str = ""
    rule: dict = field(default_factory=dict)


def parse_condition(text: str) -> dict:
    """将"条件描述"中文文本解析为结构化规则（各子条件为 AND 关系）"""
    rule: dict = {}
    if not text:
        return rule

    m = re.search(r"[＜<]\s*(\d+)\s*岁", text)
    if m:
        rule["age_lt"] = int(m.group(1))

    m = re.search(r"主要诊断编码为([A-Za-z0-9./x]+)", text)
    if m:
        rule["diag_in"] = m.group(1).split("/")

    m = re.search(r"主要诊断编码首字母为([A-Z])", text)
    if m:
        rule["diag_prefix"] = m.group(1)

    m = re.search(r"同时包含本术式和([0-9./x]+)下任一术式", text)
    if m:
        rule["combo_with_prefixes"] = m.group(1).split("/")
        rule["combo_same_day"] = "日期相同" in text

    return rule


def qualifies(
    entry: Level4Entry,
    age: int | None,
    main_diag: str | None,
    op_idx: int,
    ops: list[tuple[str, str]],
) -> bool:
    """判定某次住院中第 op_idx 台手术是否计为四级。

    Args:
        ops: 本次住院全部手术明细 [(op_code, op_date), ...]
    """
    if entry.level_type == "四级手术":
        return True
    r = entry.rule
    if not r:
        # 条件四级但规则解析失败：保守不计入，需人工复核（加载时已告警）
        return False
    if "age_lt" in r and not (age is not None and age < r["age_lt"]):
        return False
    if "diag_in" in r and main_diag not in r["diag_in"]:
        return False
    if "diag_prefix" in r and not str(main_diag or "").startswith(r["diag_prefix"]):
        return False
    if "combo_with_prefixes" in r:
        cur_date = ops[op_idx][1]
        found = any(
            i != op_idx
            and any(code.startswith(p) for p in r["combo_with_prefixes"])
            and (not r.get("combo_same_day") or date == cur_date)
            for i, (code, date) in enumerate(ops)
        )
        if not found:
            return False
    return True


def default_catalog_path() -> Path:
    full = Path(__file__).resolve().parent.parent / "data" / "level4_catalog_2025.tsv"
    if full.exists():
        return full
    return Path(__file__).parent / "level4_catalog_sample.tsv"


def load_catalog(path: str | Path | None = None) -> dict[str, Level4Entry]:
    """解析目录 TSV（兼容原始 Excel 粘贴格式：标题行、表头行自动跳过）"""
    path = Path(path) if path else default_catalog_path()
    entries: dict[str, Level4Entry] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        fields = [f.strip() for f in line.split("\t")]
        if not fields or not CODE_RE.match(fields[0]):
            continue
        padded = fields + [""] * (7 - len(fields))
        code, name, category, specialty, level, cond, remark = padded[:7]
        rule = parse_condition(cond) if level == "条件四级" else {}
        if level == "条件四级" and not rule:
            logger.warning(f"[{code}] 条件四级但条件描述无法解析，暂不计入，需人工复核: {cond}")
        entries[code] = Level4Entry(code, name, category, specialty, level, cond, remark, rule)
    logger.info(
        f"四级手术目录加载完成（{CATALOG_VERSION}版，{path.name}）：共 {len(entries)} 条，"
        f"其中条件四级 {sum(1 for e in entries.values() if e.level_type == '条件四级')} 条"
    )
    return entries


def tag_level4(conn: sqlite3.Connection, catalog: dict[str, Level4Entry]) -> int:
    """清洗层打标：按住院逐台手术判定，命中任一台即整次住院计为四级手术人数（按人数口径）"""
    rows = conn.execute(
        "SELECT s.record_id, s.op_code, s.op_date, r.age, r.main_diag_code "
        "FROM surgery_record s JOIN inpatient_record r ON r.id = s.record_id"
    ).fetchall()

    ops_by_record: dict[int, list[tuple[str, str]]] = {}
    patient: dict[int, tuple[int, str]] = {}
    for rid, code, date, age, diag in rows:
        ops_by_record.setdefault(rid, []).append((code, date))
        patient[rid] = (age, diag)

    l4_ids = []
    for rid, ops in ops_by_record.items():
        age, diag = patient[rid]
        for idx, (code, _) in enumerate(ops):
            entry = catalog.get(code)
            if entry and qualifies(entry, age, diag, idx, ops):
                l4_ids.append(rid)
                break

    conn.execute("UPDATE inpatient_record SET is_level4 = 0")
    conn.executemany(
        "UPDATE inpatient_record SET is_level4 = 1 WHERE id = ?",
        [(rid,) for rid in l4_ids],
    )
    conn.commit()
    return len(l4_ids)


if __name__ == "__main__":
    # 规则解析与判定自检（条件文本取自目录原文）
    assert parse_condition("手术患者＜6岁时，该术式在公立医院绩效监测中计为四级手术") == {"age_lt": 6}

    assert parse_condition(
        "主要诊断编码为C72.400/D33.308/D43.300x009（听神经恶性/良性/交界性肿瘤）时，"
        "此术式在公立医院绩效监测中计为四级手术"
    ) == {"diag_in": ["C72.400", "D33.308", "D43.300x009"]}

    assert parse_condition(
        "主要诊断编码首字母为C（恶性肿瘤）时,此术式在公立医院绩效监测中计为四级手术"
    ) == {"diag_prefix": "C"}

    combo = parse_condition(
        "同时包含本术式和85.7下任一术式，且手术操作日期相同，"
        "并主要诊断编码首字母为C（恶性肿瘤）时，此术式在公立医院绩效监测中计为四级手术"
    )
    assert combo == {"combo_with_prefixes": ["85.7"], "combo_same_day": True, "diag_prefix": "C"}

    e = Level4Entry("85.4301", "单侧乳腺改良根治术", "手术", "普外科", "条件四级", rule=combo)
    both = [("85.4301", "2025-01-10"), ("85.7100", "2025-01-10")]
    assert qualifies(e, 45, "C50.900", 0, both)                                   # 同日重建+恶性 -> 计
    assert not qualifies(e, 45, "N60.201", 0, both)                               # 良性 -> 不计
    assert not qualifies(e, 45, "C50.900", 0, [("85.4301", "2025-01-10")])        # 无重建 -> 不计
    assert not qualifies(
        e, 45, "C50.900", 0, [("85.4301", "2025-01-10"), ("85.7100", "2025-01-12")]
    )                                                                             # 非同日 -> 不计

    e_age = Level4Entry("02.3400x002", "脑室-腹腔分流术", "手术", "神经外科", "条件四级", rule={"age_lt": 6})
    assert qualifies(e_age, 3, "G91.900", 0, [("02.3400x002", "2025-01-10")])
    assert not qualifies(e_age, 45, "G91.900", 0, [("02.3400x002", "2025-01-10")])

    e_plain = Level4Entry("81.5100", "全髋关节置换", "手术", "骨外科", "四级手术")
    assert qualifies(e_plain, 70, "M16.900", 0, [("81.5100", "2025-01-10")])

    catalog = load_catalog()
    print(f"自检通过。当前目录 {default_catalog_path().name}：{len(catalog)} 条。")
