"""微创手术目录解析与打标

目录来源：《公立医院绩效考核微创手术目录》，国临3.0手术操作编码。
提供两个版本（体现口径版本化）：
- 第2版（现行，855条，"新增目录"列标记本版新增条目）
- 2019版（829条，"删减目录"列标记在第2版中被移除的条目）

与四级手术目录不同，微创判定无附加条件，是纯编码集合匹配。
本模块属于数据清洗层（DWD）：对病案打 is_minimally_invasive 标记，
计算层（MB_MIS_SURG 指标）只聚合标记。

注意：目录类别仅含"手术/治疗性操作"，不含介入治疗——
即心血管介入等术式不计入微创手术占比的分子，这是官方口径而非遗漏。
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from loguru import logger

CODE_RE = re.compile(r"^\d{2}\.")

VERSIONS = {
    "第2版": "第2版-表格 1.tsv",
    "2019版": "2019版-表格 1.tsv",
}
DEFAULT_VERSION = "第2版"


def default_mis_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "data" / "weichuan_v2"


def load_mis_catalog(
    version: str = DEFAULT_VERSION, path: str | Path | None = None
) -> dict[str, str]:
    """加载微创手术目录，返回 {手术编码: 手术名称}

    文件列结构：序号 / 手术编码（临床3.0）/ 手术名称（临床3.0）/ 微创目录 / 类别 / 新增或删减标记
    """
    path = Path(path) if path else default_mis_dir() / VERSIONS[version]
    codes: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        fields = [f.strip() for f in line.split("\t")]
        if len(fields) < 3 or not CODE_RE.match(fields[1]):
            continue
        codes[fields[1]] = fields[2]
    logger.info(f"微创手术目录加载完成（{version}，{path.name}）：共 {len(codes)} 条")
    return codes


def tag_minimally_invasive(conn: sqlite3.Connection, codes: dict[str, str]) -> int:
    """清洗层打标：住院期间任一术式命中微创目录，即计为微创手术人数（按人数口径）"""
    placeholders = ",".join("?" * len(codes))
    conn.execute("UPDATE inpatient_record SET is_minimally_invasive = 0")
    conn.execute(
        f"UPDATE inpatient_record SET is_minimally_invasive = 1 "
        f"WHERE id IN (SELECT DISTINCT record_id FROM surgery_record "
        f"             WHERE op_code IN ({placeholders}))",
        list(codes),
    )
    n = conn.execute(
        "SELECT COUNT(*) FROM inpatient_record WHERE is_minimally_invasive = 1"
    ).fetchone()[0]
    conn.commit()
    return n
