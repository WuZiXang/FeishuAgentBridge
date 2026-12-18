from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from bridge.config import AppConfig
from bridge.feishu import mentions
from bridge.feishu.bot import FeishuBot
from bridge.store import SessionStore
from bridge.ui.window import BridgeApp


pytestmark = pytest.mark.real_permissions


def response(**data):
    return NS(success=lambda: True, data=NS(**data))


def listed(peer, name, *, chat="oc_dm", kind="user"):
    return NS(chat_id=chat, sender=NS(id=peer, sender_type=kind, sender_name=name))


@pytest.fixture
def bot(tmp_path, monkeypatch):
    monkeypatch.setattr(mentions, "_LIBRARY", tmp_path / "people.json")
    bridge = FeishuBot(AppConfig(owner_open_ids=["ou_owner"]), SessionStore(tmp_path), Mock())
    bridge._want_running = True
    bridge._lark_client = Mock()
    bridge._lark_client.im.v1.message.list.return_value = response(items=[])
    bridge._lark_client.contact.v3.user.get.return_value = response(user=None)
    bridge._executor = Mock()
    bridge._executor.submit.side_effect = lambda fn, *args: fn(*args)
    bridge._people_executor = bridge._executor
    yield bridge
    bridge.store.close()


def test_enter_then_first_message_supplies_name_before_dispatch(bot):
    bot.perms.set_user("ou_person", role="成员")
    bot._on_p2p_entered(NS(event=NS(chat_id="oc_dm", operator_id=NS(open_id="ou_person"))))
    assert bot.perms.users()["ou_person"]["role"] == "成员"
    assert bot.store.get_chat_peer("oc_dm") == "ou_person"
    assert mentions.known_display_names() == {}
    # 进入时通讯录没有姓名。首条指令可以直接从消息补全，无须跑一轮模型。
    bot._lark_client.im.v1.message.get.return_value = response(items=[
        listed("ou_robot", "机器人", kind="app"), listed("ou_wrong", "别人"),
        listed("ou_person", "另一段会话", chat="oc_other"), listed("ou_person", "同事甲"),
    ])
    bot._ingest = Mock()
    data = NS(event=NS(message=NS(chat_id="oc_dm", message_id="om_one", chat_type="p2p",
                                  message_type="text", content='{"text":"/help"}', mentions=[]),
                       sender=NS(sender_type="user", sender_id=NS(open_id="ou_person"))))
    bot._on_message(data)
    assert mentions.known_display_names() == {"ou_person": "同事甲"}
    assert BridgeApp._p2p_label(NS(store=bot.store, perms=bot.perms), "oc_dm") == "单聊：同事甲"
    bot._ingest.assert_called_once()
    bot._on_message(data)
    bot._lark_client.im.v1.message.get.assert_called_once()


def test_registered_person_without_a_chat_uses_visible_directory_name(bot):
    bot.perms.set_user("ou_manual", role="开发")
    bot._lark_client.contact.v3.user.get.side_effect = lambda req: response(
        user=NS(name="同事戊") if req.user_id == "ou_manual" else None
    )
    bot._restore_direct_people()
    assert mentions.known_display_names() == {"ou_manual": "同事戊"}
    assert bot.perms.role_of("ou_manual") == "开发" and not bot.store.known_direct_chats()


def test_user_tab_can_display_two_people_with_the_same_name(bot):
    import tkinter as tk
    from tkinter import ttk

    for peer in ("ou_a", "ou_b", "ou_c"):
        bot.perms.set_user(peer, role="成员")
    bot._observe_direct_peer("oc_a", "ou_a", name="同事甲")
    bot._observe_direct_peer("oc_b", "ou_b", name="同事甲")
    root = tk.Tk()
    root.withdraw()
    try:
        app = BridgeApp.__new__(BridgeApp)
        app.bot = bot
        app.user_tree = ttk.Treeview(root, columns=("name", "open_id", "role", "extra"))
        app.user_name_box = ttk.Combobox(root)
        app.user_role_box = ttk.Combobox(root)
        app.denied_list = tk.Listbox(root)
        app._refresh_users(people_only=True)
        assert [app.user_tree.set(peer, "name") for peer in ("ou_a", "ou_b")] == ["同事甲", "同事甲"]
        assert "同事甲" not in app._known_people()
        app.user_tree.selection_set("ou_a")
        app.user_name_box.set("正在编辑的备注")
        bot._observe_direct_peer("oc_c", "ou_c", name="同事丙")
        app._refresh_users(people_only=True)
        assert app.user_tree.selection() == ("ou_a",)
        assert app.user_name_box.get() == "正在编辑的备注"
        assert app.user_tree.set("ou_c", "role") == "成员"
    finally:
        root.destroy()


@pytest.fixture
def user_page(bot, monkeypatch):
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.withdraw()
    try:
        app = BridgeApp.__new__(BridgeApp)
        app.bot = bot
        app._log = Mock()
        monkeypatch.setattr("bridge.ui.pages.messagebox.showerror",
                            lambda title, message: pytest.fail(f"{title}: {message}"))
        for name in ("user_id_var", "user_name_var", "user_role_var", "role_name_var"):
            setattr(app, name, tk.StringVar(root))
        app._build_users_page(ttk.Frame(root))
        yield app
    finally:
        root.destroy()


def test_chat_promotion_refreshes_open_user_form_without_losing_drafts(bot, user_page, monkeypatch):
    app = user_page
    key = "ou_member"
    bot.perms.set_user(key, role="成员", name="旧备注", allow=["send_files"], deny=["edit_memory"])
    app._refresh_users()
    app.user_tree.selection_set(key)
    app.user_tree.update()
    app.user_name_var.set("正在编辑的备注")
    bot._on_people_changed = Mock(side_effect=lambda: app._refresh_users(people_only=True))
    bot._agent_register_user("ou_owner", key, "开发", "")
    bot._on_people_changed.assert_called_once()
    assert app.user_tree.set(key, "role") == app.user_role_var.get() == "开发"
    assert app.role_cap_vars["edit_memory"].get()
    assert app.user_cap_vars["edit_memory"].get() == "按角色"
    assert app.user_cap_vars["send_files"].get() == "单独开"
    assert app.user_name_var.get() == "正在编辑的备注"
    app._save_user()
    assert bot.perms.users()[key]["name"] == "正在编辑的备注"
    # 编辑角色模板时另一个用户登记事件不能冲掉勾选或将旧角色回填给该人。
    app.role_cap_vars["manage_users"].set(True)
    bot._agent_register_user("ou_owner", key, "成员", "")
    assert app.user_role_var.get() == "成员"
    assert app.role_name_var.get() == "开发" and app.role_cap_vars["manage_users"].get()
    app._save_role()
    assert "manage_users" in bot.perms.roles()["开发"]
    assert app.user_role_var.get() == app.role_name_var.get() == "成员"
    assert not app._role_form_edited()
    # 后台草稿与飞书同时改同一字段时，过期表单不能盖掉刚保存的登记。
    app.user_role_var.set("二级管理员")
    bot._agent_register_user("ou_owner", key, "开发", "")
    assert app.user_role_var.get() == "二级管理员"
    error = Mock()
    monkeypatch.setattr("bridge.ui.pages.messagebox.showerror", error)
    app._save_user()
    error.assert_called_once()
    assert bot.perms.role_of(key) == "开发"


@pytest.mark.parametrize("registered", [True, False])
def test_denied_list_can_save_existing_and_new_users(bot, user_page, registered):
    key = "ou_blocked"
    if registered:
        bot.perms.set_user(key, role="成员", name="原备注", allow=["send_files"], deny=["use"])
    bot.denied_senders[key] = {}
    user_page._refresh_users()
    user_page.denied_list.selection_set(0)
    user_page._pick_denied()
    user_page.user_tree.update()
    assert user_page.user_id_var.get() == key
    if registered:
        assert user_page.user_name_var.get() == "原备注"
        assert user_page.user_cap_vars["send_files"].get() == "单独开"
        assert user_page.user_cap_vars["use"].get() == "单独关"
    user_page.user_role_var.set("开发")
    user_page._save_user()
    assert bot.perms.role_of(key) == "开发"
    assert bot.perms.can(key, "use")
    assert bot.perms.can(key, "send_files")
    assert ("send_files" in bot.perms.users()[key]["allow"]) == registered
    assert key not in bot.denied_senders


def test_typing_existing_user_id_loads_its_overrides(bot, user_page):
    bot.perms.set_user("ou_existing", role="成员", allow=["send_files"])
    user_page._refresh_users()
    user_page.user_id_var.set("ou_existing")
    user_page._resolve_typed_user()
    user_page.user_tree.update()
    assert user_page.user_cap_vars["send_files"].get() == "单独开"
    user_page.user_role_var.set("开发")
    user_page._save_user()
    assert bot.perms.can("ou_existing", "send_files")
    assert bot.perms.role_of("ou_existing") == "开发"
