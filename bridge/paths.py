from __future__ import annotations

import os
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# 飞书桥固定用 Python 3.14。py 启动器只认次版本号。
PYTHON_VERSION = (3, 14)
PYTHON_LAUNCHER_ARG = "-3.14"
CONFIG_PATH = ROOT / "config.json"
SECRETS_PATH = ROOT / "secrets.json"
API_KEY_FILE = ROOT / ".cursor_api_key"

# 需要随安装保存的运行数据在 data 下。临时产物和当轮发件箱放在系统临时目录。
DATA_DIR = ROOT / "data"
INBOX_DIR = DATA_DIR / "inbox"
BRIDGE_STATE_DIR = DATA_DIR / "state"
ANTIGRAVITY_STATE_DIR = BRIDGE_STATE_DIR / "antigravity"
ANTIGRAVITY_MODELS_CACHE = ANTIGRAVITY_STATE_DIR / "models_cache.json"
OWNED_PIDS_FILE = BRIDGE_STATE_DIR / "owned_pids.json"
# 窗口日志的落盘位置。环境变量 FEISHU_BRIDGE_LOG 可以改到别处。
BRIDGE_LOG_FILE = BRIDGE_STATE_DIR / "bridge.log"

def site_directory(name: str) -> Path:
    """机器自己的规则优先；共享安装使用仓库内的通用规则。"""
    local = ROOT / name
    return local if local.is_dir() else ROOT / "defaults" / name


CATALOG_PATH = site_directory("AIWorkFlow") / "CATALOG.md"
# 各通道每轮附上的权限段，改完下一轮生效。
CONSTRAINT_DIR = site_directory("Constraint")

# 临时目录仍在系统临时目录下，文件夹名与飞书桥目录名一致。
TEMP_DIR_NAME = "FeishuAgentBridge"


def bridge_temp_dir() -> Path:
    root = os.environ.get("TEMP") or os.environ.get("TMP") or tempfile.gettempdir()
    return Path(root) / TEMP_DIR_NAME


def outbox_root() -> Path:
    """给模型交付成品的目录始终在桥外，旧 data/outbox 只保留历史。"""
    # TEMP 本身有时使用 Windows 短路径或联接。它的规范路径可以用，
    # 但不能跟随临时目录中由别的任务替换的 FeishuBridge/outbox 联接。
    temp = bridge_temp_dir()
    folder = temp.parent.resolve() / temp.name / "outbox"
    resolved = folder.resolve()
    if resolved.is_relative_to(ROOT) or resolved != folder:
        raise ValueError(f"发件箱需要位于桥外的普通临时目录：{folder}")
    return resolved
