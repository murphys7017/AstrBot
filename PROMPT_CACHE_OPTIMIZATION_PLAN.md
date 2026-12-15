# 对话 Prompt 缓存优化实施计划

日期：2026-12-16
状态：已确认，核心代码已实施并复核；线上缓存命中率仍待真实 Provider 验收。

## 目标与边界

让 OLV 主动对话和普通 Persona 主回复在同一会话、同一模型及同一请求阶段内形成可持续增长的稳定 Prompt 前缀。热会话以输入 token 加权后的缓存读取率达到 90% 为目标，同时在模型上下文窗口允许时保留最近至少 100 轮逐字历史；更早的对话通过固定检查点摘要保留连续性。

本次主要改 AstrBot 的历史投影、Prompt 序列化、上下文管理配置、检查点存储和 Provider 缓存诊断。只有在 OLV 扩展内容的接入边界需要调整时才改 AG99live 插件。保留数据库中的原始聊天记录，不保留旧的 Prompt 双路径、旧滚动锚点或兼容开关。切换后缓存自然冷启动，聊天记录本身不清空。

90% 是验收目标，不是服务端保证。它必须用线上返回的缓存 token 计算，并按 Provider、模型、请求阶段及输入模态分别报告。DeepSeek 官方说明其缓存按完整前缀匹配且 best-effort；MiniMax 官方文档描述自动前缀缓存，但当前 Token Plan 端点是否返回相同 usage 字段、缓存如何折算套餐额度，仍须按实际响应和用量核验。

## 复核结论

1. OLV 的 `history_turns` 不是最终进入模型的轮数。当前 Persona 默认候选窗口为 300 轮；`target_budget.py` 再取最近 100 轮，并限制这段近期历史最多使用历史预算的 75%。默认历史预算为 16,000 个估算 token，近期轮次超出 75% 份额时从最早一轮开始裁掉，之后还会再次受总历史预算裁剪。因此设置 100 或 300 轮并不表示最终会发送 100 轮。

2. 当前 OLV 的“两轮稳定前缀”没有成为历史最前面的锚点。`targets.py` 将它传给 Persona 投影；`target_budget.py` 把保留锚点放入 `relevant_anchors`；`interfaces.py` 的 `_compile_messages` 先输出 `history/conversation`，再输出 `context/history_recall`。因此近期对话在前，稳定锚点在后。近期尾部一旦因 token 预算裁剪而左端移动，后置锚点无法保护历史前缀。

3. 本地样本日志验证了低命中现象。2026-12-09 22:36 左右，DeepSeek 主回复输入 7,272 tokens、命中 1,664 tokens，命中率 22.9%；相邻独立动作请求输入 4,022 tokens、命中 3,200 tokens，命中率 79.6%。同一时段另有主回复 8,291 / 1,664，约 20.1%。Persona 诊断显示 OLV 历史在这些样本中仅有 27–35 轮。可定位样本见 `data/logs/astrbot.log` 的 31,928、31,980、31,694、33,292 行附近。仓库日志样本主要截至 2026-12-10；用户这次重新部署后的约 20% 是当前运行反馈，不把旧样本冒充成新部署日志。

4. 动态上下文不是已证实的首要根因。渲染器把框架上下文放在对话历史之后，并通过 `_no_save` 排除在持久历史外；它会改变历史之后的后缀，却不改写前面的历史前缀。已知的首要问题是历史投影在 75% 近期子预算及总 token 预算下逐轮裁掉最旧轮次，并把相关锚点排在近期历史之后。还应检查 system 扩展、工具 schema、动态上下文和 Provider 序列化，使用相邻请求指纹确认是否存在其他更早的变化区段。

5. Provider 行为不能用一个缓存参数统一处理。DeepSeek 默认启用自动前缀缓存，并要求后续请求匹配已持久化的完整前缀单元；滚动删除历史会破坏后续共同前缀。MiniMax 官方文档描述自动前缀缓存、建议把动态信息放在消息末尾，并提供缓存用量字段；当前 Token Plan Anthropic 兼容端点仍需实测。Anthropic 原生适配器当前只在 system 文本末尾放 `cache_control`，未在增长中的历史上设置断点；Anthropic 显式断点最多回看 20 个内容块，历史断点必须逐轮前移，并考虑单轮新增块数超出回看窗口的情况。

## 目标结构

每次模型请求按以下逻辑结构构造。具体字段顺序按 Provider 的线上协议适配，不假设所有 Provider 的 wire 顺序相同。

```text
稳定 system / 人格规则 / 稳定工具定义
固定检查点摘要（如有）
从检查点位置开始连续追加的持久对话历史
本轮临时框架上下文、检索内容、时间状态、截图和当前用户消息
```

检查点处于稳定历史部分，并位于动态上下文之前。每轮新增消息只追加在持久历史末尾；时间、运行状态、检索、插件内容或截图不能插入或重写 system、检查点及已有历史。

### 1. 检查点加追加式历史

- 将热路径历史改成固定检查点加连续、按时间追加的原始对话尾部；移除 Persona 热路径中的相关性重排、散点锚点、75% 近期子预算裁剪和逐轮滚动裁剪。
- 历史软预算由模型上下文窗口扣除 system、工具、当轮动态输入及输出预留后计算；可设置显式上限。此策略成为上下文管理配置的来源，不再由 `max_context_length` 和目标内常量暗中缩小 Persona 历史。
- 最近至少 100 轮完整用户/助手对话是保留目标，不是忽略模型窗口的硬保证。只要窗口允许，就持续追加而不移动历史左端。达到软阈值后，仅当已有至少 50 轮可压缩旧历史时，才把最旧的 50 轮（或完整批次）合并到检查点，同时保留最近 100 轮原文。禁止为了始终恰好留下 100 轮，在每次新消息后删除一轮或更新摘要。
- 初始压缩阈值为历史可用预算的 75%，每批 50 轮；摘要预算和硬上限溢出处理也放入同一个「上下文管理策略」配置。若模型窗口不能同时容纳 100 轮、稳定提示和本轮输入，明确报告窗口约束及实际原文轮数，不得宣称达到了 100 轮。
- 检查点摘要只在批次边界更新；普通对话轮次只追加新消息。每次摘要记录覆盖的首尾消息位置，并增加 `history_epoch`。新会话、检查点更新及 Prompt 配置变化属于允许缓存重建的边界；普通轮次的既有历史前缀必须保持不变。
- 检查点按 AstrBot 规范会话标识持久化，与原始聊天记录分开；删除、清空、重置对话时级联清理。通过消息 ID 或稳定序号标明覆盖范围，事务提交后才推进 epoch；并发压缩使用会话锁或版本校验，失败时保留旧检查点和完整原文。
- 摘要复用项目现有压缩能力，不为每轮额外调用模型。压缩任务在批次边界触发并合并重复触发；后台摘要未完成时继续保留原文。若下次请求逼近硬窗口且摘要仍未完成，按显式溢出策略等待压缩或裁剪，并记录原因，不破坏原始数据库历史。

### 2. 稳定前缀与动态后缀

- 稳定人格、长期规则和稳定工具定义留在各 Provider 的稳定请求前缀；动态 system 扩展和工具集合变化必须纳入前缀变化诊断。
- 时间、运行状态、检索结果、临时记忆、插件运行时资料、截图和当前输入留在稳定历史之后，集中构成当前请求后缀。
- 本轮临时上下文继续不持久化；不把会变化的状态写回旧历史，也不把变量插入稳定 system 前缀。
- 工具定义按名称和 schema 做确定性序列化；Persona 不需要工具时不携带工具定义，避免无关工具变化使缓存前缀失效。
- 不同输出协议、思考配置、图片输入、工具选择和请求阶段分别记录缓存 cohort。Persona direct reply、final result、Router、Core Executor、动作请求不可混成一个命中率。

### 3. Provider 缓存策略

| Provider 路径 | 实施策略 |
| --- | --- |
| DeepSeek Chat Completions | 不增加虚构的缓存开关。保持 system、工具和历史字节级稳定；让历史前缀随会话只追加；当前轮动态数据放在尾部。使用 `prompt_cache_hit_tokens` 或 `prompt_tokens_details.cached_tokens` 记录服务端结果。 |
| MiniMax Token Plan / Anthropic 兼容 | 不发送未经确认的 Anthropic `cache_control` 参数。先确认当前 `https://api.minimaxi.com/anthropic` 请求实际返回 `cache_read_input_tokens` 和 `cache_creation_input_tokens`，并与 MiniMax Token Plan 用量页面核对。若自动缓存生效，沿用稳定前缀加动态后缀；若接口不返回缓存数据，就标记为“服务端未提供可核验指标”，不能宣称达到 90%。 |
| MiniMax 普通 API | 官方文档描述自动前缀缓存，并提供 Anthropic/OpenAI 两种用量字段。先按当前账户对应的地区域名和 API Key 类型核验，再使用缓存读取字段。不要从 Token Plan 额度推导普通 API 缓存折扣，反向也一样。 |
| Anthropic 原生 Messages API | 保留 system 稳定块断点，并在每轮“持久检查点 + 连续历史”的末尾、动态上下文之前设置增长中的历史断点；不得将断点放在临时尾部。按 20 内容块回看规则核验每轮新增块数，必要时使用允许的多个断点覆盖较长历史。记录 cache read、creation、uncached input。 |
| OpenAI、Gemini、Volcengine 等其他适配器 | 统一采集适配器已有的缓存读取统计；只有对应 Provider 官方文档明确支持时才发送控制字段。当前第一阶段不为没有缓存能力或用量字段的 Provider 伪造命中率。 |

MiniMax 当前 Token Plan 路径继承 `ProviderAnthropic`，请求发往 `https://api.minimaxi.com/anthropic`。官方 Prompt 缓存文档说明自动前缀缓存并展示缓存 usage 字段；但它不能证明此适配器所用端点会返回完整字段，也不能证明缓存 token 如何折算 Token Plan 订阅额度。先用当前端点的小样本核对实际 usage 和用量变化，再评估命中率及额度节省，两者作为不同结论。

### 4. 统一历史配置和诊断

在「上下文管理策略」中提供唯一的历史窗口与检查点策略来源。Persona、Personal Router、Personal Policy 和 Core Executor 都从这里读取生效窗口；需要保留目标差异时，只能使用同一配置组内显式展示的目标覆盖项，例如：

- `exact_recent_rounds`：主 Persona 默认保留 100 轮完整历史；
- `history_budget_mode`：默认按模型上下文窗口扣除 system、工具、当轮输入和输出预留后自动计算，也可设置显式上限；
- `checkpoint_trigger_ratio`：默认 75%；
- `checkpoint_batch_rounds`：默认每次合并最旧 50 轮；
- `checkpoint_summary_tokens`：检查点摘要预算；
- `target_overrides`：Router、Policy、Executor 的历史窗口覆盖，集中展示在同一配置组。

删除旧的独立历史长度设置和将通用 `max_context_length` 重复用作历史轮数 cap 的路径；保留 Provider 提供的真实模型上下文窗口作为容量上限，不提供旧 Prompt fallback。Router、Policy、Executor 最终都从同一策略投影历史；若使用较小窗口，其目标覆盖必须可见且写入诊断。主 Persona 路径采用最近 100 轮精确原文加固定检查点，不能再受 3,000 或 16,000 等历史 token 常量提前裁剪。

新增统一的 `DIAG prompt.cache` 记录，字段至少包含 provider ID、model、endpoint family、target、phase、stream 模式、总输入 tokens、cache read、cache creation/write、uncached input、加权命中率、输入模态、历史原文轮数、检查点 ID/epoch、裁剪原因、首个变化的 Prompt 区段和指标来源。请求阶段、模型、endpoint 及模态分组统计，并另给热会话加权总值。分段摘要只记录区段名称、长度和进程内 HMAC 指纹，不记录 Prompt 原文、对话正文、API Key 或完整会话 ID。

Anthropic 与 MiniMax Anthropic 兼容 usage 中，先核实实际响应对 `input_tokens`、`cache_read_input_tokens` 和 `cache_creation_input_tokens` 的定义；若 input 不含缓存读写，计算总输入时需将读写 token 加回。DeepSeek/OpenAI 兼容 usage 按总 prompt token 字段作为分母。若字段缺失，记录 `unavailable`，不能按零命中处理。

## 实施顺序

1. **采集线上基线**：统一记录 Provider usage 的请求阶段、总输入、读取、写入和未命中 token；核对 DeepSeek、MiniMax Token Plan 和 Anthropic 原生端点的真实字段，并按同模型、同阶段记录 30 轮基线。
2. **定位变化边界**：对稳定 system、工具、检查点、历史、动态上下文和当前输入生成脱敏摘要及指纹；比较相邻请求最早不同区段，确认历史左端裁剪以外是否还有更早变化。
3. **设计共享检查点存储**：按 AstrBot 规范会话 ID 保存摘要、覆盖消息位置和 epoch；保留原始聊天记录。明确删除、清空、重置、并发压缩及失败回滚语义。
4. **改造历史投影与统一配置**：移除 OLV 热路径的滚动裁剪、relevance anchor 和隐式 75% 近期子预算；用检查点加连续追加历史。Persona、Router、Policy、Executor 都从上下文管理策略派生历史视图。
5. **固定 Provider 序列化和断点**：稳定 system/persona/tool/history 序列化；动态上下文在持久历史之后。DeepSeek 不添加缓存参数；MiniMax 按当前订阅端点实际字段处理；Anthropic 在 system 与增长历史边界设置断点，并验证 20-block 回看限制。
6. **移除旧内部路径**：删除被取代的 `stable_history_prefix_turns`、逐轮 recent-token 裁剪和重复历史窗口来源，不新增旧 Prompt fallback 或过渡开关。
7. **用户实际验收**：完成必要的静态检查和 Prompt 结构边界校验后，由用户部署并连接 OLV 实测。用户负责真实对话体验；不增加大批模拟用例。

## 验收标准

- 同一个 Provider、model、endpoint、阶段、输出模式和固定配置下，连续 30 轮 OLV 主回复后，排除缓存建立轮次及明确的检查点重建边界，按 `sum(cache_read_tokens) / sum(total_input_tokens)` 计算的加权命中率目标为 90%；同时报告逐请求分布。
- DeepSeek 主回复、MiniMax Token Plan 主回复和 Anthropic 原生请求各自单独统计；不跨模型、阶段、endpoint 或模态平均。图片/截图请求单独报告，也纳入热会话总指标，不能静默排除。
- 100 轮上下文检查：最近 100 轮在 Provider 窗口允许时以完整用户/助手对出现；更老内容来自固定检查点；普通新消息不改变检查点摘要、历史已有前缀或左端位置。
- 新会话、模型/人格/工具配置变化、检查点压缩、缓存 TTL 过期时允许出现可解释的缓存下降；之后历史按序追加，命中率应恢复。检查点边界、图片和工具变化分别报告。
- 每轮普通对话没有额外摘要模型请求；前缀结构日志能指出最早变化区段；Prompt 正文不进入诊断日志。
- 服务端可能按完整前缀单元、缓存断点、TTL 和策略决定命中。若请求 cohort 未达到 90%，报告未达标、首个变化区段、usage 指标和服务端证据，不以代码结构正确代替线上命中。

## 风险与取舍

- 保留 100 轮会增加原始输入 token。缓存可降低重复前缀的处理量，但不能绕过上下文窗口，也不能保证降低所有 Provider 的套餐额度；首次请求、缓存失效和新摘要写入仍会增加未命中输入。
- 批量摘要可能压缩掉细节。原始历史完整保存在对话库中；模型只使用检查点摘要加最近 100 轮。检查点摘要只在批次边界更新，以控制语义损失和缓存重建频率。
- 结构稳定只能使请求具备缓存条件；最终命中受 Provider 缓存生命周期、服务负载、消息序列化、配置变化、缓存阈值和请求间隔影响。DeepSeek 的滚动前缀不能复用先前完整缓存单元；Anthropic 显式断点最多回看 20 个内容块。
- MiniMax Token Plan 的缓存命中率、订阅额度扣除规则和普通 API 定价不能互相推断。必须用当前端点 usage 和套餐用量数据验证。
- Prompt 重新排序会改变模型看到上下文的布局；实施时保留清晰的“框架事实不是用户指令”边界，并由用户按常见闲聊、截图和插件上下文场景做实际体验验收。

## 依据

- 本地代码：`astrbot/core/prompt/target_budget.py`、`astrbot/core/prompt/targets.py`、`astrbot/core/prompt/render/interfaces.py`、`astrbot/core/provider/sources/deepseek_source.py`、`astrbot/core/provider/sources/anthropic_source.py`、`astrbot/core/provider/sources/minimax_token_plan_source.py`。
- 本地样本：`data/logs/astrbot.log`，2026-12-09 至 2026-12-10。
- [DeepSeek Context Caching](https://api-docs.deepseek.com/guides/kv_cache/)：默认启用、完整前缀匹配和缓存持久化规则。
- [MiniMax Prompt Caching](https://platform.minimax.io/docs/api-reference/text-prompt-caching)：自动前缀缓存、动态信息放在消息末尾和缓存 usage 字段。
- [MiniMax Token Plan](https://platform.minimax.io/subscribe/token-plan)：订阅产品信息；不将其缓存额度规则外推到普通 API。
- [MiniMax 付费服务条款](https://platform.minimax.io/protocol/paid-agreement)：API Key 与订阅服务的边界；当前 Anthropic 兼容端点仍需实测。
- [Anthropic Prompt Caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)：显式/自动断点、20-block 回看、TTL 和 usage 字段。

确认这份计划后，再按上述顺序开始实现。
