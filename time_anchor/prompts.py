"""Prompt formatting for Planner, Replyer, commands, and WebUI widgets."""

from __future__ import annotations

import time

from time_anchor.models import (
    ActivityAnchor,
    AnchorPhase,
    SessionTimingState,
    format_clock,
    format_elapsed_cn,
    format_minutes_range_cn,
)

PLANNER_MARKER = "[TimeAnchor 实时时间锚点]"
REPLYER_MARKER = "[TimeAnchor 回复时间约束]"


def _build_delta_summary(
    session_state: SessionTimingState | None,
    now_ts: float,
) -> tuple[str, float | None]:
    """Return human-readable delta description and seconds since last bot reply."""
    if session_state is None:
        return "", None

    parts: list[str] = []
    since_bot: float | None = None
    if session_state.last_bot_ts is not None:
        since_bot = max(0.0, now_ts - session_state.last_bot_ts)
        parts.append(f"距你上一条回复过去 {format_elapsed_cn(since_bot)}")
    if session_state.last_user_ts is not None and since_bot is None:
        since_user = max(0.0, now_ts - session_state.last_user_ts)
        parts.append(f"距对方上一条消息过去 {format_elapsed_cn(since_user)}")
    return "；".join(parts), since_bot


def build_planner_block(
    *,
    session_state: SessionTimingState | None,
    anchor: ActivityAnchor | None,
    now_ts: float | None = None,
    short_interval_warn_seconds: int = 300,
    inject_delta_without_anchor: bool = True,
) -> str:
    """Build volatile time-anchor block appended to Planner's trailing UserMessageItem."""
    ts = time.time() if now_ts is None else float(now_ts)
    delta_text, since_bot = _build_delta_summary(session_state, ts)

    active_anchor = anchor
    if active_anchor is not None and active_anchor.evaluate_phase(ts) == AnchorPhase.EXPIRED:
        active_anchor = None

    if active_anchor is None:
        if not inject_delta_without_anchor or not delta_text:
            return ""
        lines = [
            PLANNER_MARKER,
            f"当前真实时间：{format_clock(ts)}（{delta_text}）",
        ]
        if since_bot is not None and since_bot <= short_interval_warn_seconds:
            lines.append(
                "时间连贯约束：距离你上一条回复仅过去很短时间，严禁违背真实流逝时间快进任何日常行为进度（如几分钟内突然做完或吃完）。"
            )
        lines.append("说明：仅作真实时间校准，回复时保持自然口吻，绝不提及“时间锚点”或系统提示。")
        return "\n".join(lines)

    phase = active_anchor.evaluate_phase(ts)
    elapsed_str = format_elapsed_cn(active_anchor.elapsed_seconds(ts))
    started_clock = format_clock(active_anchor.started_at)
    header_extra = f"（{delta_text}）" if delta_text else ""

    lines = [
        PLANNER_MARKER,
        f"当前真实时间：{format_clock(ts)}{header_extra}",
        f"进行中行为：{active_anchor.activity}（开始于 {started_clock}，已持续 {elapsed_str}）",
    ]
    if active_anchor.detail:
        lines.append(f"刚才状态摘要：{active_anchor.detail}")

    if phase == AnchorPhase.LOCKED:
        rem_range = format_minutes_range_cn(
            active_anchor.remaining_min_seconds(ts),
            active_anchor.remaining_expected_seconds(ts),
        )
        next_hint = f"或跳到「{active_anchor.next_stage}」" if active_anchor.next_stage else ""
        lines.append(
            f"物理时间约束【硬性】：距离开始才过去 {elapsed_str}，至少还需 {rem_range} 才可能完成。"
            f"现在绝不可能已经完成「{active_anchor.activity}」{next_hint}！"
            "即使对方追问“现在呢/好了吗/吃完了吗”，也必须按刚过去这点时间的真实进度自然回应，切勿顺着对方话茬快进剧情。"
        )
    elif phase == AnchorPhase.IN_PROGRESS:
        rem_exp = format_minutes_range_cn(
            max(60.0, active_anchor.remaining_expected_seconds(ts) * 0.5),
            max(60.0, active_anchor.remaining_expected_seconds(ts)),
        )
        lines.append(
            f"物理时间进度：已进行 {elapsed_str}，正处于中后段（预计还需 {rem_exp} 左右）。"
            "可以描述正在收尾或继续进行中的细节，除非明确已结束，不要突兀跳跃。"
        )
    else:  # AnchorPhase.COMPLETABLE
        next_hint = f"并自然过渡到「{active_anchor.next_stage}」" if active_anchor.next_stage else ""
        lines.append(
            f"物理时间进度：已过去 {elapsed_str}，时间上已足够完成「{active_anchor.activity}」{next_hint}，可按对话语境自然收尾或切换。"
        )

    lines.append("说明：本锚点仅校准分钟级时间进度，不替代人设与整体日程；回复时保持自然口吻，绝不提及“时间锚点”或系统提示。")
    return "\n".join(lines)


def build_replyer_block(
    *,
    session_state: SessionTimingState | None,
    anchor: ActivityAnchor | None,
    now_ts: float | None = None,
    short_interval_warn_seconds: int = 300,
    inject_delta_without_anchor: bool = True,
) -> str:
    """Build compact time-anchor constraint appended to Replyer's extra_prompt."""
    ts = time.time() if now_ts is None else float(now_ts)
    delta_text, since_bot = _build_delta_summary(session_state, ts)

    active_anchor = anchor
    if active_anchor is not None and active_anchor.evaluate_phase(ts) == AnchorPhase.EXPIRED:
        active_anchor = None

    if active_anchor is None:
        if not inject_delta_without_anchor or not delta_text:
            return ""
        if since_bot is not None and since_bot <= short_interval_warn_seconds:
            return (
                f"{REPLYER_MARKER}\n"
                f"当前 {format_clock(ts)}（{delta_text}）。刚过去很短时间，请严格符合真实时间流逝，禁止快进日常动作进度；不要提及系统提示。"
            )
        return f"{REPLYER_MARKER}\n当前 {format_clock(ts)}（{delta_text}）。请保持真实时间连贯感，不要提及系统提示。"

    phase = active_anchor.evaluate_phase(ts)
    elapsed_str = format_elapsed_cn(active_anchor.elapsed_seconds(ts))
    started_clock = format_clock(active_anchor.started_at)
    delta_suffix = f"；{delta_text}" if delta_text else ""

    if phase == AnchorPhase.LOCKED:
        rem_range = format_minutes_range_cn(
            active_anchor.remaining_min_seconds(ts),
            active_anchor.remaining_expected_seconds(ts),
        )
        next_hint = f"或变成「{active_anchor.next_stage}」" if active_anchor.next_stage else ""
        return (
            f"{REPLYER_MARKER}\n"
            f"当前 {format_clock(ts)}{delta_suffix}。你从 {started_clock} 开始「{active_anchor.activity}」，至今仅过去 {elapsed_str}（至少还需 {rem_range}）。\n"
            f"硬约束：现在绝对还没完成「{active_anchor.activity}」{next_hint}！若对方追问进度，请按真实只过了 {elapsed_str} 的状态自然回应，切勿快进，勿提及系统提示。"
        )
    if phase == AnchorPhase.IN_PROGRESS:
        return (
            f"{REPLYER_MARKER}\n"
            f"当前 {format_clock(ts)}{delta_suffix}。你从 {started_clock} 开始「{active_anchor.activity}」，已持续 {elapsed_str}，正处于进行中后段；请按真实进度自然回复，勿提及系统提示。"
        )
    next_hint = f"或自然过渡到「{active_anchor.next_stage}」" if active_anchor.next_stage else ""
    return (
        f"{REPLYER_MARKER}\n"
        f"当前 {format_clock(ts)}{delta_suffix}。你从 {started_clock} 开始的「{active_anchor.activity}」已过去 {elapsed_str}，已足够完成{next_hint}；请自然衔接，勿提及系统提示。"
    )


def build_status_report(
    *,
    session_state: SessionTimingState | None,
    anchor: ActivityAnchor | None,
    scope_mode: str,
    extract_mode: str,
    now_ts: float | None = None,
) -> str:
    """Build readable text for /锚点 command."""
    ts = time.time() if now_ts is None else float(now_ts)
    phase_labels = {
        AnchorPhase.LOCKED: "硬锁定期（禁止快进完成）",
        AnchorPhase.IN_PROGRESS: "进行中后段",
        AnchorPhase.COMPLETABLE: "可自然完成/流转",
        AnchorPhase.EXPIRED: "已过期",
    }

    lines = [
        f"⏱️ 时间锚点状态（当前 {format_clock(ts)}）",
        f"模式：提取={extract_mode} | 共享={scope_mode}",
    ]
    if session_state is not None:
        delta_text, _ = _build_delta_summary(session_state, ts)
        if delta_text:
            lines.append(f"会话间隔：{delta_text}")
    if anchor is None or anchor.evaluate_phase(ts) == AnchorPhase.EXPIRED:
        lines.append("当前行为锚点：无（空闲）")
    else:
        phase = anchor.evaluate_phase(ts)
        lines.append(f"当前行为：{anchor.activity}（来源：{anchor.extractor_source}）")
        lines.append(
            f"开始时间：{format_clock(anchor.started_at)} | 已持续：{format_elapsed_cn(anchor.elapsed_seconds(ts))}"
        )
        lines.append(
            f"阶段：{phase_labels[phase]} | 阈值：最短 {anchor.min_duration_sec // 60}m / 预计 {anchor.expected_duration_sec // 60}m / 上限 {anchor.max_duration_sec // 60}m"
        )
        if anchor.next_stage:
            lines.append(f"自然下阶段：{anchor.next_stage}")
        if anchor.detail:
            lines.append(f"详情：{anchor.detail}")

    lines.append("指令：/锚点 | /锚点 清除 | /锚点 设定 <活动> [分钟数]")
    return "\n".join(lines)
