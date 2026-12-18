from bridge.store import SessionStore


def test_close_twice_keeps_one_retired_generation_and_reopens_next(tmp_path):
    store = SessionStore(tmp_path)
    store.upsert("om_topic", chat_type="group", agent_id="agent-1", feishu_chat_id="oc_group")
    store.append_turn("om_topic", "user", "第一代的问题")
    store.append_turn("om_topic", "assistant", "第一代的回复")

    first = store.remove("om_topic")
    assert first["seq"] == 1
    assert first["turns"][0]["text"] == "第一代的问题"
    assert store.get("om_topic") is None
    assert store.is_forgotten("agent-1")
    assert store.remove("om_topic") is None

    reopened = store.upsert("om_topic", chat_type="group", last_prompt="第二代")
    assert reopened["seq"] == 2
    assert reopened["turns"] == []
    assert reopened["agent_id"] is None
    store.append_turn("om_topic", "user", "第二代的问题")

    assert [row["seq"] for row in store.history_page().rows] == [1]
    assert store.history_detail("om_topic", 1)["turns"][1]["text"] == "第一代的回复"
    assert store.get("om_topic")["turns"][0]["text"] == "第二代的问题"
    assert store.list_sessions()[0]["seq"] == 2


def test_delivered_ids_follow_the_agent_and_survive_turn_trim(tmp_path):
    store = SessionStore(tmp_path)
    store.upsert("om_topic", chat_type="group", agent_id="agent-1")
    assert store.delivered_message_ids("om_topic") == set()

    store.note_delivered_messages("om_topic", ["om_root", "om_root", ""])
    store.note_delivered_messages("om_topic", ["om_next"])
    assert store.delivered_message_ids("om_topic") == {"om_root", "om_next"}

    for index in range(201):
        store.append_turn("om_topic", "user", f"第{index}句")
    assert len(store.get("om_topic")["turns"]) == 200
    assert store.delivered_message_ids("om_topic") == {"om_root", "om_next"}

    store.upsert("om_topic", agent_id="agent-2")
    assert store.delivered_message_ids("om_topic") == set()
    store.note_delivered_messages("om_topic", ["om_old"])
    store.upsert("om_topic", clear_agent=True)
    assert store.get("om_topic")["agent_id"] is None
    assert store.delivered_message_ids("om_topic") == set()

    store.note_delivered_messages("om_topic", [f"om_{index}" for index in range(3)])
    assert store.delivered_message_ids("om_topic") == {"om_0", "om_1", "om_2"}
    store.enqueue_pending_messages("om_topic", ["om_0", "om_next", "om_tail"])
    assert store.take_pending_messages("om_topic", 1) == ["om_next"]
    assert store.has_pending_messages("om_topic")
    store.remember_message_links("om_topic", {"om_0": ["om_tail", "om_new"]})
    assert store.message_links("om_topic", "om_0") == ["om_tail", "om_new"]

    again = SessionStore(tmp_path)
    assert again.delivered_message_ids("om_topic") == {"om_0", "om_1", "om_2"}
    assert again.has_pending_messages("om_topic")
    again.requeue_inflight_messages("om_topic")
    assert again.take_pending_messages("om_topic", 10)[0] == "om_next"


def test_pending_aside_survives_restart_and_resets_with_new_generation(tmp_path):
    store = SessionStore(tmp_path)
    store.upsert("om_topic", chat_type="group", feishu_chat_id="oc_group")
    store.add_pending_aside("om_topic", "ou_a: 111")
    store.add_pending_aside("om_topic", "ou_a: 再次测试")

    again = SessionStore(tmp_path)
    assert again.take_pending_aside("om_topic") == ["ou_a: 111", "ou_a: 再次测试"]
    assert again.take_pending_aside("om_topic") == []

    again.add_pending_aside("om_topic", "ou_a: 旧对话的留言")
    again.remove("om_topic")
    again.upsert("om_topic", chat_type="group")
    assert again.take_pending_aside("om_topic") == []


def test_group_settings_survive_closing_a_topic(tmp_path):
    store = SessionStore(tmp_path)
    store.set_group_default("oc_group", str(tmp_path / "workspace"))
    store.set_group_reply_mode("oc_group", "group")
    store.add_group_topic("oc_group", thread_id="omt_1", root_id="om_root", conv_id="om_topic")
    store.upsert("om_topic", chat_type="group", feishu_chat_id="oc_group")
    store.remove("om_topic")

    again = SessionStore(tmp_path)
    assert again.get("om_topic") is None
    assert again.get_group_default("oc_group") == str(tmp_path / "workspace")
    assert again.get_group_reply_mode("oc_group") == "group"
    assert again.list_group_topics()["oc_group"][0]["thread_id"] == "omt_1"


def test_taken_aside_can_be_put_back_in_front(tmp_path):
    store = SessionStore(tmp_path)
    store.upsert("om_topic", chat_type="group", feishu_chat_id="oc_group")
    store.add_pending_aside("om_topic", "ou_a: 第一句")
    taken = store.take_pending_aside("om_topic")
    store.add_pending_aside("om_topic", "ou_a: 这一轮期间又说的")
    store.restore_pending_aside("om_topic", taken)
    store.restore_pending_aside("om_topic", [])
    assert SessionStore(tmp_path).take_pending_aside("om_topic") == ["ou_a: 第一句", "ou_a: 这一轮期间又说的"]


def test_quote_cursor_survives_restart_and_resets_with_a_new_agent(tmp_path):
    store = SessionStore(tmp_path)
    store.upsert("om_topic", chat_type="group", feishu_chat_id="oc_group")
    store.set_quote_cursor("om_topic", {"threads": [{"id": "omt_1", "token": "p2"}]})
    again = SessionStore(tmp_path)
    assert again.quote_cursor("om_topic") == {"threads": [{"id": "omt_1", "token": "p2"}]}
    again.clear_delivered_messages("om_topic", keep_pending=True)
    assert again.quote_cursor("om_topic") == {}
    assert again.quote_cursor("om_missing") == {}


def test_history_sources_survive_restart_and_reject_late_pages(tmp_path):
    store = SessionStore(tmp_path)
    seq = store.upsert("group", chat_type="group")["seq"]
    refs = {"h-a": {"kind": "file", "message_id": "om_source", "key": "resource"}}
    assert store.save_history_refs("group", refs, previous_cursor={}, next_cursor={"page": "next"})
    store.close()
    store = SessionStore(tmp_path)
    assert store.history_catalog("group") == refs
    assert not store.save_history_refs("group", {}, previous_cursor={}, next_cursor={})
    store.remove("group")
    store.upsert("group", chat_type="group")
    with store.generation("group", seq):
        assert not store.save_history_refs("group", refs)
    assert store.history_catalog("group") == {}
