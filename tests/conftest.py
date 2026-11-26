"""pytest 全局配置与公共 Fixture"""

import sys
from pathlib import Path
from typing import Generator

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tests.golden_guard import verify_golden_lock
from tests.test_cleanup import cleanup_specific_entities


@pytest.fixture(scope="session", autouse=True)
def verify_golden_dataset_integrity() -> None:
    """一旦黄金集已锁定，任何 pytest 运行前必须通过 SHA-256 完整性校验。"""
    ok, msg = verify_golden_lock()
    if not ok:
        pytest.fail(msg, pytrace=False)


@pytest.fixture
def autotest_tracker() -> Generator[dict[str, list[str]], None, None]:
    """
    跟踪单条用例创建的测试账号与会话 ID，
    无论测试成功或异常，退出时均在 finally 中自动清理 MySQL 与 Redis。
    """
    tracker: dict[str, list[str]] = {"session_ids": [], "usernames": []}
    try:
        yield tracker
    finally:
        if tracker["session_ids"] or tracker["usernames"]:
            cleanup_specific_entities(
                session_ids=tracker["session_ids"],
                usernames=tracker["usernames"],
            )
