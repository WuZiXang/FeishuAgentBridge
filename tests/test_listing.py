"""确认和计划都改成一条文字：不发表单，不带按钮，也不在这一轮里等用户。"""

from bridge.cursor.tools import ASK_LISTED_TEXT, PLAN_LISTED_TEXT, _interaction_tools
from bridge.feishu.cards import ask_listing_text, plan_listing_text
from bridge.feishu.gate import TurnGate


class _Context:
    def __init__(self, call_id: str) -> None:
        self.tool_call_id = call_id


def _gate(chat_type: str = "group"):
    gate = TurnGate("c1")
    gate.chat_type = chat_type
    posted: list[tuple[str, list[str]]] = []
    gate.on_post = lambda text, ids: posted.append((text, list(ids))) or "已发到当前对话。"
    return gate, posted


CONFIRM = {
    "title": "示例更新配置",
    "intro": "分支：demo_1.2.3\n模块：ExampleTask",
    "questions": [
        {"id": "env", "prompt": "环境", "kind": "text", "default": "演示环境"},
        {"id": "skill", "prompt": "技能 id\n没有就留空", "kind": "text", "default": ""},
        {
            "id": "go",
            "prompt": "要不要仍然执行",
            "kind": "single",
            "options": [{"id": "y", "label": "继续执行"}, {"id": "n", "label": "暂停"}],
        },
    ],
}


def test_ask_user_lists_the_content_and_returns_without_waiting():
    gate, posted = _gate()
    tools = _interaction_tools({"gate": gate})
    result = tools["ask_user"].execute({**CONFIRM, "mentions": ["ou_a"]}, _Context("call-1"))
    assert result == ASK_LISTED_TEXT
    # 没有进入等待：之后的留言不会被当成表单的回答。
    assert not gate.pending()
    assert len(posted) == 1
    text, mentions = posted[0]
    assert mentions == ["ou_a"]
    assert "**示例更新配置**" in text
    assert "分支：demo_1.2.3\n模块：ExampleTask" in text
    assert "1. **环境**：演示环境" in text
    assert "2. **技能 id**：（空）" in text
    assert "   没有就留空" in text
    assert "3. **要不要仍然执行**（选一个）" in text
    assert "   1) 继续执行" in text and "   2) 暂停" in text
    assert text.endswith("没问题就 @ 我回复「确认」。要改哪一项，@ 我写明改成什么。")
    assert "提交" not in text and "我再想想" not in text


def test_ask_user_retry_with_the_same_call_id_posts_once():
    gate, posted = _gate()
    tools = _interaction_tools({"gate": gate})
    for _ in range(2):
        assert tools["ask_user"].execute(CONFIRM, _Context("call-1")) == ASK_LISTED_TEXT
    assert len(posted) == 1
    tools["ask_user"].execute(CONFIRM, _Context("call-2"))
    assert len(posted) == 2


def test_ask_user_rejects_bad_mentions_before_posting():
    gate, posted = _gate()
    tools = _interaction_tools({"gate": gate})
    one = [{"id": "a", "prompt": "备注", "kind": "text"}]
    rejected = tools["ask_user"].execute({"questions": one, "mentions": ["ou_a", "名字"]}, None)
    assert "没有发出" in rejected and "名字" in rejected
    six = [f"ou_{index}" for index in range(6)]
    assert "没有发出" in tools["ask_user"].execute({"questions": one, "mentions": six}, None)
    assert tools["ask_user"].execute({"questions": []}, None) == "ask_user 缺少问题。"
    assert posted == []


def test_ask_user_tells_the_model_when_posting_fails():
    gate, _posted = _gate()

    def boom(_text, _ids):
        raise RuntimeError("发送被拒绝")

    gate.on_post = boom
    tools = _interaction_tools({"gate": gate})
    result = tools["ask_user"].execute(CONFIRM, _Context("call-1"))
    assert "没有发出：发送被拒绝" in result
    assert result != ASK_LISTED_TEXT


def test_submit_plan_posts_text_and_returns_without_waiting():
    gate, posted = _gate("p2p")
    tools = _interaction_tools({"gate": gate})
    result = tools["submit_plan"].execute(
        {
            "name": "改登录",
            "overview": "只动一处",
            "plan": "1. 改 A\n2. 测 B",
            "todos": [{"id": "1", "content": "改 A", "status": "pending"}],
        },
        _Context("plan-1"),
    )
    assert result == PLAN_LISTED_TEXT
    assert not gate.pending()
    text, mentions = posted[0]
    assert mentions == []
    assert text.startswith("**改登录**")
    assert "只动一处" in text and "1. 改 A\n2. 测 B" in text
    assert "- [待做] 改 A" in text
    assert text.endswith("同意就回复「接受」，我再开始做。要调整就直接留言写明改哪里。")


def test_listing_tail_depends_on_chat_type():
    one = {"questions": [{"id": "a", "prompt": "条数", "kind": "text", "default": "100"}]}
    assert ask_listing_text(one, "p2p").endswith("没问题就回复「确认」。要改哪一项，直接留言写明改成什么。")
    assert "@ 我" in ask_listing_text(one, "topic")
    assert "@ 我" in plan_listing_text({"plan": "x"}, "group")
    assert "@ 我" not in plan_listing_text({"plan": "x"}, "p2p")
