"""Core data models and time formatting helpers for local.time-anchor."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Mapping
import math
import time
import uuid


class AnchorPhase(str, Enum):
    """Lifecycle phase of an ongoing activity anchor."""

    LOCKED = "locked"
    IN_PROGRESS = "in_progress"
    COMPLETABLE = "completable"
    EXPIRED = "expired"


@dataclass
class SessionTimingState:
    """Tracks real timestamps and chat scope metadata per session."""

    session_id: str
    chat_type: str = "unknown"  # "private" | "group" | "unknown"
    group_id: str = ""
    last_user_ts: float | None = None
    last_bot_ts: float | None = None
    topic_started_ts: float | None = None
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SessionTimingState:
        session_id = str(data.get("session_id") or "").strip()
        return cls(
            session_id=session_id,
            chat_type=str(data.get("chat_type") or "unknown"),
            group_id=str(data.get("group_id") or ""),
            last_user_ts=_to_optional_float(data.get("last_user_ts")),
            last_bot_ts=_to_optional_float(data.get("last_bot_ts")),
            topic_started_ts=_to_optional_float(data.get("topic_started_ts")),
            updated_at=_to_float(data.get("updated_at"), 0.0),
        )


@dataclass
class ActivityAnchor:
    """Represents an ongoing fine-grained activity anchored in real wall-clock time."""

    anchor_id: str
    scope_key: str
    activity: str
    detail: str
    started_at: float
    min_duration_sec: int
    expected_duration_sec: int
    max_duration_sec: int
    next_stage: str = ""
    source_text: str = ""
    extractor_source: str = "rule"  # "rule" | "llm" | "manual"
    session_id: str = ""
    updated_at: float = 0.0

    @classmethod
    def create(
        cls,
        *,
        scope_key: str,
        activity: str,
        detail: str = "",
        started_at: float | None = None,
        min_duration_sec: int = 600,
        expected_duration_sec: int = 1200,
        max_duration_sec: int = 3600,
        next_stage: str = "",
        source_text: str = "",
        extractor_source: str = "rule",
        session_id: str = "",
    ) -> ActivityAnchor:
        now_ts = time.time() if started_at is None else float(started_at)
        min_sec = max(60, int(min_duration_sec))
        expected_sec = max(min_sec, int(expected_duration_sec))
        max_sec = max(expected_sec + 300, int(max_duration_sec))
        return cls(
            anchor_id=uuid.uuid4().hex[:12],
            scope_key=scope_key,
            activity=activity.strip()[:40],
            detail=detail.strip()[:120],
            started_at=now_ts,
            min_duration_sec=min_sec,
            expected_duration_sec=expected_sec,
            max_duration_sec=max_sec,
            next_stage=next_stage.strip()[:40],
            source_text=source_text.strip()[:160],
            extractor_source=extractor_source,
            session_id=session_id,
            updated_at=now_ts,
        )

    def elapsed_seconds(self, now_ts: float | None = None) -> float:
        current = time.time() if now_ts is None else float(now_ts)
        return max(0.0, current - self.started_at)

    def evaluate_phase(self, now_ts: float | None = None) -> AnchorPhase:
        elapsed = self.elapsed_seconds(now_ts)
        if elapsed >= self.max_duration_sec:
            return AnchorPhase.EXPIRED
        if elapsed >= self.expected_duration_sec:
            return AnchorPhase.COMPLETABLE
        if elapsed >= self.min_duration_sec:
            return AnchorPhase.IN_PROGRESS
        return AnchorPhase.LOCKED

    def remaining_min_seconds(self, now_ts: float | None = None) -> float:
        return max(0.0, self.min_duration_sec - self.elapsed_seconds(now_ts))

    def remaining_expected_seconds(self, now_ts: float | None = None) -> float:
        return max(0.0, self.expected_duration_sec - self.elapsed_seconds(now_ts))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ActivityAnchor:
        started_at = _to_float(data.get("started_at"), time.time())
        min_sec = max(60, int(_to_float(data.get("min_duration_sec"), 600)))
        expected_sec = max(min_sec, int(_to_float(data.get("expected_duration_sec"), 1200)))
        max_sec = max(expected_sec + 300, int(_to_float(data.get("max_duration_sec"), 3600)))
        return cls(
            anchor_id=str(data.get("anchor_id") or uuid.uuid4().hex[:12]),
            scope_key=str(data.get("scope_key") or "global"),
            activity=str(data.get("activity") or "").strip(),
            detail=str(data.get("detail") or "").strip(),
            started_at=started_at,
            min_duration_sec=min_sec,
            expected_duration_sec=expected_sec,
            max_duration_sec=max_sec,
            next_stage=str(data.get("next_stage") or "").strip(),
            source_text=str(data.get("source_text") or "").strip(),
            extractor_source=str(data.get("extractor_source") or "rule"),
            session_id=str(data.get("session_id") or ""),
            updated_at=_to_float(data.get("updated_at"), started_at),
        )


def format_clock(ts: float) -> str:
    """Format a Unix timestamp into local HH:MM:SS."""
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S")


def format_elapsed_cn(seconds: float) -> str:
    """Format a duration in seconds into concise, natural Chinese."""
    sec = max(0, int(round(seconds)))
    if sec < 1:
        return "不到 1 秒"
    if sec < 60:
        return f"{sec} 秒"
    minutes, rem_sec = divmod(sec, 60)
    if minutes < 10:
        if rem_sec == 0:
            return f"{minutes} 分钟"
        return f"{minutes} 分 {rem_sec} 秒"
    if minutes < 60:
        return f"{minutes} 分钟"
    hours, rem_min = divmod(minutes, 60)
    if hours < 24:
        if rem_min == 0:
            return f"{hours} 小时"
        return f"{hours} 小时 {rem_min} 分钟"
    days, rem_hours = divmod(hours, 24)
    if rem_hours == 0:
        return f"{days} 天"
    return f"{days} 天 {rem_hours} 小时"


def format_minutes_range_cn(min_seconds: float, max_seconds: float) -> str:
    """Format remaining min~expected duration range into readable Chinese minutes."""
    lo = max(1, int(math.ceil(min_seconds / 60.0)))
    hi = max(lo, int(math.ceil(max_seconds / 60.0)))
    if lo == hi:
        return f"约 {lo} 分钟"
    return f"约 {lo}~{hi} 分钟"


def _to_float(value: Any, default: float) -> float:
    try:
        num = float(value)
        if math.isfinite(num):
            return num
    except (TypeError, ValueError):
        pass
    return default


def _to_optional_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        num = float(value)
        if math.isfinite(num):
            return num
    except (TypeError, ValueError):
        pass
    return None
