# Mikewall

**给 agent 任务加一层质量管理：工单契约、独立验收、人工审批门。**

一句话：agent 说「做完了」不算数——验收清单在派活前冻结，独立 Verifier
逐条核查产出；危险动作经 `GatedToolRegistry` 接入审批门后暂停等人工
确认（普通 `ToolRegistry` 不拦截），声明 `Budget` 后预算超限熔断，
工单 history 与 Worker trace 留痕（传入 `EventLog` 后另有哈希链事件
日志）。验收可执行、可追踪；没查过的不冒充查过。

Mikewall 把 agent 协作从"一段 prompt 派给一个 agent"变成工程化的闭环流程：
主协调（Coordinator）把单个目标包成带验收标准的**闭环工单**（LLM 拆解
规划未实现，见路线图），Worker agent 带工具执行，独立 Verifier 按验收
清单逐条核查，花钱/对外发送/不可逆动作在接入审批门后走人工确认，
工单 history 与 Worker trace 留痕，token 用量可记账（provider 未报
usage 时为未知/下限，见下文成本口径）。当前是 Coordinator / Worker /
Verifier 角色分离、单 Worker 顺序执行；多 Worker 并行未实现。

## 为什么做这个

用过主流 agent 框架后，最痛的三个问题是：

1. **任务没有契约**：派活就是一段 prompt，做成什么样算完没人说得清；
2. **执行者自检充数**：agent 说"完成了"就算完成，没有独立复核；
3. **危险动作没人把关**：发消息、花钱、删数据和读文件走同一条通道。

Mikewall 的回答是把真实团队的管理纪律写进框架：

- **工单契约**：`Ticket` 必填非空的 title / background / scope / goal，
  验收清单必填且构造期强制非空；constraints 可选（默认空列表）。
  没有验收清单的工单**构造不出来**——"缺验收不派发"是代码约束，不是文档约定。
  经 `run_goal` / `plan` 派发时 background / scope 有默认值填充，
  契约强度与直接构造 `Ticket` 不同。
- **独立验收**：Verifier 只看工单契约与最终产出，不看 Worker 的推理过程；
  无法机器核查的验收项判定为 `UNVERIFIABLE`（报告中展示为 UNVERIFIED）
  并整体不通过（fail closed），绝不让"没查"冒充"查过"。判定共四档：
  PASS / FAIL / UNVERIFIABLE / QUARANTINED（检查本身不稳定被隔离）。
- **人工审批门**：工具按权限分级；经 `GatedToolRegistry` + `ApprovalGate`
  接线后，只读与普通副作用自动执行，花钱、对外发送、不可逆动作暂停等
  人工确认。普通 `ToolRegistry` 不拦截危险工具（接线示例见
  `examples/approval_gate.py`）。
- **留痕与记账**：工单状态流转（history）与每一步工具调用（Worker trace）
  留痕；传入 `EventLog` 后另有哈希链事件日志（`supervise()` 自建
  Coordinator 时默认挂内存日志，直接构造 `SimpleCoordinator` 时需显式
  传入）。token 用量可记账，provider 未报 usage 时记为未知、总量只是下限。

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
```

情景记忆与 trace 看板为占位模块，未实现，不在上图中（见模块表）。

| 模块 | 职责 | 状态 |
| --- | --- | --- |
| `mikewall.core` | Ticket 契约与状态机、Coordinator、Worker 循环、Verifier、LLM 抽象层 | ✅ 已实现 |
| `mikewall.core.checks` | 验收检查执行器：文件/JSON/CSV/数值/命令/pytest 等检查，fail-closed | ✅ 已实现 |
| `mikewall.core.budget` | 步数/token/时间预算与熔断（声明 `Budget` 后生效） | ✅ 已实现 |
| `mikewall.core.events` | 哈希链事件日志（内存/SQLite 持久化，JSONL 导入导出）与 replay | ✅ 已实现 |
| `mikewall.core.appeal` | 验收申诉：机器复核、人工裁决、清单升版重判 | ✅ 已实现 |
| `mikewall.core.staging` | 工作区副本托管：隔离副本、清单校验、promote/discard（副本级隔离，非 OS 沙箱） | ✅ 已实现 |
| `mikewall.core.supervise` | 极简入口 `supervise()`：目标+显式验收规格+执行器，一次调用出结果与报告 | ✅ 已实现 |
| `mikewall.core.report` | 验收报告：逐条判定与证据、落盘/加载、事件日志重生成 | ✅ 已实现 |
| `mikewall.core.snapshot` | 工作区快照与执行前后 diff（`workspace_root`） | ✅ 已实现 |
| `mikewall.errors` | 统一异常层级：`MikewallError` 基类、`LLMError` 包装客户端失败 | ✅ 已实现 |
| `mikewall.tools` | 工具协议、注册表（能力边界）、内置计算器 | ✅ 已实现（内置工具仅计算器） |
| `mikewall.approval` | 人工审批门：权限分级、参数脱敏、危险动作拦截与放行（需 `GatedToolRegistry` 接线） | ✅ 已实现 |
| `mikewall.memory` | 情景记忆：历史工单经验的存储与检索 | 🚧 占位，未实现 |
| `mikewall.observability` | trace 看板 | 🚧 占位，未实现（事件日志与预算记账在 core） |

核心零依赖：LLM 客户端走 OpenAI 兼容的 chat-completions HTTP 接口
（标准库实现），可接支持 tool calling 的 OpenAI 兼容端点（厂商或本地）；
API key 只从环境变量读取（约定不写进代码）。

## 快速开始

前提：先克隆本仓库，在仓库根目录执行以下命令；需要 Python ≥ 3.11。
本包尚未发布到 PyPI，`pip install mikewall` 不可用，只能从源码安装
（`pip install -e .`）。

一条命令看完整闭环（离线、不需要 API key，确定性 mock 模型）；
`examples/demo.py` 的输出是独立验收报告：

```bash
pip install -e . && python examples/demo.py
```

更多演示：

```bash
python examples/quickstart.py      # 完整生命周期演示（生命周期+执行轨迹+验收 summary）
python examples/approval_gate.py   # 审批门拦截演示
python examples/budget_limit.py    # 预算熔断演示
```

适合：已经有 agent/模型调用、缺「派活契约 + 独立验收 + 审批把关」这一层的团队；
以普通 Python 库形式被现有编排代码调用（无现成框架适配器）。
不适合：需要图编排引擎、并行多 Worker 调度、情景记忆或 trace 看板的场景
（这些未实现，见路线图）；多数简单场景一段胶水代码就够，不必引入本库。

接真实模型时，把示例里的离线模型换成下面的客户端（构造本身不发请求；
真正调用时需要环境变量中的 key 与网络，端点须支持 tool calling）：

```python
from mikewall.core.llm import OpenAICompatibleClient

llm = OpenAICompatibleClient(
    model="gpt-4o-mini",                      # 或任意 OpenAI 兼容模型
    base_url="https://api.openai.com/v1",     # 或本地 vLLM / Ollama
    api_key_env="MIKEWALL_LLM_API_KEY",        # key 放环境变量
)
```

最小用法（自包含、离线可照抄运行；`MockLLM` 是脚本化离线模型，
换成上面的真实客户端即可跑同一张工单）：

```python
from mikewall import AcceptanceCriterion, SimpleCoordinator, Worker
from mikewall.core.llm import LLMResponse, MockLLM
from mikewall.tools import CalculatorTool, ToolRegistry

llm = MockLLM([LLMResponse(content="411")])  # 离线脚本模型；真实场景换 OpenAICompatibleClient
coordinator = SimpleCoordinator(
    worker=Worker(llm=llm, tools=ToolRegistry([CalculatorTool()]))
)
outcome = coordinator.run_goal(
    goal="计算 17 * 24 + 3，并给出最终数值。",
    acceptance_criteria=[
        AcceptanceCriterion(
            description="最终答复恰好是 411",
            check_type="exact_answer",
            params={"expected": 411},
        )
    ],
)
print(outcome.ticket.status, outcome.report.summary())
```

注意：上面的普通 `ToolRegistry` 不拦截危险工具；需要审批门时改用
`GatedToolRegistry` + `ApprovalGate` 接线，见 `examples/approval_gate.py`。

## 极简入口与验收报告

`supervise()` 是最小入口：给目标、显式验收规格和执行器，返回结果与
交付验收报告（Markdown + 结构化 dict/JSON，逐条
PASS/FAIL/UNVERIFIED/QUARANTINED/NOT_RUN 与证据、预算用量、事件轨迹；
隐藏验收项只记计数不泄内容）。

```python
from mikewall import Budget, supervise
from mikewall.core.llm import LLMResponse, MockLLM
from mikewall.tools import CalculatorTool, ToolRegistry

result = supervise(
    "计算 17*24+3",
    [
        "exact_answer:411",        # 显式规格；自然语言检查会被明确拒绝，不猜测转换
        "hidden:exact_answer:411", # 隐藏验收：Worker 不可见，报告只记计数
                                   # （示例与公开项同值，实际放 Worker 不应预知的期望）
    ],
    llm=MockLLM([LLMResponse(content="411")]),  # 离线脚本模型；或 worker=... / coordinator=...
    tools=ToolRegistry([CalculatorTool()]),
    budget=Budget(max_steps=10),
)
print(result.passed, result.report_markdown)
```

`result.passed` 是「可放行」语义，包含 `conditional_pass`（有条件通过）；
判断是否全部通过看 `result.outcome.full_pass`，有条件通过看
`result.conditional_pass`。

已有 outcome 时可用 `build_acceptance_report` / `render_acceptance_report`
单独出报告。报告是 operator 侧记录，在途不要给 Worker 看。

检查选择与语义边界：

- `exact_answer` 要求整段输出（去空白、可选"答案:"标签、尾随句号后）
  恰好等于期望值；`contains` 只是子串匹配，"不是411而是412"、"4110"
  这类否定/子串输出都会被它误判为通过——数值或短答案请用
  `exact_answer` / `numeric_assert`，`contains` 只适合"提到即可"的场景。
  `contains` 是 `AcceptanceCriterion` 的遗留字段（或 `supervise` 的
  `contains:` 规格），不是 `check_type`，不要写 `check_type="contains"`。
- 验收项默认 `critical=True`：关键项被隔离（QUARANTINED，检查本身
  不稳定）时工单不得 DONE；显式 `critical=False` 的非关键项被隔离、
  其余全过时进入 `conditional_pass` 有条件通过终态，报告明示
  "不是全部通过"，不与 DONE 混称。FAIL/UNVERIFIABLE 不受 critical 豁免。
- 结构化检查规格在派发前校验（未知类型、参数缺失/类型错误、路径逃逸等
  直接拒绝，Worker 不会被调用）；文件不存在、hash 不符等工作区状态
  仍是验收判定，不是规格错误。
- `run_goal` / `supervise` 默认自动返工（`auto_rework=True`，上限
  `max_rework_rounds`）：REJECTED 后把公开项失败反馈（隐藏项只给计数）
  拼进下一轮 prompt 再执行；预算跨轮累计。`auto_rework=False` 恢复单轮。
- 隐藏验收项（如上例 `"hidden:exact_answer:411"`；直接构造时传
  `AcceptanceCriterion(..., visibility="hidden")`）不进 Worker 的
  prompt 与工单公开视图，返工反馈与验收报告只记计数、不泄期望内容。
- 成本口径诚实：provider 未报 usage 时记为未知（`cost_unknown`），
  token 总量只是下限而非账单；用量在调用返回后才知道，超预算后停止
  不等于费用上限——真正的限费需要 provider 侧 quota / 请求上限。
- 报告可落盘与重启重生成：`save_acceptance_report` /
  `load_acceptance_report`（含交付物 hash、清单版本/freeze hash、逐项
  证据、未知成本；整体判定由逐项结果重算，篡改的 passed 不被信任），
  或新进程打开事件日志后 `acceptance_report_from_events` 重生成。
  传 `workspace_root` 时执行前后快照 diff 区分既有文件与本次产生；
  diff 只证明执行窗口内的变化，不证明作者身份。

## 开发

```bash
pip install -e ".[dev]"
pytest          # 全部离线运行，mock LLM 驱动
ruff check .
docker build -t mikewall . && docker run --rm mikewall   # 容器内跑 examples/quickstart.py
```

## 证据边界（宣称限制）

pilot 实验（[evals/](evals/README.md)，协议 v2 见
[evals/PROTOCOL-v2.md](evals/PROTOCOL-v2.md)）目前只支持
「可执行、可追踪的验收机制」这一宣称：A 组的隐藏验收与事后真值判分是
同一套检查（`hidden_acceptance_equals_ground_truth`），错误交付率被
机制性压低，因此**未证明**正确率提高，也未证明净收益（人力 authoring
分钟仍是 ESTIMATE 估算，非实测）。要宣称正确率改善，必须先跑必跑对照
A-no-hidden（与 A 同任务同轮次）、补齐独立第三套盲评评分，并通过预登记
证伪条件；`not_evaluable` 的条件不构成通过。旧协议结果仅作历史，
不与新协议数据混合。

## 路线图

当前阶段**暂停新增功能**：只修缺陷与验证（协议 v2 重跑与报告完成前，
不再扩功能面；语义变更须升协议版本并重跑受影响组）。

- [x] **工单层核心**：Ticket 契约与状态机、单 Worker 工具循环、规则 Verifier、CI
- [x] **验收与治理**：检查执行器、预算熔断、哈希链事件日志、申诉通道、审批门、工作区副本托管
- [x] **evals 任务集**：冻结任务集与实验 harness（结果以实验报告口径为准，不预设结论）
- [ ] **协议 v2 验证**：全组重跑（A/A-no-hidden/B/D/对抗）+ 独立第三评分 + 报告
- [ ] **多 Worker 并行与 LLM 规划**：并行派发、LLM 拆解规划、LLM-as-judge 验收（未实现，冻结期后）
- [ ] **记忆与看板**：情景记忆检索、trace 看板（占位，未实现，冻结期后）

## 文档索引

- [架构说明](docs/architecture.md)
- [变更日志](CHANGELOG.md)
- [evals 说明](evals/README.md) 与 [实验协议 v2](evals/PROTOCOL-v2.md)

## License

[MIT](LICENSE)
