-- 指标结果纵表：生产环境 DDL 参考（MySQL 8.0）
-- 原型使用 SQLite（见 engine.py 中的 RESULT_DDL），结构一致。

CREATE TABLE metric_result (
    metric_code  VARCHAR(32)  NOT NULL COMMENT '指标编码',
    version      VARCHAR(16)  NOT NULL COMMENT '口径版本，如 国考2025',
    grain        VARCHAR(8)   NOT NULL DEFAULT 'month' COMMENT '时间粒度 month/year',
    period       VARCHAR(10)  NOT NULL COMMENT '期间 YYYY-MM 或 YYYY',
    dept         VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '科室，空串=全院',
    value        DECIMAL(18,4) NULL COMMENT '指标值',
    numerator    DECIMAL(18,4) NULL COMMENT '分子留痕（算子指标存本期值）',
    denominator  DECIMAL(18,4) NULL COMMENT '分母留痕（算子指标存基期值）',
    status       VARCHAR(16)  NOT NULL DEFAULT 'OK' COMMENT 'OK/DIV0/NO_DATA',
    batch_id     VARCHAR(32)  NOT NULL COMMENT '计算批次',
    computed_at  DATETIME     NOT NULL COMMENT '计算时间',
    PRIMARY KEY (metric_code, version, grain, period, dept),
    KEY idx_period (period, metric_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='指标结果纵表';

-- 四级手术目录（2025.3版）字典表：生产环境 DDL 参考
CREATE TABLE level4_catalog (
    op_code         VARCHAR(20)  NOT NULL COMMENT '国临3.0手术操作编码',
    op_name         VARCHAR(128) NOT NULL COMMENT '手术操作名称',
    category        VARCHAR(16)  NOT NULL COMMENT '手术/介入治疗',
    specialty       VARCHAR(32)  NOT NULL COMMENT '专业',
    level_type      VARCHAR(16)  NOT NULL COMMENT '四级手术/条件四级',
    condition_text  VARCHAR(512) NULL COMMENT '条件描述原文',
    condition_rule  JSON         NULL COMMENT '结构化规则（age_lt/diag_in/diag_prefix/combo）',
    remark          VARCHAR(64)  NULL COMMENT '备注（新增/原四级现条件四级等）',
    catalog_version VARCHAR(16)  NOT NULL DEFAULT '2025.3' COMMENT '目录版本',
    PRIMARY KEY (op_code, catalog_version)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='四级手术目录字典';

-- 指标元数据当前以 indicators.yaml 为唯一事实来源（版本随代码管理）。
-- 如需入库供展示层查询指标目录，可增加 metric_def 表并由加载器同步，结构与 YAML 字段一一对应。
