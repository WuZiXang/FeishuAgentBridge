import json

import pytest

from bridge.feishu.cards import post_body, result_card, status_card
from bridge.feishu.reply_links import delivery_requested, feishu_text


def test_feishu_messages_keep_web_links_and_code_without_exposing_local_targets():
    text = (
        "[明细](</E:/work/一 (1).xlsx>)、[图](..\\img\\plot.png) "
        "和 [飞书文档](https://example.org/doc)。\n"
        "[分析][ref]\n[ref]: file:///E:/work/report.pdf\n"
        "\x60[示例](./a.txt)\x60"
    )
    names = set()
    cleaned = feishu_text(text, names)
    assert names == {"一 (1).xlsx", "plot.png", "report.pdf"}
    assert cleaned == "明细、图 和 [飞书文档](https://example.org/doc)。\n分析\n\n\x60[示例](./a.txt)\x60"
    assert json.loads(post_body(text))["zh_cn"]["content"][0][0]["text"] == cleaned
    for card in (result_card(text), status_card(text)):
        assert card["body"]["elements"][0]["content"] == cleaned


def test_filesystem_links_are_text_and_never_opened():
    text = r"[数据](\\host\share\report.xlsx) ![截图](sandbox:/mnt/data/a.png) <file:///C:/tmp/a.csv>"
    assert feishu_text(text) == "数据 截图 a.csv"
    assert feishu_text("结论见 [技能](#skill)") == "结论见 [技能](#skill)"


def test_inline_code_labels_and_fences_do_not_hide_adjacent_links():
    code = "\x60\x60\x60md\n[示例](./sample.txt)\n\x60\x60\x60\x60"
    assert feishu_text(code + "\n[\x60表格\x60](</E:/work/report.xlsx>)") == code + "\n\x60表格\x60"
    assert feishu_text('<a href="file:///D:/work/report.pdf">报告</a>') == "报告"


@pytest.mark.parametrize(("before", "after"), [
    ("前面\n[结论]: 可以合入\n后面", "前面\n[结论]: 可以合入\n后面"),
    ("见 [^1]\n[^1]: 这是注释", "见 [^1]\n[^1]: 这是注释"),
    ("[注意]: 见 file:///C:/a/report.xlsx 谢谢", "[注意]: 见 report.xlsx 谢谢"),
    ("[下载](www.example.org/report.xlsx)", "[下载](www.example.org/report.xlsx)"),
    ("[官网](example.org/help)", "[官网](example.org/help)"),
    ("\x60\x60\x60\r\n[示例](./a.txt)\r\n\x60\x60\x60\r\n[报告](file:///C:/example/report.xlsx)",
     "\x60\x60\x60\r\n[示例](./a.txt)\r\n\x60\x60\x60\r\n报告"),
    (r"请看 C:\example\报告.xlsx 和 \\host\share\图.png。", "请看 报告.xlsx 和 图.png。"),
    (r"<\\host\share\图.png> <./报告.xlsx> </mnt/data/a.png>", "图.png 报告.xlsx a.png"),
    ("vscode://file/e:/example/plan.xlsx:12:3", "plan.xlsx"),
    ("<vscode://file/e:/example/plan.xlsx:12:3>", "plan.xlsx"),
    ("file:///C:/Program Files/a.xlsx", "a.xlsx"),
    ("file:///C:/a/report.xlsx.", "report.xlsx."),
])
def test_reviewed_link_and_prose_cases(before, after):
    assert feishu_text(before) == after


@pytest.mark.parametrize("question", ["发现文件里的问题", "没有附件", "请发布文档", "解释这个设置"])
def test_citing_a_document_does_not_request_delivery(question):
    assert not delivery_requested(question, "见 [说明](docs/说明.md)，详见《说明.md》。")
