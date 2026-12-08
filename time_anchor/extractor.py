"""Activity anchor extraction (fast local pre-filter + rule engine + optional fast_model)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
import json
import logging
import re
import time

from time_anchor.models import ActivityAnchor, AnchorPhase, format_elapsed_cn

LLMGenerateFn = Callable[..., Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class ActivitySpec:
    """Default duration bounds and keywords for a common daily activity."""

    name: str
    keywords: tuple[str, ...]
    min_minutes: int
    expected_minutes: int
    max_minutes: int
    next_stage: str = ""


DEFAULT_ACTIVITY_SPECS: tuple[ActivitySpec, ...] = (
    ActivitySpec(
        name="做饭",
        keywords=(
            "做饭",
            "炒菜",
            "煮饭",
            "煮面",
            "做菜",
            "烧菜",
            "切菜",
            "下锅",
            "煎蛋",
            "炖汤",
            "备菜",
            "热饭",
            "热菜",
            "做早饭",
            "做午饭",
            "做晚饭",
            "做夜宵",
            "做宵夜",
            "厨房里忙",
        ),
        min_minutes=12,
        expected_minutes=25,
        max_minutes=60,
        next_stage="吃饭",
    ),
    ActivitySpec(
        name="泡面",
        keywords=("泡面", "泡方便面", "泡杯面", "烧水泡"),
        min_minutes=3,
        expected_minutes=6,
        max_minutes=20,
        next_stage="吃饭",
    ),
    ActivitySpec(
        name="等外卖",
        keywords=("点外卖", "等外卖", "点了外卖", "外卖还在", "刚下单外卖", "骑手还在", "外卖没到"),
        min_minutes=15,
        expected_minutes=30,
        max_minutes=75,
        next_stage="吃饭",
    ),
    ActivitySpec(
        name="吃饭",
        keywords=(
            "吃饭",
            "干饭",
            "吃早饭",
            "吃早餐",
            "吃午饭",
            "吃午餐",
            "吃晚饭",
            "吃晚餐",
            "吃夜宵",
            "吃宵夜",
            "吃面",
            "吃外卖",
            "开吃了",
            "刚开吃",
            "吃东西",
        ),
        min_minutes=10,
        expected_minutes=22,
        max_minutes=60,
        next_stage="",
    ),
    ActivitySpec(
        name="洗澡",
        keywords=("洗澡", "冲澡", "泡澡", "冲个澡", "洗个澡"),
        min_minutes=10,
        expected_minutes=20,
        max_minutes=50,
        next_stage="",
    ),
    ActivitySpec(
        name="洗头吹头",
        keywords=("洗头", "吹头发", "吹干头发"),
        min_minutes=8,
        expected_minutes=18,
        max_minutes=45,
        next_stage="",
    ),
    ActivitySpec(
        name="洗漱",
        keywords=("洗漱", "刷牙", "洗脸", "卸妆", "护肤"),
        min_minutes=4,
        expected_minutes=10,
        max_minutes=30,
        next_stage="",
    ),
    ActivitySpec(
        name="出门在路上",
        keywords=(
            "出门",
            "在路上",
            "坐地铁",
            "坐公交",
            "打车",
            "开车",
            "通勤",
            "上班路上",
            "回家路上",
            "去买菜",
            "逛超市",
            "拿快递",
            "买奶茶",
        ),
        min_minutes=10,
        expected_minutes=25,
        max_minutes=90,
        next_stage="",
    ),
    ActivitySpec(
        name="午睡",
        keywords=("午睡", "睡午觉", "小睡", "眯一会", "眯会儿", "补个觉"),
        min_minutes=20,
        expected_minutes=45,
        max_minutes=120,
        next_stage="",
    ),
    ActivitySpec(
        name="打游戏",
        keywords=("打游戏", "开黑", "打一把", "打排位", "玩游戏", "刷副本", "打副本"),
        min_minutes=15,
        expected_minutes=35,
        max_minutes=120,
        next_stage="",
    ),
    ActivitySpec(
        name="看剧看番",
        keywords=("看剧", "看电影", "追剧", "看番", "看动漫", "刷剧"),
        min_minutes=20,
        expected_minutes=45,
        max_minutes=150,
        next_stage="",
    ),
    ActivitySpec(
        name="学习忙碌",
        keywords=("写作业", "复习", "写代码", "加班", "开会", "赶报告", "忙工作", "看书学习"),
        min_minutes=20,
        expected_minutes=45,
        max_minutes=150,
        next_stage="",
    ),
    ActivitySpec(
        name="运动散步",
        keywords=("跑步", "健身", "散步", "遛弯", "做瑜伽", "运动"),
        min_minutes=15,
        expected_minutes=35,
        max_minutes=120,
        next_stage="",
    ),
    ActivitySpec(
        name="做家务",
        keywords=("打扫", "收拾房间", "洗衣服", "晾衣服", "洗碗", "拖地", "大扫除"),
        min_minutes=10,
        expected_minutes=20,
        max_minutes=60,
        next_stage="",
    ),
)


@dataclass
class ExtractionDecision:
    """Normalized state transition produced by rule or LLM extraction."""

    action: str  # "start" | "update" | "finish" | "cancel" | "none"
    activity: str = ""
    detail: str = ""
    min_minutes: int = 10
    expected_minutes: int = 20
    max_minutes: int = 60
    next_stage: str = ""
    source: str = "rule"  # "rule" | "llm"


_ONGOING_CUES_RE = re.compile(
    r"(?:(?<![没不无])正在|(?<![没不无])在.{0,4}呢|刚下锅|刚开|刚去|刚点|刚坐|准备去|这就去|先去|马上去|还在|一边|忙着|着手|正准备|现在在|刚进厨房)"
)
_FINISH_CUES_RE = re.compile(
    r"(做好了|炒好了|煮好了|吃完了|吃饱了|吃好了|洗完了|洗好了|吹干了|到家了|回来了|打完了|看完了|睡醒了|醒了|弄完了|忙完了|收拾完了|已经好了)"
)
_CANCEL_CUES_RE = re.compile(
    r"(不做了|算了不|放弃|取消了|先不去|不吃了|不洗了|改点外卖|不打算做|懒得做)"
)
_STRONG_NEGATION_RE = re.compile(
    r"(没在做|没在吃|没在洗|没在打|没在看|没有在做|没有在吃|不在做|不想做|不想吃|没打算做|还没做|还没吃|还没开始)"
)
_PAST_OR_FUTURE_RE = re.compile(
    r"(早就吃完|早就做好|昨天|前天|上次|明天|下周|以后再|等会儿再|待会再|晚点再)"
)
_OTHER_PERSON_QUESTION_RE = re.compile(
    r"^[^我咱本]*你[^我咱本]{0,16}(?:吗|呢|没|了没|啊|呀|\?|？)\s*$"
)
_PREFILTER_EXTRA_RE = re.compile(
    r"(正在|刚去|先去|这就去|马上去|准备去|做好了|吃完了|吃饱了|洗完了|到家了|忙完了|不做了|改点外卖)"
)


def parse_custom_activities(raw_json: str, logger: logging.Logger | None = None) -> list[ActivitySpec]:
    """Merge default activity specs with optional user-configured JSON overrides."""
    specs_by_name: dict[str, ActivitySpec] = {spec.name: spec for spec in DEFAULT_ACTIVITY_SPECS}
    text = (raw_json or "").strip()
    if not text:
        return list(specs_by_name.values())
    try:
        parsed = json.loads(text)
    except Exception as exc:  # noqa: BLE001
        if logger:
            logger.warning("custom_activities_json 解析失败，将使用默认活动词典: %s", exc)
        return list(specs_by_name.values())
    if not isinstance(parsed, dict):
        return list(specs_by_name.values())

    for name, item in parsed.items():
        clean_name = str(name or "").strip()
        if not clean_name or not isinstance(item, dict):
            continue
        base = specs_by_name.get(clean_name)
        raw_keywords = item.get("keywords")
        if isinstance(raw_keywords, list) and raw_keywords:
            keywords = tuple(str(k).strip() for k in raw_keywords if str(k).strip())
        elif base is not None:
            keywords = base.keywords
        else:
            keywords = (clean_name,)
        min_m = max(1, int(item.get("min", base.min_minutes if base else 10)))
        exp_m = max(min_m, int(item.get("expected", base.expected_minutes if base else max(min_m, 20))))
        max_m = max(exp_m + 5, int(item.get("max", base.max_minutes if base else max(exp_m * 2, 60))))
        next_stage = str(item.get("next", base.next_stage if base else "") or "").strip()
        specs_by_name[clean_name] = ActivitySpec(
            name=clean_name,
            keywords=keywords,
            min_minutes=min_m,
            expected_minutes=exp_m,
            max_minutes=max_m,
            next_stage=next_stage,
        )
    return list(specs_by_name.values())


def should_analyze_reply(
    text: str,
    current_anchor: ActivityAnchor | None,
    specs: list[ActivitySpec],
    *,
    min_text_length: int = 4,
) -> bool:
    """Fast 0-token pre-filter to skip ordinary small talk."""
    cleaned = text.strip()
    if len(cleaned) < min_text_length:
        return False
    if _OTHER_PERSON_QUESTION_RE.match(cleaned) and "我" not in cleaned:
        return False
    if _PREFILTER_EXTRA_RE.search(cleaned):
        return True
    if current_anchor is not None and current_anchor.activity in cleaned:
        return True
    for spec in specs:
        for kw in spec.keywords:
            if kw in cleaned:
                return True
    return False


def match_activity_spec(text: str, specs: list[ActivitySpec]) -> ActivitySpec | None:
    """Find the most specific matching activity spec in text."""
    best: tuple[int, ActivitySpec] | None = None
    for spec in specs:
        for kw in spec.keywords:
            if kw in text:
                score = len(kw)
                if best is None or score > best[0]:
                    best = (score, spec)
    return best[1] if best is not None else None


def rule_extract(
    text: str,
    current_anchor: ActivityAnchor | None,
    specs: list[ActivitySpec],
) -> ExtractionDecision:
    """Deterministic zero-token activity transition extractor."""
    cleaned = text.strip()
    if not cleaned:
        return ExtractionDecision(action="none", source="rule")
    if _OTHER_PERSON_QUESTION_RE.match(cleaned) and "我" not in cleaned:
        return ExtractionDecision(action="none", source="rule")

    # Explicit cancellation / plan change
    if _CANCEL_CUES_RE.search(cleaned):
        if "外卖" in cleaned:
            delivery = next((s for s in specs if s.name == "等外卖"), None)
            if delivery:
                return ExtractionDecision(
                    action="cancel",
                    activity=delivery.name,
                    detail=cleaned[:80],
                    min_minutes=delivery.min_minutes,
                    expected_minutes=delivery.expected_minutes,
                    max_minutes=delivery.max_minutes,
                    next_stage=delivery.next_stage,
                    source="rule",
                )
        if current_anchor is not None:
            return ExtractionDecision(action="cancel", detail=cleaned[:80], source="rule")
        return ExtractionDecision(action="none", source="rule")

    # Strong negation always suppresses creation unless there is an explicit turn-around
    if _STRONG_NEGATION_RE.search(cleaned):
        return ExtractionDecision(action="none", source="rule")

    # Clearly past or future tense without an explicit ongoing cue
    if _PAST_OR_FUTURE_RE.search(cleaned) and not _ONGOING_CUES_RE.search(cleaned):
        return ExtractionDecision(action="none", source="rule")

    matched = match_activity_spec(cleaned, specs)
    has_finish = bool(_FINISH_CUES_RE.search(cleaned))
    has_ongoing = bool(_ONGOING_CUES_RE.search(cleaned))

    # Finishing current activity (unless text simultaneously starts a new one)
    if has_finish and current_anchor is not None:
        if matched is None or matched.name == current_anchor.activity:
            return ExtractionDecision(
                action="finish",
                activity=current_anchor.activity,
                detail=cleaned[:80],
                source="rule",
            )

    if matched is not None:
        # Continuing same activity
        if current_anchor is not None and matched.name == current_anchor.activity:
            return ExtractionDecision(
                action="update",
                activity=matched.name,
                detail=cleaned[:80],
                min_minutes=matched.min_minutes,
                expected_minutes=matched.expected_minutes,
                max_minutes=matched.max_minutes,
                next_stage=matched.next_stage,
                source="rule",
            )
        # Require either ongoing cue or declarative non-question self-statement
        is_question = cleaned.endswith(("?", "？")) and not has_ongoing
        if not is_question and (has_ongoing or "我" in cleaned or not has_finish):
            return ExtractionDecision(
                action="start",
                activity=matched.name,
                detail=cleaned[:80],
                min_minutes=matched.min_minutes,
                expected_minutes=matched.expected_minutes,
                max_minutes=matched.max_minutes,
                next_stage=matched.next_stage,
                source="rule",
            )

    return ExtractionDecision(action="none", source="rule")


def _build_llm_extraction_prompt(
    text: str,
    current_anchor: ActivityAnchor | None,
    now_ts: float,
) -> str:
    if current_anchor is not None:
        elapsed_str = format_elapsed_cn(current_anchor.elapsed_seconds(now_ts))
        phase = current_anchor.evaluate_phase(now_ts).value
        anchor_desc = (
            f"活动={current_anchor.activity}，已持续={elapsed_str}，"
            f"当前阶段={phase}，建议下一阶段={current_anchor.next_stage or '无'}"
        )
    else:
        anchor_desc = "无"

    return (
        "你是聊天行为时间锚点提取器。请只判断说话人（机器人自己）刚发的这段话是否表明她此刻开始、"
        "正在继续、完成或取消了一项需要真实耗时（几分钟以上）的日常物理行为。\n"
        f"当前已有锚点：{anchor_desc}\n"
        f"机器人刚发出的回复：{text}\n\n"
        "判断规则：\n"
        "1. 如果只是闲聊、询问对方（如“你吃了吗”）、谈论过去/未来计划、或否定行为，返回 action=none。\n"
        "2. 如果表明机器人自己正在做或刚去开始某件需要耗时的事（如做饭/吃饭/洗澡/出门/午睡/打游戏/等外卖等），返回 action=start。\n"
        "3. 如果只是补充当前正在进行行为的细节进度，返回 action=update。\n"
        "4. 如果明确说当前行为已经结束，返回 action=finish；如果放弃/临时改变计划，返回 action=cancel。\n"
        "5. 仅输出一个 JSON 对象，不要输出任何额外解释：\n"
        '{"action":"start|update|finish|cancel|none","activity":"简短活动名","detail":"一句话进度摘要",'
        '"min_minutes":10,"expected_minutes":25,"max_minutes":60,"next_stage":"可选下一阶段或空字符串"}'
    )


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    text = (raw_text or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:  # noqa: BLE001
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(text[start : end + 1])
            return obj if isinstance(obj, dict) else None
        except Exception:  # noqa: BLE001
            return None
    return None


async def llm_extract(
    text: str,
    current_anchor: ActivityAnchor | None,
    specs: list[ActivitySpec],
    llm_generate: LLMGenerateFn,
    *,
    task_name: str = "fast_model",
    model_name: str = "",
    timeout_seconds: int = 25,
    max_tokens: int = 0,
    now_ts: float | None = None,
    logger: logging.Logger | None = None,
) -> ExtractionDecision | None:
    """Ask host fast_model to extract structured activity transition. Returns None on failure."""
    ts = time.time() if now_ts is None else float(now_ts)
    prompt = _build_llm_extraction_prompt(text, current_anchor, ts)
    try:
        kwargs: dict[str, Any] = {
            "prompt": prompt,
            "temperature": 0.1,
            "timeout_ms": int(timeout_seconds * 1000),
        }
        if max_tokens > 0:
            kwargs["max_tokens"] = int(max_tokens)
        if model_name.strip():
            kwargs["model_name"] = model_name.strip()
        elif task_name.strip():
            kwargs["task_name"] = task_name.strip()
        res = await llm_generate(**kwargs)
    except Exception as exc:  # noqa: BLE001
        if logger:
            logger.debug("fast_model 提取时间锚点失败，将降级到规则模式: %s", exc)
        return None

    if not isinstance(res, dict) or not res.get("success", True):
        return None
    raw_response = str(res.get("response") or res.get("content") or "").strip()
    parsed = _extract_json_object(raw_response)
    if not parsed:
        return None

    action = str(parsed.get("action") or "none").strip().lower()
    if action not in {"start", "update", "finish", "cancel", "none"}:
        return None
    activity = str(parsed.get("activity") or "").strip()[:40]
    detail = str(parsed.get("detail") or text[:80]).strip()[:120]
    next_stage = str(parsed.get("next_stage") or "").strip()[:40]

    # Align durations with known activity specs when available to prevent LLM under-estimation
    matched_spec = next((s for s in specs if s.name == activity), None) or match_activity_spec(activity, specs)
    default_min = matched_spec.min_minutes if matched_spec else 10
    default_exp = matched_spec.expected_minutes if matched_spec else 20
    default_max = matched_spec.max_minutes if matched_spec else 60

    try:
        min_m = int(parsed.get("min_minutes") or default_min)
    except (TypeError, ValueError):
        min_m = default_min
    try:
        exp_m = int(parsed.get("expected_minutes") or default_exp)
    except (TypeError, ValueError):
        exp_m = default_exp
    try:
        max_m = int(parsed.get("max_minutes") or default_max)
    except (TypeError, ValueError):
        max_m = default_max

    # Clamp to safe physical bounds
    min_m = max(2, min(min_m, 180))
    if matched_spec is not None:
        min_m = max(min_m, int(matched_spec.min_minutes * 0.7))
    exp_m = max(min_m, min(exp_m, 240))
    max_m = max(exp_m + 10, min(max_m, 360))
    if not next_stage and matched_spec is not None:
        next_stage = matched_spec.next_stage

    return ExtractionDecision(
        action=action,
        activity=activity,
        detail=detail,
        min_minutes=min_m,
        expected_minutes=exp_m,
        max_minutes=max_m,
        next_stage=next_stage,
        source="llm",
    )


@dataclass
class TransitionOutcome:
    """Result of applying an ExtractionDecision through the anti-fast-forward guard."""

    kind: str  # "noop" | "created" | "updated" | "finished" | "cancelled" | "blocked_fast_forward"
    anchor: ActivityAnchor | None = None
    reason: str = ""


def apply_decision_with_guard(
    decision: ExtractionDecision,
    current_anchor: ActivityAnchor | None,
    *,
    scope_key: str,
    session_id: str,
    source_text: str,
    now_ts: float | None = None,
) -> TransitionOutcome:
    """Apply state transition while enforcing hard anti-fast-forward lock during LOCKED phase."""
    ts = time.time() if now_ts is None else float(now_ts)

    if decision.action == "none":
        return TransitionOutcome(kind="noop", anchor=current_anchor)

    current_phase = current_anchor.evaluate_phase(ts) if current_anchor is not None else None
    is_locked = current_anchor is not None and current_phase == AnchorPhase.LOCKED

    if decision.action == "cancel":
        if decision.activity:
            new_anchor = ActivityAnchor.create(
                scope_key=scope_key,
                activity=decision.activity,
                detail=decision.detail or source_text[:80],
                started_at=ts,
                min_duration_sec=decision.min_minutes * 60,
                expected_duration_sec=decision.expected_minutes * 60,
                max_duration_sec=decision.max_minutes * 60,
                next_stage=decision.next_stage,
                source_text=source_text,
                extractor_source=decision.source,
                session_id=session_id,
            )
            return TransitionOutcome(kind="created", anchor=new_anchor, reason="cancelled_and_switched")
        return TransitionOutcome(kind="cancelled", anchor=None, reason="explicit_cancel")

    if decision.action == "finish":
        if current_anchor is None:
            return TransitionOutcome(kind="noop", anchor=None)
        if is_locked:
            return TransitionOutcome(
                kind="blocked_fast_forward",
                anchor=current_anchor,
                reason=f"{current_anchor.activity} 仍处于硬锁定期，拒绝提前标记完成",
            )
        return TransitionOutcome(kind="finished", anchor=None, reason="completed")

    if decision.action == "update":
        if current_anchor is None:
            return TransitionOutcome(kind="noop", anchor=None)
        updated = ActivityAnchor.from_dict(current_anchor.to_dict())
        if decision.detail:
            updated.detail = decision.detail[:120]
        updated.updated_at = ts
        return TransitionOutcome(kind="updated", anchor=updated)

    if decision.action == "start":
        if not decision.activity:
            return TransitionOutcome(kind="noop", anchor=current_anchor)
        if current_anchor is not None:
            # Same activity -> keep original started_at so elapsed timer never resets!
            if decision.activity == current_anchor.activity:
                updated = ActivityAnchor.from_dict(current_anchor.to_dict())
                if decision.detail:
                    updated.detail = decision.detail[:120]
                updated.updated_at = ts
                return TransitionOutcome(kind="updated", anchor=updated)

            # Trying to jump prematurely into next_stage or another activity while LOCKED
            if is_locked:
                return TransitionOutcome(
                    kind="blocked_fast_forward",
                    anchor=current_anchor,
                    reason=(
                        f"{current_anchor.activity} 刚开始 {format_elapsed_cn(current_anchor.elapsed_seconds(ts))}，"
                        f"拒绝快进到 {decision.activity}"
                    ),
                )

        new_anchor = ActivityAnchor.create(
            scope_key=scope_key,
            activity=decision.activity,
            detail=decision.detail or source_text[:80],
            started_at=ts,
            min_duration_sec=decision.min_minutes * 60,
            expected_duration_sec=decision.expected_minutes * 60,
            max_duration_sec=decision.max_minutes * 60,
            next_stage=decision.next_stage,
            source_text=source_text,
            extractor_source=decision.source,
            session_id=session_id,
        )
        return TransitionOutcome(kind="created", anchor=new_anchor)

    return TransitionOutcome(kind="noop", anchor=current_anchor)
