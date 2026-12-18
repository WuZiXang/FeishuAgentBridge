from __future__ import annotations

import copy
import re
import threading
import time
import uuid
from typing import Any, Callable

from bridge.feishu.cards import _chosen_labels, _form_field_name, _option_label, question_kind

QUESTION_WAIT_SEC = 60 * 60


ACCEPT_WORDS = {"接受", "同意", "确认", "可以", "开始", "执行", "好", "好的", "行", "ok", "okay", "yes"}
REJECT_WORDS = {"拒绝", "不用", "取消", "算了", "不行", "no"}


BARE_SUBMIT_WORDS = {"提交", "就这样", "完成"}
_NUMBERED_LINE_RE = re.compile(r"^(\d+)\s*[\.、:：\)）]\s*(.*)$")
_LOOSE_LINE_RE = re.compile(r"^(\d+)\s+(\S.*)$")
_SPLIT_RE = re.compile(r"[\s,，、;；]+")


def is_bare_submit(text: str) -> bool:
    return (text or "").strip() in BARE_SUBMIT_WORDS


def _option_token_id(question: dict[str, Any], token: str) -> str:
    raw = (token or "").strip()
    if not raw:
        return ""
    for index, option in enumerate(question.get("options") or [], start=1):
        if not isinstance(option, dict):
            continue
        oid = str(option.get("id") or "")
        label = str(option.get("label") or "")
        if raw == oid or raw == label or raw == str(index):
            return oid or label
    return ""


def _selected_option_ids(question: dict[str, Any], text: str) -> list[str]:
    raw = (text or "").strip()
    if not raw or question_kind(question) == "text":
        return []
    options = [item for item in (question.get("options") or []) if isinstance(item, dict)]
    found: list[str] = []

    def add(option_id: str) -> None:
        if option_id and option_id not in found:
            found.append(option_id)

    whole = _option_token_id(question, raw)
    if whole and question_kind(question) == "single":
        return [whole]
    if re.fullmatch(r"\d{2,}", raw):
        numbers = [int(ch) for ch in raw]
        if all(1 <= number <= len(options) for number in numbers):
            for number in numbers:
                add(_option_token_id(question, str(number)))
            if question_kind(question) == "single":
                return found[:1]
            return found
    for token in _SPLIT_RE.split(raw):
        add(_option_token_id(question, token))
    if question_kind(question) == "single":
        return found[:1]
    return found


def _answer_for_question(question: dict[str, Any], text: str) -> dict[str, Any]:
    qid = str(question.get("id") or "")
    raw = (text or "").strip()
    if question_kind(question) == "text":
        return {"questionId": qid, "selectedOptionIds": [], "text": raw}
    ids = _selected_option_ids(question, raw)
    labels = _chosen_labels(question, ids)
    shown = "、".join(labels) if labels else raw
    return {"questionId": qid, "selectedOptionIds": ids, "text": shown}


def _assign_numbered_lines(questions: list[dict[str, Any]], text: str) -> dict[int, str]:
    punct: dict[int, str] = {}
    loose: dict[int, str] = {}
    count = len(questions)
    for line in (text or "").splitlines():
        stripped = line.strip()
        match = _NUMBERED_LINE_RE.match(stripped)
        if match:
            index = int(match.group(1))
            if 1 <= index <= count:
                punct[index] = match.group(2).strip()
            continue
        loose_match = _LOOSE_LINE_RE.match(stripped)
        if loose_match:
            index = int(loose_match.group(1))
            if 1 <= index <= count:
                loose[index] = loose_match.group(2).strip()
    if punct:
        return punct
    if len(loose) >= 2:
        return loose
    return {}


def resolve_ask_text(spec: dict[str, Any], text: str) -> dict[str, Any]:
    questions = [item for item in (spec.get("questions") or []) if isinstance(item, dict)]
    raw = (text or "").strip()
    if not questions:
        return {"outcome": "answered", "answers": [], "text": raw}
    if len(questions) == 1:
        return {
            "outcome": "answered",
            "answers": [_answer_for_question(questions[0], raw)],
            "text": raw,
        }
    assigned = _assign_numbered_lines(questions, raw)
    if assigned:
        answers = [
            _answer_for_question(question, assigned.get(index, ""))
            for index, question in enumerate(questions, start=1)
        ]
        return {"outcome": "answered", "answers": answers, "text": raw}
    tokens = [token for token in _SPLIT_RE.split(raw) if token]
    if (
        len(tokens) == len(questions)
        and all(_option_token_id(question, token) or question_kind(question) == "text" for question, token in zip(questions, tokens))
    ):
        answers = [_answer_for_question(question, token) for question, token in zip(questions, tokens)]
        return {"outcome": "answered", "answers": answers, "text": raw}
    if re.fullmatch(r"\d+", raw) and len(raw) == len(questions):
        pairs = list(zip(questions, raw))
        if all(_option_token_id(question, digit) for question, digit in pairs):
            answers = [_answer_for_question(question, digit) for question, digit in pairs]
            return {"outcome": "answered", "answers": answers, "text": raw}
    answers = [_answer_for_question(question, raw) for question in questions]
    return {"outcome": "answered", "answers": answers, "text": raw}


def answers_from_form(spec: dict[str, Any], form_value: dict[str, Any]) -> dict[str, Any] | None:
    questions = [item for item in (spec.get("questions") or []) if isinstance(item, dict)]
    answers = []
    filled = False
    for index, question in enumerate(questions):
        raw = form_value.get(_form_field_name(index))
        kind = question_kind(question)
        if kind == "text":
            if raw is None:
                text = str(question.get("default") or "").strip()
            else:
                # 用户交回空字符串表示清掉预填，不要再顶回 default，也不要当成没提交。
                text = str(raw).strip()
                filled = True
            if text:
                filled = True
            answers.append({"questionId": str(question.get("id") or index + 1), "selectedOptionIds": [], "text": text})
            continue
        values = raw if isinstance(raw, list) else ([] if raw in (None, "") else [raw])
        options = [item for item in (question.get("options") or []) if isinstance(item, dict)]
        ids: list[str] = []
        labels: list[str] = []
        for value in values:
            key = str(value or "")
            if not key.startswith("o"):
                continue
            try:
                opt_index = int(key[1:])
            except ValueError:
                continue
            if opt_index < 0 or opt_index >= len(options):
                continue
            option = options[opt_index]
            oid = str(option.get("id") or "")
            label = _option_label(option, str(opt_index + 1))
            if oid or label:
                ids.append(oid or label)
                labels.append(label)
        if ids:
            filled = True
        answers.append(
            {
                "questionId": str(question.get("id") or index + 1),
                "selectedOptionIds": ids,
                "text": "、".join(labels),
            }
        )
    if not filled:
        return None
    lines = [str(item.get("text") or "") for item in answers]
    return {"outcome": "answered", "answers": answers, "text": "\n".join(lines).strip()}


def resolve_plan_text(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    key = raw.lower()
    if key in ACCEPT_WORDS or raw in ACCEPT_WORDS:
        return {"outcome": "accepted", "text": raw}
    if key in REJECT_WORDS or raw in REJECT_WORDS:
        return {"outcome": "rejected", "reason": raw}
    return {"outcome": "rejected", "reason": raw or "用户希望调整计划"}


class _SharedCall:
    """同一次工具调用的重试共用这一次的结果，不再发第二张卡。"""

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: dict[str, Any] | None = None


class SubmittedForm:
    """已经收下的一张填写卡。等待更新和最终更新用同一代序号，后写的等待盖不住结果。"""

    def __init__(self, message_id: str, spec: dict[str, Any], result: dict[str, Any]) -> None:
        self.message_id = message_id
        self.spec = spec
        self.result = result
        self.generation = 1
        self.wait_generation = 1
        self.lock = threading.Lock()


class TurnGate:
    """当前这一轮里，等飞书把选择或计划确认送回来。"""

    def __init__(self, chat_id: str) -> None:
        self.chat_id = chat_id
        self.token = uuid.uuid4().hex[:12]
        self._lock = threading.Lock()
        self._event = threading.Event()
        self.stop_event = threading.Event()
        self._kind = ""
        self._spec: dict[str, Any] = {}
        self._result: dict[str, Any] | None = None
        self._picks: dict[str, list[str]] = {}
        self._responders: set[str] = set()
        self.ask_message_id = ""
        self.ask_is_card = False
        self.ask_cards: list[tuple[str, dict[str, Any]]] = []
        self.timeout_forms: list[tuple[str, dict[str, Any]]] = []
        self.plan_message_id = ""
        self.submitted_forms: list[SubmittedForm] = []
        self._card_update: SubmittedForm | None = None
        self._claimed = False
        self.thread_id = ""
        self.feishu_chat_id = ""
        self.sender_open_id = ""
        self.chat_type = ""
        self.reply_mentions: list[str] = []
        self.notify_reply_mentions = False
        # 最后一次交回填写表的时刻。没交回过就是 None，60 秒仍从收到消息算起。
        self.form_answered_at: float | None = None
        self.on_ask: Callable[[dict[str, Any]], None] | None = None
        self.on_plan: Callable[[dict[str, Any]], None] | None = None
        self.on_expired: Callable[[str, dict[str, Any]], None] | None = None
        self.on_todos: Callable[[list[dict[str, Any]]], None] | None = None
        self.on_read_document: Callable[[dict[str, Any]], str] | None = None
        self.on_image: Callable[[str, str], None] | None = None
        self._shared_calls: dict[str, _SharedCall] = {}

    def pending(self) -> bool:
        with self._lock:
            return bool(self._kind)

    def is_claimed(self) -> bool:
        with self._lock:
            return self._claimed

    def ask_state(self) -> tuple[dict[str, Any], dict[str, list[str]], bool]:
        with self._lock:
            spec = dict(self._spec)
            picks = {key: list(value) for key, value in self._picks.items()}
            still_open = self._kind == "ask"
        return spec, picks, still_open

    def ask(self, spec: dict[str, Any], *, call_id: str = "") -> dict[str, Any]:
        """call_id 相同时，后一次调用等第一次的结果，不再发一张新卡。"""
        reason = "等待选择超时，请在飞书里直接说明你的选择。"

        def send() -> None:
            if self.on_ask:
                self.on_ask(spec)

        return self._run_shared("ask", spec, call_id, reason, send)

    def confirm_plan(self, spec: dict[str, Any], *, call_id: str = "") -> dict[str, Any]:
        """call_id 相同时，后一次调用等第一次的确认，不再发一张新计划卡。"""
        reason = "等待计划确认超时。"

        def send() -> None:
            if self.on_plan:
                self.on_plan(spec)

        return self._run_shared("plan", spec, call_id, reason, send)

    def _claim_shared(self, call_id: str) -> tuple[bool, _SharedCall | None]:
        """True 表示这一次负责发卡片。同一个 call_id 的后来者只等待。"""
        key = (call_id or "").strip()
        if not key:
            return True, None
        with self._lock:
            found = self._shared_calls.get(key)
            if found is not None:
                return False, found
            shared = _SharedCall()
            self._shared_calls[key] = shared
            return True, shared

    def _publish_shared(self, shared: _SharedCall | None, result: dict[str, Any]) -> None:
        if shared is None:
            return
        shared.result = result
        shared.event.set()

    def _wait_shared(self, shared: _SharedCall | None, timeout_reason: str) -> dict[str, Any]:
        if shared is None or not shared.event.wait(QUESTION_WAIT_SEC):
            return {"outcome": "skipped", "reason": timeout_reason}
        return copy.deepcopy(shared.result or {"outcome": "skipped", "reason": timeout_reason})

    def _run_shared(
        self,
        kind: str,
        spec: dict[str, Any],
        call_id: str,
        timeout_reason: str,
        send: Callable[[], None],
    ) -> dict[str, Any]:
        leader, shared = self._claim_shared(call_id)
        if not leader:
            return self._wait_shared(shared, timeout_reason)
        self._begin(kind, spec)
        result: dict[str, Any] | None = None
        try:
            send()
            result = self._wait(timeout_reason)
            return result
        finally:
            self._publish_shared(shared, result or {"outcome": "skipped", "reason": timeout_reason})

    def todos(self, items: list[dict[str, Any]]) -> None:
        if self.on_todos:
            self.on_todos(items)

    def report_image(self, path: str, description: str) -> None:
        if self.on_image:
            self.on_image(path, description)

    def public_result(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._result or {})

    def note_form_answered(self) -> None:
        """填写表交回来了。下一张表再次交回时覆盖，不把两段时间加在一起。"""
        with self._lock:
            self.form_answered_at = time.monotonic()

    def responders(self) -> tuple[str, ...]:
        """People whose accepted answers can influence this turn, including unidentified clicks."""
        with self._lock:
            return tuple(self._responders)

    def submit_text(self, text: str, actor: str = "") -> str:
        """done：已收下。hold：只发了「提交」，继续等。dup：已经有一条收下了。miss：当前没有在等。"""
        with self._lock:
            kind = self._kind
            spec = self._spec
            target = self.ask_message_id
            is_card = self.ask_is_card
        if not kind:
            return "miss"
        raw = (text or "").strip()
        if kind == "ask" and is_card and is_bare_submit(raw):
            return "hold"
        spec = copy.deepcopy(spec)
        result = resolve_ask_text(spec, raw) if kind == "ask" else resolve_plan_text(raw)
        with self._lock:
            if self._kind != kind or self._result is not None or self._claimed:
                return "dup"
            self._responders.add(actor)
            self._claimed = True
        try:
            if kind == "ask":
                self._remember_submitted(target, spec, result, is_card)
                self.note_form_answered()
        finally:
            self._finish(result)
        return "done"

    def submit_form(self, form_value: dict[str, Any], message_id: str = "", actor: str = "") -> bool:
        with self._lock:
            if self._kind != "ask" or self._claimed:
                return False
            spec = copy.deepcopy(self._spec)
            target = self.ask_message_id or message_id
            is_card = self.ask_is_card
        result = answers_from_form(spec, form_value or {})
        if result is None:
            return False
        with self._lock:
            if self._kind != "ask" or self._result is not None or self._claimed:
                return False
            self._responders.add(actor)
            self._claimed = True
        try:
            self._remember_submitted(target, spec, result, is_card)
            self.note_form_answered()
        finally:
            self._finish(result)
        return True

    def _remember_submitted(
        self,
        message_id: str,
        spec: dict[str, Any],
        result: dict[str, Any],
        is_card: bool,
    ) -> SubmittedForm | None:
        """在放行模型之前记下这张卡。文字回退没有卡片可改。"""
        form = None
        if message_id and is_card:
            form = SubmittedForm(message_id, copy.deepcopy(spec), copy.deepcopy(result))
        with self._lock:
            if form is not None:
                self.submitted_forms.append(form)
            self._card_update = form
        return form

    def take_card_update(self) -> SubmittedForm | None:
        with self._lock:
            form = self._card_update
            self._card_update = None
            return form

    def note_ask_card(self, message_id: str, spec: dict[str, Any]) -> None:
        if not message_id:
            return
        with self._lock:
            self.ask_cards.append((message_id, copy.deepcopy(spec)))

    def unsubmitted_cards(self) -> list[tuple[str, dict[str, Any]]]:
        """还开着、且没有收下的填写卡。同一轮后面的题不会把前面的卡忘掉。"""
        with self._lock:
            submitted = {form.message_id for form in self.submitted_forms}
            submitted.update(message_id for message_id, _spec in self.timeout_forms)
            outcome = str((self._result or {}).get("outcome") or "")
            current = self.ask_message_id
            found: list[tuple[str, dict[str, Any]]] = []
            seen: set[str] = set()

            def keep(message_id: str) -> bool:
                if not message_id or message_id in submitted or message_id in seen:
                    return False
                # 「我再想想」已经换成最终卡片，不能再盖成结束语。
                return not (outcome == "later" and message_id == current)

            for message_id, spec in self.ask_cards:
                if keep(message_id):
                    found.append((message_id, copy.deepcopy(spec)))
                    seen.add(message_id)
            if self.ask_is_card and keep(current):
                spec = self._spec if isinstance(self._spec, dict) else {}
                found.append((current, copy.deepcopy(spec)))
            return found

    def note_timeout_card(self, message_id: str, spec: dict[str, Any]) -> None:
        """这张填写卡是超时收起的，后面的结束语不能把它盖掉。"""
        if not message_id:
            return
        with self._lock:
            if any(item[0] == message_id for item in self.timeout_forms):
                return
            body = spec if isinstance(spec, dict) else {}
            self.timeout_forms.append((message_id, copy.deepcopy(body)))

    def timeout_cards(self) -> list[tuple[str, dict[str, Any]]]:
        with self._lock:
            return [(message_id, copy.deepcopy(spec)) for message_id, spec in self.timeout_forms]

    def submit_action(self, value: dict[str, Any], actor: str = "") -> bool:
        if str(value.get("t") or "") != self.token:
            return False
        kind = str(value.get("k") or "")
        with self._lock:
            if self._claimed or kind != self._kind:
                return False
            if kind == "plan":
                self._responders.add(actor)
                outcome = "accepted" if value.get("o") == "accept" else "rejected"
                result = {"outcome": outcome, "reason": "" if outcome == "accepted" else "用户选择先不改"}
                self._result = result
                self._kind = ""
                self._claimed = True
                self._event.set()
                return True
            if kind != "ask":
                return False
            if str(value.get("o") or "") == "later":
                self._responders.add(actor)
                self._result = {"outcome": "later", "reason": "用户选择我再想想"}
                self.form_answered_at = time.monotonic()
                self._kind = ""
                self._claimed = True
                self._event.set()
                return True
            qid = str(value.get("q") or "")
            oid = str(value.get("o") or "")
            if not qid:
                return False
            self._responders.add(actor)
            picked = list(self._picks.get(qid) or [])
            if oid and oid not in picked:
                picked.append(oid)
            self._picks[qid] = picked
            return True

    def cancel(self) -> None:
        self.stop_event.set()
        self._finish({"outcome": "cancelled"})

    def _begin(self, kind: str, spec: dict[str, Any]) -> None:
        with self._lock:
            self._kind = kind
            self._spec = spec
            self._result = None
            self._picks = {}
            self._claimed = False
            # 填写先按卡片占住。发出文字之后才允许打字交表。
            self.ask_is_card = kind == "ask"
            self._event.clear()

    def _finish(self, result: dict[str, Any]) -> None:
        with self._lock:
            if self._result is None:
                self._result = result
            self._kind = ""
        self._event.set()

    def _wait(self, timeout_reason: str) -> dict[str, Any]:
        with self._lock:
            kind = self._kind
        timed_out = not self._event.wait(QUESTION_WAIT_SEC)
        if timed_out:
            self._finish({"outcome": "skipped", "reason": timeout_reason})
        with self._lock:
            result = dict(self._result or {"outcome": "skipped", "reason": timeout_reason})
            self._kind = ""
        if timed_out and str(result.get("outcome") or "") == "skipped" and self.on_expired:
            self.on_expired(kind, result)
        return result
