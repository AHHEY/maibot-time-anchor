"""Typed configuration models for local.time-anchor."""

from __future__ import annotations

from typing import Literal

from maibot_sdk import Field, PluginConfigBase


class PluginSectionConfig(PluginConfigBase):
    __ui_label__ = "基础设置"
    __ui_order__ = 10

    enabled: bool = Field(default=True, description="是否启用时间锚点插件")
    config_version: str = Field(default="1.0.0", description="配置文件版本号")
    debug: bool = Field(default=False, description="是否输出详细调试日志")


class ScopeSectionConfig(PluginConfigBase):
    __ui_label__ = "生效范围与共享粒度"
    __ui_order__ = 20

    chat_scope: Literal["private_only", "all", "group_only"] = Field(
        default="private_only",
        description="生效聊天范围：private_only（仅私聊）| all（私聊+群聊）| group_only（仅群聊）",
    )
    allowed_group_ids: list[str] = Field(
        default_factory=list,
        description="群聊白名单（群号列表）。chat_scope=private_only 时仍允许列表中的群；为 all/group_only 且留空时允许所有群",
    )
    anchor_scope: Literal["global", "per_session"] = Field(
        default="global",
        description="行为锚点共享粒度：global（全局共享麦麦同一条行为线）| per_session（每个会话独立记录）",
    )


class InjectionSectionConfig(PluginConfigBase):
    __ui_label__ = "注入与时间差提醒"
    __ui_order__ = 30

    inject_planner: bool = Field(
        default=True,
        description="向 Planner 末尾用户消息区注入实时时间锚点（不改写 System Prompt，保护前缀缓存）",
    )
    inject_replyer: bool = Field(
        default=True,
        description="向 Replyer 的 extra_prompt 追加精简时间锚点，防止生成回复时快进剧情",
    )
    inject_delta_without_anchor: bool = Field(
        default=True,
        description="即使当前没有进行中的行为锚点，也注入真实时间差（Δt）提醒",
    )
    short_interval_warn_seconds: int = Field(
        default=300,
        ge=30,
        le=3600,
        description="短间隔强提醒阈值（秒）：距上一条回复小于该时长时，强化禁止剧情快进约束",
    )


class ExtractionSectionConfig(PluginConfigBase):
    __ui_label__ = "行为锚点提取"
    __ui_order__ = 40

    extract_mode: Literal["hybrid", "rule", "off"] = Field(
        default="hybrid",
        description="提取模式：hybrid（本地预筛 + 异步 fast_model，失败降级规则）| rule（纯规则 0 Token）| off（只算时间差，不自动建锚点）",
    )
    llm_task_name: str = Field(
        default="fast_model",
        description="hybrid 模式调用的宿主模型任务槽位（默认 fast_model）",
    )
    llm_model_name: str = Field(
        default="",
        description="hybrid 模式指定具体模型名（留空则按任务槽位自动选择）",
    )
    llm_timeout_seconds: int = Field(
        default=25,
        ge=3,
        le=120,
        description="异步提取模型调用超时时间（秒）",
    )
    llm_max_tokens: int = Field(
        default=0,
        ge=0,
        le=16384,
        description="异步提取最大输出 Token 数（0 = 跟随宿主模型配置，推荐用于带思考链的推理模型）",
    )
    outbound_debounce_seconds: float = Field(
        default=4.0,
        ge=0.5,
        le=30.0,
        description="拆句聚合防抖窗口（秒）：同一轮连续拆成多条短句发出时合并提取",
    )
    min_text_length: int = Field(
        default=4,
        ge=1,
        le=50,
        description="参与行为锚点预筛的最短回复字符数",
    )
    custom_activities_json: str = Field(
        default="",
        description='可选自定义活动耗时 JSON，例如：{"画画": {"min": 20, "expected": 45, "max": 120, "next": ""}}',
    )


class TimeAnchorConfig(PluginConfigBase):
    plugin: PluginSectionConfig = Field(default_factory=PluginSectionConfig)
    scope: ScopeSectionConfig = Field(default_factory=ScopeSectionConfig)
    injection: InjectionSectionConfig = Field(default_factory=InjectionSectionConfig)
    extraction: ExtractionSectionConfig = Field(default_factory=ExtractionSectionConfig)
