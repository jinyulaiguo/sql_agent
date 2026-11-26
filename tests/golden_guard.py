"""黄金测试集防篡改代码守卫（Golden Guard）

提供三层硬约束：
1. SHA-256 校验锁：审核锁定后生成的 golden_dataset.sha256，在运行测试时强校验，不一致立即阻断。
2. OS 只读权限锁：锁定后将黄金数据集与锁文件设为只读 (0444)，防止误写。
3. Git 混合变更检测：检查是否在同一批未提交改动中同时修改了业务代码与黄金数据集。
"""

import hashlib
import os
import stat
import subprocess
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TESTS_DIR.parent
GOLDEN_DATASET_PATH = TESTS_DIR / "golden_dataset.json"
GOLDEN_LOCK_PATH = TESTS_DIR / "golden_dataset.sha256"

BUSINESS_CODE_PREFIXES = (
    "agent/",
    "security/",
    "services/",
    "routers/",
    "db/",
    "rag/",
    "config/",
    "schemas/",
)
GOLDEN_FILES_REL = {
    "tests/golden_dataset.json",
    "tests/golden_dataset.sha256",
}


def compute_sha256(file_path: Path) -> str:
    """计算文件内容的 SHA-256 十六进制摘要。"""
    hasher = hashlib.sha256()
    with file_path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def verify_golden_lock() -> tuple[bool, str]:
    """
    校验黄金数据集完整性。

    Returns:
        (ok, status_message):
        - 锁文件不存在时返回 (True, "UNLOCKED_DRAFT")，表示尚处于草案审核阶段。
        - 锁文件存在且哈希匹配时返回 (True, "LOCKED_VERIFIED")。
        - 锁文件存在但数据集缺失或哈希不匹配时返回 (False, 原因描述)。
    """
    if not GOLDEN_LOCK_PATH.exists():
        return True, "UNLOCKED_DRAFT"

    if not GOLDEN_DATASET_PATH.exists():
        return False, f"黄金数据集缺失: {GOLDEN_DATASET_PATH}"

    expected_line = GOLDEN_LOCK_PATH.read_text(encoding="utf-8").strip().splitlines()[0]
    expected_hash = expected_line.split()[0].strip()
    actual_hash = compute_sha256(GOLDEN_DATASET_PATH)

    if actual_hash != expected_hash:
        return (
            False,
            "[GUARD BLOCKED] golden_dataset.json 校验和不匹配，疑似未经用户审核锁定即被修改！"
            f"\n  期望 SHA-256: {expected_hash}"
            f"\n  实际 SHA-256: {actual_hash}",
        )
    return True, "LOCKED_VERIFIED"


def lock_golden_dataset() -> str:
    """生成 SHA-256 锁文件并将黄金数据集及锁文件设为只读 (0444)。"""
    if not GOLDEN_DATASET_PATH.exists():
        raise FileNotFoundError(f"找不到黄金数据集: {GOLDEN_DATASET_PATH}")

    if GOLDEN_LOCK_PATH.exists():
        os.chmod(GOLDEN_LOCK_PATH, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)

    digest = compute_sha256(GOLDEN_DATASET_PATH)
    GOLDEN_LOCK_PATH.write_text(f"{digest}  golden_dataset.json\n", encoding="utf-8")

    readonly_mode = stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH  # 0444
    os.chmod(GOLDEN_DATASET_PATH, readonly_mode)
    os.chmod(GOLDEN_LOCK_PATH, readonly_mode)
    return digest


def unlock_golden_dataset() -> None:
    """解除只读权限以便用户审阅后合法更新黄金集（不会自动删除锁文件，需更新后重新 lock）。"""
    rw_mode = stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH  # 0644
    for path in (GOLDEN_DATASET_PATH, GOLDEN_LOCK_PATH):
        if path.exists():
            os.chmod(path, rw_mode)


def check_git_mixed_changes() -> tuple[bool, str]:
    """
    检测 Git 工作区是否同时改动了业务代码与黄金数据集。
    防止重构业务代码时顺手修改黄金集。
    """
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception as e:
        return True, f"SKIPPED_GIT_CHECK ({e})"

    if proc.returncode != 0:
        return True, "SKIPPED_NOT_GIT_REPO"

    changed_files: list[str] = []
    for line in proc.stdout.splitlines():
        if len(line) >= 4:
            path = line[3:].strip().split(" -> ")[-1]
            changed_files.append(path)

    golden_touched = [f for f in changed_files if f in GOLDEN_FILES_REL]
    business_touched = [
        f for f in changed_files if f.startswith(BUSINESS_CODE_PREFIXES)
    ]

    if golden_touched and business_touched:
        return (
            False,
            "[GUARD WARNING] 检测到业务代码与黄金测试集在同一变更中同时被修改：\n"
            f"  黄金集变更: {golden_touched}\n"
            f"  业务代码变更: {business_touched[:5]}",
        )
    return True, "GIT_CLEAN_SEPARATION"
