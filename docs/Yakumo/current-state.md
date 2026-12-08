# Yakumo Current State

> 本页保留实施时间线供追溯；“当前交付补充”和模块文档说明当前状态，其余带日期的实施记录描述各自更新时点。
> 当前模块边界以 [架构入口](README.md)、本页当前交付补充及 [模块文档](modules/README.md) 为准。2026-10-31 架构同步页只记录该日期的历史状态。

## 2026-10-31 架构同步历史快照

以下内容描述 2026-10-31 时点的源码状态，不应作为当前实现说明。

最近一轮结构收口已经落地：

- Runtime 通过 `PersonaContextSeed` 为普通 Interaction、主动 Policy 和主动 Expression 提供共享的静态人格快照；Prompt collector 负责把领域人格槽投影为 `ContextSlot`，调用方不再各自拼装人格上下文。
- Persona Expression 的数据类型、schema、输出 contract、语义校验、结果 codec 和流式协议已从 `expression_agent.py` 拆出。Agent 负责生命周期、Provider 和输出编排；协议模块负责可复用的纯结构逻辑。
- JSON 基础解析和完整记录恢复位于中性 JSON/Prompt 边界；`structured_json.py` 只保留兼容导出。流式 Persona 解析保持单行单次严格解码和既有恢复边界。
- Tencent SILK 的标准头、`0x02`/`0x03` 前缀识别和剥离已由共享音频签名模块统一，Media、MiMo 和转换器复用同一协议判断。

这批结构改造没有增加 Provider 调用或跨回合 Prompt 快照。真实 Provider、平台、TTS 和 Live2D 行为仍需在重启后的运行环境中单独验收。

## 2026-11-12 AG99 与 AG99live 版本关联

当前代码基线的版本信息分别以两个源码仓库为准：

| 组件 | 当前基线 | 唯一来源 |
|---|---|---|
| AG99 主应用 | `4.29.0-beta.1` | `pyproject.toml` |
| AG99live 产品 | `1.0.0` | AG99live 根目录 `VERSION` |
| AG99live Adapter | `1.0.0` | AG99live `astrbot_plugin_ag99live_adapter/metadata.yaml` |
| WebSocket 封套 | `v2` | AG99live `protocol/schema_manifest.json` |
| 完整输出段 | `output.segment.v6` | 同上 |
| 动作意图 | `engine.motion_intent.v4` | 同上 |
| 参数计划 | `engine.parameter_plan.v3` | 同上 |

AG99live 的 TypeScript 桌面运行时负责持续开发和表现迭代，C++ 运行时负责冻结大版本后的高性能稳定实现。AG99 仓库只记录产品边界和配套版本关系；Adapter 源码仍以 [AG99live 源码仓库](https://github.com/murphys7017/AG99live) 为准，`data/plugins/astrbot_plugin_ag99live_adapter` 只是部署副本。

这组版本信息只表示代码和协议基线，不代表 AG99、TTS、Electron、Live2D、Spout 或真实设备联合验收已经完成。

## Dashboard HTTP 服务

当前 Dashboard 入口使用 FastAPI，并由 Hypercorn 提供 ASGI 服务。路由装配位于 `astrbot/dashboard/api/`，业务服务位于 `astrbot/dashboard/services/`，复用既有 Core、Manager、数据库和插件生命周期。`asgi_runtime.py` 保留有界的 Quart 插件请求/响应兼容适配，它不代表主 Dashboard 仍运行在 Quart。

FastAPI 改造已进入当前 `master` 源码，提交 `24bd14cf2` 完成 Dashboard 与插件页面迁移收口。隔离 HTTP/WS 冒烟和部分边界测试已有记录，配置 Provider、SSE 完整载荷、浏览器操作及实际平台回调仍需目标环境验收。本轮只核对源码和文档，没有检查运行中的服务或部署副本。

## 2026-12-08 当前交付补充

- Core 正在路由处理用户明确要求查询、执行或等待结果的请求时，即时 Persona 使用简短自然的处理中确认，不提前给答案或声称任务完成。Core 结果返回后，Persona 根据本轮已发送的 `immediate_reply` 区分纯处理中确认与已有部分结论，避免机械重复，并补充尚未表达的结果事实。普通聊天和无需外部处理的直接问题仍正常回答。
- Persona JSONL 分段流要求每个 segment 至少有非空文本。解析器延迟发布 `segment_start`，直到收到非空白 speech，并丢弃只有空白文本的 segment；其动作也不会单独形成流式 segment。该约束只适用于此分段流协议，不改变其他输出路径的 Canonical Result 或 OLV 纯动作能力。
- `RuntimeObservationSensorHandle.submit(cancel_on_user_input=True)` 可让事实在同一 Personal Runtime 收到真实用户输入时撤回。撤回覆盖 Inbox 中的待处理事实和正在评估的 batch；未启用此选项的事实不受影响。桌面变化与返回电脑事实均启用该选项。
- OLV 动作更新现在使用连续递增的 `motion_revision` 与固定 `segment_start` 锚点。Adapter 发布累计动作前缀；桌面校验修订顺序和锚点，并沿原动作运行只追加保留已执行前缀的新点。该协议不支持任意替换或多锚点融合，真实 Provider 与 Live2D 验收仍待完成。

## 2026-10-12 当前交付基线

本节是 2026-10-12 形成的历史快照；其中涉及当时 HEAD 的描述保留用于追溯，当前版本关系以上方 2026-11-12 基线和各仓库源码为准。

- Persona Expression 的默认表达传输是 JSON 文本加 Prompt-only 约束；严格 `persona_expression` Tool Call 是显式配置选项。当前事件有已注册且适用的 Persona Effect 时，才额外注册独立的 `persona_effect_batch` Tool Call；它只承载 `effect_calls`，不属于表达字段，也不进入业务工具执行器。无适用 effect 时不向模型提供该工具，内部聚合结果仍保留空数组。
- JSON、语义 XML 和语义 Markdown 都解析为同一 Canonical Persona 结果。Provider 页面可对编辑后的结构执行最多 10 次稳定性诊断；结果只供用户判断，不持久化、不自动改生产配置，也不证明 effect 双通道或真实平台链路已经通过。
- Canonical 结果包含 Personal 回复选择 `turn_action`、分段 `segments` 和内部聚合的 `effect_calls`。每段含 `speech`、简单动作词数组 `actions` 和 Plutchik 八维 `tendency`；情绪值为 `0..10` 整数。文本平台按顺序拼接 `segments[].speech`，TTS 保留原始分段逐段合成，并携带 `parent_message_id`、`persona_result_id`、`persona_segment_index`、`persona_segment_count`、`message_id` 与 `tts_request_id` 等关联信息。
- TTS 厂商标签仍需由适配器在生成 Prompt 中注入并在 TTS 边界按厂商规则清理；Core 没有通用 `speech_cues` 平行字段，也不会从 `tendency` 推断标签。
- Dashboard 改密流程在登录成功后先保存新会话和 `change_pwd_hint`，再直接进入 `/auth/setup`；Setup 页面在已有有效会话且仍待改密时不会因暂时的 setup-status 不一致而退回登录。迟到的旧 token 401 也不会清理已经建立的新会话。该路径已完成前端类型检查、生产构建、产物同步和差异校验；真实账号浏览器端到端验收仍待执行。

## 现行执行器与 Prompt 边界

Core 已有 Native 与 Codex CLI 执行器注册和配置选择、`ExecutorRun` 中立契约、
外部执行器运行协调与结果桥。Codex CLI 的最终文本经 Personal 输出；Native 的可见输出
仍保留专用路径，外部增量输出和资产尚不直接交付。Persona fallback 可按候选 Provider
重新编译已投影的 Prompt 树，但不会重采事实或重跑插件 Hook。下方旧快照中关于“没有
executor factory / `ExecutorRun` / 结果桥”的表述均已过期。

## 2026-09-21 Core 内部可替换执行器状态

当前已经完成的是 D5-A/D5-B：`CoreExecutionPort` 显式注入 Native Body，普通 Interaction 和
主动任务均不再让 Native adapter 通过 Event 反查 `CoreExecutionHead`。这解决的是控制端口的
归属问题，不等于已经有可配置的 executor 选择、通用运行协调、通用结果桥或第二个生产 Body。

当前执行边界以本文件的现行状态说明、`target-state.md` 和相关模块文档为准。`architecture-sync-2026-10-31.md` 仅保留历史快照。
关键约束如下：

- `ProviderRequest` 仍是 Native Provider 的目标请求，不能成为任意执行器的公共输入；
- 执行器返回 executor-neutral 的结果材料，只有共享结果桥可转换为 MessageChain/平台输出；
- Personal 保持统一对外表达，Core Head 保持唯一终态，Output Controller 保持可见输出和历史 owner；
- R7 前的 Scripted Body 只证明 Head 控制协议，不能表述为生产执行链可替换；
- D6 的 OLV/Cron/Live 验收仍待真实运行，当前仅可称“Native 内部控制边界已收口”。

## 2026-09-20 跨组件一致性收口

跨组件整改 B1 至 B7 已完成源码实施与离线验证：

- 可见消息回执分别记录物理投递、逻辑完成通知与最终状态，部分发送、完成通知失败和
  取消未知状态不再被压成同一个布尔成功。
- 模型表达、插件 Persona 和主动表达共享发送前检查；策略抑制不会继续写 artifact、
  投递成功或 `_has_send_oper`。
- 普通与主动 Core 共用请求准备生命周期；主动 Core 的总 deadline 来自目标会话配置，
  不读取所有配置，也不建立第二个预算 owner。
- Core Head 只保留真实业务控制入口：激活 Executor、补充输入和取消。通用
  `dispatch_command`、命令回执与命令 mailbox 已删除；Event mailbox/journal 仍用于
  执行事实观察。
- Dashboard 插件能力清单按配置文件解析，配置切换不会被迟到请求覆盖；配置视图明确
  标记 session permission 与 applicability 尚未评估。该批前端资源需要重新部署。
- Live 模式普通成功只在公共收尾提交一次历史；Interaction Core 仍只保存 Ledger
  执行证据，取消和失败继续使用独立出口。

离线检查已覆盖相关 Core/Interaction/主动任务用例、Ruff、compileall、Dashboard
typecheck 与生产构建。真实 OLV 普通/工具/follow-up/取消、Cron 成功/失败、双配置页面
和 Live 成功/取消尚未执行，因此当前仍不能宣布完整 Core 生命周期 owner 或可替换
Executor Body 已完成。

## 2026-09-19 收口进展

已完成第一项 owner 迁移切片：`InteractionTurnState` 与 `CoreExecutionSpec` 的主写入
事实已从 `event.extra` 移到 `AstrMessageEvent` 的 typed storage / turn state。旧 extra
键仍作为兼容投影保留，分支事件会隔离 typed state；插件输出事务状态也已迁入同一
turn owner。该切片通过 80 项针对性测试、compileall 和 diff check。

这只是 `event.extra` 收口的第一批，ProviderRequest、输出生命周期和插件专属状态仍未
完成迁移；项目仍未达到可替换 Executor Body 的闸门。

## 2026-09-19 ProviderRequest 边界盘点

已完成 `event.extra` 第一轮事实盘点，确认 `provider_request` 不是单一状态字段，而是
三种不同语义的临时汇合点：Main Agent 的规范请求、Agent lifecycle Hook 的临时暴露
请求，以及插件 `yield ProviderRequest` 的 Core 交接请求。当前不直接把可变
`ProviderRequest` 放入 `InteractionTurnState`，避免 Persona/Core 并发请求互相覆盖。
详细清单见 `docs/Yakumo/dev/event-extra-owner-inventory.md`。

下一步应先建立 `ProviderRequestBuilder` 的显式输入边界，再分别收口 lifecycle overlay
和 PluginJob 交接，最后才迁移 Prompt/Output/ProcessStage 的兼容读取。

输出边界也已完成第一轮只读盘点：`InteractionOutputController` 可作为逻辑输出 owner，
但物理投递完成、Plugin Artifact、Delayed Delivery 和 Turn Delivery 仍分别持有局部状态。
在建立 `OutputIntent -> PhysicalDelivery -> DeliveryReceipt` 身份关系前，不进行类合并或
删除旧发送拦截。清单见 `docs/Yakumo/dev/output-runtime-owner-inventory.md`。

Core 工具阶段观察的任务/state 已迁入 `InteractionTurnState`，旧 extra 仅保留兼容投影；
这不等于 Output Runtime 已完成，物理组件完成和 artifact receipt 仍待收口。

插件输出的模式、种类和 effect 调用元数据也已迁入 `InteractionTurnState`，旧 extra
仅作为兼容投影；Output Runtime 的物理投递身份仍未统一。

当前逻辑消息的物理投递结果已记录为 turn-owned delivery receipt，明确区分 delivered、
partial 和 failed，并写入 Interaction trace。Artifact、Delayed Delivery 和最终 turn
完成仍需继续接入同一身份关系。

## 2026-09-19 全局架构收口基线

全局复核确认项目当前进入“前置主链收口”阶段，而不是继续横向增加功能的阶段。
Personal、Core Head、Prompt、Capability、Output 和插件运行时的局部边界已经形成，
但旧路径、兼容投影和双轨运行时仍然同时存在。

当前工作优先级：

1. 固定 `InteractionTurnState`、Output Runtime、`CoreExecutionHead` 和
   `CapabilitySnapshot` 的唯一内部写入 owner；
2. 清点 `event.extra`，逐步改为单向兼容投影；
3. 完成输出生命周期和两条插件运行路径的真实验收；
4. 收窄 `astr_main_agent.py` 与 Prompt/Capability/ProviderRequest 的转换边界；
5. 统一 Cron/主动任务与普通 Interaction 的可见输出、TTS、历史和完成回执；
6. 满足以上条件后再继续 Executor Body 解耦。

因此当前不能将项目描述为“Core Head 已完成”或“Executor 已可替换”。准确表述是：
Native Core 已有进程内的执行事实、命令、事件、取消和终态基础；完整 Core owner、
统一执行器回流和第二个真实 Executor Body 仍未完成。

## 2026-09-19 定时任务与投递收尾

- 已确认的一次真实失败发生在 `02:41:32`：Personal 对“三分钟后提醒”选择了
  `reply`，没有委派 Core。口头承诺不代表已创建任务。本轮明确了此类请求的
  `delegate` 指令，但不声称 Prompt 能保证模型永不误判。
- Prompt 配置优先读取当轮快照，文件提取统一读取 `provider_settings.file_extract`。
  普通 Core 与主动 Core 共用配置投影；定时/后台触发会冻结目标会话配置和插件准入，
  不再仅靠少数显式参数与构建器默认值决定权限。
- 发送返回失败、物理链部分失败不再被当作完整投递。主动 Core 无法构建、被中止、
  没有最终响应或返回错误响应，会进入失败结算。
- 一次性任务成功后仍删除；失败、取消或有目标但未确认投递时，保留记录并停用。
  `completed_without_delivery` 表示运行结束但没有目标会话投递确认，不等于成功提醒，
  也不强制原本允许静默的后台任务发送消息。`missed` 表示错过调度宽限期；
  已过期的一次性计划恢复时明确失败，不自动补跑或重试副作用。
- 投递确认只代表现有输出链报告成功，不证明客户端已经播放语音。
  Cron API 现在保留 `status`，并返回 `delivery_status`、`revision`、
  `last_execution_id`；任务页分别展示执行结果与投递结果，启停开关仍只控制计划。
- 主动 Core 的内部摘要不再写入可见对话，旧 `history_saver.py` 已删除。
  已建立会话的主动执行成功、失败和取消事实复用 `CoreExecutionLedger`，
  Personal 输出仍由统一输出链提交。不是新增一套任务历史或替换 Executor。
- 每次修改计划递增 `revision`，新版本的最近执行展示重置；旧执行保留自己的记录，
  不能覆盖、删除或停用新版本。普通 basic 调度记录在执行日志中，主动 Core 记录在 Ledger。
  同一版本不并发执行；不同版本已在运行的工作不因此被强制取消或自动重试。
  APScheduler 的条目 ID 同样包含计划版本，旧执行不会占用新版的并发名额。
  错过宽限期和并发上限拒绝事件按原始版本记录；若同版任务仍在执行，
  只记录拒绝诊断，不覆盖当前执行结果；过时版本事件不改变新版计划。
- Cron 关闭时停止接收执行，取消并等待自动/手动执行的收尾落库；15 秒内未完成则明确报错，
  不伪装成已关闭并继续拆除依赖。现有数据库在启动时补齐三个新增列。
- 相关批次测试通过；另用真实 APScheduler 与临时 SQLite 验证了一次性任务成功清理、
  失败保留、重新安排后的旧执行隔离、取消收尾和历史隔离；数据库升级冒烟通过。
  前端类型检查、生产构建及模拟数据页面检查通过。尚未重启服务或做新一轮 OLV 验收；
  没有修改 AG99live 或配置文件，前端需要部署本次新构建。

## 2026-09-19 诊断与配置路由切片

- UMO 配置路由按精确段数量、固定字符数量排序，同级保留配置插入顺序。
  字符集合通配符（如 `[abc]`）不计为固定字符；这会改变重叠路由的配置选择，
  不改变 Bot 绑定机制，也不要求所有配置文件同时开启权限。
- `TurnAdmissionSnapshot` 仅记录准入时的轮次、UMO、配置 ID、当时已解析的 Persona
  以及配置/插件快照是否存在，不是新增授权裁决点，不包含完整历史或能力快照。
  Persona 后续解析通过独立的 `interaction.persona_identity` 日志关联同一 `turn_id`，
  不替换准入快照。
- Core 联网诊断仅比较既有任务判定与已挂载的已识别搜索工具，排除仅网页提取工具。
  它不校验凭据、连接或自定义工具/Provider 原生搜索，不阻断执行，也不修改 Prompt。
- 本切片不代表定时提醒、语音投递或端到端去重已验收。后续先收敛组件事实来源和
  任务失败回传，再验证创建任务、触发、Personal 表达、TTS 与投递回执的完整链路。

2026-09-13 整改进度：第一阶段 Turn state 收敛已完成，Interaction turn 的完整运行配置也在
准入时深拷贝为独立快照并由 TurnState 统一提供。兼容 extra、Event 方法拦截和旧串行插件路径
保留；Prompt/Core 主链路已统一通过 typed helper 读取 TurnState，Core 构建配置、Core Provider
选择及网页搜索工具运行时也会投影当轮快照。Core 内部解耦已进入 Phase 9：
`CoreCommand`、`CoreEvent`、`CoreExecutionHead`、`CoreExecutionSession` 与
`CoreExecutionLifecycle` 已为 Native 执行建立进程内的事件排序、取消和终态事实边界；当前
Head 仍是同步入口包装，不包含统一内部队列和可替换 Executor Body。Output Runtime 公共契约、Agent 拆分、配置版本/来源可观测性
及真实平台并行插件验收仍待后续处理。

当前仓库更接近单体式运行时。`main.py` 负责运行环境准备、WebUI 检查和启动入口，真正的系统装配发生在 `astrbot/core/initial_loader.py` 和 `astrbot/core/core_lifecycle.py`。

## 启动链路

1. `main.py`
2. `astrbot/core/initial_loader.py`
3. `astrbot/core/core_lifecycle.py`
4. 初始化配置、数据库、Persona、Provider、平台适配器、知识库、Cron、SubAgent、PluginManager、Pipeline、Dashboard

## 当前主要模块

### 1. 运行时总装配

- `astrbot/core/core_lifecycle.py`
- `astrbot/core/initial_loader.py`

职责：

- 初始化基础组件
- 组装上下文
- 启动平台适配器
- 启动事件总线和流水线
- 启动 Dashboard

问题：

- 生命周期层掌握过多具体实现
- 运行时边界偏弱，后续拆服务时会牵一发而动全身

### 2. Agent 主体

- `astrbot/core/astr_main_agent.py`
- `astrbot/core/astr_agent_context.py`
- `astrbot/core/astr_agent_tool_exec.py`
- `astrbot/core/agent_lifecycle.py`
- `astrbot/core/astr_agent_hooks.py`（仅兼容旧外部导入）
- `astrbot/core/agent/*`
- `astrbot/core/prompt/*`

职责：

- 选择模型提供商
- 构造 `ProviderRequest`
- 注入人格、技能、知识库、工具、子代理委派工具
- 运行 tool loop
- 处理 sandbox/local runtime
- 处理主 Agent 输出
- 新的 prompt collect 层开始承担结构化上下文收集

问题：

- `astr_main_agent.py` 职责过载
- Agent 层直接感知 plugin context、persona、knowledge base、skills、cron、sandbox
- Agent 内核和 AstrBot 业务实现没有明确隔离
- `prompt` 模块已经形成唯一的 collect/build/target projection/render profile/layout/prompt tree/provider render/apply 主链路。主 Agent 只准备运行能力和事实，不再另行拼接模型可见 Prompt；目标投影是确定性代码策略，不使用 LLM Selector。
- builtin 群聊上下文只通过动态 prompt extension collector 提供结构化 `conversation.group_recent`；滚动记录不会因一次渲染被消费，该层只提供群聊上下文材料，不接管 Yakumo memory。
- `PromptRenderEngine` 先强制过滤 `llm_exposure="never"`，对显式目标再执行 target projection，然后应用 `PromptRenderProfile`。`PromptLayoutInterface.render_group(...)` 是 Builder 依赖的唯一 group 落位接口；`DefaultPromptLayout` 当前仍在内部委托 `BasePromptRenderer` 的既有落位实现，但动态方法契约已经移除。Provider renderer 只按 `prompt_renderer_family` 编译已完成的树。
- prompt 输出约束已收口为 `OutputContract -> CompiledOutputContract -> ProviderRequest -> provider` 链路。Persona 表达默认使用 JSON 文本和 Prompt-only 约束，解析后按 Canonical Schema 校验；XML、Markdown 与原生 JSON 约束可按配置选择，严格 `persona_expression` tool call 仅在显式选择时使用。Provider 页的 10 次格式诊断用于观察模型稳定性，不自动修改生产设置，也不验证 effect tool call。每个结果包含 `turn_action` 和分段表达，segment 含 `speech`、`actions` 及 Plutchik 八维 `tendency`。当前事件有已注册且适用的 Persona Effect 时，同一模型响应还要求独立 `persona_effect_batch` tool call 返回 `effect_calls`；无适用 effect 时省略该工具。Core 校验后聚合为 Persona 结果。Contributor 可从只读 `InteractionResultView` 读取聚合字段并按插件需求构造输出，Core 不会自动将动作或情绪字段投递到平台。
- 当前图片输入遵循固定策略：主对话 provider 声明支持 image 时直接传图；不支持时仅使用已配置且可用的图片转述 provider；未配置或不可用时跳过图片输入，不自动切换到图像能力 fallback provider。
- runner 层 LLM 压缩已改为按对话轮次与 token 比例保留最近上下文，压缩请求会按压缩模型的 modalities 清洗多模态/工具内容；这是最终 request/messages 层优化，不参与 `astrbot/core/memory/*` 的记忆生成或召回。
- prompt collector 默认保持 required/fail-fast；只有显式 optional collector 才会局部失败并记录 `collector_failures`。当前 `MemoryCollector` 为 optional，long-term embedding/检索失败只清空长期召回，仍保留本地 Topic、ShortTerm、Experience 与 PersonaState。
- Persona target 会过滤 Core 执行能力及 `extension.capability`，但仍保留目标明确的会话扩展和表达所需事实；Core target 继续接收稳定 capability contract。
- 当前 Prompt 剩余问题集中在默认 Layout 实现的物理迁移、Provider renderer 与输出契约能力、Prompt tool schema 与实际 `func_tool` 双轨、DeepSeek 首轮 Marker、ContextPack 可变表面和 Context Catalog 契约。Interaction 的跨阶段 enrichment 已统一经 `PromptContextBuilder(base=...)` 生成版本化派生快照。当前边界见 `modules/prompt.md`。

### 2.5 Interaction Middleware

- `astrbot/core/interaction/*`
- `astrbot/core/voice/*`
- `astrbot/core/memory/postprocessor.py`
- `astrbot/core/postprocess/*`

职责：

- 在官方 EventBus / Pipeline 完成过滤、权限与插件处理后、核心 Agent 开始前维护 interaction turn state
- 处理入站媒体与 STT，由 Prompt 层先统一采集 canonical base facts，再单次收集普通插件 enrichment；Personal、Persona 和 Core 只读取各自层级与目标投影
- 在 interaction turn 中接管 `event.send(...)` / `event.send_streaming(...)` 的语义输出
- 统一 visible-reply persona layer、result contributor、TTS、t2i、stream observation、stream interjection、utterance ledger 与 finalized turn material
- 将 turn completion 收口为：middleware 产出 finalized material，先按 `turn_id` 同步幂等提交规范 Conversation，再标记 completed 并调度 postprocess；Memory Service 在 `AFTER_TURN_COMPLETED` 阶段异步消费 finalized material。Core 工具调用、结果和错误不写入可见 Conversation，而是进入独立 Core Execution Ledger
- 对普通 core 非 interaction 事件保留原 pipeline STT/TTS 兼容路径

当前已完成：

- `InteractionTurnState`、`InteractionUtterance`、`InteractionStreamState` 已成为主状态模型；Core delegation 也由 Turn State 保存，不再通过平行 event extra 协调。
- prompt / result / stream 插件扩展点已收口到只读阶段视图；通用 lifecycle observer 可读取
  `received` / `routing` / `delegated` / `speaking` / `completed` / `failed` / `cancelled`
  状态，`thinking` / `tool_running` 已作为后续执行器可上报的通用协议状态预留
- turn completion 已具有 `active` / `completed` / `failed` / `cancelled` 显式状态；
  visible output snapshot 复用 utterance 的 `message_id` / `delivered_message_ids`
- 普通主链由 Personal Runtime 持有 admission、session lease 和 turn task scope；middleware 负责本轮编排。Personal 结构化回复只选择 `reply / silent`，其中 `silent` 只在允许静默的群聊候选上开放；Core Router 独立决定是否进入 Core
- interaction outbound phase 已迁入 `InteractionOutputController`
- `InteractionEventOutputAdapter` 已接管官方 `event.send*` / visible-completion 的私有
  `MethodType` 兼容拦截；Middleware 只负责 attach Interaction context。该 adapter 尚未替代
  官方 Event API，`_interaction_original_*` 仍是平台兼容投影。
- Core final 的 Persona 表达、Persona 失败后的 raw Core 回退和最终投递现在由
  `InteractionOutputController` 作为同一输出事务处理，不再经由 Middleware 的
  `core_reply_handler` callback 回跳。每个可见输出段向 trace 写入不含正文的
  `interaction_output_segment` 记录，关联 turn、origin、逻辑段、平台消息 ID 与终态。
- `InteractionOutputController` 已接入 `complete_visible_message(message_id)`；需要原子段的 Adapter 可立即发布该逻辑消息。
  该回调的契约要求全部物理 `MessageChain` 已发送成功，`complete_visible_turn()` 仍只关闭整轮可见输出。
  部分物理发送不能被当作逻辑消息完成。
- Cron 与非 Interaction 的后台任务结果现在共用 `run_proactive_agent_turn`：统一创建
  `CronMessageEvent`、恢复会话历史、挂载可选 `send_message_to_user`、构建 Core 和运行
  runner；调用方仍各自保留业务 Prompt、权限、是否需要直接投递和 summary 持久化规则。
  这只收敛无普通平台 Event 的 Core 生命周期，尚未把主动输出迁入 Interaction Persona/Output
  事务。
- 已准入的 Interaction turn 中，`InteractionOutputController` 只读取 admission 时写入 Event 的
  `_astrbot_config` 快照，不再为当前输出重新合并插件的动态配置；非 Interaction 兼容路径保留动态读取。
- 响应安全与旧 `OnDecoratingResultEvent` 已收口到共享 `PreOutputProcessor`；
  普通 Pipeline 与 Interaction Core final 复用同一个安全评估器和装饰钩子实现，后者不再
  通过 `event.extra` 保存绑定回调
- `OnAfterMessageSentEvent`、visible completion 和 after-send postprocess 已收口到共享
  `TurnDeliveryCoordinator`；`RespondStage` 与 `InteractionOutputController` 仅保留各自的发送/兼容外观
- core 旧流程与 middleware 新流程共享 voice service
- interaction 内部主链路开发期 fail-fast，不依赖 fallback 证明正确性
- **新增** `output_modes.py`：定义 `PluginOutputMode`、`OutputOrigin`、`temporary_output_origin` 等输出身份模型
- **新增** `persona_runtime.py`：`InteractionPersonaRuntime`，Persona Runtime 种子代码
- 所有用户可见自然语言已经收口到统一的 visible-reply persona 入口：
  `first_response`、插件 persona 输出、core final reply、stream interjection 不再各自维护独立文案生成器
- “快速拟人回复”只是统一 Persona Runtime 在 Core 完成前的一次表达，不是独立拟人组件；
  Output Runtime 只消费其结果并负责 TTS、文本或流式输出物化
- Core 只保存和转发通用 `effect_calls`；Motion、Live2D 等具体 effect 的解释与执行由插件负责，
  不属于 interaction 主流程的领域知识
- Persona effect 注册支持同步 `event_filter`；Persona 只把当前事件适用的 effect 编译进输出契约。无事件参数的注册表查询仅用于管理和诊断，不代表该 effect 对所有平台都可用
- **新增** `emit_output()` / `send_direct()` / `send_persona()`：`AstrMessageEvent` 上的最终插件输出 helper；`emit_progress()` / `send_progress()` 发送可见进度但不完成 turn，供随后 yield `ProviderRequest` 的插件使用。
- 显式 `persona` 模式的插件流式输出会缓冲为一个完整语义文本，再经一次 Persona 表达发送；不会先透传原始流再追加改写回复。旧串行路径的 `direct` 流保持实时输出兼容；Phase 5B 并行 branch 暂按计划把完整 direct stream 收集为一个 artifact，不承诺逐 chunk 实时透传。
- 插件 Handler `yield ProviderRequest` 时，ProcessStage 委托同一 turn 执行 Core；Core 返回后继续恢复插件生成器的 post-yield 逻辑和剩余 Handler，随后结束 delegated turn，不再重复进入默认 Core 路径。
- Phase 5B 的并行插件运行时开关 `parallel_plugin_runtime_enabled` 默认关闭；
  `plugin_parallel_window_seconds` 默认 3 秒。新路径已接入 ProcessStage：Handler Filter discovery 与
  Handler body 分别记录耗时，PluginHandlerExecutor 统一零到多次 ProviderRequest、post-yield 和
  后续 Handler；branch-local event 隔离 result、stop、发送产物和临时媒体，并递归快照 extras
  中的普通可变容器而不复制 Context、Provider、锁等活对象；
  PluginExecutionRuntime 持有 Gate/Job、module lease、reload draining、delivery ledger 和后台
  completion。InteractionTurnCoordinator 从同一 `t0` 创建 Personal、Runtime-owned Plugin
  Job 和绝对窗口 watcher，并用显式 rendezvous 把窗口内 ProviderRequest 交回 T1 Core owner。
  ProcessStage 依据 `plugin_resolved_at` 与 Core Router 的完成状态推进统一 Core Gate；EXPIRED Job 不被 T1
  取消，迟到 ProviderRequest 不执行，只关闭产生该请求的 Handler invocation，后续已激活 Handler
  继续按官方顺序执行。第一条 HANDLED final 立即冻结并交付 T1 快照，后续 Handler final 在 T1
  settled 后走低优先级 T2；STOPPED 立即阻止 Personal/Core，但不冻结空快照，未赶上 T1 收口的
  官方 Handler final 也进入 T2。非空纯文本 semantic T2 经无工具 Personal Expression，direct/media
  以及带媒体或其他非纯文本组件的 semantic 原样发送；合并产物保留 MessageChain 的
  `type/markdown/t2i` 标志，确保平台渲染和跨路径指纹一致；
  两者固定父 conversation、携带 delayed metadata 并写 assistant-only 历史；没有可固定父对话时
  只发送而不新建历史 conversation。裸 FAILED 作为插件运行时故障 fail-open 到 Personal，
  不取得 T1 接管权。direct/media T1 与 T2 共用 assistant artifact serializer。开关仍保持 false，
  T1/T2 已通过完整 MessageChain 指纹抑制可证明相同的纯媒体输出；当前等待真实私聊和目标群日志
  验收。reload、update、uninstall 和 disable 会先等待活跃 Plugin Job lease，最长 15 秒；超时会记录
  module path、活跃 lease/Job 与最长 Job 年龄，撤销 draining 并中止本次管理操作，保留旧插件与后台
  Job 原样运行，只有 drain 成功后才终止或解绑插件；
  draining 窗口内的新消息跳过整条 Official Plugin Job，以 PASSED 继续 Personal/Core，
  不回退旧 Handler 路径，也不会让整轮消息失败；
  开关开启时空 Handler 与有 Handler 的合格 turn 均由唯一 Coordinator 管理，空 Handler 直接
  PASSED 且不创建 Plugin Job；关闭并行开关时旧串行消息行为保持不变，开启但 Coordinator 或
  delivery 依赖缺失时显式失败而不静默切回旧 owner。代码侧诊断已按同一
  `turn_id/plugin_job_id` 输出 `control_resolved`、`t1_settled`、`plugin_completed` 三阶段快照，
  并分别记录 Handler invocation、T2 reservation/delivery/history 和 Runtime 后台 Job 聚合状态；
  Personal `emitted_at` 只在平台发送成功后写入。
- ProcessStage 在插件 Handler 前取得 Personal Runtime lease；Personal、base Context Material、plugin enrichment 和 Stream Observation task 由 `TurnExecutionScope` 持有，lease 释放前统一完成或取消。
- 每个 Personal Runtime turn 在 reservation 时创建一个 `TurnDeadlineBudget`，默认总预算为
  `interaction_middleware.turn_timeout=120` 秒。Runtime binding、follow-up、session queue、
  Router、Persona、Core、Provider fallback、工具循环、Runtime Observation 和
  completion feedback 只消费同一个单调递减预算；阶段上限只能缩短当前阶段。总时限取消会
  取消并等待正在运行的工具结果 task，超时后跳过非关键 completion feedback 并释放 session
  锁。稳定诊断 reason 为 `turn_deadline_exhausted`，最终日志包含各 stage 的分配、耗时和
  `turn_limited`；未被消费的旧 Agent follow-up 会在新 turn 超时前撤回，未被最终输出认领时，
  错误文案仍通过 Output Controller 交付且不再调用模型。严格 Persona 输出契约会在请求前筛除
  无法提供 `protocol_tool_call` 的主、后备 Provider；若没有兼容候选，明确报配置错误而不发送
  一次必然失败的模型请求。
- `PersonalSessionRuntime` 不再在 turn 结束后立即删除。它现在持有进程内 `PersonalState`，按 `config_id + persona_id + audience_key + privacy_scope` 跨 turn 复用；空闲实例通过 24 小时 TTL 和最多 1024 条的 LRU 边界惰性回收。Core stop 会在插件和 Provider 释放前关闭 Runtime Manager 与 PostProcessManager。窄化的 `PersonalStateRepository` 使用独立 `personal_runtime_states` 表，只恢复最近表达、冷却、静音和每日用量等重启安全控制字段；Inbox、active turn、attention、临时 Prompt 和 diagnostics 不持久化。Turn lease 释放时会从规范 turn state 和物理投递回执形成一次 `CompletionFeedback`；所有存在 `delivered_message_ids` 的可见输出都会更新 `last_expression_at`、进程内最近表达指纹并启动 reply cooldown，只有携带 `ActionIntent.action_id` 的已送达输出才增加每日主动输出用量，发送失败不写冷却、指纹或配额。指纹经 NFKC、大小写、空白和标点规范化后哈希，不保存回复原文；重启后的首次比较可从 Persona 已使用的规范 Conversation history 快照恢复。
- `PersonalRuntimeManager.submit_observation()` 是独立的系统事实入口。它按官方会话人格、session rule、配置默认人格和统一隐私规则解析同一个 RuntimeKey；不要求目标支持主动发送，不创建 `AstrMessageEvent`，也不进入 EventBus、Pipeline、普通 Personal 计划、Core 或 Output。
- Personal State 初次持久化读取失败时，自主观察保持在 Inbox 并按 30 秒间隔重试；恢复之前 Gate 不调用 Policy，State 写回也不会覆盖未读取的存储状态。Deferred batch 唤醒时会重新检查当前 UMO 配置路由、Policy 开关、persona/runtime key、平台主动发送能力、Personal Runtime 能力及插件 Sensor 准入；关闭总策略时丢弃整个 retained batch，关闭 idle-initiation 时只移除对应事实。Heartbeat 对每个 target 独立处理故障，单个平台或提交错误不影响其他 target，失败目标 60 秒后重试。
- 每个 `PersonalSessionRuntime` 独占最多 64 条待处理 Observation 和一个 1.5 秒固定聚合窗口 task。显式 `coalesce_key` 按 `kind + source + coalesce_key` 保留最新事实；入队先清理过期项，满载后丢弃最旧项并记录稳定 reason。窗口内的新事实不会延长截止时间，避免持续输入导致 batch 饥饿。batch 关闭后由确定性 Gate 计算可验证 features，并按 expiry、有效材料、目标能力、mute、quiet hours、Runtime busy、冷却和预算返回 `evaluate / hold / reject`。只有 `evaluate` 可以进入默认关闭的 Personal Policy；Policy 使用独立 Provider、JSON 文本与 prompt-only 契约，代码校验决策并在失败时保持 `observe`，无需 Provider 工具调用能力，并把“近期已表达同一意图且 batch 无新事实”约束为 `ignore / observe`。`express` 生成仅含 action ID 与表达意图的内部 `ActionIntent`，再复用同一 Runtime 的 `RuntimeObservationEvent -> Persona Expression -> Output Controller` 链路；自主 Persona 请求明确要求避开最近 assistant 回复，生成后还会在 effect、TTS、平台投递和 Conversation 提交前执行确定性指纹防重。命中时 final output 记为 `suppressed`，不执行 effect、不发送、不写历史，也不推进冷却或主动配额。`defer` 保留原 batch 并写入持久化的无动作截止时间。生命周期托管的 Wake Scheduler 会在 defer、冷却或 quiet hours 到期后重新评估 retained batch；busy hold 仍在当前 turn settle 后重评。Policy 不调用 Core 或工具，调用期间到达的新事实会由同一 Runtime 顺序调度为下一批。待处理事实、wake deadline 和 task 存在时 Runtime 不可回收，shutdown 会取消并等待 task。
- `PersonalState` 只维护进程内的材料序号和已结算序号；Inbox 条目拥有对应 revision，批次关闭时带出材料数量、最新材料时间和此前 hold 原因。无 coalesce identity 的 Observation，以及同一 Sensor identity 下 payload 实际变化的事实才推进 revision；普通用户 turn 不进入主动 Policy 材料，Heartbeat 也不入队或唤醒空 Inbox。`reject`、`ignore`、`observe`、fail-closed 和 `express` 投递前都会结算批次；只有 `hold` 和 `defer` 保留原批次。因此发送失败不写冷却或配额，但同一事实不会在下一次 Heartbeat 重跑 Policy、Persona 或发送；调用期间到达的新事实拥有更高 revision，不会被当前批次吞掉。Sensor payload 指纹和未持久化批次序号仅在当前进程有效。
- `PromptTarget.PERSONAL_POLICY` 只投影人格摘要、有限 Conversation history、必要 Memory 和 Runtime facts；不投影工具、Skills、知识库、effect 或普通 Personal 计划的临时决策。`personal_policy_enabled` 默认关闭，Provider 必须显式选择；每日调用计数在 Provider 请求前先写入 Personal State Repository，持久化失败时以 `policy_usage_persistence_error` fail closed，且不会发起 Provider 请求。普通回复与自主回复都只在可见消息确认送达后启动自主表达冷却；每日主动输出只统计确认送达且携带 Action ID 的自主表达。
- Persona-only、即时 Personal 与 Core-final 输出使用同一 turn 级 materialization 和 completion 边界。普通显式消息由独立 Core Router 判断是否进入 Core，Personal 同时生成用户可见回复：`reply` 会直接发出表达，`silent` 仅允许群聊候选且不产生可见输出。Personal 的静默状态不会改写 Router 决定。Final-output reservation 会取消仍未提交的 pending Personal，但不会撤回已经送达的表达。
- `Context.send_message()` 的主动纯文本输出进入 Personal Runtime；当前 session 的 Core 工具输出作为 progress，跨 session 输出建立独立 proactive turn。显式支持 Personal Runtime 的 Observation 输出会按逻辑 TTS message ID 保留 Record 与双输出 Plain 的复合消息链，因此一次自主表达只建立一个 proactive turn；其他投递仍保持 Record 独立发送兼容行为。上一条回复防重只限 Policy 形成的 `PersonalActionIntent` 自主表达，不改写或抑制 `Context.send_message()`、Cron 和插件显式主动发送。assistant-only 输出以空 `user_message` 为规范表示，作为 `TurnRecord` 进入后续 Conversation、Prompt 与 Memory history，但不更新 TopicState、ShortTermMemory、PersonaState 或启动 consolidation / promotion；真实附件或媒体用户输入归一化为 `[attachment]`，不被误判为 assistant-only。
- `platform_settings.proactive_message_target` 保存默认主动消息目标，WebUI 从已有会话中选择完整 UMO，并只展示当前支持主动消息的 Adapter。`Context.send_message(None, ...)` 与未携带 `session` 的主动 Cron 读取该目标；显式目标优先，运行时会再次校验 Adapter 是否仍可用。
- 旧 `router_agent.py` 与 `PromptTarget.ROUTER` 已删除；当前由独立 `CoreRouterAgent` 和 `PromptTarget.CORE_ROUTER` 处理任务路由。普通显式唤醒与合格群聊候选并行启动 Router 和 Personal：Persona 表达默认使用 JSON 文本和 Prompt-only 约束，并经 Canonical Schema 校验；只有显式配置 `tool_call` 才使用严格 `persona_expression` 虚拟 Tool Call。`turn_action` 只选择 `reply` 或在允许静默的群聊候选中选择 `silent`，不决定是否进入 Core。适用 Persona Effect 通过独立 `persona_effect_batch` Tool Call 返回；无适用 effect 时不提供该工具。`silent` 时 `segments` 必须为空。
- 合格的普通显式消息和群聊候选由同一 `TurnExecutionScope` 并行启动 Router 与 Personal；开关开启时 Plugin Job 也与它们同 `t0` 启动。Personal 先等待同一个 base Context Material single-flight，base 完成后立即预取 Persona/Core 共用的 plugin enrichment task；`interaction_middleware.persona_plugin_context_mode` 由用户选择 Persona 是否等待该 task：`wait_complete` 等待完整插件上下文，`best_effort` 只在 task 已就绪时消费、否则直接用 base。Core 始终等待同一个 task。Plugin Job 不依赖这两个 Prompt pack。Personal 的 `reply / silent` 不改变 Router 的 Core 路由结果；插件接管只能压制仍 pending 的 Personal，已经 committed / emitted 的表达继续按 replied turn 收口。`route_mode` 记录 Router 结果，与 `personal_status` 和 `turn_outcome` 分开记录。
- Core Router 选择进入 Core 后，运行时直接从当前用户输入和 canonical context facts 生成 `CoreTaskSpec`，不再进行内置 Planner 的第二次模型调用；Core 使用当前 Profile 配置的 Executor，Personal 仍负责所有用户可见表达。
- Core 执行上下文只携带任务和执行事实，要求 Core 直接返回实质结果材料；即时 Persona 是同一表达层的低延迟分支，Core 完成后仍由该 Persona 层生成最终可见表达。
- Interaction turn 中，插件 LLM 生命周期默认路由到 Persona Expression，并按 `interaction_middleware.plugin_capability_targets.<plugin>.llm_hooks`、插件类 `interaction_runtime_target` 声明、Persona 默认值依次解析。插件拥有的可执行工具独立解析且默认进入 Core；工具声明或 `interaction_middleware.plugin_capability_targets.<plugin>.tools` 用户配置可明确选择 Persona。Persona 使用共享 `ToolLoopAgentRunner`：授权业务工具保持同一 Agent 循环；显式选择严格 Tool Call 表达格式时才注册 terminal `persona_expression`，存在适用 effect 时另注册独立 terminal `persona_effect_batch`，effect tool 不进入业务可执行工具集。默认 JSON/XML/Markdown 表达由对应 parser 校验并聚合为同一结果。关键词、命令和 `AdapterMessageEvent` Handler 保持官方 Pipeline 所有权与终止语义。
- Native Core 当前按 `ContextPack -> CoreExecutionSpec -> Native 目标渲染 -> RenderResult -> NativeExecutionAdapter -> ProviderRequest` 进入官方 AgentRunner；请求完成 Hook 后再绑定过渡性的 `CoreExecutionHead`，由 Head 持有执行 Lifecycle。`CoreExecutionSpec` 只保存执行身份、TaskSpec、规范 ContextPack、执行历史和能力快照，不包含渲染结果或 Provider 请求。它在形成时深拷贝 ContextPack、TaskSpec、执行历史及可序列化 capability 描述，因此不与 Prompt 构建侧共享可变数据；Native `ToolSet` 是明确保留的实时执行句柄。它目前仍在 Native `build_main_agent` 内形成，不是完整 Backend API。最终解析为 `core` 的插件会在最终 `ProviderRequest` 形成后、执行前运行一次 `OnLLMRequest`；Hook 后的实际工具集由 `bind_effective_core_request()` 单点重新授权并同步回请求、Main Agent 构建结果、CoreExecutionSpec、工具 schema 与预算诊断，第三方 Runner 也复用同一请求绑定边界。`ToolLoopAgentRunner` 从实际执行的最终请求解析文件读取辅助工具，上层不再缓存该 handler。Core Prompt projection 与 Native Agent 工具循环使用同一个历史轮数预算；显式配置优先，`max_context_length=-1` 时两层都受 64 轮安全上限约束。
- Persona、Native Core 和第三方 Agent Runner 的生产插件生命周期现由 `AgentRequestLifecycle` 统一。各入口保留原有可用阶段；Persona 与 Native Core 包含 Waiting，第三方兼容 Runner 仍从 LLMRequest 开始，随后统一进入 AgentBegin、模型/工具循环、LLMResponse、AgentDone 与可选 postprocess。同一分支使用一个 lifecycle ID。Persona fallback 保留 Hook 后冻结的同一 ProviderRequest 与公开 Agent context，并按候选 Provider 重新编译已投影的语义 PromptTree；它不重新采集事实、不重放 Hook 或工具副作用。非视觉后备 Provider 会把当前轮图片投影为受控文字材料。若备用 Provider 无法满足严格 terminal tool contract，则明确失败。`astr_agent_hooks.py` 仅保留为旧外部导入兼容面，不再是生产 Main Agent owner。
- `CoreCapabilitySnapshot` 不再把 SubAgent 建模为一等通用能力。Native Core 仍通过 `SubagentCollector`、`SubAgentOrchestrator` 和 `HandoffTool` 兼容承载，当前 Native ContextPack 和 ToolSet 因此仍会携带 handoff 信息；未来 Backend 不需要实现 AstrBot SubAgent，新增专业能力优先注册为插件 Tool。
- Core Execution Ledger 以 `execution_id` 独立保存 task、attempt、有限工具证据、结果、错误和 token usage，并仅投影给 Core。Native 当前已通过 `CoreExecutionLifecycle` 统一排序执行事件并承载取消/终态事实，但最终 Ledger 调用仍位于 `InternalAgentSubStage`，跨 Native/Third-party 的共同回流契约尚未完成，因此当前尚不具备直接接入可替换 Backend 的条件。
- Interaction 的普通 Prompt Extension 与 Prompt Contributor 在 base facts 完成后统一后台运行一次，形成 Core 使用的 plugin enrichment pack；插件贡献项仍只通过 `meta.targets` 进入目标投影。即时 Persona View 使用 base facts，不等待完整 plugin pack；Persona 表达另外收集 `targets` 含 `persona` 的 Prompt Extension，并由 View 白名单限制 `extension.system` 可见，桌宠身份等人格扩展因此能进入 Persona system prompt。Core 等待 plugin task 后在 enrichment pack 上加入阶段性的 `CoreTaskSpec` 并投影为 Core 视图。单个 Prompt Contributor 失败只记录并跳过。
- `expression_agent` 已从 phase 驱动改为“visible reply material”驱动：
  prompt tree 通过 `astrbot/core/prompt` 组装材料，Persona 表达默认请求 JSON 文本并使用 Prompt-only 格式约束；显式选择 Tool Call 时才注册 `persona_expression` terminal tool。Schema 要求 `turn_action` 和 `segments`，每个 segment 含 speech、actions 及 Plutchik 八维 tendency。当前事件有适用 Persona Effect 时另注册独立 `persona_effect_batch`，只要求 `effect_calls`；适用时两通道在同一响应后聚合为内部结果。`turn_action` 仅表示 Personal 是否发出可见回复；Core Router 使用独立契约与上下文决定是否进入 Core。JSON/XML/Markdown 文本解析均进入同一 Canonical Schema。`segments[].speech` 按顺序拼接为文本平台使用的整合文本，TTS 保留分段并逐段消费；只有 `speech` 会进入用户文本和普通对话历史。Persona 的稳定职责和输出契约保留在 system prompt，普通计划、结果表达与进度提示分别由 request prompt 声明；当前轮待表达材料由 Collector 进入 `input.visible_reply_material`，其中 `progress_stage` 明确流式观察、单个工具运行中或单个工具完成，防止把局部步骤误说成整轮完成
- Persona visible-reply 默认使用 JSON + Prompt-only；`persona_expression` 严格 Tool Call 是可显式选择的配置。适用 effect 仍通过独立严格 `persona_effect_batch` 通道返回；自由文本始终不算 Persona 成功输出。
- 旧 `finalizer.py` 已删除；core final reply 不再走独立 finalizer provider
- stream interjection 不再在 `output_controller` 内独立拼 prompt 调模型生成文案，而是只通过统一 persona visible-reply 入口生成
- **origin 路由**：`send_wrapper` / `send_streaming_wrapper` 通过 `_interaction_output_origin` 区分 core/plugin 输出，
  `respond/stage.py` 中的 event.send / event.send_streaming 调用已加 CORE origin 标记；未标记的插件主动流式输出会走 plugin output path，不再记录为 `core_stream`
- 插件通过 `return/yield MessageEventResult` 交给 `RespondStage` 的非流式官方结果已按 plugin output 进入 interaction Output Runtime；core model result 和 core streaming result 仍通过 CORE origin 进入核心输出路径

当前仍需继续收口：

- output gateway：`capture_plugin_output()` 已建立，但 `event.send` / `event.send_streaming`
  interception 仍为 MethodType 替换形态，后续可演进为正式 Output Gateway
- Output Runtime 已把插件 Artifact 的 delivery identity 接入统一
  `InteractionTurnState.output_delivery_receipts`：inline 记录单个
  `PluginDeliveryKey`，delayed 记录 delivery group 及其 keys；内部 identity 在平台
  发送前剥离，Ledger 仍独立负责 reservation/disposition。当前仍未把 receipt 做成跨
  组件公共接口，也未改变 delayed delivery 的时序或完成策略。
- live audio 缺 provider / 文本降级 / completion diagnostics 仍需进一步统一
- 真实平台手动日志断点仍需补齐，尤其是 Record/Image/Text 投递形态与 ledger metadata 的一致性
- `platform_settings.personal_runtime_observation_targets` 是 Personal Runtime 的显式会话列表；留空表示没有目标。旧配置首次加载时会将原主动消息默认目标迁入一次。Context 仅汇总已加载配置中声明、且 UMO 实际路由回所属配置的目标。Heartbeat 按目标独立重评已保留批次，空 Inbox 不会生成材料。只有已选择且开启该功能的群聊消息才会进入 Policy，作为带有最多 800 字符不可信原文片段的 `conversation_activity` fact；原事件会在限流、插件、普通 Personal 计划和 Core 之前终止。普通回复的群聊上下文功能仍独立配置。插件 Runtime Sensor 通过同一 Lifecycle 管理器提交结构化事实。
- 群聊历史上下文本身不授予隐式唤醒权限。连续对话 owner 由 `PersonalRuntimeManager` 按 `config_id + audience_key + privacy_scope` 统一持有，不随 Persona Runtime 分裂；只有通过唤醒命令、`@Bot` 或回复 Bot 明确触发对话的用户可以取得 owner。没有显式触发 Bot 的 Handler-only turn、仅 `@` 其他群成员和环境消息不会建立、刷新或清空 owner。active turn 中存在可吸收 Runner 且没有 Handler 接管候选时可内联 follow-up，否则安全降级为同一 owner 的 direct continuation 并排在当前 turn 后继续。Bot 成功发送可见回复后的前 `personal_runtime_direct_continuation_seconds` 秒仅该用户可直接续接，Personal 只允许 `reply`；此后到 `personal_runtime_conversation_continuation_seconds` 截止仍只接受该用户，并向 Personal 开放 `silent`。窗口外和其他发送者不进入对话；群聊 `silent` 不产生可见输出，不能撤回已经送达的表达。Core 路由由独立 Router 判断，不编码为 Persona `turn_action`。
- Dashboard 的 `/stat/personal-runtime` 诊断除了已实体化 Runtime 的 Gate、Policy 和投递终态外，也返回 Heartbeat 的已配置目标、启用状态、间隔和下一次调度状态；该视图不包含 Observation payload、用户原文或可见回复内容。
- `CompletionFeedback` 已接入真实 turn completion。最后一份不可变反馈进入 Runtime diagnostics；`defer` 立即写入不动作冷却，带 `ActionIntent/action_id` 的 `express` 只有在可见输出确认送达后才写回复冷却并递增主动输出预算，普通被动回复不会被误算。

### 3. 插件与工具整合层

- `astrbot/core/star/context.py`
- `astrbot/core/star/star_manager.py`
- `astrbot/core/star/register/star_handler.py`
- `astrbot/core/provider/register.py`

职责：

- 暴露插件 API
- 维护插件上下文
- 注册命令、事件处理器、工具
- 将插件工具写入全局 `llm_tools`

问题：

- `star.Context` 已经是“大一统上下文”
- 插件系统直接影响 Agent 可见工具集合
- 工具注册中心和插件系统耦合过深

### 4. 基础服务实现

- `astrbot/core/provider/manager.py`
- `astrbot/core/persona_mgr.py`
- `astrbot/core/conversation_mgr.py`
- `astrbot/core/db/*`
- `astrbot/core/platform/*`
- `astrbot/core/voice/*`

职责：

- 提供模型、STT、TTS、会话、数据库、消息平台能力
- `voice` 是共享 STT/TTS service port，core 旧流程与 interaction middleware 都通过它解析 provider、执行转写/合成与记录 diagnostics

问题：

- 这些模块当前是“实现 + 装配目标”混在一起
- 还没有被抽象成稳定的基础接口层

### 5. 能力扩展模块

- `astrbot/core/skills/skill_manager.py`
- `astrbot/core/subagent_orchestrator.py`
- `astrbot/core/tools/*`
- `astrbot/core/computer/*`
- `astrbot/core/knowledge_base/*`
- `astrbot/core/cron/*`

职责：

- 提供 Skills、SubAgent、工具执行、知识库、定时任务等能力

问题：

- 多数能力是直接注入主 Agent，而不是通过独立能力层接入
- 未来拆成多服务时，协议边界尚不清晰

## 当前关键耦合点

### 1. Agent 依赖插件上下文

`astrbot/core/astr_agent_context.py` 中的 `AstrAgentContext` 直接持有 `star.Context`。这意味着 Agent 运行时不是依赖抽象接口，而是依赖完整插件运行时。

### 2. 主 Agent 直接做所有能力注入

`astrbot/core/astr_main_agent.py` 目前统一处理：

- provider 选择
- conversation 获取
- persona 注入
- skills prompt 注入
- knowledge base 注入
- subagent handoff 工具注入
- cron 工具注入
- runtime 工具注入

这使它既是内核，又是平台层，又是能力装配层。

### 3. Tool Registry 不是独立层

全局 `llm_tools` 既被 Provider 层引用，也被 PluginManager、Star 注册器、主 Agent 工具组装逻辑引用。当前没有独立的 Tool Registry/Capability Registry 边界。

### 4. 生命周期层直接掌握所有实现

`astrbot/core/core_lifecycle.py` 负责实例化几乎所有核心组件。这在单体里简单，但会限制未来把 Agent、Plugin、Skill、SubAgent 拆成单独平台或服务。

## 适合拆分的边界

### 1. Agent Kernel

保留纯 Agent 运行能力：

- message model
- tool loop runner
- handoff protocol
- hooks
- response model
- context management

### 2. Agent Platform

主服务器负责：

- API 网关
- 主 Agent 编排
- provider/stt/tts/message/persona/database 的接口访问
- session/conversation 路由
- subagent 调度入口

### 3. Capability Platform

能力平台负责：

- tools
- plugins
- skills
- sandbox/browser/python/shell
- knowledge base
- cron

## 当前拆分判断

当前代码已经具备“可拆”前提，但还不具备“直接服务化”前提。

原因：

- 已经存在主 Agent、SubAgent、Skill、Plugin、Provider、Platform 等天然模块
- 但接口层不足，抽象还没从实现里分离出来
- 更适合先做模块化重构，再做多服务部署

## 2026-10-20 Runtime Observation 更新

本节描述当前工作区源码；尚未提交的语音/流式改动不代表已发布或完成现场验收。

- 空闲主动接话复用 Heartbeat → Runtime Observation → Gate → Personal Policy → Persona。默认阈值为 1800 秒，只对已有真实用户互动生成每轮一次的机会。计时基准取最近用户输入与最近成功回复完成时间中的较晚者；回复完成时间优先使用 turn terminal 时间，避免用流式 utterance 创建时间提前启动冷却或空闲窗口。
- 有排队、执行、跟进中的对话工作或未完成清理时不提交机会，也不提前消耗该用户活动周期。事实有效 5 分钟；新用户输入在 Runtime 绑定、等待 turn 执行权之前撤销旧事实。策略不表达或用户没有回应都不会让同一轮空闲不断重试。
- 空闲表达可以承接近期话题，也可以结合人格和已知偏好轻量开启新话题。没有合适内容时保持安静；不从沉默推断用户离开、孤独或低落，不重复询问“在吗”或催促回应。
- `personal_idle_initiation_enabled` 默认关闭，阈值由 `personal_idle_initiation_after_seconds` 控制。Heartbeat 周期决定实际检查时点，因此该值是最早准入时间而非精确触发器。详细加载和验收边界见 [空闲主动接话](../runtime/idle-initiation.md)。
- `astrbot_plugin_ag99_desktop_awareness` 通过插件 Runtime Sensor 提交 `desktop_changed` 与 `desktop_returned` 事实。它读取 AG99live 通过 Core SnapshotHub 发布的桌面状态，桌面变化仅在插件内以分块 SSIM/颜色差做数学比较；返回来源读取 Windows Presence 快照。AG99live 截图采集默认关闭；插件内变化提交默认开启但没有采集帧时不会产生事实，返回提交默认关闭。Personal Runtime Gate 在评估时检查运行时忙碌状态，但截图采集仍按 Adapter 配置间隔运行；两类桌面事实都启用 `cancel_on_user_input`，同一 Personal Runtime 收到真实用户输入时会撤回 Inbox 中及正在评估的旧事实。变化图像不进入事实，Personal 仅在视觉请求中按帧引用读取。真实桌面、Windows 锁屏/休眠、对话优先级和语音/动作仍待配套加载验收，细则见 AG99live 文档中心的两份桌面计划。

以上已通过针对性静态检查和运行时边界验证；重启后的实际策略 Provider、语音及 Live2D 表现仍需现场验收。

## 2026-10-28 Personal 互动与简短回复更新

本节描述当前工作区行为；本轮运行了相关定向测试，尚未重启 AstrBot 进行实机验收。

- `platform_settings.personal_runtime_observation_targets` 是显式 Personal Runtime 会话列表；留空时不创建目标。旧版全局配置和配置档首次加载时，会将原 `proactive_message_target` 迁移到该列表一次。Dashboard 入口位于“自动化 → 自动化配置 → Personal 主动互动”。
- 空闲主动联系只作用于已选择、有过真实用户互动的私聊会话，不会枚举联系人，也不会在群聊中空闲发言。它还需要启用 Heartbeat、空闲主动发起和 Personal Policy；阈值是最早准入时间，实际检查随 Heartbeat 周期进行。
- 群聊环境观察只处理已选择且开启该功能的群聊目标。通过官方白名单和会话状态检查后，最多 800 字符的原文作为明确标记为不可信的 `conversation_activity` 事实交给 Policy；原事件在限流、插件、普通 Personal 计划和 Core 前结束。它不进入普通对话历史，Policy 决定是否形成表达。
- 即时用户回复不设置约 40 字限制；Personal 自主接话仍偏好简短口语，通常不超过两句、约 40 个汉字，这是 Prompt 风格偏好而非截断。用户明确要求展开或准确回答需要时允许扩展。自主表达意图是表达目的，不要求逐字复述。

## 2026-10-29 日常 Persona 对话风格试点

- Expression Agent 仅承载表达协议和运行边界；具体人格、关系与日常表达风格来自当前 Persona 设定及其插件注入上下文，不在通用运行时提示中重复定义。
- 即时表达提示不再附加日常闲聊专属的行为清单、通用关系设定或 Core 路由/任务承接说明；但当前请求需要外部检索、业务操作或持久状态变更且材料没有对应结果时，仍不得编造结果或声称操作已完成。Persona 风格调整应落在实际生效的人格配置层，并使用目标配置档进行实机对话评估。
