"""把 ask_user 的题目填进 layouts 目录里的模板。模板是可重复的竖排，不是某一次发出去的卡片。"""

from __future__ import annotations

import json
import re
from typing import Any

from bridge.paths import ROOT

LAYOUTS_DIR = ROOT / "layouts"
CONFIRM_LAYOUT_ID = "confirm-text-stack"
DEFAULT_LAYOUT_ID = "form-stack"
_LAYOUT_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_ALLOWED_KEYS = {
    "id",
    "hint",
    "choice_hint",
    "intro_label",
    "later",
    "text_only",
    "choice_preview",
    "empty_placeholder",
    "submit",
}


def _questions(spec: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for item in (spec.get("questions") or []) if isinstance(item, dict)]


def is_confirm_shape(spec: dict[str, Any]) -> bool:
    """所有问题都用文本框、允许稍后答复时使用确认表。"""
    from bridge.feishu.cards import question_kind

    questions = _questions(spec)
    if not spec.get("allow_later") or not questions:
        return False
    return all(question_kind(question) == "text" for question in questions)


def resolve_layout(spec: dict[str, Any], requested: str = "") -> tuple[str, str]:
    """返回 (布局 id, 错误)。有错误时卡片还没发。确认表一律用固定 id。"""
    raw = (requested or "").strip()
    if is_confirm_shape(spec):
        # 确认表固定用这一份。传错 id、甚至传了路径，也不要拦住这张表。
        layout_id = CONFIRM_LAYOUT_ID
    elif raw and not _LAYOUT_ID_RE.fullmatch(raw):
        return "", "布局 id 只能是小写字母、数字和短横线。先看布局说明，不要编路径。"
    elif raw:
        layout_id = raw
    else:
        layout_id = DEFAULT_LAYOUT_ID
    try:
        layout = load_layout(layout_id)
    except ValueError as exc:
        return "", str(exc)
    if layout.get("text_only") and not _all_text(spec):
        return "", f"{layout_id} 只收文本框。这张里有选择，改用 {DEFAULT_LAYOUT_ID}。"
    return layout_id, ""


def load_layout(layout_id: str) -> dict[str, Any]:
    if not _LAYOUT_ID_RE.fullmatch(layout_id or ""):
        raise ValueError("布局 id 只能是小写字母、数字和短横线。")
    path = LAYOUTS_DIR / f"{layout_id}.json"
    if not path.is_file():
        raise ValueError(f"没有布局 {layout_id}。先看布局说明。现有提问用 {DEFAULT_LAYOUT_ID}。")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"布局 {layout_id} 读不了：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"布局 {layout_id} 不是一份 JSON 对象。")
    unknown = sorted(set(data) - _ALLOWED_KEYS)
    if unknown:
        raise ValueError(
            f"布局 {layout_id} 用了还没接上的字段：{'、'.join(unknown)}。卡片没发。"
            "按钮、勾选、并排不能只写进 JSON。"
        )
    if str(data.get("id") or "") != layout_id:
        raise ValueError(f"布局 {layout_id} 的 id 和文件名不一致。")
    if str(data.get("submit") or "") != "提交":
        raise ValueError(f"布局 {layout_id} 的提交按钮必须写「提交」。")
    data["later"] = bool(data.get("later"))
    data["text_only"] = bool(data.get("text_only"))
    data["choice_preview"] = bool(data.get("choice_preview"))
    return data


def _all_text(spec: dict[str, Any]) -> bool:
    from bridge.feishu.cards import question_kind

    questions = _questions(spec)
    return bool(questions) and all(question_kind(question) == "text" for question in questions)
