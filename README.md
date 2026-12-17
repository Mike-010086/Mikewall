# Mikewall

**给 agent 任务加一层质量管理：工单契约、独立验收、人工审批门。**

一句话：agent 说「做完了」不算数——验收清单在派活前冻结，独立 Verifier
逐条核查产出，危险动作先经人工审批，预算超限自动熔断，全程留痕。
验收被证明，意图不冒充。

Mikewall 把多 agent 协作从"一段 prompt 派给一个 agent"变成工程化的闭环流程：
主协调（Coordinator）把目标拆成带验收标准的**闭环工单**，Worker agent 带工具执行，
独立 Verifier 按验收清单逐条核查，经验沉淀进记忆，花钱/对外发送/不可逆动作走人工审批门，
全程 trace 可观测、token 成本可记账。

## 为什么做这个

用过主流 agent 框架后，最痛的三个问题是：

1. **任务没有契约**：派活就是一段 prompt，做成什么样算完没人说得清；
2. **执行者自检充数**：agent 说"完成了"就算完成，没有独立复核；
3. **危险动作没人把关**：发消息、花钱、删数据和读文件走同一条通道。

Mikewall 的回答是把真实团队的管理纪律写进框架：

- **工单契约**：每张工单必须包含背景 / 范围 / 目标 / 可勾选验收 / 约束。
  没有验收清单的工单**构造不出来**——"缺验收不派发"是代码约束，不是文档约定。
- **独立验收**：Verifier 只看工单契约与最终产出，不看 Worker 的推理过程；
  无法机器核查的验收项判定为 UNVERIFIED 并整体不通过（fail closed），
  绝不让"没查"冒充"查过"。
- **人工审批门**：工具按权限分级，只读与普通副作用自动执行，
  花钱、对外发送、不可逆动作暂停等人工确认。
- **全程可观测**：工单状态流转、每一步工具调用、token 用量全部留痕。

与 LangGraph / CrewAI 的定位差异：它们解决"agent 怎么编排"，Mikewall 解决
"任务怎么派、怎么验收、怎么把关"——Mikewall 更像一套带纪律的派单与验收机制，而不是又一个图引擎。

## 架构

```mermaid
flowchart LR
    Goal[目标] --> Coordinator
    Coordinator -->|闭环工单| Worker
    Worker <-->|工具调用| Tools[工具集<br/>权限分级]
    Worker -->|提交结果| Verifier
    Verifier -->|通过| Done[关闭工单]
    Verifier -->|不通过| Coordinator
    Tools -.危险动作.-> Approval[人工审批门]
    Approval -.放行/拒绝.-> Tools
    Coordinator <--> Memory[情景记忆]
    Worker -.trace/成本.-> Obs[可观测]
```

| 模块 | 职责 | 状态 |
| --- | --- | --- |
| `mikewall.core` | Ticket 契约与状态机、Coordinator、Worker 循环、Verifier、LLM 抽象层 | ✅ 已实现 |
| `mikewall.core.checks` | 验收检查执行器：文件/JSON/CSV/数值/命令/pytest 等检查，fail-closed | ✅ 已实现 |
| `mikewall.core.budget` | 步数/token/时间预算与熔断 | ✅ 已实现 |
| `mikewall.core.events` | 哈希链事件日志（内存/SQLite/JSONL）与 replay | ✅ 已实现 |
| `mikewall.core.appeal` | 验收申诉：机器复核、人工裁决、清单升版重判 | ✅ 已实现 |
| `mikewall.core.staging` | 工作区副本托管：隔离副本、清单校验、promote/discard | ✅ 已实现 |
| `mikewall.tools` | 工具协议、注册表（能力边界）、内置计算器 | ✅ 已实现（内置工具仅计算器） |
| `mikewall.approval` | 人工审批门：权限分级、参数脱敏、危险动作拦截与放行 | ✅ 已实现 |
| `mikewall.memory` | 情景记忆：历史工单经验的存储与检索 | 🚧 占位，未实现 |
| `mikewall.observability` | trace 看板 | 🚧 占位，未实现（事件日志与预算记账在 core） |

核心零依赖：LLM 客户端走 OpenAI 兼容 HTTP 接口（标准库实现），可接任意厂商或本地模型；
API key 只从环境变量读取，永不进代码仓库。

## 快速开始

一条命令看完整闭环（离线、不需要 API key，确定性 mock 模型）：

```bash
pip install -e . && python examples/demo.py
```

更多演示：

```bash
python examples/quickstart.py      # 完整生命周期演示
python examples/approval_gate.py   # 审批门拦截演示
python examples/budget_limit.py    # 预算熔断演示
```

适合：已经有 agent/模型调用、缺「派活契约 + 独立验收 + 审批把关」这一层的团队；
可嵌入现有编排（LangGraph/CrewAI 等）作工单层使用。
不适合：需要图编排引擎、并行多 Worker 调度、情景记忆或 trace 看板的场景
（这些未实现，见路线图）；多数简单场景一段胶水代码就够，不必引入本库。

输出会展示工单的完整生命周期、执行轨迹与独立验收报告。

接真实模型时，把示例里的 `DemoLLM` 换成：

```python
import os
from mikewall.core.llm import OpenAICompatibleClient

llm = OpenAICompatibleClient(
    model="gpt-4o-mini",                      # 或任意 OpenAI 兼容模型
    base_url="https://api.openai.com/v1",     # 或本地 vLLM / Ollama
    api_key_env="MIKEWALL_LLM_API_KEY",        # key 放环境变量
)
```

最小用法：

```python
from mikewall import AcceptanceCriterion, SimpleCoordinator, Worker
from mikewall.tools import CalculatorTool, ToolRegistry

coordinator = SimpleCoordinator(
    worker=Worker(llm=llm, tools=ToolRegistry([CalculatorTool()]))
)
outcome = coordinator.run_goal(
    goal="计算 17 * 24 + 3，并给出最终数值。",
    acceptance_criteria=[
        AcceptanceCriterion(description="最终答复包含正确结果 411", contains="411")
    ],
)
print(outcome.ticket.status, outcome.report.summary())
```

## 极简入口与验收报告

`supervise()` 是最小入口：给目标、显式验收规格和执行器，返回结果与
交付验收报告（Markdown + 结构化 dict/JSON，逐条 PASS/FAIL/证据、
预算用量、事件轨迹；隐藏验收项只记计数不泄内容）。

```python
from mikewall import Budget, supervise

result = supervise(
    "计算 17*24+3",
    ["contains:411"],            # 显式规格；自然语言检查会被明确拒绝，不猜测转换
    llm=my_llm,                  # 或 worker=... / coordinator=...
    budget=Budget(max_steps=10),
)
print(result.passed, result.report_markdown)
```

已有 outcome 时可用 `build_acceptance_report` / `render_acceptance_report`
单独出报告。报告是 operator 侧记录，在途不要给 Worker 看。

## 开发

```bash
pip install -e ".[dev]"
pytest          # 全部离线运行，mock LLM 驱动
ruff check .
docker build -t mikewall . && docker run --rm mikewall   # 一键跑示例
```

## 路线图

- [x] **工单层核心**：Ticket 契约与状态机、单 Worker 工具循环、规则 Verifier、CI
- [x] **验收与治理**：检查执行器、预算熔断、哈希链事件日志、申诉通道、审批门、工作区副本托管
- [x] **evals 任务集**：冻结任务集与实验 harness（结果以实验报告口径为准，不预设结论）
- [ ] **多 Worker 并行与 LLM 规划**：并行派发、LLM 拆解规划、LLM-as-judge 验收（未实现）
- [ ] **记忆与看板**：情景记忆检索、trace 看板（占位，未实现）

## License

MIT
