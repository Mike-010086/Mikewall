# Mikewall 架构设计

本文档记录 Mikewall 的核心设计决策与取舍。定位与快速开始见
[README](../README.md)。

## 三个角色，严格分离

多 agent 系统最常见的失效模式不是模型不够聪明，而是职责糊在一起：
执行者自己定标准、自己干活、自己宣布完成。Mikewall 把三件事拆给三个角色，
且互不越界：

| 角色 | 职责 | 不做什么 |
| --- | --- | --- |
| Coordinator | 把目标包成/登记为闭环工单、派发、路由结果、记录状态 | 不亲自执行，不判定通过与否 |
| Worker | 在工单范围内用工具执行，提交结果与轨迹 | 不修改验收标准，不宣布自己通过 |
| Verifier | 按验收清单逐条核查产出 | 不看 Worker 的推理过程，不帮忙补救 |

三者之间只通过工单契约通信。可替换的是协议面：
`LLMClient`、`Verifier`、`Coordinator` 均为 Protocol，
实现可替换（如规则 Verifier → LLM-as-judge）而不影响另外两方；
`Worker` 是具体类，替换需按其接口做 duck-typing 适配。
当前 `SimpleCoordinator.plan` 只是把单个目标包成一张工单，
没有 LLM 拆解规划（未实现，见 README 路线图）。

## 工单契约

工单（`mikewall.core.ticket.Ticket`）是系统的最小工作单元，字段即契约：

- **title**：工单标题，必填非空。
- **background**：为什么做。Worker 缺上下文时会自行脑补，背景就是防脑补的。
- **scope**：能动什么、不能动什么。配合工具注册表，范围从"口头约定"
  变成"能力边界"——没注册给 Worker 的工具，它根本调不到。
- **goal**：做成什么样算完。
- **acceptance_criteria**：可逐条勾选的验收清单。**没有验收清单的工单
  在构造时就被拒绝**（`ValueError`），任何规划器都绕不过去。
- **constraints**：预算、时限、禁用动作等硬限制（可选，默认空列表）。

直接构造 `Ticket` 时 title/background/scope/goal 必填非空、
验收清单必填非空；经 `run_goal`/`plan` 路径时 background/scope
有默认值填充（title 默认取 goal），契约强度与直构不同。

状态机：`draft → ready → dispatched → running → submitted → verifying
→ done / conditional_pass / rejected`，`rejected → ready` 支持返工
（`run_goal`/`supervise` 默认自动返工，retry prompt 含上轮公开失败反馈，
隐藏项只给计数；预算跨轮累计），`rejected → appealed`
支持对验收清单本身申诉（机器复核/人工裁决后回
`done`/`conditional_pass`/`ready`/`rejected`，申诉三结果为
upheld/quarantined/rejected；机器复核无法裁决时争议停留在
`needs_human`、工单停留在 `appealed` 等人工裁决），
`rejected`/`appealed` 期间预算超限同样进入 `budget_exceeded`，
任意非终态可 `cancelled`（含 `appealed`）。
`conditional_pass` 是独立终态：仅当全部可判定项 PASS、且被隔离
（QUARANTINED）的只有显式 `critical=False` 的非关键项时成立；
验收项默认关键，关键项隔离不得 DONE，报告不宣称全部通过。
非法流转直接抛 `InvalidTransitionError`——状态错乱是编程错误，
不该被静默吞掉。每一次流转都记录进 `history` 审计轨迹。

## 独立验收与 fail closed

Verifier 只拿到工单契约与最终产出，看不到 Worker 的思维链。
这是刻意的：执行者的话术不该影响判定。

判定分四档（`CheckStatus`）：`PASS` / `FAIL` / `UNVERIFIABLE` /
`QUARANTINED`。无法机器核查的验收项（没有定义检查方式）判定为
UNVERIFIABLE（报告展示标签为 UNVERIFIED，不是 API 枚举名），
且整体不通过；QUARANTINED 是 flaky 隔离态——检查本身不稳定，
该项既不算过也不算不过，关键项隔离阻断放行、非关键项隔离
至多 `conditional_pass`。
原则是 **fail closed**：没查过绝不能看起来像查过。
这会倒逼验收清单写成可核查的形式，而不是"报告写得通顺"这类空话。

自定义 Verifier 的报告必须完整覆盖冻结清单：缺项/重复/多余、或同 ID
但规则内容（描述/检查/参数/可见性/critical）被换掉，一律按契约错误
拒绝、不交付。结构化规格在派发前校验参数，非法规格在 Worker 运行前
拒绝（隐藏规格只报计数）。检查选择上，`contains` 是子串匹配，
否定句与超长数字（"不是411而是412"、"4110"）都会误过；数值/短答案
用 `exact_answer`（整段恰好等于期望）或 `numeric_assert`。
`contains` 是 `AcceptanceCriterion.contains` 遗留字段（或 `supervise`
的 `contains:` 规格），不是 `check_type`，与 `check_type` 互斥；
写成 `check_type="contains"` 会被判 UNVERIFIABLE。

报告层同样不信任存储的整体判定：`passed`/verdict 由逐项结果与异常
（NOT_RUN、重复、不匹配、同 ID 换规则、关键项隔离、预算超限）重算，
构建、落盘、加载、渲染、事件重生成各入口一致。报告含交付物 hash、
清单版本/freeze hash、逐项证据与未知成本，可落盘
（`save/load_acceptance_report`）或重启后由事件日志重生成
（`acceptance_report_from_events`）；隐藏项始终只计数。传
`workspace_root` 时执行前后快照 diff 区分既有文件与本次产生，
但 diff 只证明窗口内变化、不证明作者身份，并发写入无法区分。

成本口径：provider 未报 usage 记未知（`cost_unknown`），token 总量
只是下限；用量调用后才知道，超预算停止不等于费用上限，
真限费靠 provider 侧 quota。

### 检查执行器与类型

结构化检查由 `mikewall.core.checks` 执行，`CHECK_TYPES` 共 8 种：
`exact_answer`（整段输出恰好等于期望）、`file_exists`、`file_hash`、
`json_schema`、`numeric_assert`、`csv_assert`、`command_exit`、
`pytest_run`。未知类型、非法参数、文件缺失/不可解析、命令跑不起来，
一律 UNVERIFIABLE（fail closed），不抛异常冒充通过。命令类检查
（`command_exit`/`pytest_run`）失败时重跑一次：两次都失败才是真
FAIL，结果不一致则判检查不稳定、隔离为 QUARANTINED。

### 隐藏验收与封存

验收项带可见性（`Visibility.PUBLIC` / `Visibility.HIDDEN`）：
公开项渲染进 Worker prompt，Worker 知道自己将被如何验收；
隐藏项只存在于 Verifier 侧，不进 prompt、不进工单的公开视图，
反馈只给未通过计数（不给 id/描述/期望值），防对公开清单过拟合。
清单在派发前冻结并哈希（带 per-ticket salt 的 freeze hash），
冻结后清单被改动则拒绝派发。运行期事件日志只记录加盐哈希与
公开计数，不记录隐藏项内容；完整记录在工单到达终态后才经
`unseal_audit` 解封审计——飞行中封存、事后可审计。

## 预算熔断

预算（`mikewall.core.budget.Budget`：`max_steps` / `max_tokens` /
`max_seconds`，至少声明一项）须在派发前显式声明在工单上或经
`supervise(budget=...)` 传入；不声明就没有预算熔断（`run_goal`
默认无预算）。任一上限被跨越即熔断：工单进入 `budget_exceeded`
终态，不再验收、不放行，哪怕部分产出看起来已完成。计量是协作式
的：在 LLM 调用边界计数，单个长调用可 overshoot；token 用量调用
返回后才知道，触发熔断的那次调用已全额计费，provider 未报
usage 时该部分记未知/下限、token 预算不会因未上报用量熔断
（步数/时长上限仍约束调用次数与时长）。熔断不是费用上限，
真限费靠 provider 侧 quota。

## 申诉通道

验收清单本身可能写错（期望值错误、检查不稳定、与任务矛盾），
fail-closed 会误判正确交付。被拒工单可经 `appealed` 对单条验收项
申诉（`mikewall.core.appeal`），裁决只有三结果：upheld（修订/
删除/降级该项、清单版本递增、旧清单哈希留痕，现有交付按新清单
重判，不必重做）、rejected（维持拒绝、回 `rejected` 返工；同一项
只能申诉一次，防刷）、quarantined（检查证实 flaky，隔离出判定）。
裁决顺序是机器复核在先（`machine_review`：重跑 flaky 主张、查
参数自相矛盾），机器定不了的升级人工（`needs_human`），不编造
裁决；清单与冻结哈希不符时直接拒绝申诉，不给篡改洗白。裁决者
与原 Verifier 须为不同角色。隐藏项只按 id 申诉，申诉不携带项
内容，日志对隐藏项证据脱敏，申诉通道不能变成探查封存期望的
探针。误拒按规格错误/flaky/真误拒三类分开统计，不合并。

## 工作区副本托管（staging）

`mikewall.core.staging` 提供副本级托管：Worker 在工作区副本里
运行（隐藏材料按 exclude 模式不进副本），产出经清单校验后才
`promote` 回真实工作区，或 `discard` 丢弃。**这是副本级隔离，
非 OS 沙箱**：它防相对路径读取与目录列举找到隐藏文件，不防同
用户进程按绝对路径探查，不用容器或独立 OS 用户；staging marker
可被同用户进程伪造（只是防误删的护栏，不是所有权证明）；
promote 的清单比对以 Verifier 侧保存的 manifest 为准，该 manifest
须留在副本之外；stage/promote 的保证只在 Worker 已停止、无并发
写入时成立，对活写入者存在 TOCTOU 缺口。符号链接从不复制、
从不跟随，promote 时发现符号链接即拒绝；promote 须显式
`confirm=True` 且清单完全一致，目标冲突默认整批拒绝。

## 事件日志

`mikewall.core.events.EventLog` 是追加式哈希链事件日志：工单
创建、清单冻结、状态流转、判定、预算熔断、申诉等生命周期事实
逐条追加，每条事件的哈希覆盖前一条，改写或抽删中间事件会在
replay 时暴露。裸哈希链防不了截断尾部与整链重算，须把
`head_hash` 锚定到日志写者改不了的地方再比对。存储后端是内存
（默认）或 SQLite（传路径，表层触发器拒绝 UPDATE/DELETE）；
JSONL 只是 `dump_jsonl`/`load_jsonl` 导入导出，不是存储后端。
事件日志须显式传入（`SimpleCoordinator(event_log=...)`，默认
`None` 时只有工单 `history` 与 Worker trace，无哈希链日志；
`supervise` 自建 coordinator 时默认挂内存日志）。日志是操作者侧
审计记录，飞行中不交给 Worker；隐藏项内容不进日志（见上）。

## supervise / report 入口

`supervise`（`mikewall.core.supervise`）是最小入口：一个目标 +
显式检查规格 → 闭环工单 → 派发/执行/验收 → 结果与验收报告。
检查规格从不猜测：只接受 `AcceptanceCriterion`、dict 规格或带
显式前缀的字符串（`exact_answer:` / `contains:` / `file_exists:` /
`pytest_run:`，可加 `hidden:` / `noncritical:` 前缀），自然语言
规格直接抛 `CheckSpecError`。执行器也不虚构：`coordinator=` /
`worker=` / `llm=` 三选一显式传入。报告（`mikewall.core.report`）
逐项给出 PASS/FAIL/UNVERIFIED/QUARANTINED/NOT_RUN 标签，隐藏项
只记计数，整体判定由逐项结果重算（见上）。

## Worker 循环

经典的工具调用循环，三个工程细节：

1. **契约渲染进 prompt**：Worker 始终看得见自己将被如何验收
   （仅公开项），验收清单不是事后才出现的突袭。
2. **工具失败回喂模型**：工具不存在、参数错误、执行报错都作为
   observation 返回，模型可在同一工单内自我纠正，而不是整单崩溃。
3. **步数上限**：`max_steps`（默认 8）是 Worker 自身的硬上限，
   耗尽时以失败结果提交给 Verifier 验收；这与声明 `Budget`
   超限不同——后者进 `budget_exceeded` 终态且不验收（见预算节）。
   两者都不保证单次 LLM 调用不挂起：调用终局靠 client timeout
   （`OpenAICompatibleClient` 默认 60s）。

## LLM 抽象层

所有模型调用走 `LLMClient` 协议。内置两个实现：

- `OpenAICompatibleClient`：标准库实现的 chat-completions 客户端，
  接 OpenAI 兼容的 chat-completions 端点（云厂商、本地 vLLM /
  Ollama），端点须支持 tool calling 才能用工具。
  API key 只从环境变量读（约定不写进代码；无 key 时不带
  Authorization 头，适配本地端点）。核心因此零依赖。
- `MockLLM`：脚本化响应，用于测试与离线演示。整个系统在无网络、
  无 key 时可端到端运行，CI 因此快速且确定。

## 工具安全

内置计算器用 `ast` 解析 + 运算符白名单求值，绝不使用 `eval`：
函数调用、属性访问、变量名一律拒绝，指数有上限防资源耗尽。
这是工具层的通用原则：**工具的输入来自模型，必须按不可信输入处理**。

工具带权限分级（只读 / 副作用 / 危险对外），审批门
（`mikewall.approval`）对危险动作暂停并请求人工确认，审批展示前
参数先脱敏；未声明分级的工具默认按危险处理（fail-closed）。
审批只在用 `GatedToolRegistry` + `ApprovalGate` 接线时生效，
普通 `ToolRegistry` 不拦截。fail-closed 细则无例外：拒绝、审批者
异常、审批超时、非法返回值（只有真正的 `True` 才放行，`"false"`/
`1` 等真值替身无效）、审计日志写失败，均不执行，Worker 收到
`ApprovalDenied` 作为 observation。审批逐次进行，批一次不批下次；
危险调用参数在询问前深拷贝冻结，执行的是冻结副本，无法深拷贝
的参数直接拒绝。

## 路线图对应的设计预留

- **memory**（占位，未实现）：已完成工单沉淀为情景记忆、
  规划前检索相似经验，是后续方向，当前包仅为占位。
- **approval**（已实现）：危险动作的人工审批门，见上。
- **observability**（占位，未实现）：传入 `EventLog` 后状态轨迹
  与执行步骤由事件日志记录（默认不传则只有工单 `history` 与
  Worker trace），token 用量由预算模块计量（provider 未报时为
  未知/下限）；看板未做。
- **evals**：冻结任务集与实验 harness 已就位，协议 v2 见
  `evals/PROTOCOL-v2.md`。宣称限定：A 组隐藏验收即 ground truth，
  未跑 A-no-hidden 对照与独立第三评分集前不宣称正确率提高；
  `not_evaluable` 的证伪条件不构成通过；human-time 为 ESTIMATE
  时不宣称净收益。当前功能冻结：只修缺陷/文档/验证，不加新机制，
  直至 v2 实验与报告完成。
