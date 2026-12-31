"""会话清洗、内联/拆分工具结果配对、首尾预算裁剪与完整用户轮次封批（脱敏由宿主后台统一负责）。"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from ...enums import SessionRole, SessionTrigger
from ...exceptions import InvalidInputError
from ...protocols._validation import check_bool, check_enum, check_float, check_nonblank_str
from ...protocols.config import AlgorithmConfig
from ...protocols.session import (
    CompressedSessionBatch,
    SessionCompressResult,
    SessionMessage,
    SessionToolCall,
)

_ASSISTANT_MARKER_RE = re.compile(r" \[\.\.\.\d+ chars omitted\.\.\.\] ")
_TOOL_MARKER_RE = re.compile(r"\n\n\[\.\.\.\d+ bytes omitted by truncate\.\.\.\]\n\n")


@dataclass(frozen=True)
class _RenderedView:
    """单条渲染后的消息视图（内联展开的合成工具结果 is_real_message=False，不污染真实消息 ID 列表）。"""

    message_id: str
    rendered_line: str
    raw_index: int | None
    is_real_message: bool
    has_detail_source: bool
    role: SessionRole


def _tool_view(text: str, config: AlgorithmConfig) -> str:
    """按 UTF-8 字节保留工具回执首尾，已有合规截断标记时直接复用。"""
    raw = text.encode("utf-8")
    if len(raw) <= config.tool_result_max_bytes:
        return text
    head_size, tail_size = config.tool_result_head_bytes, config.tool_result_tail_bytes
    for marker in _TOOL_MARKER_RE.finditer(text):
        if (
            len(text[: marker.start()].encode("utf-8")) <= head_size
            and len(text[marker.end() :].encode("utf-8")) <= tail_size
        ):
            return text
    head = raw[:head_size].decode("utf-8", errors="ignore")
    tail = raw[-tail_size:].decode("utf-8", errors="ignore") if tail_size else ""
    omitted = len(raw) - len(head.encode("utf-8")) - len(tail.encode("utf-8"))
    return f"{head}\n\n[...{omitted} bytes omitted by truncate...]\n\n{tail}"


def _assistant_view(text: str, config: AlgorithmConfig) -> str:
    """按字符保留助手回复首尾，重复渲染时识别已有截断标记。"""
    head, tail = config.assistant_head_chars, config.assistant_tail_chars
    if len(text) <= head + tail or _ASSISTANT_MARKER_RE.fullmatch(text[head : len(text) - tail]):
        return text
    return f"{text[:head]} [...{len(text) - head - tail} chars omitted...] " + (text[-tail:] if tail else "")


def _render_assistant_line(content: str, calls: Sequence[SessionToolCall], config: AlgorithmConfig) -> str:
    text = _assistant_view(content, config)
    if calls:
        rendered_calls: list[str] = []
        for call in calls:
            args_text = json.dumps(call.arguments, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            cap = config.tool_args_max_chars
            if len(args_text) > cap:
                args_text = args_text[: max(0, cap - 3)] + "..."[:cap]
            rendered_calls.append(f"{call.tool_name}({args_text})")
        text += " [tools: " + "; ".join(rendered_calls) + "]"
    return f"assistant: {text}"


def _validate_id_set(values: Iterable[str], name: str) -> set[str]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise InvalidInputError(f"{name} 必须为字符串序列")
    return {check_nonblank_str(v, name) for v in values}


def _clean_and_expand(
    history: Sequence[SessionMessage],
    messages: Sequence[SessionMessage],
    *,
    hidden_ids: set[str],
    blocked_tools: set[str],
    no_detail_ids: set[str],
    config: AlgorithmConfig,
) -> tuple[list[_RenderedView], list[_RenderedView]]:
    """清洗历史与新增消息：自动跳过 system、过滤记忆工具并展开内联 result_text。"""
    if isinstance(history, (str, bytes)) or not isinstance(history, Sequence):
        raise InvalidInputError("history 必须为 SessionMessage 序列")
    if isinstance(messages, (str, bytes)) or not isinstance(messages, Sequence):
        raise InvalidInputError("messages 必须为 SessionMessage 序列")

    explicit_ids: set[str] = set()
    standalone_tool_call_ids: set[str] = set()
    for group in (history, messages):
        for msg in group:
            if not isinstance(msg, SessionMessage):
                raise InvalidInputError("会话消息元素必须为 SessionMessage")
            if msg.message_id is not None:
                if msg.message_id in explicit_ids:
                    raise InvalidInputError(f"重复的会话消息 ID：{msg.message_id!r}")
                explicit_ids.add(msg.message_id)
            if msg.role == SessionRole.TOOL and msg.tool_call_id is not None:
                standalone_tool_call_ids.add(msg.tool_call_id)

    next_index = 1

    def _allocate_id() -> str:
        nonlocal next_index
        while True:
            cand = f"m{next_index}"
            next_index += 1
            if cand not in explicit_ids:
                explicit_ids.add(cand)
                return cand

    tool_names_by_call_id: dict[str, str] = {}
    hidden_call_ids: set[str] = set()
    clean_history: list[_RenderedView] = []
    clean_messages: list[_RenderedView] = []

    for is_new_stream, src_group, out_views in (
        (False, history, clean_history),
        (True, messages, clean_messages),
    ):
        for raw_idx, msg in enumerate(src_group):
            mid = msg.message_id or _allocate_id()
            if msg.role == SessionRole.SYSTEM:
                continue

            for call in msg.tool_calls:
                if call.tool_call_id:
                    if call.tool_call_id in tool_names_by_call_id:
                        raise InvalidInputError(f"重复的工具调用 ID：{call.tool_call_id!r}")
                    tool_names_by_call_id[call.tool_call_id] = call.tool_name
                    if mid in hidden_ids or call.tool_name in blocked_tools:
                        hidden_call_ids.add(call.tool_call_id)

            if mid in hidden_ids:
                continue

            if msg.role == SessionRole.TOOL:
                if msg.tool_call_id and msg.tool_call_id in hidden_call_ids:
                    continue
                linked_name = tool_names_by_call_id.get(msg.tool_call_id) if msg.tool_call_id else None
                if msg.tool_name and linked_name and msg.tool_name != linked_name:
                    raise InvalidInputError("工具回执的 tool_name 与对应工具调用名称不一致")
                resolved_tool_name = msg.tool_name or linked_name
                if resolved_tool_name in blocked_tools:
                    continue
                rendered_line = f"tool({resolved_tool_name or '?'}): {_tool_view(msg.content, config)}"
                out_views.append(
                    _RenderedView(
                        message_id=mid,
                        rendered_line=rendered_line,
                        raw_index=raw_idx if is_new_stream else None,
                        is_real_message=True,
                        has_detail_source=(mid not in no_detail_ids and bool(msg.content.strip())),
                        role=SessionRole.TOOL,
                    )
                )
                continue

            if msg.role == SessionRole.ASSISTANT:
                kept_calls: list[SessionToolCall] = []
                inline_results: list[tuple[str, str]] = []
                for call in msg.tool_calls:
                    if call.tool_name in blocked_tools:
                        continue
                    kept_calls.append(call)
                    if call.result_text is not None and (
                        call.tool_call_id is None or call.tool_call_id not in standalone_tool_call_ids
                    ):
                        inline_results.append((call.tool_name, call.result_text))

                if msg.tool_calls and not kept_calls and not msg.content.strip():
                    continue

                has_detail = mid not in no_detail_ids and (
                    bool(msg.content.strip()) or any(bool(res.strip()) for _, res in inline_results)
                )
                out_views.append(
                    _RenderedView(
                        message_id=mid,
                        rendered_line=_render_assistant_line(msg.content, kept_calls, config),
                        raw_index=raw_idx if is_new_stream else None,
                        is_real_message=True,
                        has_detail_source=has_detail,
                        role=SessionRole.ASSISTANT,
                    )
                )
                for sub_idx, (tname, res_text) in enumerate(inline_results, start=1):
                    out_views.append(
                        _RenderedView(
                            message_id=f"{mid}#tool{sub_idx}",
                            rendered_line=f"tool({tname}): {_tool_view(res_text, config)}",
                            raw_index=raw_idx if is_new_stream else None,
                            is_real_message=False,
                            has_detail_source=False,
                            role=SessionRole.TOOL,
                        )
                    )
                continue

            out_views.append(
                _RenderedView(
                    message_id=mid,
                    rendered_line=f"user: {msg.content}",
                    raw_index=raw_idx if is_new_stream else None,
                    is_real_message=True,
                    has_detail_source=(mid not in no_detail_ids and bool(msg.content.strip())),
                    role=SessionRole.USER,
                )
            )

    return clean_history, clean_messages


def _group_turns(views: Sequence[_RenderedView], *, drop_leading_non_user: bool) -> list[list[_RenderedView]]:
    """以 user 消息为轮首将后续 assistant/tool 消息归入同一完整轮次；支持自动裁掉首部非 user 残片。"""
    turns: list[list[_RenderedView]] = []
    for view in views:
        if view.role == SessionRole.USER:
            turns.append([view])
        elif not turns:
            if drop_leading_non_user:
                continue
            raise InvalidInputError("完整会话轮次必须以 user 消息开头")
        else:
            turns[-1].append(view)
    return turns


def compress_session_messages(
    messages: Sequence[SessionMessage],
    config: AlgorithmConfig,
    *,
    history: Sequence[SessionMessage] = (),
    trigger_reason: SessionTrigger | str = SessionTrigger.MANUAL,
    elapsed_idle_seconds: float | None = None,
    internal_message_ids: Iterable[str] = (),
    memory_tool_names: Iterable[str] = (),
    no_detail_message_ids: Iterable[str] = (),
    drop_leading_non_user: bool = True,
) -> SessionCompressResult:
    """将原始会话消息过滤、裁剪工具回执并按完整用户轮次切分为可抽取批次（纯计算，不调用 LLM）。"""
    trigger = check_enum(trigger_reason, SessionTrigger, "trigger_reason")
    assert trigger is not None
    if elapsed_idle_seconds is not None:
        elapsed_idle_seconds = check_float(elapsed_idle_seconds, "elapsed_idle_seconds", min_value=0.0)
    check_bool(drop_leading_non_user, "drop_leading_non_user")

    hidden_set = _validate_id_set(internal_message_ids, "internal_message_ids")
    blocked_set = _validate_id_set(memory_tool_names, "memory_tool_names")
    no_detail_set = _validate_id_set(no_detail_message_ids, "no_detail_message_ids")

    clean_history, clean_messages = _clean_and_expand(
        history,
        messages,
        hidden_ids=hidden_set,
        blocked_tools=blocked_set,
        no_detail_ids=no_detail_set,
        config=config,
    )
    previous_turns = _group_turns(clean_history, drop_leading_non_user=drop_leading_non_user)
    new_turns = _group_turns(clean_messages, drop_leading_non_user=drop_leading_non_user)

    if not new_turns:
        return SessionCompressResult(
            batches=(),
            consumed_message_ids=(),
            remaining_messages=(),
            total_rendered_chars=0,
        )

    total_rendered_chars = sum(sum(len(v.rendered_line) for v in turn) + len(turn) - 1 for turn in new_turns) + max(
        0, len(new_turns) - 1
    )

    turn_batches: list[list[list[_RenderedView]]] = []
    pending: list[list[_RenderedView]] = []
    pending_chars = 0

    for turn in new_turns:
        turn_chars = sum(len(v.rendered_line) for v in turn) + len(turn) - 1
        if pending and pending_chars + 1 + turn_chars > config.extract_max_chars:
            turn_batches.append(pending)
            pending = []
            pending_chars = 0
        pending_chars += int(bool(pending)) + turn_chars
        pending.append(turn)
        if len(pending) >= config.batch_turn_threshold or pending_chars >= config.extract_max_chars:
            turn_batches.append(pending)
            pending = []
            pending_chars = 0

    idle_due = trigger == SessionTrigger.IDLE_TIMEOUT and (
        elapsed_idle_seconds is None or elapsed_idle_seconds >= config.batch_idle_seconds
    )
    unconsumed_turns: list[list[_RenderedView]] = []
    if pending:
        if idle_due or trigger in (SessionTrigger.IMPORT_END, SessionTrigger.MANUAL):
            turn_batches.append(pending)
        else:
            unconsumed_turns = pending

    batches: list[CompressedSessionBatch] = []
    consumed_ids: list[str] = []
    rolling_prev = list(previous_turns)

    for group in turn_batches:
        past = rolling_prev[-config.history_turn_window :] if config.history_turn_window else []
        old_views = [v for turn in past for v in turn]
        new_views = [v for turn in group for v in turn]
        real_new_views = [v for v in new_views if v.is_real_message]
        batch_msg_ids = tuple(v.message_id for v in real_new_views)
        consumed_ids.extend(batch_msg_ids)

        history_text = "\n".join(f"[{idx}] {v.rendered_line}" for idx, v in enumerate(old_views, start=1))
        new_messages_text = "\n".join(
            f"[{idx}] {v.rendered_line}" for idx, v in enumerate(new_views, start=len(old_views) + 1)
        )
        batch_chars = sum(len(v.rendered_line) for v in new_views) + max(0, len(new_views) - 1)
        suppress_details = not any(v.has_detail_source for v in real_new_views)

        batches.append(
            CompressedSessionBatch(
                history_text=history_text,
                new_messages_text=new_messages_text,
                message_ids=batch_msg_ids,
                rendered_chars=batch_chars,
                suppress_details=suppress_details,
            )
        )
        rolling_prev.extend(group)

    if unconsumed_turns:
        first_unconsumed_idx = unconsumed_turns[0][0].raw_index
        assert first_unconsumed_idx is not None
        remaining = tuple(messages[first_unconsumed_idx:])
    else:
        remaining = ()

    return SessionCompressResult(
        batches=tuple(batches),
        consumed_message_ids=tuple(consumed_ids),
        remaining_messages=remaining,
        total_rendered_chars=total_rendered_chars,
    )
