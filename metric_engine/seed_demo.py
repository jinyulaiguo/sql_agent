"""演示数据生成器

生成 4 个科室 × 24 个月（2024-01 ~ 2025-12）的模拟数据。
病案首页含患者年龄、主要诊断编码；手术明细表 surgery_record 含国临3.0术式编码与手术日期，
用于验证四级手术目录（含条件四级）的清洗层打标逻辑。
落地时以医院数据中心清洗层（DWD）的真实表替换，改写 indicators.yaml 中的抽取 SQL 即可。
"""

from __future__ import annotations

import random
import sqlite3

DEPTS = {
    # 科室: (月出院基数, 手术率, 择期率|手术, 日间率|择期, 并发症率|择期)
    # 微创不再按比例模拟，而是由手术编码命中微创目录（第2版）打标
    "骨科":   (260, 0.72, 0.85, 0.18, 0.012),
    "普外科": (310, 0.68, 0.80, 0.25, 0.010),
    "心内科": (280, 0.35, 0.75, 0.10, 0.008),
    "神经外科": (250, 0.60, 0.78, 0.06, 0.011),
}

COMMON_DIAGS = ["K35.900", "J18.900", "I25.103", "M17.900", "C34.900"]

SOURCE_DDL = """
CREATE TABLE inpatient_record (          -- 病案首页（极简版）
    id INTEGER PRIMARY KEY,
    month TEXT NOT NULL,                 -- 出院月份 YYYY-MM
    dept TEXT NOT NULL,
    age INTEGER NOT NULL,
    main_diag_code TEXT NOT NULL,        -- 主要诊断编码（ICD-10）
    is_surgery INTEGER NOT NULL DEFAULT 0,
    is_elective INTEGER NOT NULL DEFAULT 0,
    is_day_surgery INTEGER NOT NULL DEFAULT 0,
    is_minimally_invasive INTEGER NOT NULL DEFAULT 0,   -- 由清洗层 mis_catalog.tag_minimally_invasive 打标
    is_level4 INTEGER NOT NULL DEFAULT 0,               -- 由清洗层 level4.tag_level4 打标
    has_surgical_complication INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE surgery_record (            -- 手术操作明细（国临3.0编码）
    id INTEGER PRIMARY KEY,
    record_id INTEGER NOT NULL REFERENCES inpatient_record(id),
    op_code TEXT NOT NULL,
    op_date TEXT NOT NULL
);
CREATE TABLE outpatient_stat_monthly (   -- 门诊统计（全院月汇总）
    month TEXT PRIMARY KEY,
    visits_registered INTEGER NOT NULL,  -- 挂号口径（指标1分子）
    visits_all INTEGER NOT NULL          -- 门急诊含体检口径（指标38分母）
);
CREATE TABLE finance_income_monthly (    -- 财务收入（全院月汇总，元）
    month TEXT PRIMARY KEY,
    outp_income REAL NOT NULL,
    inp_income REAL NOT NULL
);
"""


def periods_24m() -> list[str]:
    return [f"{y}-{m:02d}" for y in (2024, 2025) for m in range(1, 13)]


def _surgery_case(dept: str, rng: random.Random, period: str):
    """生成一次手术住院的场景：(手术明细[(编码,日期)], 年龄, 主要诊断)"""
    day = f"{period}-{rng.randint(1, 28):02d}"
    age = rng.randint(16, 88)
    diag = rng.choice(COMMON_DIAGS)
    r = rng.random()

    if dept == "骨科":
        if r < 0.28:  # 无条件四级（开放）
            return [(rng.choice(["00.7000x001", "81.5100", "81.5400", "03.0900x006"]), day)], age, diag
        if r < 0.55:  # 微创（其中 80.5110/81.4000x005 同时也是四级）
            return [(rng.choice(["83.9100x001", "80.5110", "81.4000x005"]), day)], age, diag
        return [(rng.choice(["79.3501", "78.0501"]), day)], age, diag

    if dept == "普外科":
        if r < 0.15:  # 无条件四级（开放）
            return [(rng.choice(["43.9901", "50.3x01", "52.7x00"]), day)], age, diag
        if r < 0.25:  # 条件四级：甲状腺切除，仅恶性(C)计入
            diag = "C73.x00" if rng.random() < 0.6 else "E04.101"
            return [("06.2x02", day)], age, diag
        if r < 0.31:  # 条件四级：乳腺切除，需同日重建+恶性
            diag = "C50.900" if rng.random() < 0.7 else "N60.201"
            ops = [("85.4301", day)]
            if rng.random() < 0.6:
                ops.append(("85.7100", day))
            return ops, age, diag
        if r < 0.36:  # 条件四级：淋巴结清扫，仅恶性(C)计入
            diag = "C16.900" if rng.random() < 0.5 else "K31.900"
            return [("40.5100", day)], age, diag
        if r < 0.62:  # 微创（其中 17.3600x001 同时也是四级）
            return [(rng.choice(["51.2301", "17.3600x001"]), day)], age, diag
        return [(rng.choice(["47.0901", "53.0501"]), day)], age, diag

    if dept == "心内科":
        # 注意：心血管介入不在微创目录内（目录仅含手术/治疗性操作），微创占比低是官方口径的结果
        if r < 0.35:  # 无条件四级（介入）
            return [("00.6102", day)], age, diag
        return [("36.0701", day)], age, diag

    # 神经外科
    if r < 0.20:  # 无条件四级（开放）
        return [("01.5901", day)], age, diag
    if r < 0.32:  # 微创且四级（神经内镜）
        return [("01.5900x051", day)], age, diag
    if r < 0.42:  # 条件四级：脑室-腹腔分流，仅<6岁计入
        age = rng.randint(0, 5) if rng.random() < 0.5 else rng.randint(16, 70)
        return [("02.3400x002", day)], age, "G91.900"
    if r < 0.50:  # 条件四级：听神经瘤，仅特定诊断编码计入
        diag = rng.choice(["C72.400", "D33.308"]) if rng.random() < 0.6 else "D36.100"
        return [("04.0100", day)], age, diag
    return [("01.0901", day)], age, diag


def seed(conn: sqlite3.Connection, seed_value: int = 42) -> None:
    rng = random.Random(seed_value)
    conn.executescript(SOURCE_DDL)
    rid = sid = 0

    for i, period in enumerate(periods_24m()):
        growth = 1 + 0.04 * (i / 12)  # 年化约 4% 的业务量增长
        for dept, (base, surg, elective, day_rate, compl) in DEPTS.items():
            n = int(base * growth * rng.uniform(0.93, 1.07))
            rec_rows, surg_rows = [], []
            for _ in range(n):
                rid += 1
                is_surg = rng.random() < surg
                is_elec = is_surg and rng.random() < elective
                if is_surg:
                    ops, age, diag = _surgery_case(dept, rng, period)
                    for code, date in ops:
                        sid += 1
                        surg_rows.append((sid, rid, code, date))
                else:
                    age, diag = rng.randint(16, 88), rng.choice(COMMON_DIAGS)
                rec_rows.append((
                    rid, period, dept, age, diag,
                    int(is_surg),
                    int(is_elec),
                    int(is_elec and rng.random() < day_rate),
                    int(is_elec and rng.random() < compl),
                ))
            conn.executemany(
                "INSERT INTO inpatient_record "
                "(id, month, dept, age, main_diag_code, is_surgery, is_elective, "
                " is_day_surgery, has_surgical_complication) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                rec_rows,
            )
            conn.executemany("INSERT INTO surgery_record VALUES (?,?,?,?)", surg_rows)

        visits_reg = int(52000 * growth * rng.uniform(0.95, 1.05))
        visits_all = int(visits_reg * rng.uniform(1.22, 1.28))  # 加上急诊与体检
        conn.execute(
            "INSERT INTO outpatient_stat_monthly VALUES (?,?,?)",
            (period, visits_reg, visits_all),
        )
        # 次均费用年化约 +3%，用于验证同比增幅
        fee_growth = 1 + 0.03 * (i / 12)
        conn.execute(
            "INSERT INTO finance_income_monthly VALUES (?,?,?)",
            (period,
             visits_all * 310 * fee_growth * rng.uniform(0.98, 1.02),
             sum(d[0] for d in DEPTS.values()) * growth * 13500 * fee_growth * rng.uniform(0.98, 1.02)),
        )
    conn.commit()
