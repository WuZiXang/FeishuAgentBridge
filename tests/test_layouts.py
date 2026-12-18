import json

from bridge.feishu.cards import ask_card
from bridge.feishu.layouts import CONFIRM_LAYOUT_ID, resolve_layout


def _form(card):
    return next(item for item in card["body"]["elements"] if item.get("tag") == "form")


def _texts(card):
    return [item.get("content") for item in card["body"]["elements"] if item.get("tag") == "markdown"]


def test_confirm_shape_forces_the_fixed_layout():
    spec = {
        "allow_later": True,
        "questions": [
            {"id": "env", "prompt": "环境", "kind": "text", "default": "演示环境"},
            {"id": "push", "prompt": "推送", "kind": "text", "default": "否"},
        ],
    }
    layout_id, err = resolve_layout(spec, "../secrets")
    assert err == ""
    assert layout_id == CONFIRM_LAYOUT_ID
    card = ask_card({**spec, "title": "确认", "intro": "- 分支：trunk", "layout": layout_id}, "tok")
    texts = _texts(card)
    assert texts[0] == "**已经确定，不用改**"
    assert texts[1] == "- 分支：trunk"
    assert "每一格都要核对" in texts[2]
    form = _form(card)
    inputs = [item for item in form["elements"] if item.get("tag") == "input"]
    assert [item["name"] for item in inputs] == ["q0", "q1"]
    assert inputs[0]["default_value"] == "演示环境"
    assert inputs[1]["default_value"] == "否"
    assert all(item["placeholder"]["content"] == "没有就留空" for item in inputs)
    assert all(item["required"] is False for item in inputs)
    assert "select_static" not in json.dumps(form, ensure_ascii=False)
    button = card["body"]["elements"][-1]
    assert button["text"]["content"] == "我再想想"
    assert button["tag"] == "button"
    assert "form" not in button


def test_short_choices_are_listed_above_the_dropdown():
    card = ask_card(
        {
            "title": "确认上传",
            "intro": "- 仓库：svn://example.test\n- 路径：trunk",
            "questions": [
                {
                    "id": "ok",
                    "prompt": "要不要按这份清单上传",
                    "kind": "single",
                    "options": [{"id": "yes", "label": "上传"}, {"id": "no", "label": "先不传"}],
                }
            ],
        },
        "tok",
    )
    form = _form(card)
    markdown = [item["content"] for item in form["elements"] if item.get("tag") == "markdown"]
    assert markdown[0] == "**1. 要不要按这份清单上传**"
    assert markdown[1] == "<font color='grey'>单选 · 可选：上传、先不传</font>"
    assert form["elements"][-1]["text"]["content"] == "提交"
    assert card["body"]["elements"][-1]["tag"] == "form"


def test_long_or_many_choices_stay_in_the_dropdown():
    options = [{"id": str(i), "label": f"选项{i}"} for i in range(7)]
    card = ask_card(
        {"questions": [{"id": "m", "prompt": "选一个", "kind": "single", "options": options}]},
        "tok",
    )
    markdown = [item["content"] for item in _form(card)["elements"] if item.get("tag") == "markdown"]
    assert not any("可选：" in str(item) for item in markdown)
    long = ask_card(
        {
            "questions": [
                {
                    "id": "m",
                    "prompt": "选一个",
                    "kind": "single",
                    "options": [
                        {"id": "a", "label": "这是一个写得很长的选项名称用来占满一行"},
                        {"id": "b", "label": "短"},
                    ],
                }
            ]
        },
        "tok",
    )
    markdown = [item["content"] for item in _form(long)["elements"] if item.get("tag") == "markdown"]
    assert not any("可选：" in str(item) for item in markdown)


def test_unknown_template_field_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.feishu.layouts.LAYOUTS_DIR", tmp_path)
    (tmp_path / "buttons.json").write_text(
        json.dumps({"id": "buttons", "submit": "提交", "present": "buttons"}, ensure_ascii=False),
        encoding="utf-8",
    )
    layout_id, err = resolve_layout(
        {"questions": [{"id": "a", "prompt": "分支", "kind": "text"}]},
        "buttons",
    )
    assert layout_id == ""
    assert "present" in err
