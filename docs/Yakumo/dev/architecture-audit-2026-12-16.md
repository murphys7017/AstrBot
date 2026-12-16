# 全仓架构审阅记录：2026-12-16

本记录是全仓精简工作的第一轮源码与文档校准，不是完成全仓逐符号审计的声明。范围覆盖架构入口、当前状态页、运行时依赖示意图、event.extra/输出 owner 清单，以及相关 Core、Interaction、Executor、Dashboard 源码入口。

没有修改运行时行为，也没有把静态搜索无命中当作删除依据。工作区已有未提交源码、测试和用户数据；本轮仅编辑下列架构文档。

## 当前架构轮廓

AstrBot/AG99 当前是一个进程内装配的模块化单体。`main.py` 进入 `InitialLoader` 和 `AstrBotCoreLifecycle`，由组合根创建配置、数据库、Provider、平台 Adapter、插件、Pipeline、Personal Runtime、Core、Dashboard 和后台服务。平台事件通过 EventBus/Pipeline 进入 Interaction；Personal Runtime 管理 turn 准入和仲裁，Prompt 负责上下文编译，Core 执行器处理被委派任务，Persona Expression 统一形成用户可见表达，Interaction Output Controller 协调输出及投递回执。插件和平台仍是主要扩展边界，Dashboard 与 Core 共享同一运行时和生命周期。

这描述的是主要职责和运行路径，不是完整静态 import 图，也不意味着每条输出路径都已端到端统一。模块边界以源码和 [`README.md`](../README.md)、[`current-state.md`](../current-state.md) 为准。

## 本轮确认

| 领域 | 源码证据 | 当前判断 | 下一步 |
|---|---|---|---|
| 启动与装配 | `astrbot/core/initial_loader.py`、`core_lifecycle.py` | 组合根集中创建并持有主要运行时对象；模块级架构仍是单体运行时 | 后续画清初始化、重载、关闭及后台任务所有权 |
| Executor | `astrbot/core/executors/registry.py`、`assembly.py`、`coordinator.py`、`interaction/executor_result_bridge.py` | Native 与 Codex CLI 已注册；`ExecutorRun`、协调器和结果桥已存在 | Native 用户可见输出仍走专用路径；外部增量输出和资产交付未统一 |
| Interaction 状态 | `interaction/turn_state.py` 及 `current-state.md` 记录 | 多类 turn 状态已有 typed owner；extra 仍包含兼容投影及临时绑定 | 逐 key 盘点读写、动态消费者和插件兼容面；不按旧 key 数量推断冗余 |
| 输出与投递 | `interaction/output_controller.py`、`turn_state.py` | `output_delivery_receipts` 已由 Controller 写入 TurnState；完成反馈会读取回执 | 核实所有输出源、Artifact、Delayed Delivery 与真实 Adapter 的语义覆盖 |
| Dashboard | `astrbot/dashboard/services/` | 18 个 Service 文件引用 `AstrBotCoreLifecycle`；这证明存在直接依赖面，但不代表每个服务都应移除该依赖 | 分析服务实际读取面和组合根，再挑一个低耦合路由域做试点评估 |
| Plugin Context | `astrbot/core/star/context.py` | 构造时聚合多个 Core 服务，并拥有按插件生命周期清理的多类扩展注册表；它是明确的公开 SDK 边界 | 先区分产品必需的插件能力与生命周期/所有权职责，不将 API 数量或文件长度视作冗余 |
| 文档图 | `dev/runtime-dependency-structure.mmd` | 旧图将静态依赖与运行时关系混画，并保留已过期的 executor/receipt 缺口及 key 数 | 已改为标注运行时关系示意，并更新已确认状态和剩余缺口 |
| 数据库统计接口 | `BaseDatabase.get_platform_stats()`、SQLite 实现 | 当前仓库未发现调用方；Dashboard 使用 `get_platform_stats_history()`，其查询语义也不同 | 检查第三方 BaseDatabase 实现和插件消费者；在确认公共兼容范围前不删除 |

## 提交审阅：`9dd929928`

该提交让平台统计按 Adapter 实例 ID 存储，同时单独保存 Adapter 类型；统计页面按类型合并多实例，并对旧 `unknown` 类型记录回退使用原名称。SQLite 查询排序增加主键作为同一时间戳下的稳定次序。本次源码审阅未发现明显的行为回归。

提交新增 `tests/unit/test_metrics.py` 覆盖两个同类型实例分开持久化，以及关闭遥测上传时本地统计仍保存。使用仓库虚拟环境运行 `.\.venv\Scripts\python.exe -m pytest tests/unit/test_metrics.py -q`，结果为 1 passed、2 条 `aiosqlite` 日期适配弃用警告。`uv run --no-sync pytest ...` 在当前环境因脚本路径规范化失败；改用仓库虚拟环境后已完成该定向测试。

## 提交审阅：`94387d239`

元数据新增字段在 `StarMetadata -> PluginManager -> PluginService -> PluginDetailPage` 有完整传递；前端外链只接受 HTTPS，元数据解析会过滤未知链接类型。新增的脱敏与元数据解析定向测试通过：2 passed。

**发现（中）：代理凭据仍会写入日志。** `log_connection_failure()` 现在对失败异常中的 URL 做隐藏，但同文件 `create_proxy_client()` 仍在 `network_utils.py:105` 记录完整 `proxy` 值。如果 Provider 配置使用 `https://user:password@proxy/...`，客户端创建时仍会把凭据写入 info 日志；新增测试只检查失败日志，不覆盖这个创建日志。建议移除完整 URL 输出，或只记录“已配置代理”及脱敏后的 host/端口。该日志语句在本提交前已存在，因此这是本提交脱敏目标未覆盖的相邻安全问题，不是本提交新增的泄露路径。

## 提交审阅：`0a3f54065`

抽查 MCP 输入 schema 递归归一化、UTF-8/BOM 需求文件读取、共享偏好迁移、固定大小分块终止、EPUB 外链过滤、错误脱敏和 T2I 网络渲染及取消处理，未发现明显实现回归。

定向运行该提交相关测试文件：120 passed、1 failed。唯一失败为 `tests/test_pip_installer.py::test_find_missing_requirements_skips_unmatched_markers`：夹具写入 `sys_platform == "win32"`，本轮运行环境正是 Windows，marker 因而匹配，解析器将包列为缺失与测试预期冲突。该测试假定了非 Windows 平台；应在非 Windows 环境复核或让测试显式固定 marker 环境。其余相关用例通过。

## 提交审阅：`bcbb2433b`

审阅聊天会话切换预取、toast 队列 key、外链 `noopener noreferrer` 和 T2I 模板依赖更新，未发现明显问题。`DocumentDetail` 的分块请求序号检查能阻止旧响应覆盖新页数据，并只让最新请求结束 loading 状态。该提交未运行独立浏览器验收；现有审阅为源码检查。

## 提交审阅：`ff6492a90`

请求形状诊断在 DEBUG 级别下计算消息/工具组件的进程内 HMAC 指纹，只在日志写入摘要、长度、组件序号和每进程随机盐化的会话键；缓存 cohort 通过 response request ID 关联。原始消息文本和会话 ID没有直接格式化进日志。内存比较表限制为 256 项和 15 分钟，不落盘。

运行 `tests/test_tool_loop_agent_runner.py -k prompt_cache_cohort_log`，2 passed。该测试验证缓存 usage 日志，没有直接覆盖新加入的 `log_prompt_request_shape()` 的多模态脱敏、差异计算、TTL/LRU 和并发访问；建议补充直接边界验证，尤其确认嵌套 image/audio URL 与任意第三方 schema 不会进入日志。

**发现（中）：DEBUG 判断没有阻止生产请求上的指纹开销。** `cache_diagnostics.py` 用 `logger.isEnabledFor(logging.DEBUG)` 决定是否序列化并 HMAC 完整 messages/tools/选项；但 `LogManager.GetLogger()` 将命名 logger 的级别固定设为 DEBUG，而实际 console/file sink 才按配置过滤日志。因此即使部署日志级别为 INFO，provider 请求仍会同步构造和散列整个 payload，只是后续 DEBUG 输出被 sink 丢弃。建议用显式诊断开关或可验证的 sink/log-level 状态保护计算，并测量大 Prompt 开销。

## Prompt history/checkpoint 提交审阅：`dc37859c4`

检查 Prompt target 预算、最近历史投影、异步 checkpoint 生成和 cache cohort 接入。`tests/unit/test_prompt_targets.py` 结果为 47 passed。源码搜索未找到覆盖 checkpoint 阈值触发、并发更新、前缀 digest 失配、任务失败重试或重启恢复的测试；现有 `test_conversation_checkpoint.py` 覆盖的是消息对象的 checkpoint 编解码，不是数据库 collector 生命周期。由于这条路径写持久化摘要并影响后续 Prompt 上下文，应把这些生命周期案例列入必要验收后再宣称 checkpoint 稳定。

## 提交审阅：`90f6eb9ff`

该提交在 WebChat 标题、知识库分块修复、记忆分析器、历史 checkpoint、图片描述、JSON 恢复及插件 `Context.llm_generate()` 这些辅助请求后记录 cache cohort，并让缺失/非整数 usage 直接跳过日志，避免诊断代码因不完整 Provider 响应中断调用。审阅源码未发现会改变这些请求业务结果的新增分支。

覆盖边界是逐提交演进的：当时的改动没有覆盖上下文压缩、Core Router 和 Personal Policy；之后 `dc37859c4` 与 `a1024178b` 已分别给这些路径加入 cohort 记录。因此当前主要内部辅助调用均有归类，但尚不能据此断言所有插件自定义 Provider 调用都经过公共诊断入口。`PromptJsonMemoryAnalyzer` 的流式实现只保留最后一个带 usage 的响应；若 Provider 只在较早 chunk 提供累计 usage，最终日志可能缺失或低报，需结合各 Provider 的流式 usage 契约确认。

现有直接测试覆盖正常 usage 格式和不可用 usage 被忽略；没有针对该提交新增调用点的日志验收，也没有覆盖流式 usage 在首/末 chunk 的边界。使用虚拟环境运行 `tests/test_tool_loop_agent_runner.py -k prompt_cache_cohort_log`，2 passed。

## 提交审阅：`416c9d8bc`

Agent fallback 在切换 Provider 前依据已知 context window 跳过明显过小的候选，并保留主 Provider 首次失败信息；候选按对象身份去重，已产生可见流式内容后不再重试空输出。源码行为与两项新增 runner 验收及 runner 状态恢复逻辑一致，未发现明显回归。针对当前分支已有测试运行 `tests/test_tool_loop_agent_runner.py -k "fallback_skips_oversized or fallback_provider_used"` 时，相关旧测试通过，但当前分支没有 `fallback_skips_oversized` 用例；因此超限跳过和首错保留的新增关键行为在当前 checkout 中没有直接 runner 回归保护。`tests/unit/test_astr_main_agent.py -k fallback_context_limits` 结果为 2 passed，验证候选窗口从模型元数据解析并传入 runner。以上是验收覆盖缺口，不是已确认的运行故障。

## event.extra 盘点边界

在 `astrbot/core/interaction`、`pipeline`、`prompt` 和 `astr_main_agent.py` 的定向静态搜索中，`get_extra()`/`extra[...]` 共命中 273 处。该数包含重复访问及不同语义字段，不等于独立 key 数；它也不覆盖插件仓库、反射、字符串注册、配置驱动加载或外部消费者。

已知 `provider_request` 至少承载三种不能混为一谈的用途：Main Agent 规范请求、Agent lifecycle Hook 的临时暴露，以及插件交给 Core 的请求。它仍是后续最值得沿调用链核实的候选，但移除共享 extra 前必须把三种路径分别显式传递，并确认插件兼容策略。

## 风险排序

1. **高：** 输出终态及历史由多个协作组件共同完成。先追踪普通消息、流式、插件 Artifact、延迟投递和主动输出的 identity、失败、取消及历史提交；没有链路证据前不合并 Controller 或删除 Event 拦截。
2. **高：** 插件 `Context` 是公开扩展面。先枚举 API、持有对象、注册能力、动态调用和代表性外部消费者；新边界采用渐进兼容。
3. **中高：** Dashboard Service 直接依赖 CoreLifecycle。依赖事实已确认，但重构收益需要逐服务评估；从依赖窄且验收明确的服务切入。
4. **中：** event.extra 双轨状态和 `provider_request` 临时覆盖。应以字段/语义为单位收口，避免按字段总量刷删减指标。
5. **中：** 基础依赖可能包含可选 Provider、平台或媒体能力。尚未完成依赖功能映射，不据此直接改 extras 或安装行为。
6. **低：** 文档陈旧和确认无人使用的纯转发代码。依赖图陈旧部分已校准；其他转发层仍需消费者证据，文件长度本身不构成问题。

## 下一批工作

1. 以 `IdentityService` 为只读样本：目前构造时接收整个 CoreLifecycle，但请求只访问其 `identity_candidate_registry` 和 `db`；API 装配由 `dashboard/api/app.py` 传入 Core。形成这两个依赖的窄接口提案，并核对 CoreLifecycle 对 registry 的所有权仍由 EventBus 使用。
2. 为 `provider_request` 的三条用途分别记录创建者、传递路径、读取者、临时范围和兼容消费者。
3. 以只读身份候选服务为样本，列出 Dashboard Service 依赖、实际读取面、组合根装配和行为验收；先形成边界试点提案。
4. 抽查插件 Context 的公开方法与动态注册入口，建立外部消费者验证方法。
5. 选取普通消息、流式输出、Artifact/延迟输出各一条路径，沿 receipt 追踪到历史提交和 turn completion。
6. 复核 `BaseDatabase.get_platform_stats()`：当前仓库搜索仅找到接口和 SQLite 实现，未发现生产调用者；盘点它与 `get_platform_stats_history()` 的契约差异及可能的外部实现消费者，再判断是否为死接口。
7. 每项审计结果注明源码证据、静态搜索限制、未验证运行场景和建议验收；之后才提出具体删除/迁移批次。

## 本轮文档变更

- 校准 [`runtime-dependency-structure.mmd`](runtime-dependency-structure.mmd)：标明其为运行时关系示意，更新 Executor、receipt 和 extra 状态。
- 在 [`event-extra-owner-inventory.md`](event-extra-owner-inventory.md) 与 [`output-runtime-owner-inventory.md`](output-runtime-owner-inventory.md) 追加 2026-12-16 校准记录，保留旧阶段内容用于追溯。
- 审阅提交 `9dd929928`：源码未见明显回归；其新增定向测试通过。
- 审阅提交 `94387d239`：新增两项定向测试通过；发现代理创建日志仍可能输出 URL 凭据，已记录为待修复项。
- 审阅提交 `0a3f54065`：相关测试 120 通过；1 项因测试将 Windows marker 当作不匹配而失败，未发现代码回归。
- 审阅提交 `bcbb2433b`：源码检查未发现明显问题；浏览器交互未验证。
- 审阅提交 `ff6492a90`：缓存 cohort 定向测试 2 通过；发现 DEBUG logger 级别检查无法阻止生产请求上的同步指纹开销；新请求形状指纹功能缺少直接测试，未发现内容写入日志。
- 审阅提交 `dc37859c4`：Prompt target 测试 47 通过；持久化 checkpoint 生命周期缺少直接测试。
- 审阅提交 `90f6eb9ff`：cohort 日志边界测试 2 通过；辅助调用覆盖随后由相邻提交补全，流式 usage 与新增调用点缺少直接验收。
- 审阅提交 `416c9d8bc`：Agent 窗口元数据装配测试 2 通过；当前 runner 测试未覆盖超限跳过和主错误保留场景。
- 本轮未删除源码、改变公开 API 或修改持久化格式。
