"""每个用户能做什么。

权限只看人，不分单聊还是群聊。角色给一组能力项，个别用户可以在角色之上单独加减。
config.json 的 owner_open_ids 永远是管理员，拥有全部能力项，这份名单不受 users.json 影响。
未登记的人没有使用权限，收到消息时不自动登记。
数据在 data\\users.json，窗口「用户」页可以改。文件变了下一次判断就用新的，不用重启。
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Iterable

from bridge.config import write_text_atomic
from bridge.paths import DATA_DIR

USERS_PATH = DATA_DIR / "users.json"
# (能力项, 名称, 说明, 由谁拦)。顺序就是窗口里的显示顺序。说明写给管理员看：有这一项能做什么、没有会怎样。
CAPABILITIES: tuple[tuple[str, str, str, str], ...] = (
    (
        "use",
        "使用机器人",
        "发消息会得到回复。没有这一项时，这个人在单聊、群和话题里 @ 机器人都不回复，也不提示。用来挡住某个人。",
        "桥直接拦，消息不交给模型",
    ),
    (
        "new_chat",
        "开新对话",
        "发 /newchat 清掉这条对话的上下文，下一句从头开始。群和话题是多人共用一条对话，清掉后所有人的上下文都没了。没有这一项时发 /newchat 会被拒绝。",
        "桥直接拦",
    ),
    (
        "stop_others",
        "停止别人的一轮",
        "用 /stop 停掉别人发起、正在跑的那一轮。自己发起的一轮不需要这一项，随时能停。没有这一项时停别人的会被拒绝。",
        "桥直接拦",
    ),
    (
        "set_model",
        "改当前对话的模型",
        "发 /模型 模型名 只改这一条对话用的模型，/模型 默认 恢复成群的设置。不同模型的费用和速度差别很大。/模型列表 谁都能看。",
        "桥直接拦",
    ),
    (
        "bind_chat",
        "改群的设置",
        "改这个群（或这条单聊）的后端、默认模型、思考强度、Cursor Fast 和 Codex Fast、新话题的默认目录和回复方式。影响这个群里所有人；换后端后这里的对话会新开。",
        "工具里按发送者拦",
    ),
    (
        "bind_workspace",
        "换当前对话的工作区",
        "把这条对话切到另一个工程目录，需事先在本机配置。切换后下一句在新目录里新开对话，之前的上下文不带过去。/工作区 只是查看，谁都能用。",
        "指令和工具都拦",
    ),
    (
        "send_files",
        "允许所有文件发回",
        "可发回桥支持的所有附件，包括 Excel、图片、录像和 .txt。",
        "桥按支持的格式上传",
    ),
    (
        "send_txt",
        "允许txt发回",
        "只有这项权限时，只发回 .txt 附件，其他新文件会清理。普通文字回复始终可发。",
        "桥按附件扩展名筛选",
    ),
    (
        "lark_read",
        "读飞书文档",
        "读飞书云文档、电子表格、多维表格和知识库。没有这一项时，消息里的文档链接不会去读。聊天里的图片和文件不受这一项影响。",
        "桥内工具按本轮权限检查。第三方工具应另行审查",
    ),
    (
        "svn_commit",
        "上传 SVN",
        "仅在本机配置 allow_svn_commit 且本轮有工作区编辑权限时允许提交。每次提交仍需用户明确授权。",
        "提示词和桥进程 PATH 中的 SVN 命令检查，不能替代服务端权限",
    ),
    (
        "edit_other_files",
        "编辑工作区文件",
        "修改当前授权工作区内的文件。",
        "受后端限制，具体见安全说明",
    ),
    (
        "echo",
        "回显和说明实现",
        "可要求机器人回显可见提示、说明规则、技能和实现、贴大段源码，也可要求它回复当前群或单聊（含话题）中已读到的聊天记录。"
        "关闭时，机器人仍可查历史回答业务问题。索取受限内容或探问有哪些记录时，只提示缺少本项权限。",
        "提示词",
    ),
    (
        "edit_memory",
        "改群记忆",
        "让机器人记下、修改或清掉这个群（或这条单聊）的记忆。记忆会在这里每条新对话的第一轮带给模型，所有人都受影响。查看记忆不需要这一项。",
        "工具里按发送者拦",
    ),
    (
        "manage_users",
        "登记用户",
        "在飞书里让机器人登记别人或改别人的角色。只能登记成权限比自己低的角色，不能登记管理员、不能改自己、不能改权限不低于自己的人。",
        "桥直接拦",
    ),
)
ALL_CAPS: tuple[str, ...] = tuple(item[0] for item in CAPABILITIES)
CAP_NAMES: dict[str, str] = {item[0]: item[1] for item in CAPABILITIES}

ADMIN_ROLE = "管理员"
DEPUTY_ROLE = "二级管理员"
# 在本机登记成员时预选的角色。
DEFAULT_ROLE = "成员"
DEFAULT_ROLES: dict[str, list[str]] = {
    ADMIN_ROLE: list(ALL_CAPS),
    DEPUTY_ROLE: [cap for cap in ALL_CAPS if cap not in {"echo", "svn_commit"}],
    "开发": [
        "use",
        "new_chat",
        "set_model",
        "bind_workspace",
        "lark_read",
        "edit_other_files",
        "send_files",
        "send_txt",
        "edit_memory",
    ],
    "成员": ["use", "new_chat", "send_txt"],
}


def effective_caps(caps: Iterable[str]) -> set[str]:
    """比较权限高低时，完整的文件回传已包含 txt；保留名单里的独立开关。"""
    effective = set(caps)
    if "send_files" in effective:
        effective.add("send_txt")
    return effective


def denied_text(cap: str) -> str:
    return f"你没有这项权限：{CAP_NAMES.get(cap, cap)}。需要的话请找管理员开通。"


def _clean_caps(raw: Any) -> list[str]:
    seen: list[str] = []
    for item in raw if isinstance(raw, (list, tuple, set)) else []:
        cap = str(item or "").strip()
        if cap in ALL_CAPS and cap not in seen:
            seen.append(cap)
    return seen


class Permissions:
    def __init__(self, owner_open_ids: Iterable[str] = (), path: Path | None = None) -> None:
        self._owners = {str(item).strip() for item in owner_open_ids if str(item).strip()}
        self._path = Path(path) if path is not None else USERS_PATH
        self._lock = threading.RLock()
        self._stamp: tuple[int, int] | None = None
        self._roles: dict[str, list[str]] = {name: list(caps) for name, caps in DEFAULT_ROLES.items()}
        self._users: dict[str, dict[str, Any]] = {}
        self._loaded = False
        # 名单文件读不出来：内容坏了，或者读到过之后又不见了。这时不知道谁被单独关过，没登记的人先不放行。
        self._broken = False
        # 这个进程里读到过、或写下过名单文件。之后文件不见了不能当成「还没有名单」。
        self._had_file = False

    # ---- 读写 ----

    def _file_stamp(self) -> tuple[int, int] | None:
        try:
            stat = self._path.stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def _refresh(self) -> None:
        with self._lock:
            stamp = self._file_stamp()
            if self._loaded and stamp == self._stamp:
                return
            self._loaded = True
            self._stamp = stamp
            self._broken = False
            roles = {name: list(caps) for name, caps in DEFAULT_ROLES.items()}
            users: dict[str, dict[str, Any]] = {}
            if stamp is None and self._had_file:
                # 读到过的名单不见了。名单损坏时只允许固定管理员。
                self._broken = True
                return
            if stamp is not None:
                try:
                    data = json.loads(self._path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    # 文件坏了不能放开权限。保持上一次读到的内容；没登记的人在文件修好之前不放行。
                    self._broken = True
                    return
                listed = data.get("users") if isinstance(data, dict) else None
                if (
                    not isinstance(data, dict)
                    or (listed is not None and not isinstance(listed, dict))
                    or any(not isinstance(item, dict) for item in (listed or {}).values())
                ):
                    # 能解析但形状不对，同样认不出谁被单独关过。
                    self._broken = True
                    return
                self._had_file = True
                if isinstance(data, dict):
                    raw_roles = data.get("roles")
                    if isinstance(raw_roles, dict):
                        # 文件里写了角色就以文件为准，删掉的预设角色不再冒出来。
                        roles = {}
                        for name, caps in raw_roles.items():
                            key = str(name or "").strip()
                            if key and key != ADMIN_ROLE:
                                roles[key] = _clean_caps(caps)
                    raw_users = data.get("users")
                    if isinstance(raw_users, dict):
                        for open_id, item in raw_users.items():
                            key = str(open_id or "").strip()
                            if not key or not isinstance(item, dict):
                                continue
                            role = str(item.get("role") or "").strip()
                            if role == ADMIN_ROLE:
                                continue
                            users[key] = {
                                "name": str(item.get("name") or "").strip(),
                                "role": role,
                                "allow": _clean_caps(item.get("allow")),
                                "deny": _clean_caps(item.get("deny")),
                            }
            # 管理员角色永远是全部能力项，不让文件把它改小。
            roles[ADMIN_ROLE] = list(ALL_CAPS)
            self._roles = roles
            self._users = users

    def _save(self) -> None:
        data = {
            "known_caps": list(ALL_CAPS),
            "roles": {name: list(caps) for name, caps in self._roles.items() if name != ADMIN_ROLE},
            "users": {open_id: dict(item) for open_id, item in self._users.items()},
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(self._path, json.dumps(data, ensure_ascii=False, indent=2))
        self._stamp = self._file_stamp()
        self._had_file = True
        self._broken = False

    # ---- 判断 ----

    def is_owner(self, open_id: str | None) -> bool:
        return str(open_id or "").strip() in self._owners

    def caps_for(self, open_id: str | None) -> set[str]:
        key = str(open_id or "").strip()
        if not key:
            return set()
        if key in self._owners:
            return set(ALL_CAPS)
        self._refresh()
        with self._lock:
            user = self._users.get(key)
            if user is None or self._broken:
                return set()
            caps = set(self._roles.get(str(user.get("role") or ""), []))
            caps |= set(user.get("allow") or [])
            caps -= set(user.get("deny") or [])
        return caps

    def can(self, open_id: str | None, cap: str) -> bool:
        return cap in self.caps_for(open_id)

    def role_of(self, open_id: str | None) -> str:
        key = str(open_id or "").strip()
        if key in self._owners:
            return ADMIN_ROLE
        self._refresh()
        with self._lock:
            user = self._users.get(key)
            if user is None:
                return ""
            return str(user.get("role") or "")

    # ---- 给窗口用 ----

    def roles(self) -> dict[str, list[str]]:
        self._refresh()
        with self._lock:
            return {name: list(caps) for name, caps in self._roles.items()}

    def users(self) -> dict[str, dict[str, Any]]:
        """登记过的人，加上 owner_open_ids 里的人。后者标成 owner，窗口里不能改。"""
        self._refresh()
        with self._lock:
            found = {open_id: {**item, "owner": False} for open_id, item in self._users.items()}
            for open_id in sorted(self._owners):
                name = str((found.get(open_id) or {}).get("name") or "")
                found[open_id] = {"name": name, "role": ADMIN_ROLE, "allow": [], "deny": [], "owner": True}
        return found

    def ensure_direct_member(self, open_id: str) -> bool:
        # 不通过消息自动授权。
        return False

    def set_user(
        self,
        open_id: str,
        *,
        name: str | None = None,
        role: str | None = None,
        allow: Iterable[str] | None = None,
        deny: Iterable[str] | None = None,
        expected: dict[str, Any] | None = None,
    ) -> None:
        key = str(open_id or "").strip()
        if not key.startswith("ou_"):
            raise ValueError("open_id 要以 ou_ 开头")
        with self._lock:
            self._refresh()
            existing = self._users.get(key) or {}
            if expected is not None and existing != expected:
                raise ValueError("这个用户的登记已变更。请核对名单，重新选择该用户后再保存。")
            if role == ADMIN_ROLE:
                # 管理员只认 config.json 的 owner_open_ids。名单里写成管理员会让一个不在那份名单里的人拿到全部能力。
                raise ValueError("管理员只能写在 config.json 的 owner_open_ids 里，不能在这里登记")
            if role is not None and role not in self._roles:
                raise ValueError(f"没有这个角色：{role}")
            item = dict(existing or {"name": "", "role": "", "allow": [], "deny": []})
            if name is not None:
                item["name"] = str(name).strip()
            if role is not None:
                item["role"] = role
            if allow is not None:
                item["allow"] = _clean_caps(list(allow))
            if deny is not None:
                item["deny"] = _clean_caps(list(deny))
            if not item.get("role"):
                raise ValueError("要先选一个角色")
            item["deny"] = self._role_change_denies(existing, item["role"], item["deny"])
            self._store_user(key, item)

    def _role_change_denies(self, existing: dict, role: str, denies: list[str]) -> list[str]:
        old_role = existing.get("role")
        if old_role not in self._roles or role == old_role:
            return denies
        target = effective_caps(self._roles[role])
        if effective_caps(self._roles[old_role]) < target:
            # 只清升权前遗留的冲突项，后台这次新选的个人例外照常保存。
            conflicts = target.intersection(existing["deny"])
            return [cap for cap in denies if cap not in conflicts]
        return denies

    def _store_user(self, key: str, item: dict) -> None:
        previous = self._users.get(key)
        self._users[key] = item
        try:
            self._save()
        except OSError:
            if previous is None:
                del self._users[key]
            else:
                self._users[key] = previous
            raise

    def assignable_roles(self, actor_open_id: str | None) -> list[str]:
        """这个人能把别人登记成哪些角色：能力项必须是他自己的真子集，而且不能是管理员。

        只能往下登记。管理员能登记二级管理员、开发、成员；二级管理员能登记开发、成员；
        和自己一样大或更大的角色登记不了，所以没有人能通过对话给别人或自己提权。
        """
        own = effective_caps(self.caps_for(actor_open_id))
        if "manage_users" not in own:
            return []
        return [
            name
            for name, caps in self.roles().items()
            if name != ADMIN_ROLE and effective_caps(caps) < own
        ]

    def register_by(self, actor_open_id: str, target_open_id: str, role: str, name: str = "") -> str:
        """在飞书里由 actor 把 target 登记成 role。不合规就抛 ValueError，名单不变。返回一句结果。"""
        actor = str(actor_open_id or "").strip()
        target = str(target_open_id or "").strip()
        role = str(role or "").strip()
        if not target.startswith("ou_"):
            raise ValueError("没有拿到对方的 open_id。先用 lookup_mentions 按名字查")
        if target == actor:
            raise ValueError("不能改自己的角色")
        if self.is_owner(target):
            raise ValueError("对方是固定的管理员，不能在这里改")
        with self._lock:
            own = effective_caps(self.caps_for(actor))
            if "manage_users" not in own:
                raise ValueError(f"这一轮的发送者没有「{CAP_NAMES['manage_users']}」权限")
            allowed = self.assignable_roles(actor)
            if role not in self._roles:
                raise ValueError(f"没有「{role}」这个角色。可以登记的角色：{'、'.join(allowed) or '无'}")
            if role not in allowed:
                raise ValueError(f"不能登记成「{role}」，只能登记成权限比自己低的角色：{'、'.join(allowed) or '无'}")
            existing = self._users.get(target) or {}
            # 对方现在的权限必须比 actor 低，才轮得到 actor 来改。未登记者没有权限。
            if not effective_caps(self.caps_for(target)) < own:
                current = existing.get("role") or self.role_of(target) or "未登记"
                raise ValueError(f"对方现在是「{current}」，权限不比你低，你不能改")
            deny = self._role_change_denies(existing, role, existing.get("deny", []))
            allow = existing.get("allow", [])
            after = (set(self._roles[role]) | set(allow)) - set(deny)
            if not effective_caps(after) < own:
                raise ValueError("对方有单独开的能力项，改完后权限不比你低。请管理员在窗口「用户」页处理")
            before = existing.get("role", "")
            name = str(name or existing.get("name", "")).strip()
            self._store_user(target, {"name": name, "role": role, "allow": allow, "deny": deny})
        shown = name or target
        if before and before != role:
            return f"已把 {shown} 从「{before}」改为「{role}」，立刻生效。"
        if before:
            return f"{shown} 已经是「{role}」，没有变化。"
        return f"已把 {shown} 登记为「{role}」，立刻生效。"

    def remove_user(self, open_id: str) -> None:
        self._refresh()
        with self._lock:
            if self._users.pop(str(open_id or "").strip(), None) is not None:
                self._save()

    def set_role(self, name: str, caps: Iterable[str]) -> None:
        key = str(name or "").strip()
        if not key:
            raise ValueError("角色要有名字")
        if key == ADMIN_ROLE:
            raise ValueError("管理员固定拥有全部能力项，不能改")
        self._refresh()
        with self._lock:
            self._roles[key] = _clean_caps(list(caps))
            self._save()

    def remove_role(self, name: str) -> None:
        key = str(name or "").strip()
        if key == ADMIN_ROLE:
            raise ValueError("管理员角色不能删")
        self._refresh()
        with self._lock:
            used = [open_id for open_id, item in self._users.items() if item.get("role") == key]
            if used:
                raise ValueError(f"还有 {len(used)} 个用户在用这个角色，先给他们换角色")
            if self._roles.pop(key, None) is not None:
                self._save()
