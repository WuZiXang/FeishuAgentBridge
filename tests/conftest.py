import importlib
import json
import pkgutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def pytest_configure(config):
    config.addinivalue_line("markers", "real_permissions: 覆盖用户权限判断")


@pytest.fixture(autouse=True)
def _local_config_for_tests(monkeypatch, tmp_path, tmp_path_factory):
    """所有测试默认用临时机器配置，不依赖或读取生产凭据和本机目录。"""
    from bridge import config

    configuration_root = tmp_path_factory.mktemp("bridge-test-config")
    temporary = configuration_root / "config.json"
    temporary.write_text(json.dumps({
        "workspace": str(tmp_path),
        "enabled_backends": ["cursor", "codex", "antigravity"],
        "default_backend": "cursor",
        "model_id": "test-model",
        "model_params": {"context": "256k"},
        "new_chat_command": "/newchat",
        "bridge_timeout_sec": 90,
        "owner_open_ids": ["ou_test"],
        "bot_name": "测试机器人",
    }), encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_PATH", temporary)
    monkeypatch.setattr(config, "SECRETS_PATH", configuration_root / "secrets.json")
    monkeypatch.setattr(config, "API_KEY_FILE", configuration_root / "api-key")
    monkeypatch.delenv("CURSOR_API_KEY", raising=False)
    from bridge.antigravity import locate as antigravity_locate
    from bridge.feishu import mentions, turn
    from bridge.feishu.media import attachments
    from bridge.system import processes, running_cards

    monkeypatch.setenv("TEMP", str(configuration_root))
    monkeypatch.setattr(mentions, "_LIBRARY", configuration_root / "people.json")
    for name in ("_KNOWN_BOTS", "_KNOWN_APP_IDS", "_OTHER_BOTS"):
        monkeypatch.setattr(mentions, name, set())
    monkeypatch.setattr(attachments, "INBOX_DIR", configuration_root / "inbox")
    monkeypatch.setattr(turn, "INBOX_DIR", configuration_root / "inbox")
    monkeypatch.setattr(processes, "OWNED_PIDS_FILE", configuration_root / "owned_pids.json")
    monkeypatch.setattr(running_cards, "state_dir", lambda: configuration_root)

    monkeypatch.setattr(
        antigravity_locate,
        "MODELS_CACHE_PATH",
        configuration_root / "antigravity_models_cache.json",
    )


@pytest.fixture(autouse=True)
def _permissions_for_tests(monkeypatch, tmp_path):
    """所有权限判断都保留真实规则，名单始终使用临时文件。"""
    from bridge import permissions

    monkeypatch.setattr(permissions, "USERS_PATH", tmp_path / "users.json")


@pytest.fixture
def patch_media(monkeypatch):
    """media 下各模块各自导入同一个函数，替换时要把每个模块里的那一份都换掉。"""
    import bridge.feishu.media as package

    modules = [
        importlib.import_module(f"{package.__name__}.{info.name}")
        for info in pkgutil.iter_modules(package.__path__)
    ]

    def apply(name, value):
        if name == "merged_turns":
            from bridge.feishu.media import attachments

            def fetch(client, key, emit, *, strict=False, **_):
                return value(client, key, emit, strict=strict)

            # 合并转发测试直接提供解析后的消息和关联信息。
            monkeypatch.setattr(attachments, "_message_items", fetch)
            monkeypatch.setattr(attachments, "_to_quoted", lambda record: record)
            return
        hit = False
        for module in modules:
            if hasattr(module, name):
                monkeypatch.setattr(module, name, value)
                hit = True
        assert hit, f"media 里没有 {name}"

    return apply
