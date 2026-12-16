# Output Runtime Owner Inventory

更新时间：2026-12-16

本清单是 Output Runtime 收口前的事实盘点。目标是区分“用户可见输出的规范事实”、
“插件/平台投递过程状态”和“诊断兼容投影”，避免把所有状态都继续写进
`AstrMessageEvent.extra` 或让多个 coordinator 共同完成同一件事。

## 1. 当前组件职责

| 组件 | 当前实际职责 | 收口方向 |
|---|---|---|
| `InteractionOutputController` | 生成可见输出意图、物化消息、处理 Persona/Core/Plugin 输出、观察工具阶段 | 作为逻辑输出与 turn completion 的主要 owner |
| `InteractionOutputAdapter` | 拦截事件发送方法并转给 Controller | 作为平台兼容边界，逐步只保留适配与委托 |
| `PluginArtifactDeliveryCoordinator` | 投递插件 artifact、T1/T2 边界和重复投递保护 | 只拥有 artifact 投递状态，不决定普通 turn completion |
| `DelayedPluginDeliveryCoordinator` | 保存并恢复延迟插件输出 | 只拥有延迟队列/迟到投递，不复活已完成 turn |
| `TurnDeliveryCoordinator` | 组织整轮可见消息的完成回执 | 只拥有 turn-level completion，不确认单个 artifact 组件 |
| `RespondStage` | 兼容旧 Pipeline 结果发送和 streaming finished 标记 | 逐步成为旧路径适配，不再新增输出状态 |

## 2. `event.extra` 输出字段分类

### 2.1 已有 typed owner 或明确专属 owner

- `_interaction_plugin_output_transaction_*`：插件 Handler 输出事务，主状态已迁入
  `InteractionTurnState`，extra 仅兼容投影。
- `_interaction_output_controller`：Controller 引用，属于 Event/Adapter 绑定，不是
  turn 事实。
- `_interaction_original_*`：平台原始发送方法，属于 Event Adapter 兼容边界。
- artifact delivery reservation、delivery key、duplicate fingerprint：属于
  `PluginArtifactDeliveryCoordinator` / Ledger，不应复制进 turn state。

### 2.2 仍由 Controller 写入的输出过程或诊断字段

- `_interaction_plugin_output_mode`
- `_interaction_plugin_output_last_mode`
- `_interaction_plugin_output_last_kind`
- `_interaction_plugin_output_effect_calls`
- `_interaction_plugin_streaming_failed`
- `_interaction_plugin_streaming_failure_reason`
- `_interaction_core_streaming_failed`
- `_interaction_core_streaming_failure_reason`
- `_interaction_tool_stage_observation_tasks`
- `_interaction_tool_stage_observation_state`
- `_interaction_stream_decider_failures`
- `_interaction_result_contributor_failures`
- `_interaction_outbound_materialization_failed`
- `_interaction_outbound_materialization_stage`
- `_interaction_outbound_materialization_failure_reason`

这些字段混合了结果事实和诊断信息。当前不能直接删除，需先确认是否有插件、Dashboard、
测试或平台适配器读取；但它们不能继续作为第二个输出状态机。

其中 Tool Stage observation 的 `tasks/state` 已在 2026-09-19 迁入
`InteractionTurnState`，旧 key 仅作为兼容投影；下一步仍需确认是否应拆成独立
`ToolObservationRuntime`，目前不影响逻辑输出完成语义。

插件输出的 `last_mode`、`last_kind` 和 `effect_calls` 也已在 2026-09-19 迁入
`InteractionTurnState`，Output Controller 与 Persona Runtime 通过 typed accessor 写入，
旧 key 仅作为兼容投影。它们仍属于当前 turn 的输出事实，不是平台适配状态。

### 2.3 TurnState 中已有但仍需核对读取面的状态

- `visible_outputs`
- `assistant_artifacts`
- `utterances`
- `visible_message_fingerprints`
- `final_output_status`
- `completion_state`
- `finalized_turn_material`

这些字段是逻辑输出事实，但物理投递成功、部分失败、重复和迟到行为仍跨多个组件，
尚未形成一份公开的 `DeliveryReceipt`/`OutputSegmentReceipt` 契约。

2026-09-19 起，Controller 会在每次物理投递后把
`message_id/message_kind/attempted_count/failed_count/status` 写入
`InteractionTurnState.output_delivery_receipts`，并同步写入 trace。2026-09-19 起，
插件 Artifact 与 Delayed Delivery 通过内部
`_interaction_output_delivery_identity` 传入可序列化的 identity：

- inline artifact：`scope=plugin_artifact`、`delivery_mode=inline`、单个
  `delivery_key` 和可选 `delivery_group_id`；
- delayed artifact group：`scope=plugin_artifact_group`、`delivery_mode=delayed`、
  `delivery_group_id` 和该组的 `delivery_keys`。

Controller 在平台发送前剥离这个内部字段，只将它写入 turn receipt/trace，因此
平台适配器不会依赖插件 Runtime ledger 的对象类型。Ledger 仍负责 reservation、
duplicate suppression 和 disposition；TurnState receipt 只记录可见投递事实。重复抑制、
目标不支持和投递失败的 artifact 不会伪造 `delivered` receipt。

## 3. 必须保持的完成语义

1. 一条逻辑消息的所有物理组件成功后，才能发出该逻辑消息完成回调。
2. 单个组件失败不能被“至少有一个组件成功”解释成逻辑消息完成。
3. `complete_visible_turn()` 只在本轮没有未结算的逻辑消息、artifact 或延迟投递约束
   时执行。
4. T1/T2 artifact 投递不能重新打开已完成的普通 turn；迟到输出必须拥有独立 delivery
   identity 和明确的历史策略。
5. Core、Personal、Plugin 都只能提交输出意图；平台发送由 Output Adapter/平台 Sink
   完成，不能各自直接写历史或完成状态。

## 4. 下一步最小迁移

1. 画出 `OutputIntent -> MaterializedMessage -> PhysicalDelivery -> DeliveryReceipt`
   的字段和 identity 关系。
2. 把 Controller 目前写入的 `last_mode/last_kind` 与失败字段分为规范结果和 diagnostics。
3. 确认 Tool Stage observation 的 task/state 是否属于 turn state，或应由独立
   `ToolObservationRuntime` 持有。
4. 让 Plugin Artifact、Delayed Delivery 和 Turn Delivery 只通过 receipt/identity
   与 Controller 协作，不直接修改彼此的内部状态。（Artifact 与 Delayed Delivery
   的第一步 identity 接入已完成。）
5. 在真实私聊、群聊、取消、reload、迟到输出和重复投递 trace 通过前，不删除旧
   `send*` 兼容拦截。

## 5. 当前结论

Output Controller 可以作为长期逻辑输出 owner，但还不能直接改名为完整
`OutputRuntime`：物理组件完成、artifact、delayed delivery 和 turn completion 的
身份关系尚未完全收口。下一批应先建立 receipt/identity 表，不做大规模类合并。

## 2026-10-24 状态校准

上文“尚未形成 `DeliveryReceipt`/`OutputSegmentReceipt` 契约”和“下一步先画 receipt/identity 表”记录的是 2026-09-19 的审计基线，不代表当前实现状态。当前代码已有 `InteractionTurnState.output_delivery_receipts`、`begin_interaction_turn_delivery_receipt()` 和 `finish_interaction_turn_delivery_receipt()`；跨组件方案 B1 也已扩展物理投递、完成通知和取消未知状态。

后续工作应审计各输出来源是否都使用这套既有 receipt/identity，并完成 Artifact、Delayed Delivery、整轮完成和真实平台路径的验收。只有代码证据证明现有结构无法表达某个缺口时，才新增最小字段；不另建平行 receipt 或 delivery ledger。

## 2026-10-28 标准流式输出覆盖

Core `capture_streaming`、插件 direct `capture_plugin_streaming` 和非 OLV Persona
segment stream 原先直接调用 `send_interaction_streaming`，缺少逻辑 stream receipt。
这三个入口现已共用 Controller 内的流式交付边界，写入现有 TurnState receipt 与 trace。

- 非空 generator 自然耗尽且 adapter 正常返回后，记录一个逻辑 stream 的
  `delivered/completed` receipt。计数为一次逻辑 adapter 交接，不是 chunk 或网络包数量。
- adapter 抛错、取消、未消费或提前返回时记录 `unknown`；提前返回会报错，避免提交
  半截内容为成功输出。关闭 wrapper 与源 generator，不依赖异步 GC 清理。
- 空流不产生成功交付证据，receipt 保留 `unknown`。adapter 正常返回是此处的完成边界，
  不代表客户端已接收或播放；adapter 必须透传发送失败。

OLV legacy segment stream 由 `_deliver_visible_message` 结算；独立的
`open_interaction_incremental_output` writer 现在也在 Persona stream 收口时写一条父级
receipt。Controller 汇总各 segment 的 text/audio/motion 终止结果、writer 接受的 payload、
资源失败和缺失的 motion action；完整输出记 `delivered`，确认已有部分输出但资源失败记
`partial`，只确认发生过 wire activity、不能确认 payload 时记 `unknown`。空控制流不会伪造
成功 receipt。

`require_complete()`（writer 提供时）和 Controller 记录的资源关闭事实共同定义逻辑 stream
完成。adapter coordinator 后续发送的 `synth_finished` 是 Turn 级最终控制，不属于该逻辑
消息 receipt，也不代表客户端已播放或确认。adapter 必须继续透传发送失败；source 侧尚无
真实连接验收，motion 的关闭回调也需通过已部署 adapter 验证。

源码验收：新增 Core/插件公共入口的 6 个边界案例通过；两个相关测试文件合计
73 通过、2 失败，失败均在未修改的 middleware 测试夹具读取缺失的
`interaction_config` 时发生。OLV incremental output 与 Persona segment stream 共 21 项通过；
新增测试覆盖成功、部分资源取消、写失败及无 payload 的 motion。Scoped Ruff、compileall
和 diff 检查通过。尚未重启服务或做真实平台验收，未拆分 Controller，也未移除 Event
兼容拦截。

## 2026-12-16 架构审阅校准

上文早期关于“先建立 receipt/identity 表”的结论已由 2026-10-24 及 2026-10-28 的后续记录
更新。当前源码存在 turn-owned receipt，Controller 的普通消息和流式边界使用对应 helper。
本轮源码检索确认 `output_delivery_receipts` 定义在 `turn_state.py`，投递开始/完成记录由
`output_controller.py` 多条路径写入，Personal Runtime 消费这些回执形成完成反馈。

当前审计应核对各输出来源、插件 Artifact/Delayed Delivery 与真实平台 adapter 是否遵守既有
identity、失败透传和完成语义；不再把 receipt 契约缺失列为已证实问题，也不预设新增平行
receipt。未完成真实平台验收的部分继续标为未验证。
