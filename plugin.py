"""时间锚点 (local.time-anchor) · MaiBot 1.4.x 插件入口.

通过确定性的真实时间差（Δt）计算与进行中行为状态锚点，防止大模型在连续对话中
出现“1 分钟做完饭、1 分钟吃完饭”的剧情快进；严格保护 LLM Prompt 前缀缓存，
并与 private-humanizer / mai-life / maibot-body-emulator 无缝共存。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping
import asyncio
import re
import sys
import time

_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

from maibot_sdk import (  # noqa: E402
    Command,
    ConfigWidget,
    ConfigWidgetState,
    HomeCard,
    HookHandler,
    MaiBotPlugin,
)
from maibot_sdk.types import ErrorPolicy, HookMode, HookOrder  # noqa: E402

from time_anchor.config import TimeAnchorConfig  # noqa: E402
from time_anchor.extractor import (  # noqa: E402
    ActivitySpec,
    apply_decision_with_guard,
    llm_extract,
    parse_custom_activities,
    rule_extract,
    should_analyze_reply,
)
from time_anchor.injection import (  # noqa: E402
    append_replyer_extra_prompt,
    inject_planner_volatile,
    is_main_planner_turn,
)
from time_anchor.models import (  # noqa: E402
    ActivityAnchor,
    AnchorPhase,
    format_clock,
    format_elapsed_cn,
)
from time_anchor.prompts import (  # noqa: E402
    PLANNER_MARKER,
    REPLYER_MARKER,
    build_planner_block,
    build_replyer_block,
    build_status_report,
)
from time_anchor.store import TimeAnchorStore  # noqa: E402

PLUGIN_ID = "local.time-anchor"
PLUGIN_VERSION = "1.0.0"
_SELF_COMMAND_PREFIX = "⏱️"
_SET_ARGS_RE = re.compile(r"^(?:设定|设置|set)\s+(\S+)(?:\s+(\d+))?$", re.IGNORECASE)
_CLEAR_ARGS_RE = re.compile(r"^(?:清除|清空|解除|重置|clear|reset)$", re.IGNORECASE)


def _extract_message_scope(message: Mapping[str, Any]) -> tuple[str, str, str]:
    """Return (session_id, chat_type, group_id) from serialized SessionMessage."""
    session_id = str(message.get("session_id") or "").strip()
    info = message.get("message_info")
    if isinstance(info, Mapping):
        group_info = info.get("group_info")
        if isinstance(group_info, Mapping):
            gid = str(group_info.get("group_id") or "").strip()
            if gid:
                return session_id, "group", gid
        user_info = info.get("user_info")
        if isinstance(user_info, Mapping) and user_info.get("user_id"):
            return session_id, "private", ""
    return session_id, "unknown", ""


def _extract_plain_text(message: Mapping[str, Any]) -> str:
    """Extract clean text from a serialized SessionMessage."""
    processed = message.get("processed_plain_text")
    if isinstance(processed, str) and processed.strip():
        return processed.strip()
    raw = message.get("raw_message")
    if isinstance(raw, list):
        parts: list[str] = []
        for seg in raw:
            if not isinstance(seg, Mapping):
                continue
            seg_type = str(seg.get("type") or "").strip().lower()
            data = seg.get("data")
            if seg_type == "text":
                if isinstance(data, Mapping):
                    text = str(data.get("text") or "").strip()
                else:
                    text = str(data or "").strip()
                if text:
                    parts.append(text)
        return "".join(parts).strip()
    return ""


class TimeAnchorPlugin(MaiBotPlugin):
    """Real-time delta & ongoing activity anchor plugin for MaiBot 1.4.x."""

    config_model = TimeAnchorConfig
    config_reload_subscriptions = ()

    config_widgets = [
        ConfigWidget(id="current_anchor", kind="status", label="当前进行中的行为时间锚点"),
        ConfigWidget(
            id="clear_anchor",
            kind="action",
            label="立即清除所有时间锚点",
            confirmation="确认清除当前所有进行中的行为时间锚点吗？",
        ),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._store: TimeAnchorStore | None = None
        self._activity_specs: list[ActivitySpec] = parse_custom_activities("")
        self._outbound_buffers: dict[str, list[str]] = {}
        self._outbound_tasks: dict[str, asyncio.Task[None]] = {}
        self._scope_lookup_cache: dict[str, tuple[str, str, float]] = {}
        self._stopping = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def _cfg(self) -> TimeAnchorConfig:
        try:
            cfg = self.config
            if isinstance(cfg, TimeAnchorConfig):
                return cfg
        except Exception:  # noqa: BLE001
            pass
        return TimeAnchorConfig()

    def _ensure_store(self) -> TimeAnchorStore:
        if self._store is None:
            data_dir = self.ctx.paths.data_dir
            data_dir.mkdir(parents=True, exist_ok=True)
            self._store = TimeAnchorStore(data_dir / "state.json", logger=self.ctx.logger)
        return self._store

    def _refresh_specs(self) -> None:
        cfg = self._cfg()
        self._activity_specs = parse_custom_activities(
            cfg.extraction.custom_activities_json,
            logger=self.ctx.logger,
        )

    async def on_load(self) -> None:
        self._stopping = False
        store = self._ensure_store()
        await store.load()
        self._refresh_specs()
        self.ctx.logger.info(
            "[%s] 时间锚点插件已加载 (mode=%s, chat_scope=%s, anchor_scope=%s)",
            self.ctx.plugin_id,
            self._cfg().extraction.extract_mode,
            self._cfg().scope.chat_scope,
            self._cfg().scope.anchor_scope,
        )

    async def on_unload(self) -> None:
        self._stopping = True
        tasks = list(self._outbound_tasks.values())
        self._outbound_tasks.clear()
        self._outbound_buffers.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._store is not None:
            await self._store.save()
        self.ctx.logger.info("[%s] 时间锚点插件已卸载", self.ctx.plugin_id)

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        self._refresh_specs()
        self.ctx.logger.info("[%s] 配置已热更新: scope=%s, version=%s", self.ctx.plugin_id, scope, version)

    # ------------------------------------------------------------------
    # WebUI Runtime Widgets & HomeCard
    # ------------------------------------------------------------------

    async def get_config_widget_state(self) -> dict[str, ConfigWidgetState]:
        store = self._ensure_store()
        now_ts = time.time()
        active = store.peek_all_active_anchors(now_ts=now_ts)
        if not active:
            status_state = ConfigWidgetState(
                text="当前无进行中的行为锚点（仅在对话时计算实时时间差 Δt）。",
                tone="neutral",
            )
            clear_state = ConfigWidgetState(text="暂无可清除锚点", disabled=True)
        else:
            lines: list[str] = []
            has_locked = False
            for anc in active[:5]:
                phase = anc.evaluate_phase(now_ts)
                if phase == AnchorPhase.LOCKED:
                    has_locked = True
                phase_cn = {
                    AnchorPhase.LOCKED: "硬锁定",
                    AnchorPhase.IN_PROGRESS: "进行中",
                    AnchorPhase.COMPLETABLE: "可完成",
                    AnchorPhase.EXPIRED: "已过期",
                }[phase]
                scope_label = "全局" if anc.scope_key == "global" else anc.scope_key
                lines.append(
                    f"[{scope_label}] {anc.activity}｜始于 {format_clock(anc.started_at)}｜已持续 {format_elapsed_cn(anc.elapsed_seconds(now_ts))}｜{phase_cn}"
                )
            status_state = ConfigWidgetState(
                text="\n".join(lines),
                tone="warning" if has_locked else "success",
            )
            clear_state = ConfigWidgetState(text=f"清除 {len(active)} 个锚点", disabled=False)

        return {
            "current_anchor": status_state,
            "clear_anchor": clear_state,
        }

    async def on_config_widget_action(self, action_id: str) -> None:
        if action_id == "clear_anchor":
            count = await self._ensure_store().clear_all_anchors()
            self.ctx.logger.info("[%s] 通过 WebUI 清除了 %d 个时间锚点", self.ctx.plugin_id, count)
            return
        raise ValueError(f"未实现配置页操作: {action_id}")

    @HomeCard(
        name="time_anchor_card",
        title="时间锚点",
        description="实时计算对话时间差（Δt）并锁定进行中的细粒度日常动作，防止 1 分钟做完饭/吃完饭的剧情快进。",
        content=[
            {
                "type": "key_value",
                "entries": {
                    "版本": PLUGIN_VERSION,
                    "管理指令": "/锚点",
                    "缓存策略": "不改写 System（KV Cache 友好）",
                },
            },
            {
                "type": "list",
                "items": [
                    "在配置页可实时查看当前行为锚点并一键清除",
                    "支持 hybrid（fast_model+规则降级）与纯规则 0 Token 模式",
                    "使用 HookOrder.LATE 友好追加，兼容私聊拟人化 / 麦生活 / 麦麦身体",
                ],
            },
        ],
        link_url=f"/plugin-config?plugin={PLUGIN_ID}",
        link_label="打开时间锚点配置",
        icon="clock",
        width="medium",
        order=430,
    )
    async def home_card(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        return {"success": True}

    # ------------------------------------------------------------------
    # Scope Resolution
    # ------------------------------------------------------------------

    def _resolve_anchor_scope_key(self, session_id: str) -> str:
        cfg = self._cfg()
        if cfg.scope.anchor_scope == "per_session" and session_id:
            return session_id
        return "global"

    async def _resolve_chat_type_and_group(
        self,
        session_id: str,
        kwargs: Mapping[str, Any],
    ) -> tuple[str, str]:
        """Resolve (chat_type, group_id) using store cache first, then optional Host lookup."""
        store = self._ensure_store()
        snap = store.get_session_snapshot(session_id)
        if snap is not None and snap.chat_type in {"private", "group"}:
            return snap.chat_type, snap.group_id

        direct_gid = str(kwargs.get("group_id") or "").strip()
        if direct_gid:
            return "group", direct_gid

        now_ts = time.time()
        cached = self._scope_lookup_cache.get(session_id)
        if cached is not None and (now_ts - cached[2]) < 300:
            return cached[0], cached[1]

        # Best-effort lookup via Host chat capability (only once per unknown session)
        try:
            streams = await self.ctx.chat.get_all_streams()
            if isinstance(streams, list):
                for item in streams:
                    if not isinstance(item, Mapping):
                        continue
                    sid = str(item.get("stream_id") or item.get("session_id") or "").strip()
                    if sid != session_id:
                        continue
                    gid = str(item.get("group_id") or "").strip()
                    if not gid and isinstance(item.get("group_info"), Mapping):
                        gid = str(item["group_info"].get("group_id") or "").strip()
                    chat_type = "group" if gid else "private"
                    self._scope_lookup_cache[session_id] = (chat_type, gid, now_ts)
                    return chat_type, gid
        except Exception:  # noqa: BLE001
            pass

        self._scope_lookup_cache[session_id] = ("unknown", "", now_ts)
        return "unknown", ""

    def _is_scope_allowed(self, chat_type: str, group_id: str) -> bool:
        cfg = self._cfg()
        scope_mode = cfg.scope.chat_scope
        whitelist = {str(g).strip() for g in cfg.scope.allowed_group_ids if str(g).strip()}

        if scope_mode == "all":
            if chat_type == "group" and whitelist:
                return group_id in whitelist
            return chat_type in {"private", "group"}
        if scope_mode == "group_only":
            if chat_type != "group":
                return False
            return (not whitelist) or (group_id in whitelist)
        # Default: private_only (plus explicit allowed_group_ids if configured)
        if chat_type == "private":
            return True
        if chat_type == "group" and whitelist:
            return group_id in whitelist
        return False

    # ------------------------------------------------------------------
    # Hooks (Conflict-Free & Cache-Friendly)
    # ------------------------------------------------------------------

    @HookHandler(
        "chat.receive.after_process",
        name="time_anchor_observe_receive",
        description="旁路记录入站消息真实时间与会话类型，不阻塞、不修改消息",
        mode=HookMode.OBSERVE,
        error_policy=ErrorPolicy.SKIP,
    )
    async def on_receive_observe(self, **kwargs: Any) -> None:
        if self._stopping or not self._cfg().plugin.enabled:
            return
        message = kwargs.get("message")
        if not isinstance(message, Mapping):
            return
        session_id, chat_type, group_id = _extract_message_scope(message)
        if not session_id:
            return
        await self._ensure_store().record_incoming(
            session_id,
            chat_type=chat_type,
            group_id=group_id,
            now_ts=time.time(),
        )

    @HookHandler(
        "maisaka.planner.before_request",
        name="time_anchor_planner_inject",
        description="在主 Planner 末尾用户消息区注入实时时间差与行为锚点（保护前缀缓存）",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
        error_policy=ErrorPolicy.SKIP,
    )
    async def on_planner_before_request(self, **kwargs: Any) -> dict[str, Any]:
        cfg = self._cfg()
        if self._stopping or not cfg.plugin.enabled or not cfg.injection.inject_planner:
            return {"action": "continue"}
        if not is_main_planner_turn(kwargs):
            return {"action": "continue"}

        session_id = str(kwargs.get("session_id") or "").strip()
        if not session_id:
            return {"action": "continue"}

        chat_type, group_id = await self._resolve_chat_type_and_group(session_id, kwargs)
        if not self._is_scope_allowed(chat_type, group_id):
            return {"action": "continue"}

        now_ts = time.time()
        store = self._ensure_store()
        session_state = store.get_session_snapshot(session_id)
        scope_key = self._resolve_anchor_scope_key(session_id)
        anchor = await store.get_active_anchor(scope_key, now_ts=now_ts)

        block = build_planner_block(
            session_state=session_state,
            anchor=anchor,
            now_ts=now_ts,
            short_interval_warn_seconds=cfg.injection.short_interval_warn_seconds,
            inject_delta_without_anchor=cfg.injection.inject_delta_without_anchor,
        )
        if not block:
            return {"action": "continue"}

        modified = inject_planner_volatile(kwargs, block, PLANNER_MARKER)
        if modified is None:
            return {"action": "continue"}

        if cfg.plugin.debug:
            self.ctx.logger.info(
                "[%s] 已向 Planner 末尾快变区注入时间锚点 session=%s anchor=%s",
                self.ctx.plugin_id,
                session_id,
                anchor.activity if anchor else "none",
            )
        return {"action": "continue", "modified_kwargs": modified}

    @HookHandler(
        "maisaka.replyer.before_request",
        name="time_anchor_replyer_inject",
        description="向 Replyer 的 extra_prompt 友好追加精简时间锚点约束",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
        error_policy=ErrorPolicy.SKIP,
    )
    async def on_replyer_before_request(self, **kwargs: Any) -> dict[str, Any]:
        cfg = self._cfg()
        if self._stopping or not cfg.plugin.enabled or not cfg.injection.inject_replyer:
            return {"action": "continue"}

        session_id = str(kwargs.get("session_id") or "").strip()
        if not session_id:
            return {"action": "continue"}

        chat_type, group_id = await self._resolve_chat_type_and_group(session_id, kwargs)
        if not self._is_scope_allowed(chat_type, group_id):
            return {"action": "continue"}

        now_ts = time.time()
        store = self._ensure_store()
        session_state = store.get_session_snapshot(session_id)
        scope_key = self._resolve_anchor_scope_key(session_id)
        anchor = await store.get_active_anchor(scope_key, now_ts=now_ts)

        block = build_replyer_block(
            session_state=session_state,
            anchor=anchor,
            now_ts=now_ts,
            short_interval_warn_seconds=cfg.injection.short_interval_warn_seconds,
            inject_delta_without_anchor=cfg.injection.inject_delta_without_anchor,
        )
        if not block:
            return {"action": "continue"}

        modified = append_replyer_extra_prompt(kwargs, block, REPLYER_MARKER)
        if modified is None:
            return {"action": "continue"}

        if cfg.plugin.debug:
            self.ctx.logger.info(
                "[%s] 已向 Replyer extra_prompt 追加时间锚点 session=%s anchor=%s",
                self.ctx.plugin_id,
                session_id,
                anchor.activity if anchor else "none",
            )
        return {"action": "continue", "modified_kwargs": modified}

    @HookHandler(
        "send_service.after_send",
        name="time_anchor_observe_send",
        description="旁路监听真正发送成功的回复，记录出站时间并在拆句聚合后异步提取行为锚点",
        mode=HookMode.OBSERVE,
        error_policy=ErrorPolicy.SKIP,
    )
    async def on_send_after(self, **kwargs: Any) -> None:
        cfg = self._cfg()
        if self._stopping or not cfg.plugin.enabled:
            return
        if not bool(kwargs.get("sent")):
            return

        message = kwargs.get("message")
        if not isinstance(message, Mapping):
            return
        session_id, chat_type, group_id = _extract_message_scope(message)
        if not session_id:
            return

        text = _extract_plain_text(message)
        if text.startswith(_SELF_COMMAND_PREFIX):
            return

        store = self._ensure_store()
        now_ts = time.time()
        state = await store.record_outgoing(
            session_id,
            chat_type=chat_type,
            group_id=group_id,
            now_ts=now_ts,
        )
        if cfg.extraction.extract_mode == "off" or not text:
            return

        resolved_type = chat_type if chat_type in {"private", "group"} else state.chat_type
        resolved_gid = group_id or state.group_id
        if resolved_type == "unknown":
            resolved_type, resolved_gid = await self._resolve_chat_type_and_group(session_id, {})
        if not self._is_scope_allowed(resolved_type, resolved_gid):
            return

        self._schedule_outbound_extraction(session_id, text)

    def _schedule_outbound_extraction(self, session_id: str, text: str) -> None:
        """Buffer consecutive split reply messages and extract once after debounce window."""
        buf = self._outbound_buffers.setdefault(session_id, [])
        buf.append(text)

        prev_task = self._outbound_tasks.get(session_id)
        if prev_task is not None and not prev_task.done():
            prev_task.cancel()

        delay = float(self._cfg().extraction.outbound_debounce_seconds)
        self._outbound_tasks[session_id] = asyncio.create_task(
            self._debounced_extract_worker(session_id, delay),
            name=f"time_anchor_extract_{session_id}",
        )

    async def _debounced_extract_worker(self, session_id: str, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return

        chunks = self._outbound_buffers.pop(session_id, [])
        self._outbound_tasks.pop(session_id, None)
        if self._stopping or not chunks:
            return

        combined = " ".join(part.strip() for part in chunks if part.strip()).strip()
        if not combined:
            return
        await self.process_sent_reply_text(session_id, combined)

    async def process_sent_reply_text(
        self,
        session_id: str,
        text: str,
        *,
        now_ts: float | None = None,
    ) -> str:
        """Run pre-filter -> rule/hybrid extraction -> anti-fast-forward guard -> store update."""
        cfg = self._cfg()
        mode = cfg.extraction.extract_mode
        if mode == "off":
            return "off"

        ts = time.time() if now_ts is None else float(now_ts)
        store = self._ensure_store()
        scope_key = self._resolve_anchor_scope_key(session_id)
        current_anchor = await store.get_active_anchor(scope_key, now_ts=ts)

        if not should_analyze_reply(
            text,
            current_anchor,
            self._activity_specs,
            min_text_length=cfg.extraction.min_text_length,
        ):
            return "skipped_prefilter"

        decision = None
        if mode == "hybrid":
            decision = await llm_extract(
                text,
                current_anchor,
                self._activity_specs,
                self.ctx.llm.generate,
                task_name=cfg.extraction.llm_task_name,
                model_name=cfg.extraction.llm_model_name,
                timeout_seconds=cfg.extraction.llm_timeout_seconds,
                max_tokens=cfg.extraction.llm_max_tokens,
                now_ts=ts,
                logger=self.ctx.logger,
            )

        if decision is None:
            decision = rule_extract(text, current_anchor, self._activity_specs)

        outcome = apply_decision_with_guard(
            decision,
            current_anchor,
            scope_key=scope_key,
            session_id=session_id,
            source_text=text,
            now_ts=ts,
        )

        if outcome.kind in {"created", "updated"} and outcome.anchor is not None:
            await store.set_anchor(outcome.anchor)
            if cfg.plugin.debug or outcome.kind == "created":
                self.ctx.logger.info(
                    "[%s] 行为锚点%s: [%s] %s (min=%dm, exp=%dm, source=%s)",
                    self.ctx.plugin_id,
                    "已建立" if outcome.kind == "created" else "已更新",
                    outcome.anchor.scope_key,
                    outcome.anchor.activity,
                    outcome.anchor.min_duration_sec // 60,
                    outcome.anchor.expected_duration_sec // 60,
                    outcome.anchor.extractor_source,
                )
        elif outcome.kind in {"finished", "cancelled"}:
            await store.clear_anchor(scope_key)
            self.ctx.logger.info(
                "[%s] 行为锚点已结束/清除: scope=%s reason=%s",
                self.ctx.plugin_id,
                scope_key,
                outcome.reason,
            )
        elif outcome.kind == "blocked_fast_forward":
            self.ctx.logger.info(
                "[%s] 已拦截过早状态跳变: %s",
                self.ctx.plugin_id,
                outcome.reason,
            )

        return outcome.kind

    # ------------------------------------------------------------------
    # Management Command
    # ------------------------------------------------------------------

    @Command(
        "time_anchor",
        description="查看、清除或手动设定当前时间锚点",
        pattern=r"^(?:/锚点|/时间锚点|/time_anchor)(?:\s+(?P<args>.+))?$",
        aliases=["锚点", "时间锚点"],
    )
    async def cmd_time_anchor(
        self,
        stream_id: str = "",
        matched_groups: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> tuple[bool, str, int]:
        del kwargs
        cfg = self._cfg()
        store = self._ensure_store()
        scope_key = self._resolve_anchor_scope_key(stream_id)
        now_ts = time.time()
        raw_args = str((matched_groups or {}).get("args") or "").strip()

        if not raw_args:
            anchor = await store.get_active_anchor(scope_key, now_ts=now_ts)
            report = build_status_report(
                session_state=store.get_session_snapshot(stream_id),
                anchor=anchor,
                scope_mode=cfg.scope.anchor_scope,
                extract_mode=cfg.extraction.extract_mode,
                now_ts=now_ts,
            )
            await self.ctx.send.text(report, stream_id)
            return True, report, 2

        if _CLEAR_ARGS_RE.match(raw_args):
            removed = await store.clear_anchor(scope_key)
            reply = "⏱️ 已清除当前行为时间锚点。" if removed else "⏱️ 当前没有进行中的行为时间锚点。"
            await self.ctx.send.text(reply, stream_id)
            return True, reply, 2

        set_match = _SET_ARGS_RE.match(raw_args)
        if set_match:
            activity = set_match.group(1).strip()
            expected_min = int(set_match.group(2)) if set_match.group(2) else 20
            expected_min = max(2, min(expected_min, 240))
            min_min = max(1, int(round(expected_min * 0.5)))
            max_min = max(expected_min * 2, expected_min + 20)
            anchor = ActivityAnchor.create(
                scope_key=scope_key,
                activity=activity,
                detail=f"手动设定：{activity}",
                started_at=now_ts,
                min_duration_sec=min_min * 60,
                expected_duration_sec=expected_min * 60,
                max_duration_sec=max_min * 60,
                extractor_source="manual",
                session_id=stream_id,
            )
            await store.set_anchor(anchor)
            reply = (
                f"⏱️ 已手动设定时间锚点：【{activity}】\n"
                f"开始时间：{format_clock(now_ts)} | 硬锁 {min_min} 分钟 / 预计 {expected_min} 分钟 / 上限 {max_min} 分钟"
            )
            await self.ctx.send.text(reply, stream_id)
            return True, reply, 2

        usage = (
            "⏱️ 时间锚点指令用法：\n"
            "- /锚点：查看当前行为锚点与时间差\n"
            "- /锚点 清除：立即解除当前行为锚点\n"
            "- /锚点 设定 <活动名> [预计分钟数]：例如 /锚点 设定 做饭 25"
        )
        await self.ctx.send.text(usage, stream_id)
        return True, usage, 2


def create_plugin() -> MaiBotPlugin:
    return TimeAnchorPlugin()
