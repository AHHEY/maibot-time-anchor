"""Atomic JSON persistence and in-memory state store for local.time-anchor."""

from __future__ import annotations

from pathlib import Path
from typing import Any
import asyncio
import json
import logging
import os
import time

from time_anchor.models import ActivityAnchor, AnchorPhase, SessionTimingState

MAX_SESSIONS = 300
TOPIC_RESET_GAP_SECONDS = 30 * 60


class TimeAnchorStore:
    """Thread/async-safe in-memory + JSON file store for timing and activity anchors."""

    def __init__(self, state_path: Path, logger: logging.Logger | None = None) -> None:
        self._state_path = state_path
        self._logger = logger or logging.getLogger(__name__)
        self._lock = asyncio.Lock()
        self._sessions: dict[str, SessionTimingState] = {}
        self._anchors: dict[str, ActivityAnchor] = {}

    @property
    def state_path(self) -> Path:
        return self._state_path

    async def load(self) -> None:
        async with self._lock:
            self._load_sync()

    def _load_sync(self) -> None:
        if not self._state_path.exists():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            self._logger.warning("读取时间锚点状态文件失败，将从空状态启动: %s", exc)
            return
        if not isinstance(raw, dict):
            return

        now_ts = time.time()
        sessions_raw = raw.get("sessions")
        if isinstance(sessions_raw, dict):
            for sid, item in sessions_raw.items():
                if isinstance(item, dict):
                    state = SessionTimingState.from_dict(item)
                    if not state.session_id:
                        state.session_id = str(sid)
                    if state.session_id:
                        self._sessions[state.session_id] = state

        anchors_raw = raw.get("anchors")
        if isinstance(anchors_raw, dict):
            for scope_key, item in anchors_raw.items():
                if not isinstance(item, dict):
                    continue
                anchor = ActivityAnchor.from_dict(item)
                if not anchor.activity:
                    continue
                if not anchor.scope_key:
                    anchor.scope_key = str(scope_key)
                if anchor.evaluate_phase(now_ts) != AnchorPhase.EXPIRED:
                    self._anchors[anchor.scope_key] = anchor

    async def save(self) -> None:
        async with self._lock:
            self._save_sync()

    def _save_sync(self) -> None:
        try:
            self._prune_sessions_locked()
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            payload: dict[str, Any] = {
                "schema": 1,
                "saved_at": time.time(),
                "sessions": {sid: st.to_dict() for sid, st in self._sessions.items()},
                "anchors": {key: anc.to_dict() for key, anc in self._anchors.items()},
            }
            tmp_path = self._state_path.with_suffix(".tmp")
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_path, self._state_path)
        except Exception as exc:  # noqa: BLE001
            self._logger.warning("保存时间锚点状态文件失败: %s", exc)

    def _prune_sessions_locked(self) -> None:
        if len(self._sessions) <= MAX_SESSIONS:
            return
        ordered = sorted(self._sessions.items(), key=lambda kv: kv[1].updated_at, reverse=True)
        self._sessions = dict(ordered[:MAX_SESSIONS])

    async def record_incoming(
        self,
        session_id: str,
        *,
        chat_type: str = "unknown",
        group_id: str = "",
        now_ts: float | None = None,
    ) -> SessionTimingState:
        ts = time.time() if now_ts is None else float(now_ts)
        async with self._lock:
            state = self._sessions.get(session_id)
            if state is None:
                state = SessionTimingState(session_id=session_id)
                self._sessions[session_id] = state

            if chat_type and chat_type != "unknown":
                state.chat_type = chat_type
            if group_id:
                state.group_id = group_id

            prev_activity = max(
                [t for t in (state.last_user_ts, state.last_bot_ts) if t is not None],
                default=None,
            )
            if state.topic_started_ts is None or (
                prev_activity is not None and (ts - prev_activity) >= TOPIC_RESET_GAP_SECONDS
            ):
                state.topic_started_ts = ts

            state.last_user_ts = ts
            state.updated_at = ts
            self._save_sync()
            return SessionTimingState.from_dict(state.to_dict())

    async def record_outgoing(
        self,
        session_id: str,
        *,
        chat_type: str = "",
        group_id: str = "",
        now_ts: float | None = None,
    ) -> SessionTimingState:
        ts = time.time() if now_ts is None else float(now_ts)
        async with self._lock:
            state = self._sessions.get(session_id)
            if state is None:
                state = SessionTimingState(session_id=session_id)
                self._sessions[session_id] = state

            if chat_type and chat_type != "unknown":
                state.chat_type = chat_type
            if group_id:
                state.group_id = group_id
            if state.topic_started_ts is None:
                state.topic_started_ts = ts

            state.last_bot_ts = ts
            state.updated_at = ts
            self._save_sync()
            return SessionTimingState.from_dict(state.to_dict())

    def get_session_snapshot(self, session_id: str) -> SessionTimingState | None:
        state = self._sessions.get(session_id)
        if state is None:
            return None
        return SessionTimingState.from_dict(state.to_dict())

    async def get_active_anchor(
        self,
        scope_key: str,
        *,
        now_ts: float | None = None,
    ) -> ActivityAnchor | None:
        ts = time.time() if now_ts is None else float(now_ts)
        async with self._lock:
            anchor = self._anchors.get(scope_key)
            if anchor is None:
                return None
            if anchor.evaluate_phase(ts) == AnchorPhase.EXPIRED:
                self._anchors.pop(scope_key, None)
                self._save_sync()
                return None
            return ActivityAnchor.from_dict(anchor.to_dict())

    def peek_active_anchor(self, scope_key: str, *, now_ts: float | None = None) -> ActivityAnchor | None:
        """Non-blocking read for synchronous/UI status snapshots."""
        ts = time.time() if now_ts is None else float(now_ts)
        anchor = self._anchors.get(scope_key)
        if anchor is None or anchor.evaluate_phase(ts) == AnchorPhase.EXPIRED:
            return None
        return ActivityAnchor.from_dict(anchor.to_dict())

    def peek_all_active_anchors(self, *, now_ts: float | None = None) -> list[ActivityAnchor]:
        ts = time.time() if now_ts is None else float(now_ts)
        active: list[ActivityAnchor] = []
        for anchor in self._anchors.values():
            if anchor.evaluate_phase(ts) != AnchorPhase.EXPIRED:
                active.append(ActivityAnchor.from_dict(anchor.to_dict()))
        active.sort(key=lambda item: item.started_at, reverse=True)
        return active

    async def set_anchor(self, anchor: ActivityAnchor) -> None:
        async with self._lock:
            self._anchors[anchor.scope_key] = anchor
            self._save_sync()

    async def clear_anchor(self, scope_key: str) -> bool:
        async with self._lock:
            removed = self._anchors.pop(scope_key, None) is not None
            if removed:
                self._save_sync()
            return removed

    async def clear_all_anchors(self) -> int:
        async with self._lock:
            count = len(self._anchors)
            if count:
                self._anchors.clear()
                self._save_sync()
            return count
