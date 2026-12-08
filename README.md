# MaiBot 时间锚点插件（Time Anchor）

一个用于 **MaiBot 1.4.0+（Plugin SDK >= 2.20.0）** 的扩展插件，专门解决对话中分钟级“时间失真 / 剧情快进”问题。

> **典型痛点**：你问麦麦什么时候吃饭，她说“正在做饭”；1 分钟后你再问“现在呢”，模型顺着对话顺口变成“已经在吃饭了”；再过 1 分钟问“吃完了吗”，她又顺口答“刚吃完”。
> **时间锚点**通过维护真实时钟流逝（`Δt`）与正在进行的细粒度行为时间锁，在 Planner 与 Replyer 阶段向模型提供准确的时间现实约束，让行为推进贴近真实物理时间。

---

## 核心特性

- **真实时间差（Δt）感知**：精确记录用户入站与麦麦真实发出消息的时间戳，计算每轮对话距上次回复的真实流逝时间；短间隔追问自动附加防快进提醒。
- **细粒度行为锚点与四阶段状态机**：
  - `LOCKED`（硬锁期，未达最低合理耗时）：明确禁止说已完成或跳到下一阶段（如做饭刚过 1 分钟禁止跳到吃饭/吃完）。
  - `IN_PROGRESS`（进行中期，已过最低耗时、未到预计耗时）：默认仍在进行中，可描述中途进展。
  - `COMPLETABLE`（可完成期，达到预计耗时）：允许自然结束或进入下一阶段。
  - `EXPIRED`（超时过期）：超过最长耗时自动清理，不卡死后续状态。
- **0-Token 本地预筛 + 混合异步提取（`hybrid`）**：
  - 旁路监听 `send_service.after_send`（只采信平台确认 `sent=True` 的最终回复），带 4 秒拆句聚合防抖。
  - 日常闲聊在本地预筛直接放行（0 Token）；命中活动信号后异步调用 `fast_model` 精准判定，超时或失败自动降级到本地规则引擎。
  - 内置 14 类常见日常活动耗时（做饭、泡面、等外卖、吃饭、洗澡、洗头吹头、洗漱、出门在路上、午睡、打游戏、看剧看番、学习忙碌、运动散步、做家务），支持通过 `custom_activities_json` 扩展。
  - 内置否定/过去/计划句式防护（如“我没在做饭呢”“一会儿去做饭”不会误建锚点）与硬锁期防跳变拦截。
- **不破坏 KV Cache & 无缝多插件共存**：
  - Planner 注入仅追加到尾部 `UserMessageItem`（永不改写 `SystemMessageItem`），保护提示词前缀缓存命中率。
  - 自动跳过 `expression_selector` / `sub_agent` 等非主决策轮次。
  - Replyer 阶段在 `HookOrder.LATE` 幂等追加 `extra_prompt`，并完整保留原始 `kwargs` 全部键，可与 `private-humanizer`、`mai-life`、`maibot-body-emulator` 等插件安全共存。
- **持久化 & WebUI 集成**：
  - 状态原子落盘到 `data/plugins/local.time-anchor/state.json`，重启不丢失进行中的行为锚点。
  - 内置 WebUI 配置页运行态卡片（可查看与一键清除锚点）和主页卡片（`@HomeCard`）。

---

## 环境要求

- **MaiBot**：`>= 1.4.0`
- **maibot_plugin_sdk**：`>= 2.20.0`
- **额外依赖**：无（纯标准库 + `maibot_sdk`）

---

## 安装方式

1. 将本仓库下载或放入 MaiBot 实例的 `plugins/` 目录下（建议文件夹名为 `local_time-anchor`）：
   ```text
   <你的 MaiBot 实例目录>/plugins/local_time-anchor/
   ```
2. （可选）如需手动预置配置，可将 `config.toml.example` 复制为 `config.toml`；也可以直接启动，由 MaiBot 自动生成默认配置。
3. 重启 MaiBot，或在 WebUI 插件管理中重新加载插件即可生效。

---

## 聊天指令

| 指令 | 说明 |
| --- | --- |
| `/锚点`（或 `/时间锚点`、`/time_anchor`） | 查看当前会话时间差、行为锚点阶段与耗时进度 |
| `/锚点 清除` | 立即解除当前行为锚点 |
| `/锚点 设定 <活动名> [预计分钟数]` | 手动设定行为锚点，例如 `/锚点 设定 做饭 25`（默认 20 分钟） |

---

## 主要配置项

所有配置均可在 MaiBot WebUI 插件配置页中可视化修改（也可编辑 `config.toml`）：

### `[plugin]` 基础设置
| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `enabled` | `true` | 是否启用插件 |
| `config_version` | `"1.0.0"` | 配置版本号，请勿随意修改 |
| `debug` | `false` | 输出详细注入与提取调试日志 |

### `[scope]` 生效范围与共享粒度
| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `chat_scope` | `"private_only"` | 生效范围：`private_only`（仅私聊）/ `all`（私聊+群聊）/ `group_only`（仅群聊） |
| `allowed_group_ids` | `[]` | 群聊白名单（群号列表） |
| `anchor_scope` | `"global"` | 锚点共享粒度：`global`（跨会话共享同一行为线）/ `per_session`（按会话独立） |

### `[injection]` 注入与时间差提醒
| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `inject_planner` | `true` | 向 Planner 尾部快变区注入时间锚点 |
| `inject_replyer` | `true` | 向 Replyer `extra_prompt` 追加精简时间约束 |
| `inject_delta_without_anchor` | `true` | 无进行中行为锚点时也注入真实时间差（Δt） |
| `short_interval_warn_seconds` | `300` | 短间隔强提醒阈值（秒） |

### `[extraction]` 行为锚点提取
| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `extract_mode` | `"hybrid"` | `hybrid`（本地预筛 + 异步 `fast_model`，失败降级规则）/ `rule`（纯规则 0 Token）/ `off`（仅时间差） |
| `llm_task_name` | `"fast_model"` | `hybrid` 模式使用的宿主模型任务槽位 |
| `llm_model_name` | `""` | 指定模型名（留空按任务槽位自动选择） |
| `llm_timeout_seconds` | `25` | 异步提取超时时间（秒） |
| `llm_max_tokens` | `0` | 异步提取最大输出 Token 数（`0` 表示跟随宿主模型配置，兼容带思考链的推理模型） |
| `outbound_debounce_seconds` | `4.0` | 拆句合并防抖窗口（秒） |
| `min_text_length` | `4` | 参与预筛的最短回复字数 |
| `custom_activities_json` | `""` | 自定义活动耗时覆盖 JSON，例如 `{"画画": {"min": 20, "expected": 45, "max": 120, "next": ""}}` |

---

## 目录结构

```text
.
├── _manifest.json          # MaiBot Manifest v2 插件清单
├── plugin.py               # 插件主入口、Hook、指令、WebUI 卡片与组件
├── config.toml.example     # 默认配置示例
├── time_anchor/
│   ├── config.py           # 强类型配置模型（PluginConfigBase）
│   ├── models.py           # 状态模型与四阶段时间锁计算
│   ├── store.py            # 异步并发安全 + 原子落盘存储
│   ├── extractor.py        # 本地预筛、规则提取、异步 LLM 提取与防跳变守卫
│   ├── prompts.py          # Planner / Replyer 提示词模板与状态报告
│   └── injection.py        # 保护前缀缓存与多插件兼容的注入工具
└── tests/
    └── test_time_anchor.py # Manifest 校验、真实 PluginLoader 加载与全链路单测
```

---

## 运行测试

在 MaiBot 运行环境的 Python 下执行：

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

---

## License

[MIT](./LICENSE)
