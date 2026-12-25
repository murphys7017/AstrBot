# 当前架构问题与后续计划汇总

审阅日期为 2026-12-14。

审阅基线为 `master` 上的 `0bf96d471`。检查时工作区干净。

本文集中登记此前提出的执行器选择、Observation、插件运行环境分布式化方向，并补充 Prompt 构建与 Personal/Persona 的代码核对结果。它用于汇总代码事实、架构风险和待判断事项，尚未批准运行时改造。

本轮为静态审阅，没有修改运行时代码，也没有运行测试。

## 总体判断

当前主链已经有较清楚的分层。普通消息经过 Interaction 编排、Prompt 上下文构建、Persona 表达和统一输出。Core 任务通过独立的执行准备与执行器路径处理。插件仍由当前 AstrBot 进程加载并持有宿主能力。

本轮确认一处 Personal Policy 决策契约与执行行为不一致。Observation 的有界队列体现了明确的短时处理策略，但它是否适合承担所有插件事件和需要长期保留的事实，尚未形成统一的产品语义。

Prompt 主链目前没有发现需要立即推翻的结构性问题。更适合先厘清现有职责边界和未完成的过渡设计，再决定是否收敛。Personal/Persona 的主要关注点是编排职责集中，以及不同策略入口重复组装 Prompt 的候选。

下表的优先级描述架构影响和澄清需要，具体实施排期待后续确认。

## 问题清单

| 优先级 | 领域 | 当前判断 | 主要影响 |
|---|---|---|---|
| 高 | Observation 与 Personal Policy | 已确认决策语义与运行行为存在不一致，队列的短时和有界语义还需确认 | 部分观察事实无法成为后续可读取的状态，多个来源的事件可能被合并或丢弃 |
| 高 | 执行器选择 | 本地 Native/Codex 选择已经存在，跨机器节点和插件能力路由仍未实现，外部编排入口目前只接入 Codex CLI | 容易把任务语义路由、执行器选择和机器节点选择混成一个 Router |
| 高 | 插件运行环境分布式化 | 当前插件宿主仍是本地进程内模型，SubAstrBot 方案仍是计划 | 远程插件需要节点连接、能力契约、生命周期管理和宿主服务边界 |
| 中 | Prompt 构建 | 主链分层较清楚，但 Context Catalog 没有成为运行时约束，默认 Layout 仍委托给 Base Renderer | 目录定义、实际 slot 与布局职责可能长期分离 |
| 中 | Personal/Persona 编排 | 主要职责集中于 Middleware、Personal Runtime Manager 和 Expression Agent；现有所有权基本可追踪，复杂度与职责边界需要继续盘点 | 后续调整可能同时影响回合准入、表达、观察和输出 |
| 低 | 策略 Prompt 复用 | 普通 Observation 策略和对话后的桌面反应分别组装策略 Prompt | 公共装配步骤可能重复，输入语义仍应保持独立 |

## 1. Observation 与 Personal Policy

### 已确认事实

- `RuntimeObservation` 是不可变的内部事实对象，带有来源、类型、时间、过期时间、合并键、取消标记和业务 payload。
- 每个 `PersonalSessionRuntime` 持有一个内存中的 `ObservationInbox`。默认容量为 64 条。
- 有合并键的项目按 `(kind, source, coalesce_key)` 合并；过期、取消和队列溢出都会移除项目。队列满时丢弃最旧条目，并累计溢出、过期和取消计数。
- Observation 批次进入确定性准入 Gate，满足条件后才请求 Personal Policy 模型。模型决策再由 `PersonalActionCoordinator` 转成表达、延期或无动作。
- Policy 提示词把 `observe` 定义为“事实值得记住或影响状态”。当前 `PersonalActionCoordinator.plan()` 只为 `express` 与 `defer` 创建动作。`observe` 和 `ignore` 都返回空计划，运行时随后结算并移除该批次。
- `importance` 是必填输出字段并会被解析、范围校验。生产路径的静态搜索只命中字段定义、解析和 Schema，尚未发现 `decision.importance` 的读取点。
- `PersonalStateRepository` 保存冷却、活动时间、计数等控制状态，不保存 Observation 内容或 Policy 选择 `observe` 后的事实摘要。

相关源码包括 `astrbot/core/interaction/observation.py`、`observation_inbox.py`、`personal_gate.py`、`personal_policy.py`、`personal_action.py`、`personal_runtime.py` 和 `personal_state_repository.py`。

### 架构风险

当前队列是短时、进程内、允许合并和丢弃的策略输入通道，适合承载可过期的环境触发候选。可靠事件消费和长期事实保存还需要明确的 owner。若插件把每条 Observation 当作必须执行的事件，队列语义会造成事件丢失。若模型选择 `observe` 期待事实可被后续读取，当前持久化路径也无法兑现这个含义。

这里需要分别确认三种数据的语义。桌面或设备的最新状态适合由状态快照持有。环境变化适合由可过期的 Observation 通知。必须完成的操作应进入带明确生命周期的执行任务。它们可以共享来源身份和追踪字段，但需要各自的保留、合并、失败和重试规则。

### 建议的后续工作

1. 先决定 `observe` 的准确含义。如果它只代表本次安静处理，应调整名称或提示语，并决定是否删除 `importance`。如果它代表保存事实，则需定义保存位置、读取范围、过期策略和隐私边界。
2. 为已注册 Sensor 盘点其产物属于最新状态、短时触发还是不可丢失任务，并据此确定是否允许合并、过期和溢出丢弃。
3. 核对 Gate、Policy 与 Action Coordinator 的职责边界，保留确定性准入策略和模型语义判断各自独立的优点。
4. 选取一个真实 Sensor 场景做运行验收，观察 coalesce、overflow、defer、取消和用户新消息打断后的最终结果。

## 2. 执行器选择

### 已确认事实

- `ExecutorRun` 与执行器工厂注册已经存在，当前注册项包括 Native 和 Codex CLI。
- 执行器选择来自当前配置快照。未知执行器会明确失败，不会静默回退到 Native。
- Native 仍沿 AstrBot 原有 Core 运行路径处理。外部执行协调入口 `execute_external_core_turn()` 当前明确只接受 `codex_cli`。
- Codex 外部路径接收准备好的 `CoreExecutionSpec`，使用受限能力模式，并通过现有输出桥交付结果。
- 当前工厂解析和执行器会话管理都位于本地 AstrBot 进程中。跨机器节点派发属于 SubAstrBot 计划范围，普通插件能力也有独立的运行与调用生命周期。

相关源码包括 `astrbot/core/executors/contracts.py`、`registry.py`、`coordinator.py`、`session_registry.py` 和 `astrbot/core/astr_main_agent.py`。真实运行验收要求已记录在 `execution-backend-acceptance-matrix.md`。

### 架构风险

当前工厂抽象覆盖了执行器实例构建。各执行器的执行、输出、资产、取消和恢复协议仍需逐项核对。未来分布式方向需要明确三个选择点。Core Router 判断是否进入任务执行，Planner 形成结构化任务，节点路由决定由哪台机器上的哪个能力执行。

远程 Codex 执行和远程 AstrBot 插件调用可以复用节点连接、健康状态及追踪基础设施。任务契约、插件生命周期与能力调用契约仍需要各自明确。

### 建议的后续工作

1. 按 Native、Codex CLI、未来远程执行器记录输入、能力、进度、最终结果、资产、取消和失败语义。
2. 根据当前 Router、Planner 和 `CoreExecutionSpec` 的真实调用链确认稳定的任务交接点。
3. 明确 Executor 表示执行后端，NodeRouter 表示执行位置与节点能力选择，避免把语义规划放到节点路由里。
4. 保持已存在的真实平台验收矩阵作为执行器边界验收入口。

## 3. 分布式插件运行环境

### 已确认事实

- AstrBot 的 `PluginManager` 在当前进程中加载插件，并向插件构造函数提供 `Context`。
- `Context` 直接持有数据库、Provider Manager、Platform Manager、Conversation Manager、Persona Manager、知识库和 Cron 等宿主服务，也提供多类插件注册能力。
- `PluginExecutionRuntime` 管理当前进程内插件任务、模块 lease、排空和投递状态。远程节点运行时仍处于计划阶段。
- `sub-astrbot-distributed-node-plan.md` 已记录主从节点、NodeRouter、节点插件宿主、协议和插件兼容阶段，目前状态仍为方案记录。

### 架构风险

现有插件实例依赖 `Context`、事件对象和进程内服务。远程插件应通过明确的序列化请求和 Host Service RPC 使用主节点能力。

官方插件包格式与完整的官方运行时兼容是两个不同目标。SDK 或官方运行组件后续变化会影响节点插件宿主设计，因此阶段 0 应先核对官方扩展接口和版本演进方式，再界定首期兼容范围。

### 建议的后续工作

1. 选取一组代表性官方插件，核对它们依赖的事件、Context、Provider、存储和生命周期 API。
2. 分清主节点插件、从节点插件和双端插件各自的运行职责。
3. 先以固定配置把能力绑定到单个节点，验证注册、调用、进度、取消、错误和断线状态。
4. 让 AG99 的结构化任务交接和官方 AstrBot 插件入口进入同一派发服务，但保留不同的入口适配器。
5. Node Runtime 的兼容层基于明确的 SDK/Host Service 契约逐步扩展，再评估插件安装、升级和配置管理。

## 4. Prompt 构建

### 当前结构

普通 Prompt 主链已经形成 Collector、`ContextPack`、Context View 与 Target Projection、`PromptRenderProfile`、Layout/Tree、Provider Renderer 和 Provider Request Adapter 的分层。Context 收集与插件扩展也有按轮缓存和 single-flight 机制。Persona 目标有独立的 slot 白名单与调用视图，执行工具能力不会因为 Persona 复用事实包而自动进入 Persona Prompt。

普通 Persona 请求会复用按轮构建的基础 Context Material 和目标 ContextPack，源码中未发现每个表达阶段重新采集完整历史与 Memory 的路径。Persona 的 Render Profile 在请求时构建，其中包含当前表达意图、输出协议、Provider 能力和历史预算等调用级内容。这属于动态请求的一部分，本轮未发现需要启动时冻结整个 Profile 的依据。

### 待评估项

- `ContextCatalogLoader` 会严格加载 YAML 并把 `catalog.version` 写入 ContextPack。当前主收集路径没有使用 Catalog 中的 `required`、`multiple`、`lifecycle` 或 `slots` 对真实 Collector 输出进行校验。若 Catalog 预期成为运行时契约，目前存在落地缺口；若它只用于版本追踪，则需要明确其定位。
- `DefaultPromptLayout` 当前把 slot 分组方法转交给 `BasePromptRenderer`，并通过方法名动态查找各组渲染逻辑。这是已存在的过渡结构，职责尚未彻底分开，但本轮没有确认具体 Prompt 错误。
- Collector 接口直接依赖 `AstrMessageEvent`、`Context` 和 `ProviderRequest`。这是当前 AstrBot 进程内插件扩展的便利接口，也是未来远程 Collector 或分布式插件适配需要面对的 Core 耦合点。公开签名应结合兼容评估逐步演进。
- `ContextPack` 和 slot 目前可变。Builder 与 Render Engine 在跨阶段派生和目标投影时会创建副本，主要调用路径有隔离措施。类型本身没有强制不可变，因此调用约定和实际边界还需要保持一致。

相关设计说明见 `docs/Yakumo/modules/prompt.md`。建议先决定 Catalog 是否需要成为运行时校验依据，再处理 Layout 过渡结构。远程插件需求应通过新 DTO/适配边界评估，不应直接改变现有 Collector 的公开签名。

## 5. Personal 与 Persona

### 当前职责链

- `InteractionMiddleware` 是消息轮次和 Personal/Core 协同的主要编排入口。
- `InteractionPersonaRuntime` 提供 Persona 输出阶段入口，并委托 `InteractionExpressionAgent`。
- `InteractionExpressionAgent` 负责准备 Persona Prompt、选择输出协议、调用 Provider、校验表达结果和处理补全路径。
- `PersonalRuntimeManager` 管理每会话 `PersonalSessionRuntime` 的创建、回收、回合准入、Observation 唤醒、主动表达和桌面反应调度。
- `PersonalSessionRuntime` 持有会话级队列、PersonalState、Observation Gate 与 Policy 评估流程。

这条调用链的状态 owner 可以追踪。当前证据不足以把 `InteractionPersonaRuntime` 视为重复实现，也不足以仅凭 `Middleware`、`PersonalRuntimeManager` 或 `ExpressionAgent` 的文件长度判断需要拆分。

### 需要继续审阅的结构点

- `PersonalRuntimeManager` 同时承担会话 Runtime 管理、回合预留、观察唤醒、主动表达和跨平台反应调度。它是明确的中心协调者，后续需要逐项核对这些职责的状态与生命周期归属。
- `PersonalPolicyAgent` 中的常规 Observation 策略与对话后桌面反应分别构建 `ProviderRequest`、调用 Context Builder 和 Render Engine。两类 Prompt 输入不同，公共装配步骤有重复。后续可以比较调用参数与失败语义，再决定是否抽取有限的共用准备逻辑。
- Observation 批次完成策略后会被结算。PersonalStateRepository 目前持久化控制状态，Observation 内容和 `observe` 事实还没有对应的存储 owner。这与 `observe` 的提示词含义相关，优先级高于单纯的类拆分。
- Persona 正常表达复用按轮 Context Material 和目标 ContextPack。未来若优化构建速度，应先依据阶段耗时数据识别实际重复工作，避免重新采集历史、记忆或插件上下文。

相关设计说明见 `docs/Yakumo/modules/interaction.md` 与 `docs/Yakumo/modules/runtime.md`。

## 建议的审阅顺序

| 顺序 | 工作 | 产出 |
|---|---|---|
| 1 | 确定 Observation 数据类别以及 `observe`、`ignore`、`importance` 的行为契约 | 一页语义表，列出每类数据的保留、合并、过期、丢弃和持久化规则 |
| 2 | 复核执行器调用链与未来节点派发的边界 | 从 Router/Planner 到 `CoreExecutionSpec`、Executor 和 NodeRouter 的职责图 |
| 3 | 对照官方插件 API 评估节点插件运行时的最小兼容范围 | 插件 API 兼容矩阵和 Host Service RPC 首期清单 |
| 4 | 复核 Prompt Catalog、Layout、ContextPack 的边界，并追踪 Personal 关键调用 | Prompt 与 Personal 的 owner/调用关系图，以及保留、收敛或暂缓清单 |
| 5 | 据审阅结果统一已有专题计划与流程图 | 一份没有冲突的实施顺序和验收条件 |

以上顺序优先解决运行语义，再确定可复用的分布式边界，最后处理结构收敛。每一步完成审阅后再判断是否进入代码改造。

## 已有专题文档

- 全仓审阅与精简流程：`whole-project-architecture-review-and-simplification-plan.md`
- 执行器真实验收：`execution-backend-acceptance-matrix.md`
- SubAstrBot 主从节点与插件分发：`sub-astrbot-distributed-node-plan.md`
- Prompt 模块现状：`../modules/prompt.md`
- Interaction 模块现状：`../modules/interaction.md`
- Runtime 模块现状：`../modules/runtime.md`
- 当前运行时依赖示意：`runtime-dependency-structure.mmd`
