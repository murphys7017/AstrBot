# 跨平台对话并行 Persona 身体反应计划

状态：阶段 0 与阶段 1 已完成。阶段 2 的 Core 回复快照、消费者接口、AG99Live dispatcher 和 Personal Runtime 队列已实现。插件输出事务会在事务结束时发布最终 Persona 回复快照，但事务内的插件输出已经发送，尚未实现来源平台物理投递前的并行分叉。阶段 3 的 Personal Policy 处理器、来源上下文与桌面输出目标拆分，以及通往现有 AG99Live 输出链路的代码已接通。阶段 4 的代码路径已接入，阶段 5 的实际运行验收仍待完成。

更新时间：2026-12-13。

## 目标

当用户在 QQ 等普通消息平台与 Persona 对话时，先由 AstrBot 生成普通回复。普通回复确定后，AstrBot 再把本轮用户消息和已生成的回复交给两个并行分支：一个将普通回复送回来源平台，另一个交给 Personal 判断是否让 AG99Live 做出动作、表情，或说一句只在桌面播放的简短回应。

分叉时机是普通回复完整生成并确定之后。桌面反应不会在用户消息刚被接纳时启动，也不等待来源平台发送完成。对于流式输出，平台发送可能已经开始，反应分支仍只在完整回复确定后启动。桌面反应是一项独立的 Persona 表达，不会把桌面短句转发到来源平台，也不改变普通回复的内容。两条输出链路各自推进，桌面反应可以先于或后于普通平台回复到达。

## 当前代码基础

| 能力 | 当前实现 |
| --- | --- |
| 完成后的对话材料 | AstrBot 的 `PostProcessTrigger.AFTER_TURN_COMPLETED` 提供来源事件、`turn_id`、可见输出和最终轮次材料，适合记录轮次结果与诊断。它发生在可见输出完成之后，不作为身体反应的触发点。 |
| LLM 响应触发点 | `PostProcessTrigger.ON_LLM_RESPONSE` 发生在 Persona 表达和输出贡献合并之前，不能直接视为最终普通回复。 |
| 回复生成与发送边界 | Core 最终回复和非事务式插件 Persona 最终回复会构建不可变 `ReplyReadyContext`，并通过同步消费接口发布。Core 发布发生在来源平台投递前。插件输出事务会在事务结束时发布最后一个最终 Persona 回复快照，但因事务内已经实际发送输出，尚未实现来源平台物理投递前的并行分叉。 |
| 后台任务管理 | `PostProcessManager` 的 `AFTER_TURN_COMPLETED` 晚于可见投递。身体反应需要从最终回复挂点直接进入 Personal Runtime 的有界处理通道。 |
| Personal Runtime | 普通平台轮次在 Pipeline 开始时取得会话准入锁，直到输出流程结束才释放。身体反应若复用普通 Runtime Observation 事件准入，会排在来源平台投递之后。 |
| AG99Live 主动输出 | Adapter 已提供 `create_runtime_output()`、主动输出 turn 和输出队列，可接入现有桌面播放与前端回执流程。 |
| 动作交付 | AG99Live 已有动作输出链路。新反应动作应继续进入现有参数编译与参数混合流程。 |

跨平台反应以来源会话和 Persona 作为判断上下文，以 AG99Live 作为输出目标，因此请求契约必须拆分两者。对话材料不能复用只承载结构化事实的 `RuntimeObservation`。当前已建立 `ReplyReadyContext` 和消费者注册接口。身体反应仍需由 Personal Runtime 的独立有界处理通道调度，避免等待普通平台轮次释放会话锁。

## 职责边界

| 部分 | 职责 |
| --- | --- |
| AstrBot Core Interaction | 在最终普通回复生成后、来源平台开始投递前发布 `ReplyReadyContext`。普通回复投递和身体反应从该点分支，后续失败互不回滚。 |
| AG99Live Adapter 集成 | 接收不可变的 `ReplyReadyContext`，按来源会话配置筛选，并将来源上下文与 AG99Live 投递目标分别传递。 |
| Personal Runtime | 管理身体反应专用的有界处理通道与策略状态。它独立于普通平台轮次准入锁，按来源会话和 Persona 运行准入、Policy、冷却与预算，再将获准的表达请求送往桌面投递目标。 |
| AG99Live | 接收桌面表达，使用现有 turn、输出段、播放回执和动作驱动链路完成呈现。 |

`BodyReactionDispatcher` 负责来源配置筛选、轻量校验和将不可变的身体反应请求提交给 Personal Runtime，不维护自己的队列。Personal Runtime 的 Observation Inbox 继续承载结构化环境事实；身体反应使用独立的有界工作队列，按来源会话串行处理。该队列不经过普通平台轮次锁，也不与 Observation Inbox 合并。请求携带有界对话快照，不长期保存 AstrBot Event、Provider 实例或整份对话对象。

## 总体流程

```mermaid
flowchart LR
    A["QQ 等平台收到用户消息"] --> B["消息标准化与普通对话接纳"]
    B --> C["Router / Executor 生成普通回复"]
    C --> D["最终普通回复确定"]
    D --> E["发布 ReplyReadyContext"]
    E --> F["普通回复投递或继续投递到来源平台"]
    E --> G["按来源会话配置筛选"]
    G --> H["BodyReactionDispatcher 快速校验与非阻塞提交"]
    H --> I["Personal Runtime 身体反应队列"]
    I --> J["按来源状态准入与 Policy 判断"]
    J --> K{"表达决策"}
    K -->|沉默| L["结束"]
    K -->|获准表达| M["来源 Persona 生成桌面表达"]
    M --> N["AG99Live 输出队列"]
    N --> O["现有参数混合与桌面播放链路"]
    F -. 完成结果用于诊断 .-> P["AFTER_TURN_COMPLETED"]
```

反应分支只在最终普通回复生成完成后启动。对于非流式输出，两条分支从 `ReplyReadyContext` 发布点开始各自推进。对于流式或分段输出，身体反应等待本轮完整语义文本确定后再进入调度，此时来源平台的流式投递可能已经完成。因此这里保证的是两条链路互不等待，不保证每次运行的墙钟耗时都实际重叠。Personal 使用当前用户消息、已生成的最终 Persona 回复和来源会话近期对话作出决定。

## 来源会话配置

新增独立配置 `platform_settings.persona_body_reaction_source_sessions`，值为完整 UMO 列表。

- 默认值为空列表，表示关闭跨平台桌面反应。
- 每个 UMO 对应一个明确启用的来源会话。
- 该字段与 `personal_runtime_observation_targets` 分开维护。前者授权“已生成普通回复的会话可以触发桌面反应”，后者控制现有 Personal Runtime 主动观察与表达。
- Web 配置使用会话多选器。来源列表不应按平台是否支持主动发消息过滤，因为来源平台负责接收普通对话，桌面输出由 AG99Live 承担。
- 配置继续保留用户已选的 UMO，即使相应平台暂时离线或会话不在最近活动列表中。

桌面输出目标来自当前可用的 AG99Live Adapter。第一版按一个明确的 AG99Live 输出实例设计；多实例场景的目标选择方式是实现前仍需确定的产品与配置决策。

## 轮次事实

`ReplyReadyContext` 是来源平台回复生成完成后的不可变快照，不带 AG99Live 目标。提交给 Personal Runtime 时，另行附加 `DeliveryTarget`。快照至少包含以下字段：

| 字段 | 用途 |
| --- | --- |
| `source_umo` | 查找启用配置、Personal 会话状态与来源上下文。 |
| `source_turn_id` | 去重和关联日志。需复用普通对话已分配的 turn ID。 |
| `persona_id` | 保持本轮原有的人格选择。 |
| `sender_identity` | 提供当前已有的发送者或统一身份信息。 |
| `user_text` | 说明刚才用户说了什么。 |
| `assistant_text` | 提供完成 Persona 表达及文本贡献合并后的最终语义回复。它不包含平台格式化、TTS 或桌面短句。 |
| `recent_context` | 提供来源会话近期对话的有界快照，并明确是否已包含当前用户消息及 `assistant_text`，避免重复拼接。 |
| `reply_ready_at` | 记录最终语义回复确定的时间，用于排序、过期判断和诊断。 |
| `delivery_target` | 不属于 `ReplyReadyContext`。由 dispatcher 创建 `BodyReactionRequest` 时添加，明确对应的 AG99Live Adapter 实例与桌面输出会话。 |

来源会话、Persona 身份和桌面投递目标必须是分开的字段。`assistant_text` 应取自 Persona 表达、所有文本贡献合并及前输出处理完成后、平台发送之前的语义内容，不能直接读取 `InteractionOutputDraft`。桌面短句只能投递到 AG99Live，不回发到来源平台，也不作为来源平台会话的新 assistant 回复写入历史。身体反应分支无需等待来源平台确认送达。

## 处理规则

1. 仅接收明确配置的来源 UMO。
2. 只在本轮最终语义回复确定、且没有被输出策略抑制后提交身体反应请求。回复生成失败、取消、重复抑制或没有用户可见回复时不触发。
3. 请求提交后，来源平台发送失败或取消不撤销已经提交的身体反应；来源平台投递和反应处理互不等待。
4. 忽略命令、系统事件、内部 Observation、工具进度及由本功能产生的桌面反应，防止递归触发。
5. 在 Personal Runtime 的有界入口按 `source_turn_id` 去重。`BodyReactionDispatcher` 不另建一套等待队列。
6. Personal 使用来源 UMO 对应的人格、身份关系、当前用户消息、最终普通回复和近期对话作出决策。Policy 负责选择是否表达及表达意图，实际桌面台词或动作仍经 Persona 表达生成链路构建。
7. 桌面正在播放其他 turn、AG99Live 离线或请求过期时，按明确原因跳过或终止反应。原平台回复不受影响。
8. 身体反应使用自己的来源准入与时效检查。可共享 Personal Runtime 中语义适配的静音时段、冷却和预算状态；观察专用的 Gate 判断继续处理 ObservationBatch，不直接套用到对话反应。
9. 动作输出沿用 AG99Live 现有的动作协议和参数混合器。不得从反应链路直接写入 Cubism 参数或绕开参数混合。
10. 队列达到容量上限时，丢弃新反应请求并记录来源 turn 与原因。队列准入不等待空位，不影响来源平台回复。

| 轮次结果 | 身体反应处理 |
| --- | --- |
| 回复失败、取消、被抑制、为空或只有进度/工具内容 | 不提交反应请求。 |
| 最终语义回复确定且通过准入 | 提交一次 `BodyReactionRequest`，由 Personal Runtime 队列继续处理。 |
| 同一 `source_turn_id` 再次发布 | 丢弃重复请求。 |
| 队列已满 | 记录原因并丢弃新请求。 |
| 请求提交后来源平台投递失败或取消 | 已提交的反应请求继续独立处理。 |
| 流式或分段回复 | 完整最终语义文本确定后提交一次，来源平台投递可先行完成。 |

## 来源身份与投递目标拆分

实现需要明确两个概念：

- **Source Context**：来源 UMO、来源 Persona、发送者身份、当前用户消息、已生成的普通回复和来源会话近期对话。
- **Delivery Target**：AG99Live Adapter 实例及其桌面输出会话。

现有 `RuntimeObservationTarget` 同时承担运行时会话与主动输出目标，不能直接把它改成 AG99Live UMO 后再期待 Personal 自动读取 QQ 上下文。跨平台反应需要显式的来源上下文和投递目标契约。Personal Runtime 应以 Source Context 解析配置、Persona 和策略状态，再将最终表达送往 Delivery Target。

Personal Policy 的 `express` 决策只提供表达意图，不是最终台词。获准后还需要通过 Persona 表达生成链路生成桌面短句或动作表达，再使用 Delivery Target 经 AG99Live 现有主动输出 turn 和输出队列交付。该拆分应限制在必要的运行时接口上，不把 AG99Live 专用字段加入通用 Persona 轮次材料。

## 阶段 0 核对结果

### 回复发布点

- Core 最终回复经过 `InteractionOutputController._deliver_core_final_message()`，在结果贡献合并和前输出处理完成后形成最终 `semantic_text`，之后才进入增量段或普通平台投递。这是 Core 回复的候选发布位置。
- 插件文本回复经过 `capture_plugin_output()`，也会先完成 Persona 表达、文本贡献合并和前输出处理，再进入平台投递。该路径需要发布同一类上下文。
- 两条路径没有现成的统一发布事件。实现应提供一个共享的发布接口，由各自的最终输出路径调用，并以 `source_turn_id` 保证每轮只发布一次。
- `ON_LLM_RESPONSE` 早于 Persona 表达和贡献合并。`AFTER_TURN_COMPLETED` 在可见输出完成后触发。两者均不满足本功能的发布时机。
- 发布内容采用最终用户可见的语义文本。立即确认、进度消息、工具内部输出和中间流片段不单独触发。流式或分段回复在完整最终文本确定后只触发一次。

### Personal Runtime 并发

- Pipeline 在处理平台事件时进入 `PersonalRuntimeManager.submit_platform_event()`，轮次准入由 `PersonalSessionRuntime.turn_lock` 管理。
- 该准入锁由 Pipeline 的轮次清理流程释放，释放点位于输出处理结束之后。因此，在发布点调用普通 `submit_runtime_observation_event()` 会与来源平台轮次竞争同一准入锁，反应处理可能排在平台投递后。
- 身体反应应进入 Personal Runtime 自己管理的有界工作队列。它独立于普通平台轮次锁和环境事实的 `ObservationInbox`，按来源会话串行处理。`BodyReactionDispatcher` 只筛选并提交，不持有队列。
- 模型调用前，在来源会话状态保护下读取用户活动标记、冷却和预算快照，随后释放状态锁再请求 Provider。得到表达候选后，重新检查请求时效、用户活动、冷却和预算，并通过共享状态接口预留所需状态，再提交 AG99Live 输出。Provider 调用期间不持有会话状态锁。

### Policy 与桌面输出

- 当前 `PersonalPolicyAgent` 使用 `ObservationBatch` 构建提示，并读取批次中的观察事实。身体反应不能直接传入该批次。
- 身体反应需要专用的类型化 Policy 输入和对话提示构建路径。可以复用 Policy 的决策契约、Provider 选择及 Personal 状态规则；观察事实的 Gate 和 Inbox 继续服务原有环境观察流程。
- 现有 Personal Action 派发将输出事件目标与 Policy 来源会话绑定在一起，不能直接表达跨平台来源与桌面投递目标。
- AG99Live 的 `create_runtime_output(event)` 和 `ProactiveOutput` 依赖目标事件的 turn ID 与 `unified_msg_origin`。实现需要构造目标绑定到 AG99Live 的输出事件，同时显式携带来源 Persona 上下文及 `source_turn_id` 关联信息。
- Policy 的获准表达先产生意图，实际桌面短句或动作还要经过 Persona 表达生成。普通回复不等待这两步，桌面反应允许受独立队列时效约束。

## 分阶段实施

### 阶段 0：代码边界核对（已完成）

代码核对结果、回复挂点、来源与目标边界、队列 owner、类型化输入方向及状态同步原则记录在前面的“阶段 0 核对结果”一节。触发结果矩阵见“处理规则”。AG99Live 多实例目标选择、群聊覆盖范围和桌面反应预算参数仍需在对应实施阶段确定。

### 阶段 1：配置与会话选择

- [x] 在 AstrBot 配置中增加 `platform_settings.persona_body_reaction_source_sessions`，默认关闭。
- [x] 增加适用于来源会话的多选控件，不要求来源平台支持主动消息。
- [x] 保存标准 UMO，并保留暂时离线或当前会话列表中缺失的已选项。
- [x] 保持它与 Personal Runtime Observation 会话设置完全独立。
- [x] 运行时只接受好友私聊和群聊类型的来源会话。

### 阶段 2：回复生成后的分支触发与有界队列

- [x] 定义不可变且有字段上限的 `ReplyReadyContext`，包含来源 UMO、轮次、Persona、发送者、当前对话和最多 8 条近期文本消息。
- [x] 在 Core 最终 Persona 语义文本确定后、来源平台投递前发布快照。
- [x] 增加带插件能力准入和卸载清理的 `register_interaction_reply_ready_consumer()` 接口。消费者同步执行快速有界接收，异常不影响来源平台回复。
- [x] 仅对显式选中的来源 UMO 发布，按来源 `turn_id` 在轮次状态中去重。
- [x] 在 `PersonalRuntimeManager` 中增加唯一的身体反应队列 owner。队列容量为 64，按来源 UMO FIFO 串行处理，不同来源可并行；请求最多保留 60 秒，同一来源轮次 10 分钟内去重，队列满时快速拒绝，关闭时清理 worker 和队列。
- [x] AG99Live 注册 reply-ready dispatcher，构造独立的来源上下文和桌面投递目标并提交到 Personal Runtime。第一版要求恰有一个已配置的 AG99Live Adapter 实例；零个或多个实例时记录原因并跳过。
- [x] 在插件输出事务结束时，从已完成的 Persona 输出中选取最后一个最终候选并发布 reply-ready 快照；Core 接管的事务不会发布此快照。
- [ ] 若要实现来源平台物理投递前的并行分叉，需要先让插件输出事务在最终回复确定前暂存可见输出，再于最终回复投递前发布快照。当前插件输出在捕获时已经实际发送。

### 阶段 3：Personal 决策与目标拆分

- [x] 将 Personal Policy 对话处理器绑定到阶段 2 的队列，并让它在每个来源 UMO 的 worker 中串行运行。
- [x] 将 `BodyReactionRequest` 送入 Personal Runtime 专用入口；Policy 使用类型化对话上下文，不把来源对话伪装成 `ObservationBatch`。
- [x] 区分来源 Persona/身份上下文与 AG99Live 输出目标。
- [x] 使用来源会话的配置、Persona 和 Personal 状态；检查请求时效、来源新活动、静音、安静时段、每日预算及桌面目标忙碌状态。
- [x] 为 Policy prompt 增加 `runtime.body_reaction` 类型化上下文，复用现有决策契约，不复用观察事实载荷。
- [x] Policy 先决定是否表达及表达意图，获准后再通过现有 Persona 表达链路生成桌面短句或动作表达。
- [x] Provider 请求前读取来源会话状态快照，不持有来源会话的对话轮次锁等待模型。
- [x] 将表达上下文绑定来源会话，将运行时输出事件绑定 AG99Live Delivery Target；来源回复文本不会发送回来源平台。
- [x] 在 Persona 表达候选生成后、实际发送前再次核对请求时效、来源新活动、共享输出预算和桌面目标状态。
- [ ] 明确身体反应与普通 Personal 输出之间适用的冷却规则；当前不以普通回复冷却拦截紧随该回复产生的身体反应。

### 阶段 4：AG99Live 输出接入

- [x] 将动作和桌面短句通过 AG99Live 的运行时输出入口交付。
- [x] 复用现有 turn、output segment、播放回执、打断与失败清理。
- [x] 动作经现有编译、混合、渲染链路执行。
- [x] AG99Live 离线、忙碌或发送失败时跳过或沿现有失败清理路径结束，不阻塞来源平台回复。

### 阶段 5：真实运行验收

- [ ] 确认最终语义回复确定后才提交反应任务，且来源平台发送不等待 Personal 决策或 AG99Live 播放。
- [ ] 确认反应任务不等待来源平台发送完成；流式场景允许来源平台已完成投递后再开始反应，不以实际耗时重叠作为验收条件。
- [ ] 确认反应分支不会在输入接纳或 LLM 中间响应时提前触发。
- [ ] 确认文本贡献覆盖后的最终 Persona 回复进入反应上下文，且没有重复拼接当前用户消息或 assistant 回复。
- [ ] 在未选择会话完成相同对话，确认没有 Personal 反应请求和桌面输出。
- [ ] 覆盖沉默、动作/表情、桌面短句三种决策。
- [ ] 确认桌面短句只在 AG99Live 播放，不回发来源平台。
- [ ] 确认连续回调不会重复播放，AG99Live 离线或忙碌不会影响来源平台回复。
- [ ] 确认桌面动作仍经参数混合器，并可从现有 turn 日志追踪来源轮次。

## 验收标准

- 配置为空时功能完全关闭。
- 只有显式选择的来源 UMO 能产生反应任务。
- 最终语义回复确定后，来源平台投递与反应分支异步推进、互不等待，反应处理不增加原回复的发送等待时间；不保证流式场景下两者实际耗时重叠。
- Personal 获得来源会话的 Persona、用户消息、已生成普通回复与对话上下文，桌面输出目标明确指向 AG99Live。
- 身体反应使用 Personal Runtime 专用类型化请求，由 Personal Runtime 的一个有界队列管理，不进入通用 `RuntimeObservation` payload，也不形成与 dispatcher 重复的队列。
- Policy 决策与 Persona 表达生成职责清楚，获准表达后的台词或动作通过 Persona 表达链路构建。
- 同一来源 turn 最多触发一次反应决策。
- 沉默时桌面没有输出；动作或短句均只经过 AG99Live 现有输出链路。
- AG99Live 不可用时原平台回复保持成功，反应有可追踪的跳过或失败状态。
- 不新增一套与 Personal Runtime 并行的记忆、冷却和表达策略。

## 当前待确认事项

- AG99Live Adapter 多实例时使用哪个实例作为桌面输出目标，以及如何配置该选择。
- 身体反应与现有 Personal Runtime 预算、冷却状态的共享范围，以及是否需要单独的反应频率上限。
- 新一轮用户活动发生在 Provider 决策期间时，反应候选的过期阈值与取消策略。

首版来源范围已定为明确配置的好友私聊和群聊 UMO。群聊反应上下文带当前发送者 ID 与昵称，来源 Persona 仍按来源会话解析。阶段 0 的回复挂点、独立队列 owner 与来源/投递目标拆分作为后续实施依据。

阶段 1 已实现。阶段 2 的 Core 发布路径、reply-ready 消费者 API、AG99Live dispatcher 和 Personal Runtime 队列已实现。插件事务结束时会发布最后一个已完成的 Persona 输出候选，Core 接管的事务不会重复发布。由于插件输出在事务结束前已实际发送，这个挂点尚未实现物理投递前的并行分叉。阶段 3 的 Policy 决策、来源/目标拆分和发送前有效性复核已接通，阶段 4 已通过现有运行时输出链路交付。阶段 5 需要在实际对话中验收；共享冷却规则仍待明确。
