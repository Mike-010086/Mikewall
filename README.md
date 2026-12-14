# Mikewall

**轻量多 agent 任务执行框架：工单契约、独立验收、人工审批门。**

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
- **人工审批门**（M3）：工具按权限分级，只读与普通副作用自动执行，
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
| `mikewall.core` | Ticket 模型与状态机、Coordinator、Worker 循环、Verifier、LLM 抽象层 | ✅ M1 |
| `mikewall.tools` | 工具协议、注册表（能力边界）、内置工具 | ✅ M1（计算器）/ M2 扩充 |
| `mikewall.memory` | 情景记忆：历史工单经验的存储与检索 | 🚧 M3 |
| `mikewall.approval` | 人工审批门：危险动作拦截与放行 | 🚧 M3 |
| `mikewall.observability` | trace 日志、token/成本统计 | 🚧 M3 |

核心零依赖：LLM 客户端走 OpenAI 兼容 HTTP 接口（标准库实现），可接任意厂商或本地模型；
API key 只从环境变量读取，永不进代码仓库。

## 快速开始

离线示例（不需要 API key，用确定性 mock 模型跑通完整闭环）：

```bash
pip install -e .
python examples/quickstart.py
```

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

## 开发

```bash
pip install -e ".[dev]"
pytest          # 全部离线运行，mock LLM 驱动
ruff check .
docker build -t mikewall . && docker run --rm mikewall   # 一键跑示例
```

## 路线图

- [x] **M1 骨架**：仓库结构、Ticket 契约与状态机、单 Worker 工具循环、规则 Verifier、CI
- [ ] **M2 多 Worker + 工具集**：LLM 拆解规划、并行派发、LLM-as-judge 验收、搜索/文件/沙箱工具
- [ ] **M3 记忆 + 审批门 + 看板**：情景记忆检索、权限分级与人工审批、任务板与 trace 查看
- [ ] **M4 evals**：基准任务集与通过率报告、完整文档与演示

## License

MIT
