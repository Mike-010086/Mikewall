# Mikewall 架构设计

本文档记录 Mikewall 的核心设计决策与取舍。定位与快速开始见
[README](../README.md)。

## 三个角色，严格分离

多 agent 系统最常见的失效模式不是模型不够聪明，而是职责糊在一起：
执行者自己定标准、自己干活、自己宣布完成。Mikewall 把三件事拆给三个角色，
且互不越界：

| 角色 | 职责 | 不做什么 |
| --- | --- | --- |
| Coordinator | 把目标拆成闭环工单、派发、路由结果、记录状态 | 不亲自执行，不判定通过与否 |
| Worker | 在工单范围内用工具执行，提交结果与轨迹 | 不修改验收标准，不宣布自己通过 |
| Verifier | 按验收清单逐条核查产出 | 不看 Worker 的推理过程，不帮忙补救 |

三者之间只通过工单契约通信。任何一方的实现都可以替换
（规则 Verifier → LLM-as-judge、简单 Coordinator → LLM 规划器），
而不影响另外两方。

## 工单契约

工单（`mikewall.core.ticket.Ticket`）是系统的最小工作单元，字段即契约：

- **background**：为什么做。Worker 缺上下文时会自行脑补，背景就是防脑补的。
- **scope**：能动什么、不能动什么。配合工具注册表，范围从"口头约定"
  变成"能力边界"——没注册给 Worker 的工具，它根本调不到。
- **goal**：做成什么样算完。
- **acceptance_criteria**：可逐条勾选的验收清单。**没有验收清单的工单
  在构造时就被拒绝**（`ValueError`），任何规划器都绕不过去。
- **constraints**：预算、时限、禁用动作等硬限制。

状态机：`draft → ready → dispatched → running → submitted → verifying
→ done / rejected`，`rejected → ready` 支持返工，`rejected → appealed`
支持对验收清单本身申诉（机器复核/人工裁决后回 `done`/`ready`/`rejected`），
任意非终态可 `cancelled`，预算超限进入 `budget_exceeded` 终态。
非法流转直接抛 `InvalidTransitionError`——状态错乱是编程错误，
不该被静默吞掉。每一次流转都记录进 `history` 审计轨迹。

## 独立验收与 fail closed

Verifier 只拿到工单契约与最终产出，看不到 Worker 的思维链。
这是刻意的：执行者的话术不该影响判定。

判定分三档：`PASS` / `FAIL` / `UNVERIFIED`。无法机器核查的验收项
（没有定义检查方式）判定为 UNVERIFIED，且整体不通过。
原则是 **fail closed**：没查过绝不能看起来像查过。
这会倒逼验收清单写成可核查的形式，而不是"报告写得通顺"这类空话。

## Worker 循环

经典的工具调用循环，三个工程细节：

1. **契约渲染进 prompt**：Worker 始终看得见自己将被如何验收，
   验收清单不是事后才出现的突袭。
2. **工具失败回喂模型**：工具不存在、参数错误、执行报错都作为
   observation 返回，模型可在同一工单内自我纠正，而不是整单崩溃。
3. **步数预算**：`max_steps` 硬上限，超限以失败结果提交给 Verifier，
   保证每张工单都有确定的终局，不存在无限循环烧 token。

## LLM 抽象层

所有模型调用走 `LLMClient` 协议。内置两个实现：

- `OpenAICompatibleClient`：标准库实现的 chat-completions 客户端，
  兼容任意 OpenAI 协议端点（云厂商、本地 vLLM / Ollama）。
  API key 只从环境变量读。核心因此零依赖。
- `MockLLM`：脚本化响应，用于测试与离线演示。整个系统在无网络、
  无 key 时可端到端运行，CI 因此快速且确定。

## 工具安全

内置计算器用 `ast` 解析 + 运算符白名单求值，绝不使用 `eval`：
函数调用、属性访问、变量名一律拒绝，指数有上限防资源耗尽。
这是工具层的通用原则：**工具的输入来自模型，必须按不可信输入处理**。

工具带权限分级（只读 / 副作用 / 危险对外），审批门
（`mikewall.approval`）对危险动作暂停并请求人工确认，审批展示前
参数先脱敏；未声明分级的工具默认按危险处理（fail-closed）。

## 路线图对应的设计预留

- **memory**（占位，未实现）：已完成工单沉淀为情景记忆、
  规划前检索相似经验，是后续方向，当前包仅为占位。
- **approval**（已实现）：危险动作的人工审批门，见上。
- **observability**（占位，未实现）：状态轨迹、执行步骤与 token
  用量已由 core 的事件日志与预算模块记录；看板未做。
- **evals**：冻结任务集与实验 harness 已就位；通过率结论以
  实验报告的预登记口径为准，样本不足时只报中间数、不下定论。
