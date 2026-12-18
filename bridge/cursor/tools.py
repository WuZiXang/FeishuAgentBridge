from __future__ import annotations

import json
import os
from typing import Any, Collection, Mapping


# 不发表单，也不在这一轮里等用户。内容用一条文字列出去，用户确认或修改时再留言，那是下一轮。
ASK_LISTED_TEXT = (
    "已把这些内容用一条文字列给用户，没有表单，这一轮不会等到回复。"
    "现在用一句话结束这一轮，不要把清单再抄一遍。"
    "要等这些内容确认后才能做的写入、上传、触发，这一轮都不要做，也不要把任何一项当成已经确认。"
    "用户之后留言时是新的一轮：说确认，就按列出的内容做；写了改动，就按改动后的做；没提到的项按列出的值。"
)
PLAN_LISTED_TEXT = (
    "计划已用一条文字发给用户，没有按钮，这一轮不会等到回复。"
    "现在用一句话结束这一轮，不要改文件，不要把计划再抄一遍。"
    "用户之后留言时是新的一轮：说接受，就按这份计划做；写了修改意见，先改计划再发一次。"
)


def _post_listing(gate: Any, call_id: str, text: str, mentions: list[str]) -> str:
    """把清单或计划发到当前对话。成功返回空串，失败返回原因。

    同一次工具调用被重试时带着同一个 call_id，只发一次。
    """
    callback = getattr(gate, "on_post", None)
    if not callable(callback):
        return "当前没有发消息通道"
    sent = getattr(gate, "listed_calls", None)
    if sent is None:
        sent = set()
        try:
            gate.listed_calls = sent
        except AttributeError:
            pass
    if call_id and call_id in sent:
        return ""
    try:
        callback(text, list(mentions or []))
    except Exception as exc:
        return str(exc)
    if call_id:
        sent.add(call_id)
    return ""


def _tool_call_id(context: Any) -> str:
    """同一次工具调用重试时带着同一个 id。空着就按新的一次处理。"""
    return str(getattr(context, "tool_call_id", "") or "").strip()


def _interaction_tools(slot: Mapping[str, Any], names: Collection[str] | None = None) -> dict[str, Any]:
    """slot 每一轮都换成这一轮的回调。缓存的对话句柄沿用同一个 slot，调用时按名字取最新的。
    names 给出时只注册这几个工具，模型看不到其余的。"""

    def current(name: str) -> Any:
        return slot.get(name)

    def lacks(cap: str) -> str:
        """缺少本轮权限信息时拒绝受限工具。协作通道只开放单独注册的目录切换回调。"""
        gate = slot.get("gate")
        if gate is None and cap == "bind_workspace" and names and set(names) == {"bind_workspace"}:
            return ""
        check = getattr(gate, "can", None)
        if callable(check) and check(cap):
            return ""
        from bridge.permissions import CAP_NAMES

        return (
            f"没有做。这一轮的发送者没有「{CAP_NAMES.get(cap, cap)}」权限。"
            "不要换别的办法去做，直接告诉用户没有这项权限。"
        )

    from cursor_sdk import CustomTool

    question_schema = {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "intro": {
                "type": "string",
                "description": "清单顶部的说明，保留换行。已经确定、不用改的内容放这里，一行一项。可改的项不要放这里。",
            },
            "mentions": {
                "type": "array",
                "items": {"type": "string"},
                "description": "要在这条清单上 @ 的 open_id，形如 ou_。先 lookup_mentions。最多 5 个。不合法或超过 5 个就不发。",
            },
            "questions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "prompt": {"type": "string"},
                        "kind": {
                            "type": "string",
                            "description": "single 选一个，multiple 可多选，text 是一项内容。要列出当前值让用户确认或改，用 text。",
                        },
                        "placeholder": {"type": "string"},
                        "default": {
                            "type": "string",
                            "description": "这一项现在打算用的值，会原样列给用户。用户没提到这一项就按这个值。",
                        },
                        "required": {"type": "boolean"},
                        "allow_multiple": {"type": "boolean"},
                        "options": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "id": {"type": "string"},
                                    "label": {"type": "string"},
                                },
                                "required": ["id", "label"],
                            },
                        },
                    },
                    "required": ["id", "prompt"],
                },
            },
        },
        "required": ["questions"],
    }

    def ask_user(args: Mapping[str, Any], _context: Any) -> str:
        gate = current("gate")
        if gate is None:
            return "当前没有飞书回传通道，请直接在回复里说明需要用户决定的点。"
        questions = []
        for index, item in enumerate(args.get("questions") or [], start=1):
            if not isinstance(item, Mapping):
                continue
            kind = str(item.get("kind") or "").strip().lower()
            options = []
            for opt_index, option in enumerate(item.get("options") or [], start=1):
                if not isinstance(option, Mapping):
                    continue
                label = str(option.get("label") or option.get("id") or opt_index)
                options.append({"id": str(option.get("id") or label), "label": label})
            allow_multiple = bool(item.get("allow_multiple")) or kind in {"multiple", "multi"}
            if kind in {"text", "input", "string"} or not options:
                kind = "text"
                options = []
                allow_multiple = False
            elif allow_multiple:
                kind = "multiple"
            else:
                kind = "single"
            question = {
                "id": str(item.get("id") or index),
                "prompt": str(item.get("prompt") or ("请填写" if kind == "text" else "请选择")),
                "kind": kind,
                "allow_multiple": allow_multiple,
                "options": options,
                "placeholder": str(item.get("placeholder") or ""),
            }
            if "required" in item:
                question["required"] = bool(item.get("required"))
            if "default" in item:
                question["default"] = str(item.get("default") or "")
            questions.append(question)
        if not questions:
            return "ask_user 缺少问题。"
        spec: dict[str, Any] = {"title": str(args.get("title") or "需要你回复"), "questions": questions}
        intro = str(args.get("intro") or "").strip()
        if intro:
            spec["intro"] = intro
        raw_mentions = args.get("mentions")
        if raw_mentions is None:
            spec["mentions"] = []
        else:
            if isinstance(raw_mentions, str):
                raw_mentions = [raw_mentions]
            if not isinstance(raw_mentions, list):
                return "没有发出。mentions 不是名单。"
            from bridge.feishu.turn import filter_mention_ids

            kept, dropped = filter_mention_ids(raw_mentions, limit=5)
            if dropped:
                return "没有发出。这些没有留下：" + "、".join(dropped)
            spec["mentions"] = kept
        from bridge.feishu.cards import ask_listing_text

        text = ask_listing_text(spec, str(getattr(gate, "chat_type", "") or ""))
        failed = _post_listing(gate, _tool_call_id(_context), text, spec["mentions"])
        if failed:
            return f"没有发出：{failed}。把这些内容直接写在回复里，然后结束这一轮。"
        return ASK_LISTED_TEXT

    def submit_plan(args: Mapping[str, Any], _context: Any) -> str:
        gate = current("gate")
        if gate is None:
            return "当前不能向飞书确认计划，请把计划直接写在回复里。"
        todos = []
        for item in args.get("todos") or []:
            if isinstance(item, Mapping):
                todos.append(
                    {
                        "id": str(item.get("id") or ""),
                        "content": str(item.get("content") or ""),
                        "status": str(item.get("status") or "pending"),
                    }
                )
        from bridge.feishu.cards import plan_listing_text

        text = plan_listing_text(
            {
                "name": str(args.get("name") or "计划"),
                "overview": str(args.get("overview") or ""),
                "plan": str(args.get("plan") or ""),
                "todos": todos,
            },
            str(getattr(gate, "chat_type", "") or ""),
        )
        failed = _post_listing(gate, _tool_call_id(_context), text, [])
        if failed:
            return f"没有发出：{failed}。把计划直接写在回复里，然后结束这一轮，不要改文件。"
        return PLAN_LISTED_TEXT

    def update_todos(args: Mapping[str, Any], _context: Any) -> str:
        gate = current("gate")
        items = []
        for item in args.get("todos") or []:
            if isinstance(item, Mapping):
                items.append(
                    {
                        "content": str(item.get("content") or ""),
                        "status": str(item.get("status") or "pending"),
                    }
                )
        if gate is not None:
            gate.todos(items)
        return json.dumps({"outcome": "accepted", "count": len(items)}, ensure_ascii=False)

    def report_image(args: Mapping[str, Any], _context: Any) -> str:
        gate = current("gate")
        path = str(args.get("path") or "")
        description = str(args.get("description") or "")
        refused = lacks("send_files")
        if refused:
            return refused
        if not path:
            return "缺少 path。"
        if gate is None:
            return "没有发出。当前没有飞书回传通道。"
        if not os.path.isfile(path):
            return f"没有发出。找不到这个文件：{path}。先把图片写进发件箱，再用它的完整路径调用。"
        gate.report_image(path, description)
        return "已通知飞书发送这张图。"

    def set_reply_mentions(args: Mapping[str, Any], _context: Any) -> str:
        gate = current("gate")
        if gate is None:
            return "没有记下。"
        raw = args.get("mentions")
        if raw is None:
            raw = []
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list):
            return "没有记下。mentions 不是名单。"
        from bridge.feishu.turn import filter_mention_ids

        kept, dropped = filter_mention_ids(raw, limit=4)
        gate.reply_mentions = kept
        gate.notify_reply_mentions = bool(kept) and args.get("notify") is True
        kept_text = "、".join(kept) if kept else "没有"
        dropped_text = "、".join(dropped) if dropped else "没有"
        when = "本轮正常结束时在群聊正式回复中 @" if gate.notify_reply_mentions else "等得久的群聊正式回复才 @"
        return f"留下：{kept_text}。没留下：{dropped_text}。{when}。单聊、用户自己停止时都不 @。"

    def post_chat(args: Mapping[str, Any], _context: Any) -> str:
        gate = current("gate")
        text = str(args.get("text") or "").strip()
        if gate is None:
            return "没有发出。当前没有对话。"
        if not text:
            return "没有发出。正文是空的。"
        callback = getattr(gate, "on_post", None)
        if not callable(callback):
            return "没有发出。当前没有发消息通道。"
        raw = args.get("mentions") or []
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list):
            return "没有发出。mentions 不是名单。"
        from bridge.feishu.turn import filter_mention_ids

        kept, dropped = filter_mention_ids(raw, limit=5)
        try:
            sent = str(callback(text, kept))
        except Exception as exc:
            return f"没有发出：{exc}"
        if dropped:
            sent += " 这些没有 @：" + "、".join(dropped)
        return sent

    def lookup_mentions_tool(args: Mapping[str, Any], _context: Any) -> str:
        from bridge.feishu.mentions import lookup_mentions

        raw = args.get("names") if isinstance(args, Mapping) else None
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list):
            return "没有要查的名字。"
        return lookup_mentions([str(item) for item in raw])

    def bind_workspace_tool(args: Mapping[str, Any], _context: Any) -> str:
        callback = current("bind_workspace")
        target = str(args.get("target") or "").strip()
        refused = lacks("bind_workspace")
        if refused:
            return refused
        if callback is None:
            return "切换失败：当前没有工作区切换通道。当前绑定没有改。"
        try:
            return str(callback(target))
        except Exception as exc:
            return f"切换失败：{exc}。当前绑定没有改。"

    def get_chat_name_tool(_args: Mapping[str, Any], _context: Any) -> str:
        callback = current("chat_name")
        if callback is None:
            return "当前没有群名通道，拿不到群名。"
        try:
            return str(callback())
        except Exception as exc:
            return f"获取群名失败：{exc}"

    def get_chat_memory_tool(_args: Mapping[str, Any], _context: Any) -> str:
        callback = current("chat_memory_get")
        if callback is None:
            return "当前没有记忆通道。"
        try:
            return str(callback())
        except Exception as exc:
            return f"读取记忆失败：{exc}"

    def set_chat_memory_tool(args: Mapping[str, Any], _context: Any) -> str:
        callback = current("chat_memory_set")
        refused = lacks("edit_memory")
        if refused:
            return refused
        if callback is None:
            return "没有改。当前没有记忆通道。"
        if "content" not in args or args.get("content") is None:
            return "没有改。缺少 content。要清空就传空字符串。"
        try:
            return str(callback(str(args.get("content"))))
        except Exception as exc:
            return f"没有改：{exc}。记忆保持原样，把原因告诉用户。"

    def list_chat_members_tool(_args: Mapping[str, Any], _context: Any) -> str:
        callback = current("chat_members")
        if callback is None:
            return "当前没有群成员通道，拿不到成员。"
        try:
            return str(callback())
        except Exception as exc:
            return f"获取群成员失败：{exc}"

    def read_group_messages_tool(args: Mapping[str, Any], _context: Any) -> str:
        callback = current("read_group_history")
        if callback is None:
            return "当前没有群历史通道，读不到消息。"
        raw_limit = args.get("limit", 200)
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            limit = 200
        related = args.get("related_to_me")
        if isinstance(related, str):
            related = related.strip().lower() in {"1", "true", "yes", "y", "是"}
        else:
            related = bool(related)
        def flag(value: Any) -> bool:
            if isinstance(value, str):
                return value.strip().lower() in {"1", "true", "yes", "y", "是"}
            return bool(value)

        try:
            return str(callback(limit, related, flag(args.get("continue")), flag(args.get("continue_quotes"))))
        except Exception as exc:
            return f"读取历史消息失败：{exc}"

    def checked_read(args: Mapping[str, Any], cap: str, callback_name: str, unavailable: str) -> str:
        from bridge.permissions import CAP_NAMES, denied_text

        gate = current("gate")
        callback = getattr(gate, callback_name, None)
        if gate is None:
            return unavailable

        def read_status() -> str:
            if gate is not current("gate") or gate.stop_event.is_set():
                return "本轮读取已结束。"
            can = getattr(gate, "can", None)
            if not callable(can):
                return f"本轮无法核验「{CAP_NAMES[cap]}」权限。"
            return "" if can(cap) else denied_text(cap)

        status = read_status()
        if status:
            return status
        if not callable(callback):
            return unavailable
        try:
            result = callback(dict(args))
        except Exception as exc:
            result = f"读取失败：{exc}"
        return read_status() or result

    def read_document_tool(args: Mapping[str, Any], _context: Any) -> str:
        return checked_read(args, "lark_read", "on_read_document", "本轮的飞书文档读取通道不可用。")

    def download_history_media_tool(args: Mapping[str, Any], _context: Any) -> str:
        callback = current("download_history_media")
        if callback is None:
            return "当前没有历史附件通道，下不了历史图片或文件。"
        try:
            return str(callback(args.get("ids")))
        except Exception as exc:
            return f"下载失败：{exc}"

    def set_reply_mode_tool(args: Mapping[str, Any], _context: Any) -> str:
        callback = current("set_reply_mode")
        mode = str(args.get("mode") or "").strip()
        refused = lacks("bind_chat")
        if refused:
            return refused
        if callback is None:
            return "没有改。当前没有回复方式通道。"
        try:
            return str(callback(mode))
        except Exception as exc:
            return f"没有改：{exc}"

    def open_topic_tool(_args: Mapping[str, Any], _context: Any) -> str:
        callback = current("open_topic")
        if callback is None:
            return "没有开话题。当前没有话题通道。"
        try:
            return str(callback())
        except Exception as exc:
            return f"没有开话题：{exc}"

    def bind_group_default_tool(args: Mapping[str, Any], _context: Any) -> str:
        callback = current("bind_group_default")
        target = str(args.get("target") or "").strip()
        refused = lacks("bind_chat")
        if refused:
            return refused
        if callback is None:
            return "设置失败：当前没有群默认目录通道。群默认和当前话题都没有改。"
        try:
            return str(callback(target))
        except Exception as exc:
            return f"设置失败：{exc}。群默认和当前话题都没有改。"

    def bind_chat_agent_tool(args: Mapping[str, Any], _context: Any) -> str:
        callback = current("bind_chat_agent")
        refused = lacks("bind_chat")
        if refused:
            return refused
        if callback is None:
            return "没有改。当前没有这个通道。"

        def field(name: str) -> str | None:
            # 没传就是不动这一项；传了空串是清掉、回到全局默认。
            return None if name not in args or args.get(name) is None else str(args.get(name)).strip()

        try:
            fast = field("fast")
            target = field("fast_backend")
            if target is not None and (target not in ("cursor", "codex") or fast is None):
                return "没有改：fast_backend 要和 fast 一起使用，填 cursor 或 codex。"
            speed = {}
            if fast is not None:
                if fast not in ("true", "false", "ultrafast", ""):
                    return "没有改：fast 只能填 true、false、ultrafast 或空串（跟随全局）。"
                if fast == "ultrafast" and target == "cursor":
                    return "没有改：Cursor 不支持 Ultrafast，仅 Codex 支持。"
                speed[f"{target}_fast" if target else "fast"] = fast
            return str(callback(field("backend"), field("model"), field("effort"), **speed))
        except Exception as exc:
            return f"没有改：{exc}"

    def register_user_tool(args: Mapping[str, Any], _context: Any) -> str:
        callback = current("register_user")
        refused = lacks("manage_users")
        if refused:
            return refused
        if callback is None:
            return "没有登记。当前没有这个通道。"
        try:
            return str(
                callback(
                    str(args.get("open_id") or "").strip(),
                    str(args.get("role") or "").strip(),
                    str(args.get("name") or "").strip(),
                )
            )
        except Exception as exc:
            return f"没有登记：{exc}。名单没有变，把原因告诉用户，不要换别的办法。"

    tools = {
        "register_user": CustomTool(
            description=(
                "把一个飞书用户登记为机器人的使用者，或改他的角色。用户明确要求登记某人、给某人开通、改某人角色时才调用。"
                "open_id 形如 ou_，先用 lookup_mentions 按名字查；同名未唯一时先问用户，不要猜。name 填他的显示名。"
                "role 填角色名，例如 二级管理员、开发、成员。只能登记成权限比这一轮发送者低的角色，"
                "能不能登记由桥判断，被拒绝就把原因原样告诉用户。"
                "不能登记成管理员，不能改自己，不能改权限不低于自己的人。"
                "单独开关某一项能力、删除用户要管理员在窗口「用户」页做，这个工具做不了。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "open_id": {"type": "string"},
                    "role": {"type": "string"},
                    "name": {"type": "string"},
                },
                "required": ["open_id", "role"],
            },
            execute=register_user_tool,
        ),
        "ask_user": CustomTool(
            description=(
                "把要用户确认或选择的内容用一条文字列到当前对话，立刻返回，不等用户。没有表单，也没有按钮。"
                "调用之后用一句话结束这一轮。要等确认才能做的写入、上传、触发，这一轮不要做。"
                "用户之后留言确认或写出改动，那是新的一轮，到那时再按留言做。不要在用户回答前假设结论。"
                "要列出当前值让用户确认或改的项用 kind=text，default 写打算用的值。"
                "要用户挑的用 kind=single 或 multiple，并给出 options。一条清单里可以混着用。"
                "已经确定、不用用户改的内容放 intro，一行一项。prompt 第一行只写这一项的名字，背景另起一行。"
                "要别人确认时，mentions 填 lookup_mentions 返回的 open_id，@ 写在这条清单上，不另发消息。不传就不 @。"
            ),
            input_schema=question_schema,
            execute=ask_user,
        ),
        "submit_plan": CustomTool(
            description=(
                "把计划用一条文字发到当前对话，立刻返回，不等用户，没有按钮。"
                "调用之后用一句话结束这一轮，不要改文件。"
                "用户之后留言接受或写出修改意见，那是新的一轮：接受了再按计划做，有修改意见就先改计划再发一次。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "overview": {"type": "string"},
                    "plan": {"type": "string"},
                    "todos": {"type": "array"},
                },
                "required": ["plan"],
            },
            execute=submit_plan,
        ),
        "update_todos": CustomTool(
            description="把当前待办同步到飞书，不需要用户回复。",
            input_schema={
                "type": "object",
                "properties": {"todos": {"type": "array"}},
                "required": ["todos"],
            },
            execute=update_todos,
        ),
        "post_chat": CustomTool(
            description=(
                "往当前这一轮的对话发一条文字消息。话题里发在话题内，群聊发在群里，单聊发在单聊。"
                "不要传对话 id。仅在用户要求中途通知时使用，最终结论放在正式回复里。"
                "正文写短句，不要贴全部字段，也不要把这句再抄进正式回复。"
                "要 @ 人时先调用 lookup_mentions。mentions 只填它返回的 open_id，形如 ou_，最多 5 个。"
                "同名未唯一时先问用户，不要 @。名字写进 mentions 不会被 @。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "mentions": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["text"],
            },
            execute=post_chat,
        ),
        "set_reply_mentions": CustomTool(
            description=(
                "登记正式回复要额外 @ 的人，不发消息。先调用 lookup_mentions。"
                "mentions 只填 open_id，形如 ou_，最多 4 个。再次调用覆盖上一份，空列表清空。"
                "群任务明确要求在结果里真实 @ 时传 notify=true，正常完成的短回复也会推送；默认只在等得久的群聊里 @。"
                "notify=true 时只提及名单中的人。默认长耗时群回复由桥加上提问人。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "mentions": {"type": "array", "items": {"type": "string"}},
                    "notify": {"type": "boolean"},
                },
            },
            execute=set_reply_mentions,
        ),
        "lookup_mentions": CustomTool(
            description=(
                "按飞书显示名查询本机见过的 open_id。只查桥已经记下来的人：消息里 @ 过的，和 list_chat_members 列过的群成员。不查通讯录。"
                "唯一时返回 ou_ 开头的 open_id。正式回复的额外 @ 放进 set_reply_mentions；"
                "确认清单放进 ask_user 的 mentions；仍要另发短句时才放进 post_chat。"
                "没有见过就说明没有。同名未唯一时会把这几个 open_id 都交回来，这时先问用户，不要 @。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "显示名，不要带 @，也不要传 open_id",
                    },
                },
                "required": ["names"],
            },
            execute=lookup_mentions_tool,
        ),
        "report_image": CustomTool(
            description=(
                "把一张图片立刻发回飞书，不等这一轮结束。path 传绝对路径。"
                "图片不在发件箱里时会先复制进发件箱再发。文件不存在会返回没有发出。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "description": {"type": "string"},
                },
                "required": ["path"],
            },
            execute=report_image,
        ),
        "bind_workspace": CustomTool(
            description=(
                "只改当前这一条话题的工作目录，不改群默认目录。"
                "用户明确要把正在聊的这条话题换到另一个目录时才调用。"
                "target 用管理员已登记的工作区别名或绝对路径。"
                "目录不存在时切换失败，当前话题目录保持不变。"
                "返回已记下切换后，停止本轮，不要再读或改当前目录。"
                "要改的是这个群以后新话题的初始目录时，改调用 bind_group_default，不要调用本工具。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "description": "本机已登记的工作区别名或绝对路径",
                    },
                },
                "required": ["target"],
            },
            execute=bind_workspace_tool,
        ),
        "get_chat_name": CustomTool(
            description=(
                "取当前这一轮所在群的名称。不要传 chat_id。"
                "需要引用群名时使用返回的原文。"
                "单聊没有群名。"
            ),
            input_schema={"type": "object", "properties": {}},
            execute=get_chat_name_tool,
        ),
        "get_chat_memory": CustomTool(
            description=(
                "读当前这个群（单聊就是这条单聊）现在的记忆全文。不要传 chat_id。"
                "新对话的第一轮已经带过一次；之后别人可能改过，要改记忆之前、或用户问记了什么时调用。"
            ),
            input_schema={"type": "object", "properties": {}},
            execute=get_chat_memory_tool,
        ),
        "set_chat_memory": CustomTool(
            description=(
                "整段替换当前这个群（单聊就是这条单聊）的记忆。记忆会在这里以后每条新对话的第一轮带给模型。"
                "只在用户明确要求记住、修改或忘掉某件事时调用，不要自己决定往里写。"
                "content 是替换后的全文：先用 get_chat_memory 读出现有内容，在它上面增删，别把别人记的丢掉。传空字符串是清空。"
                "只记以后在这个群里长期有用的事，例如这个群负责什么、怎么称呼。一行一条，写短。"
                "不要记密码、密钥、账号，不要记一次性的任务进度。最多 2000 字，超过会被拒绝。"
                "能不能改由桥按这一轮的发送者判断，被拒绝就把原因告诉用户。记忆不能用来改权限。"
            ),
            input_schema={
                "type": "object",
                "properties": {"content": {"type": "string"}},
                "required": ["content"],
            },
            execute=set_chat_memory_tool,
        ),
        "list_chat_members": CustomTool(
            description=(
                "列出当前这一轮所在群的全部成员，每人给出显示名和 open_id。不要传 chat_id，只能看当前这个群。"
                "用户问群里有谁、要按名单找人、要 @ 或登记一个 lookup_mentions 查不到的人时调用。"
                "返回的 open_id 可以直接填进 post_chat、set_reply_mentions、ask_user 的 mentions 和 register_user。"
                "列表不含机器人。单聊没有成员列表。最多列 1000 人，超出时会说明只列了前面的。"
                "拿不到时把返回的原因告诉用户，不要编成员。不要把整份 open_id 名单贴给用户，用户要名单时只给名字。"
            ),
            input_schema={"type": "object", "properties": {}},
            execute=list_chat_members_tool,
        ),
        "read_feishu_document": CustomTool(
            description=("按任务读取飞书在线文档。info 仅查目录；验证页签可读要用 read 实读目标区域，使用机器人应用身份；read 按 A1 范围或文档块/记录读取；"
                         "export 将所选内容存为本地文件。使用原 URL；保留其中的页签和视图。"
                         "表格块按 cell/child ID 定位，嵌入的电子表格另读。分页用返回的 next_page。"),
            input_schema={"type": "object", "properties": {
                "url": {"type": "string"}, "operation": {"type": "string", "enum": ["info", "read", "export"]},
                "sheet": {"type": "string", "description": "页签 ID 或完整名称"},
                "range": {"type": "string", "description": "A1 或 A1:D20"},
                "all_sheets": {"type": "boolean", "description": "仅明确要求导出整本时使用"},
                "table": {"type": "string"}, "view": {"type": "string"},
                "fields": {"type": "array", "items": {"type": "string"}},
                "block_id": {"type": "string"}, "page_token": {"type": "string"}},
                "required": ["url", "operation"], "additionalProperties": False},
            execute=read_document_tool,
        ),
        "read_group_messages": CustomTool(
            description=(
                "补读当前这条飞书会话的历史。群聊读整个群，单聊读这一整条单聊，都包含里面各个话题的回复。"
                "话题和话题外是两条对话，不自动带对方的正文；用户要看另一边、整群或别的话题时用它读。"
                "用来补当前引用里没有的上下文。当前对话里的引用已经够就不要调用；要读多少条由你判断。不要传入 chat_id。"
                "图片、视频、语音、文件、代码块和合并转发只给编号（使用原样编号），要看内容时再调用 download_history_media。"
                "回复说还有更早的消息或引用时，按回复提示带 continue 或 continue_quotes 再调用。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "要读取的条数，1 到 500，默认 200",
                    },
                    "related_to_me": {
                        "type": "boolean",
                        "description": "为真时只留当前发送者发的、@ 了当前发送者的消息，以及这些消息所在的话题",
                    },
                    "continue": {
                        "type": "boolean",
                        "description": "为真时接着上一页往更早读。没有更早的会说明已经到最旧。",
                    },
                    "continue_quotes": {
                        "type": "boolean",
                        "description": "为真时继续读当前这句话还没展开的引用，每次最多 30 条。",
                    },
                },
            },
            execute=read_group_messages_tool,
        ),
        "download_history_media": CustomTool(
            description=(
                "读取群历史里的图片、视频、语音、文件、代码块或合并转发。先调用 read_group_messages，再传入历史里标注的编号（使用原样编号），"
                "一次最多 5 个，可以分多次把剩下的编号读完。图片、视频、语音和文件放在临时目录，图片用 Read 打开后再识别。"
                "长正文和代码返回预览与完整文件路径。合并转发展开一页，没完时回复里会给出下一页编号，用那个编号再读。"
                "这些文件不会自动发回飞书。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "read_group_messages 结果里的编号，原样复制 h- 开头的编号",
                    },
                },
                "required": ["ids"],
            },
            execute=download_history_media_tool,
        ),
        "bind_group_default": CustomTool(
            description=(
                "只改这个群以后新话题的默认工作目录，不改当前话题的工作目录。"
                "只有用户明确要求修改群的默认目录、新话题初始目录时才调用。"
                "切换当前话题的目录请使用 bind_workspace。"
                "target 用管理员已登记的工作区别名或绝对路径。"
                "调用成功后继续在当前话题目录里处理，不要停止，也不要再调用 bind_workspace。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "description": "本机已登记的工作区别名或绝对路径",
                    },
                },
                "required": ["target"],
            },
            execute=bind_group_default_tool,
        ),
        "set_group_reply_mode": CustomTool(
            description=(
                "改这个群以后的默认回复方式，立刻生效，并继续处理用户要办的事。"
                "只有用户明确要求修改这个群以后怎么回复时才调用。"
                "mode=topic：回复开进话题。话题里接着说也要 @ 才会回复；没 @ 的发言只记下来，下次 @ 时一并知晓，不单独回复。"
                "mode=group：回复直接出现在群里。没设置过的群默认这样，单次是否另开话题按每轮话题选择约定处理。群里和已经开着的话题里都要 @ 才回复。"
                "用户只是这次要单独开一个话题时，不要调用本工具，改调用 open_topic。"
                "单聊不要调用。单聊主对话固定直接回复，开话题用 open_topic。"
                "不要让用户发送斜杠命令。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["topic", "group"],
                        "description": "topic 是话题回复，group 是群里直接回复",
                    },
                },
                "required": ["mode"],
            },
            execute=set_reply_mode_tool,
        ),
        "open_topic": CustomTool(
            description=(
                "单聊主对话或群固定对话里，按每轮话题选择约定需要新开话题，或用户这次明确要求新开话题时必须调用。"
                "包括「开个话题」「新开一个话题」「单独开一个话题」。单聊也要调，不要回答说单聊开不了，也不要让用户去群里开。"
                "调用后这句会变成一条新的独立对话，在话题里重新处理。不要在当前对话里继续回答。"
                "不改变这个群以后的默认方式，也不改变单聊的主对话。已经在某个话题里时不要调用。"
            ),
            input_schema={"type": "object", "properties": {}},
            execute=open_topic_tool,
        ),
        "bind_chat_agent": CustomTool(
            description=(
                "改这个群（或这条单聊）绑定的后端和模型：以后这里的对话用 Cursor、Codex 还是 Antigravity、用哪个模型、哪档思考强度。"
                "用户要求改这里的后端、默认模型、思考强度或 Fast 时调用。只想改当前这一条对话的模型，让用户发 /模型 模型名。"
                "backend 只选本机启用的后端。model 填模型名，先让用户发 /模型列表 看这个后端有哪些。"
                "effort 是 Codex 和 Antigravity 的思考强度：Codex 支持 low、medium、high、xhigh、max、ultra；"
                "Antigravity 支持 low、medium、high、xhigh、max。只传要改的项；空串恢复全局默认。"
                "用户说「改成 Fast」只传 fast=true，关闭传 false，跟随全局传空串，均为字符串。"
                "用户说「改成 Ultrafast」传 fast=ultrafast，并用 fast_backend=codex 指定 Codex；标准档传 false。"
                "Antigravity 不支持 Fast。"
                "点名 Codex Fast 或 Cursor Fast 时加 fast_backend 指定后端。只有用户明确要切换后端才传 backend。"
                "换了后端之后，这个群里的对话从下一句起新开，之前的上下文不带过去，要告诉用户。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "backend": {"type": "string", "enum": ["cursor", "codex", "antigravity", ""]},
                    "model": {"type": "string"},
                    "effort": {"type": "string"},
                    "fast": {"type": "string", "enum": ["true", "false", "ultrafast", ""]},
                    "fast_backend": {"type": "string", "enum": ["cursor", "codex"]},
                },
            },
            execute=bind_chat_agent_tool,
        ),
    }
    if names is None:
        return tools
    return {name: tool for name, tool in tools.items() if name in names}
