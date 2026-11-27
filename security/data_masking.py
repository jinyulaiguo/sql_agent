"""独立数据字段脱敏模块

与用户鉴权解耦，作为独立的出库脱敏策略引擎运行。
在 SQL 查询结果返回给工具/LLM/审计日志之前，对命中的敏感字段统一掩码，
确保敏感明文不进入模型上下文与会话日志。
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import re
from typing import Any, Callable

import pandas as pd


MaskFn = Callable[[Any], str]

_AGG_SUFFIX_RE = re.compile(r"(^|_)(count|cnt|num|total|sum|avg|min|max)$", re.IGNORECASE)


def _mask_secret(_val: Any) -> str:
    return "***REDACTED***"


def _mask_phone(val: Any) -> str:
    s = str(val).strip()
    if len(s) >= 7:
        return f"{s[:3]}****{s[-4:]}"
    if len(s) >= 3:
        return f"{s[:1]}***{s[-1:]}"
    return "***"


def _mask_email(val: Any) -> str:
    s = str(val).strip()
    if "@" not in s:
        return "***"
    local, domain = s.split("@", 1)
    prefix = local[:1] if local else "*"
    return f"{prefix}***@{domain}"


def _mask_id_card(val: Any) -> str:
    s = str(val).strip()
    if len(s) >= 8:
        return f"{s[:4]}{'*' * (len(s) - 8)}{s[-4:]}"
    return "***"


def _mask_bank_card(val: Any) -> str:
    s = str(val).strip()
    if len(s) >= 4:
        return f"****{s[-4:]}"
    return "****"


@dataclass(frozen=True)
class MaskingRule:
    """单条脱敏策略规则"""

    name: str
    pattern: re.Pattern[str]
    mask_fn: MaskFn
    redact_non_string: bool = False


DEFAULT_MASKING_RULES: tuple[MaskingRule, ...] = (
    MaskingRule(
        name="secret",
        pattern=re.compile(r"(password|passwd|pwd|secret|token|api_key|private_key)", re.IGNORECASE),
        mask_fn=_mask_secret,
        redact_non_string=True,
    ),
    MaskingRule(
        name="phone",
        pattern=re.compile(r"(phone|mobile|tel|cellphone)", re.IGNORECASE),
        mask_fn=_mask_phone,
    ),
    MaskingRule(
        name="email",
        pattern=re.compile(r"(e_?mail)", re.IGNORECASE),
        mask_fn=_mask_email,
    ),
    MaskingRule(
        name="id_card",
        pattern=re.compile(r"(id_?card|identity_?no|ssn|passport)", re.IGNORECASE),
        mask_fn=_mask_id_card,
    ),
    MaskingRule(
        name="bank_card",
        pattern=re.compile(r"(bank_?card|card_?no|credit_?card)", re.IGNORECASE),
        mask_fn=_mask_bank_card,
    ),
)


class DataMasker:
    """独立的字段脱敏策略执行器"""

    def __init__(
        self,
        enabled: bool = True,
        rules: tuple[MaskingRule, ...] = DEFAULT_MASKING_RULES,
    ) -> None:
        self.enabled = enabled
        self.rules = rules

    def match_rule(self, col_name: str) -> MaskingRule | None:
        """根据列名匹配脱敏规则（自动跳过明显的聚合统计列名）。"""
        if not self.enabled or not col_name:
            return None
        clean = str(col_name).strip()
        if _AGG_SUFFIX_RE.search(clean):
            return None
        for rule in self.rules:
            if rule.pattern.search(clean):
                return rule
        return None

    def mask_value(self, col_name: str, val: Any) -> Any:
        if val is None or (isinstance(val, float) and pd.isna(val)):
            return val
        rule = self.match_rule(col_name)
        if rule is None:
            return val
        if not rule.redact_non_string and not isinstance(val, str):
            # 非字符串（如 COUNT 产生的整数）仅在是秘密字段时强脱敏，避免误伤统计值
            return val
        return rule.mask_fn(val)

    def mask_dataframe(self, df: pd.DataFrame) -> tuple[pd.DataFrame, list[str]]:
        """对 DataFrame 命中的敏感列就地拷贝脱敏，返回 (新DataFrame, 被脱敏的列名列表)。"""
        if not self.enabled or df.empty:
            return df, []

        masked_cols: list[str] = []
        result_df = df.copy()
        for col in result_df.columns:
            rule = self.match_rule(str(col))
            if rule is None:
                continue
            series = result_df[col]
            if not rule.redact_non_string and pd.api.types.is_numeric_dtype(series):
                continue
            result_df[col] = series.apply(
                lambda v, r=rule: v
                if (v is None or (isinstance(v, float) and pd.isna(v)))
                else (r.mask_fn(v) if (r.redact_non_string or isinstance(v, str)) else v)
            )
            masked_cols.append(str(col))
        return result_df, masked_cols


@lru_cache()
def get_data_masker() -> DataMasker:
    """获取默认独立脱敏器实例。"""
    return DataMasker()
