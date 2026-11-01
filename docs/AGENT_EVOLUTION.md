# 知记 Zhiji · Agent 化演进架构评审

> 评审对象：`D:\DOUYIN-search`（Python 3.11 / FastAPI / Vue3 / SQLite+PostgreSQL，模块化单体，自托管单用户）  
> 评审人：高见远（架构）  
> 结论导向：先定性，再选路线，再给可施工的接口与里程碑。

---

## 1. 架构定性判定

**一句话：当前不是 Agent，是一个「LLM 参与内容生成、但不参与流程控制」的固定 ETL 工作流（L0 级）。**

判定依据（全部可验证，不看感觉看代码）：

| 判据     | 现状                                                                                                       | 结论            |
| ------ | -------------------------------------------------------------------------------------------------------- | ------------- |
| 工具调用能力 | `LLMClient.complete/stream_chunks` 的 payload 无 `tools`/`tool_choice`，不解析 `tool_calls`；全仓 `tool_call` 零命中 | ❌ 不满足         |
| 决策环    | `NotePipeline.run()` 是编译期固定的 `parse→fetch→transcribe→generate→save`，顺序由代码决定                              | ❌ 不满足         |
| 选择权    | LLM 只被调用做「素材→Markdown」的文本变换，无分支、无重试决策、无工具选择                                                              | ❌ 不满足         |
| 状态机    | 有 `TaskStatus`（pending/running/…），**但那是任务生命周期状态机，不是「思考-行动-观察」步进状态机；无 step 记录**                           | ⚠️ 部分（错位的状态机） |
| 记忆     | `build_chat_messages()` = 固定 system + 最近 24 条 + 至多 30000 字符 note_content；无工作记忆、无检索入环                     | ⚠️ 仅短期会话历史    |
| 可恢复    | 任务级可恢复（DB 队列 + `scheduled_at`），但步骤级不可恢复：进程崩溃后 `RUNNING` 任务永久卡住，无断点                                       | ❌ 不满足         |
| 自主性    | `extract_supported_links()` 注释自陈「聊天模式只做链接识别、不发起网络请求」——连「要不要抓」都不决策                                        | ❌ 不满足         |

### 能力成熟度定位

| 级别          | 定义                  | 关键特征                       |
| ----------- | ------------------- | -------------------------- |
| **L0 工作流**  | 流程由代码编排，LLM 是其中一个函数 | 无 tools、无循环、无状态            |
| **L1 工具调用** | LLM 能在单轮内选择并调用工具    | 有 tool schema + 执行器，但无多步反馈 |
| **L2 决策环**  | 观察结果 → 再决策，多步闭环     | 有 loop、步数上限、终止条件           |
| **L3 自主规划** | 能拆解目标、自建子任务、跨会话持久计划 | 有 planner + 长期记忆 + 恢复      |

**当前位置：L0（偏上沿）**。`pipeline` 有阶段划分和进度上报，形态上像编排，但控制流 100% 由 Python 代码决定，LLM 的输入输出都不影响「下一步做什么」。这不是 Agent，是「带 LLM 节点的批处理管道」。

**要直说的问题**：产品叙事（"AI 助手"）和架构现实（"ETL + 模板渲染"）之间有落差。这个落差不是靠加 prompt 能补的，必须补三样东西：**工具契约、决策环、步骤级 trace**。

---

## 2. 演进方向选型

### 路线 A：保留 pipeline，把每个阶段「工具化」+ orchestrator 决定顺序

- **改造范围**：`pipeline.py` 拆 5 个 tool；新增 `ToolRegistry` + 轻量 orchestrator；`LLMClient` 加 tools 支持。
- **收益**：改动最小，两周内能出东西；能讲「我把工作流拆成工具交给 LLM 编排」。
- **代价**：**决策空间是假的**。`parse` 必须在 `fetch` 前，`fetch` 必须在 `transcribe` 前——LLM 选来选去只有一种合法顺序。它唯一能决策的是"要不要跳过 transcribe"（无字幕时）。
- **风险**：这是典型的「为了 agent 而 agent」。成本翻倍、延迟翻倍、稳定性下降，换来的自主性是零。面试官一问"你的 agent 做了哪些非确定性决策"就露馅。
- **破坏度**：低（但收益也低）。

**判定：不推荐作为主线。** 但「把阶段抽成可复用函数」这件事本身必须做——它是路线 C 的工具素材。

### 路线 B：引入 LangGraph 做显式状态机 Agent

- **改造范围**：新建 StateGraph（节点=阶段，边=条件分支），checkpointer 落 SQLite；`LLMClient` 仍需自己支持 tools（**LangGraph 不提供 tool calling，模型侧还是你发 HTTP**）。
- **收益**：图/状态/checkpoint/interrupt 是现成的，断点续跑和审批中断有官方语义；简历关键词直接命中；能画出漂亮的状态图。
- **代价**：**双执行模型**（TaskWorker 线程池 + Graph 执行器）并存，状态双写；图的拓扑是人写的，自主性只比 pipeline 多「条件边 + 回边」，本质仍是 L1.5；调试链路变长，单人维护成本实打实。
- **风险**：只用了 `StateGraph` 而不用 `checkpointer`/`interrupt`，等于白引入一层抽象，还多一个依赖。
- **破坏度**：中。

**判定：不作为 M1/M2 的主线，作为 M3 的「长任务编排层」按需引入。**

### 路线 C：从聊天入口做通用 agent loop（tool-calling loop），把 5 个工作区能力注册为工具

- **改造范围**：`LLMClient` 支持 tools（含流式 `delta.tool_calls` 拼装）；新增 `ToolRegistry` + `AgentRuntime` 主循环 + 3 张运行轨迹表；`chat_stream` 增加 agent 分支；写操作加审批中断。
- **收益**：***这是唯一能产生真实决策空间的入口****——跨工作区的组合任务（"把这个链接做成笔记→入库→再基于它出个提纲"）里，LLM 真的有选择：先搜知识库还是先抓链接、要不要读原笔记、写完要不要入库。这才是 L2。*
- **代价**：工具设计、权限分级、循环终止、成本控制、流式 tool_calls 的正确性——都是硬活，但没有一项需要分布式或新基础设施。
- **破坏度**：中（以新增 `zhiji/agent/` 包为主，现有 5 个 workspace 的 API 一行不改，只在 handler 注册处加一行）。

**判定：推荐作为主线。**

### 最终推荐

> **C 为主干，A 的工具化作为 C 的工具来源，B 的 LangGraph 推迟到 M3 只用于长任务图。**

三条理由：

1. **自主性来自决策空间，不来自框架。** 单条 pipeline 内部没有选择，跨工作区才有。把 C 做出来，"agent 感"是真实的；把 A 做出来，只是把直线画成了曲线。
2. **单人开发的破坏面可控。** C 的新代码集中在 `src/zhiji/agent/`，与 `web/*_api.py` 解耦；A/B 都要动主链路。你可以在 2 周内交付一个可演示的增量，而不是一次大重构。
3. **作品集叙事最清晰。** "固定工作流 → 工具调用 Agent"，diff 可讲、图可画、指标可量化（工具调用成功率、平均步数、审批拦截次数）。LangGraph 作为 M3 的演进点，反而比一上来就用它更有说服力——**能解释"为什么这个场景才需要状态机"比"我用了 LangGraph"值钱**。

---

## 3. 目标架构设计

### 3.1 分层图

```mermaid
flowchart TB
  FE["Vue3 工作台<br/>Agent 模式开关 / 运行轨迹面板 / 审批卡片"]

  subgraph API["接入层（现有，最小改动）"]
    CHAT["/api/chat/stream<br/>mode=agent"]
    RUN["/api/agent/runs/{id}<br/>/approve /cancel"]
    SSE["SSE 订阅（TaskEventBus）"]
  end

  subgraph RT["Agent Runtime 层（新增 zhiji/agent/）"]
    LOOP["AgentRuntime.run()<br/>决策环 + 终止条件 + 预算"]
    POL["ToolPolicy<br/>权限 / 审批 / 幂等键"]
    MEM["Memory<br/>短期压缩 / 工作记忆 / 按需检索"]
  end

  subgraph TOOLS["工具层（新增）"]
    REG["ToolRegistry<br/>name / desc / JSON Schema / side_effect"]
    T1["search_knowledge"]
    T2["read_note / list_notes"]
    T3["fetch_content"]
    T4["generate_note → pipeline"]
    T5["create_note / create_todo"]
    T6["import_note_to_knowledge"]
    T7["get_task_status"]
  end

  subgraph EXE["执行层（复用现有资产）"]
    TW["TaskWorker<br/>线程池 / 取消 / 事件总线"]
    PIPE["NotePipeline（保留为门面）"]
    ADP["平台适配器 registry（4 平台）"]
    ASR["faster-whisper 转写"]
    REPO["Repository 层（notes/docs/knowledge/media）"]
  end

  subgraph ST["存储层"]
    DB[("SQLite / PostgreSQL<br/>+ agent_runs / agent_steps / tool_invocations")]
    FS[("artifacts / transcripts / 笔记文件")]
  end

  LLM["外部 OpenAI 兼容 API<br/>chat/completions（+ tools）"]

  FE --> CHAT --> TW
  FE --> RUN
  TW --> LOOP
  LOOP --> POL --> REG
  LOOP --> MEM
  REG --> T1 & T2 & T3 & T4 & T5 & T6 & T7
  T1 --> REPO
  T4 --> PIPE --> ADP & ASR
  T5 --> REPO
  T7 --> TW
  LOOP <--> LLM
  LOOP --> DB
  T3 --> FS
  LOOP -. "step / tool_call / delta 事件" .-> SSE --> FE
```

**关键复用原则**：`NotePipeline` **不拆掉**，它降级为 `generate_note` 工具的实现细节。现有 5 个 workspace 的 REST 端点**不改**，工具直接调 Repository/Service，不绕 HTTP 自调用（省一次序列化，也避免鉴权死循环）。


### 3.2 关键接口骨架

```python
# src/zhiji/agent/tools/base.py
"""工具契约：LLM 能看到的部分（spec）与执行的部分（invoke）分离。"""

from __future__ import annotations

from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field


class ToolSpec(BaseModel):
    """工具的对外声明，直接映射为 OpenAI tools[].function。"""

    name: str                      # 蛇形，全局唯一，动词开头
    description: str               # 写清「何时用 / 何时不用」，这是 LLM 选对工具的唯一依据
    parameters: dict[str, Any]     # JSON Schema（properties / required）
    #: read=只读；network=外网抓取（慢、可能失败）；write=落库/改文件（需审批）
    side_effect: Literal["read", "network", "write"] = "read"
    requires_approval: bool = False
    timeout_seconds: float = 60.0
    #: 同一 run 内重复调用同工具同参数的允许次数，防止死循环
    max_repeat: int = 2


class ToolResult(BaseModel):
    """执行结果。content 回灌给 LLM，必须已截断；data 落库给前端。"""

    ok: bool
    content: str                          # 给 LLM 看的文本摘要（建议 ≤ 2000 字）
    data: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    #: 幂等键：写操作必填，重放时用它判重
    dedupe_key: str | None = None


class ToolContext(BaseModel):
    """一次工具调用的执行上下文，由 Runtime 注入。"""

    run_id: str
    user_id: str | None
    conversation_id: str
    step_no: int
    scratchpad: dict[str, Any] = Field(default_factory=dict)  # 工作记忆，可读写


class Tool(Protocol):
    spec: ToolSpec

    def invoke(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult: ...


# src/zhiji/agent/registry.py
class ToolRegistry:
    """工具注册表：注册、按策略过滤、转成 LLM 可用 schema。"""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        if tool.spec.name in self._tools:
            raise ValueError(f"工具重名: {tool.spec.name}")
        self._tools[tool.spec.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def openai_specs(self, *, allow_write: bool = False) -> list[dict[str, Any]]:
        """只把当前策略允许的工具交给模型；写工具在只读模式下完全不出现。"""
        return [
            {
                "type": "function",
                "function": {
                    "name": t.spec.name,
                    "description": t.spec.description,
                    "parameters": t.spec.parameters,
                },
            }
            for t in self._tools.values()
            if allow_write or t.spec.side_effect != "write"
        ]
```

```python
# src/zhiji/agent/state.py
class AgentState(BaseModel):
    """一次 agent run 的全部可变状态；可完整序列化，用于断点续跑。"""

    run_id: str
    user_id: str | None = None
    conversation_id: str = ""
    messages: list[dict[str, Any]] = Field(default_factory=list)  # OpenAI 格式，含 tool 消息
    step_no: int = 0
    max_steps: int = 8
    tool_calls_total: int = 0
    token_budget: int = 60_000
    tokens_used: int = 0
    #: 挂起中的审批请求；非 None 时 run 处于 waiting_approval
    pending: PendingApproval | None = None
    scratchpad: dict[str, Any] = Field(default_factory=dict)


class PendingApproval(BaseModel):
    """等待人工确认的写操作。参数只存摘要 + 完整 JSON，UI 展示摘要。"""

    tool_call_id: str
    tool_name: str
    args: dict[str, Any]
    summary: str          # 人读的一行，如「写入笔记《XXX》到知识库『学习』」
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
```

```python
# src/zhiji/agent/runtime.py
class AgentRuntime:
    """决策环：模型思考 → 调工具 → 观察结果 → 再思考，直到产出最终答复。"""

    def __init__(
        self,
        llm_factory: Callable[[str | None], LLMClient],
        registry: ToolRegistry,
        *,
        runs: AgentRunRepository,
        bus: TaskEventBus,
    ) -> None: ...

    def run(
        self,
        state: AgentState,
        *,
        model_name: str | None = None,
        allow_write: bool = False,
        is_cancelled: Callable[[], bool] = lambda: False,
    ) -> Iterator[dict[str, Any]]:
        """产出事件流（step / tool_call / tool_result / approval / final），由调用方转发 SSE。"""

        client = self.llm_factory(model_name)
        tools = self.registry.openai_specs(allow_write=allow_write)

        while state.step_no < state.max_steps:
            if is_cancelled():
                yield {"type": "final", "status": "cancelled"}
                return
            state.step_no += 1

            reply = client.complete_with_tools(state.messages, tools=tools or None)
            state.tokens_used += reply.usage_total
            self._record_step(state, "llm", reply.content or "", reply.tool_calls)
            yield {"type": "step", "step_no": state.step_no, "content": reply.content}

            # 终止条件 1：模型不再要工具，就是最终答复
            if not reply.tool_calls:
                state.messages.append({"role": "assistant", "content": reply.content})
                yield {"type": "final", "status": "succeeded", "text": reply.content}
                return

            state.messages.append(reply.as_message())  # 必须原样回填 tool_calls

            for call in reply.tool_calls:
                tool = self.registry.get(call.name)
                if tool is None:
                    state.messages.append(_tool_msg(call.id, f"错误：不存在工具 {call.name}"))
                    continue

                # 终止条件 2：写操作需人工确认 → 挂起（可恢复，不阻塞线程）
                if tool.spec.requires_approval and not allow_write:
                    state.pending = PendingApproval(
                        tool_call_id=call.id,
                        tool_name=call.name,
                        args=call.arguments,
                        summary=_summarize(tool, call.arguments),
                    )
                    yield {"type": "approval", "pending": state.pending.model_dump()}
                    return  # run 落 waiting_approval，等 /approve 后从 state 续跑

                started = time.monotonic()
                try:
                    result = tool.invoke(call.arguments, _ctx(state, call))
                except Exception as exc:  # 工具异常不能让 run 崩，交给模型自行修正
                    result = ToolResult(ok=False, content=f"工具执行失败：{exc}", error=str(exc))
                state.tool_calls_total += 1
                self._record_tool(state, call, result, time.monotonic() - started)
                state.messages.append(_tool_msg(call.id, result.content))
                yield {"type": "tool_result", "name": call.name, "ok": result.ok}

            # 终止条件 3：步数 / 工具数 / token 预算耗尽 → 让模型做收尾总结
            if state.tool_calls_total > state.max_steps * 3:
                state.messages.append(
                    {"role": "system", "content": "工具调用已达上限，请基于已有信息直接回答。"}
                )

        # 兜底：超出 max_steps，强制收尾（不允许无限循环）
        final = client.complete(state.messages + [
            {"role": "system", "content": "请用已有信息给出最终答复，不要再调用工具。"}
        ])
        yield {"type": "final", "status": "succeeded", "text": final}
```

### 3.3 必须改造的现有文件

| 文件                              | 改动点                                                                                                                                                                | 说明                                                                         |
| ------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------- |
| `src/zhiji/llm/client.py`       | 抽出 `_payload()`；新增 `complete_with_tools()`、`stream_with_tools()`；新增 `LLMReply`/`ToolCall` 模型                                                                       | `complete`/`stream_chunks` 签名与行为**完全不变**，现有调用方零影响                          |
| `src/zhiji/pipeline.py`         | 从 `run()` 中抽出 `fetch_bundle(url)`（parse+fetch+transcribe）与 `generate_note_body(bundle, ...)`；`run()` 改为调用两者                                                        | 保留 `run()` 作为兼容门面，worker 与 web 不受影响                                        |
| `src/zhiji/chat.py`             | 新增 `build_agent_messages()`（system + 最近 8 轮 + 工具说明，**不再注入 30000 字符 note_content**）；`build_chat_messages()` 保留给非 agent 模式                                           | `extract_supported_links()` 在 agent 模式下不再调用（改为 LLM 自己决定是否 `fetch_content`） |
| `src/zhiji/web/app.py`          | `chat_stream` 增加 `mode=="agent"` 分支：`submit(task_type="agent.run")` + 订阅 bus；新增 `GET /api/agent/runs/{id}`、`POST /api/agent/runs/{id}/approve`、`/reject`、`/cancel` | 复用现有 `_sse`、`_queue_get`、`TaskEventBus`，不新写 SSE 机制                         |
| `src/zhiji/worker/service.py`   | `_install_handlers` 增加 `agent.run` handler；`stage_progress` 字典从硬编码改为 handler 自报（`on_progress(stage, message, percent)` 直传百分比）                                      | 顺手修掉"阶段名+百分比硬编码在 worker 层"这个设计债                                            |
| `src/zhiji/storage/tables.py`   | 新增 `AgentRunRow` / `AgentStepRow` / `ToolInvocationRow`                                                                                                            | 沿用现有 `Mapped` + `Index` 风格                                                 |
| `src/zhiji/storage/__init__.py` | 导出 `AgentRunRepository` 等                                                                                                                                          | 与现有 `TaskRepository` 一致                                                    |

### 3.4 新增文件

```
src/zhiji/agent/__init__.py
src/zhiji/agent/runtime.py          # AgentRuntime 主循环
src/zhiji/agent/state.py            # AgentState / PendingApproval
src/zhiji/agent/policy.py           # ToolPolicy：权限分级、幂等键、重复调用检测
src/zhiji/agent/memory.py           # 短期压缩 + scratchpad + 按需检索
src/zhiji/agent/prompts.py          # agent system prompt（含工具使用纪律）
src/zhiji/agent/tools/__init__.py   # build_default_registry()
src/zhiji/agent/tools/base.py       # ToolSpec / ToolResult / Tool / ToolContext
src/zhiji/agent/tools/knowledge.py  # search_knowledge
src/zhiji/agent/tools/notes.py      # list_notes / read_note / create_note / create_todo
src/zhiji/agent/tools/content.py    # fetch_content
src/zhiji/agent/tools/generate.py   # generate_note（包装 pipeline）
src/zhiji/agent/tools/tasks.py      # get_task_status
src/zhiji/storage/agent_repository.py
src/zhiji/web/agent_api.py          # /api/agent/* 路由
tests/test_llm_tools.py             # tool_calls 解析 + 流式拼装（关键）
tests/test_agent_runtime.py         # 用 FakeLLM 脚本化驱动主循环
tests/test_agent_tools.py           # 每个工具的 schema 与幂等
```

### 3.5 新增数据表

```python
# src/zhiji/storage/tables.py 追加
class AgentRunRow(Base):
    """一次 agent 运行：与 tasks 一对多（一个 run 可能派生多个长任务）。"""

    __tablename__ = "agent_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    conversation_id: Mapped[str | None] = mapped_column(String(36), index=True, default=None)
    task_id: Mapped[str | None] = mapped_column(String(36), index=True, default=None)  # 承载它的任务
    #: running / waiting_approval / succeeded / failed / cancelled / interrupted
    status: Mapped[str] = mapped_column(String(20), index=True, default="running")
    goal: Mapped[str] = mapped_column(Text, default="")            # 用户原始输入
    model: Mapped[str | None] = mapped_column(String(80), default=None)
    allow_write: Mapped[bool] = mapped_column(Boolean, default=False)
    state_json: Mapped[str] = mapped_column(Text, default="{}")     # AgentState 全量，断点续跑用
    final_text: Mapped[str | None] = mapped_column(Text, default=None)
    step_count: Mapped[int] = mapped_column(Integer, default=0)
    tool_call_count: Mapped[int] = mapped_column(Integer, default=0)
    tokens_used: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    created_at / updated_at / finished_at: Mapped[datetime | None]


class AgentStepRow(Base):
    """决策环的一步：一次 LLM 调用或一次工具调用，构成可回放的时间轴。"""

    __tablename__ = "agent_steps"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("agent_runs.id", ondelete="CASCADE"), index=True)
    step_no: Mapped[int] = mapped_column(Integer, default=0)
    kind: Mapped[str] = mapped_column(String(16), default="llm")   # llm / tool / approval
    #: 摘要，不是全文（全文在 tool_invocations / artifacts）
    summary: Mapped[str] = mapped_column(Text, default="")
    content: Mapped[str | None] = mapped_column(Text, default=None)  # LLM 文本输出
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    tokens: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime]


class ToolInvocationRow(Base):
    """一次工具调用明细：参数、结果、耗时、是否经审批。用于成本核算与复现。"""

    __tablename__ = "tool_invocations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("agent_runs.id", ondelete="CASCADE"), index=True)
    step_id: Mapped[str | None] = mapped_column(String(36), index=True, default=None)
    tool_call_id: Mapped[str] = mapped_column(String(64), default="")   # 模型给的 id
    tool_name: Mapped[str] = mapped_column(String(64), index=True)
    args_json: Mapped[str] = mapped_column(Text, default="{}")
    result_summary: Mapped[str] = mapped_column(Text, default="")
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    #: 审批结果：none / approved / rejected / auto
    approval: Mapped[str] = mapped_column(String(16), default="none")
    dedupe_key: Mapped[str | None] = mapped_column(String(120), default=None)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime]

    __table_args__ = (Index("ix_tool_invocations_run_tool", "run_id", "tool_name"),)
```

---

## 4. 关键技术决策点

### 4.1 LLMClient 怎么支持 tools

**决策：改造现有 client，新增方法，不动老方法。**

理由：`client.py` 里重试/退避/429 分类/`started` 防重复输出这些细节已经打磨过（`_MAX_RETRIES`、`_RETRYABLE_STATUS`、`_sleep_backoff`），新建一个 client 等于把这些坑重踩一遍。抽 `_payload(messages, **kw)` 统一构造，三个方法共用。

```python
# 新增：非流式带工具
def complete_with_tools(self, messages, *, tools=None, tool_choice="auto",
                        temperature=0.3, max_tokens=8000) -> LLMReply: ...

# 新增：流式带工具
def stream_with_tools(self, messages, *, tools=None, ...) -> Iterator[StreamEvent]: ...
```

**流式 `tool_calls` 增量拼装**（这是最容易写错的地方）：

```python
buffers: dict[int, dict[str, str]] = {}
for delta in _iter_sse_deltas(response):
    if delta.get("content"):
        yield TextDelta(delta["content"])
    for piece in delta.get("tool_calls") or ():
        index = piece.get("index", 0)          # 并发多工具时靠 index 区分，不能只用一个 buf
        buf = buffers.setdefault(index, {"id": "", "name": "", "arguments": ""})
        if piece.get("id"):                    # id 只在第一片出现
            buf["id"] = piece["id"]
        fn = piece.get("function") or {}
        if fn.get("name"):                     # name 可能分片，必须累加而不是覆盖
            buf["name"] += fn["name"]
        if fn.get("arguments"):                # arguments 是字符串分片，禁止逐片 json.loads
            buf["arguments"] += fn["arguments"]
# [DONE] 或流结束后，才对每个 buf 做一次 json.loads，解析失败要降级成 {"_raw": ...} 回灌模型
```

**模型不支持 tools 的降级**：`complete_with_tools` 收到 400 且 body 含 `tools`/`function` 关键词时，抛 `LLMError(code="TOOL_UNSUPPORTED")`，Runtime 捕获后切纯文本模式（`complete()` + 提示"你当前无法调用工具，请直接回答"）。这个分支必须有测试——用户会配各种中转模型。

### 4.2 工具调用的权限与副作用控制

**决策：三级 `side_effect` + run 级审批挂起 + 幂等键。不做"弹窗阻塞线程"。**

- `read`（搜知识库/读笔记/查任务）：直接执行。
- `network`（`fetch_content`）：直接执行但强制缓存（见 4.7），超时 60s，失败即回灌错误让模型自己换路。
- `write`（建笔记/待办/入库/生成笔记）：`requires_approval=True`，run 落 `waiting_approval`，`state_json` 存盘，线程**退出**。

审批流程（复用现有 SSE，不新造机制）：

```
Runtime 遇 write → state.pending 落库 → run.status=waiting_approval → 推 {"type":"approval"}
前端弹卡片（显示 summary，不显示完整 JSON）→ POST /api/agent/runs/{id}/approve
  → 服务端把 approval=approved 写进 tool_invocations → submit 一个新的 agent.resume 任务
  → Runtime 从 state_json 恢复，跳过该 pending，执行该工具，继续循环
reject → 把 "用户拒绝该操作" 作为 tool 消息回灌模型，让它自己换方案（不要直接终止 run）
```

**run 级豁免**：同一次 run 内，同 `tool_name + args_hash` 第二次调用不再弹窗（`auto`）。避免"连环弹窗"劝退用户。

**只读开关**：`allow_write=False` 时写工具**根本不出现在 tools 列表里**（不是靠 prompt 说"别写"）。这是硬约束，prompt 只是软约束。

### 4.3 长任务怎么和 agent loop 结合

**决策：`agent.run` 本身就是一个 task 类型，跑在现有 `TaskWorker` 线程池里；但 loop 内部不等待长任务完成。**

- run 作为 task：复用 `submit`/`cancel`/`TaskEventBus`/SSE，浏览器断连不丢 run（这点现在的 `chat_stream` 是裸线程，断连就丢，agent 模式必须走 task）。
- 工具内部的耗时操作（转写、文档转换）**同步执行但设超时**（`timeout_seconds`）。M1/M2 不做异步挂起，因为「挂起-唤醒」需要 task 完成回调 resume run，复杂度高、收益低（转写本来就 1-3 分钟，用户能等）。
- M3 再做：`generate_note` 返回 `task_id`，LLM 下一步用 `get_task_status` 轮询——把等待变成 agent 的显式决策。**不要为此引入 Celery**，`TaskWorker` 的 DB 队列够。

线程数要留意：默认 `DEFAULT_MAX_WORKERS=2`，agent run 占一个线程跑 30-60 秒，容易把笔记任务饿死。**建议 agent 任务单独一个 `TaskWorker` 实例（`max_workers=2`），或把默认值提到 4。**

### 4.4 记忆怎么做

三层，各管各的：

| 层  | 载体                                      | 策略                                                                |
| -- | --------------------------------------- | ----------------------------------------------------------------- |
| 短期 | `conversation_messages`                 | 进 loop 只取最近 8 轮；**不再注入 30000 字符 note_content**（这是当前最大的上下文浪费）      |
| 工作 | `AgentState.scratchpad` + `agent_steps` | 存本轮已产出的 note_id/doc_id/chunk 引用；工具回灌只给摘要 + id，细节靠 `read_note` 二次取 |
| 长期 | `knowledge_chunks`                      | **只通过 `search_knowledge` 工具按需检索**，不自动注入。自动注入 = 每轮都烧 token 且不可控    |

会话绑定笔记的场景，改成 system 里只放「本会话关联笔记 id=xxx，标题 yyy」，模型需要正文时调 `read_note`。这一步能把单轮 token 从 30k 降到 3k，是最划算的优化。

### 4.5 可观测性

现在只有 `TraceContext` 透传 trace_id，agent 需要三样：

1. **run 级**：`agent_runs` 一行 = 一次可回放的运行（goal / model / 步数 / token / 终态）。
2. **step 级**：`agent_steps` = 时间轴（每步 kind / summary / latency / tokens / error）。前端做一个「运行轨迹」面板，逐条展开——**这是演示时最有说服力的东西**，比"回答得好"更能证明它是 agent。
3. **tool 级**：`tool_invocations` = 成本与复现（args / 结果摘要 / 审批结果 / 幂等键）。

另外在 `worker/trace.py` 的 `TraceContext` 里加 `run_id` 字段，让日志能用 `run_id` 串起来（现在只有 trace_id，一个 trace 可能含多个 run）。

### 4.6 检索要不要换真 embedding

**决策：要换，但不是现在换；换的方式是「调外部 embeddings 端点」，不是本地模型。**

- 约束是「不内置本地大模型推理」，但 `/embeddings` 是外部 API，不违反约束。多数 OpenAI 兼容中转都提供 `text-embedding-3-small`（1536 维，便宜）。
- 实现：`ModelConfig` 加 `embedding_model` 字段；`knowledge_chunks` 加 `embedding_model`（str）+ `embedding_dim`（int）两列。**不同模型的向量不可比**，检索时按当前模型过滤，无匹配则回退哈希向量。
- 无配置时保持现有 SHA-256 哈希向量（零依赖可跑）。这是"渐进增强"，不是"二选一"。
- **不要引入向量库**。10 万 chunk 以内，纯 Python 余弦（现有 `cosine()`）够用；真到瓶颈再上 pgvector。
- 诚实说：**agent 化的瓶颈不在这**。M1/M2 阶段检索质量差只会让 agent 少一个工具，不会让它变不成 agent。放到 M3。

### 4.7 失败恢复与幂等

| 层级      | 机制                                                                                                                                                                  |
| ------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| run 级恢复 | `state_json` 全量落库；进程重启时把 `status=running` 的 run 标 `interrupted`；`/api/agent/runs/{id}/resume` 从 `state_json` 续跑（M2）                                                 |
| 工具级幂等   | 写工具必须给 `dedupe_key`：`create_note` 用 `conversation_id:source_url`；`import_note_to_knowledge` 用 `note_id:library_id`；`create_todo` 用 `title:due_date`。命中则返回已有 id，不重复写 |
| 抓取缓存    | `fetch_content` 按 `(platform, content_id)` 查 `artifacts/*/meta.json`，命中直接返回，**不打网络**。这既省钱又让重试安全                                                                     |
| 循环防护    | `max_steps=8` + `max_repeat=2`（同工具同参数）+ `tool_calls_total` 上限 + `token_budget`；任一触发则注入"停止调用工具，直接总结"的 system 消息                                                      |
| 工具异常    | 工具异常**不终止 run**，转成 `ok=False` 的 tool 消息回灌，让模型自己换路（这是 agent 和 pipeline 的本质区别）                                                                                        |

---

## 5. 分阶段实施路线图

### M1（第 1-2 周）：Tool Calling 地基 + 只读 Agent

**范围**：`llm/client.py` 加 tools（非流式即可，流式放到 M2）；`ToolRegistry`；6 个只读工具（`search_knowledge` / `list_notes` / `read_note` / `fetch_content` / `get_task_status` / `list_docs`）；`AgentRuntime` 主循环（非流式）；3 张表；`POST /api/agent/chat`（非流式 JSON）；前端一个"Agent 模式"开关。

**验收标准（可测）**：

- `test_llm_tools.py`：构造 3 片 `delta.tool_calls`（name 分片、arguments 分 3 片、两个并发 index），断言拼装结果与完整 JSON 一致。
- `test_agent_runtime.py`：FakeLLM 脚本化返回 `[search_knowledge] → 文本回答`，断言 `step_count==2`、`agent_steps` 落 2 行、`tool_invocations` 落 1 行。
- 真实模型冒烟：「我知识库里关于 X 的内容有哪些」必须触发 `search_knowledge` 且答复含 chunk 引用（人工验收）。
- 无工具模型（配一个不支持 tools 的模型）不崩溃，走降级路径（自动化）。
- `max_steps` 耗尽时必定产出 `final`，不无限循环（FakeLLM 永远返回 tool_call）。

**能演示什么**：一句话提问 → AI 自己决定去知识库检索 → 回答带引用 + 右侧显示"运行轨迹：第1步思考、第2步调用 search_knowledge(耗时 120ms)、第3步总结"。

### M2（第 3-5 周）：写操作 + 审批中断 + 流式

**范围**：写工具（`create_note` / `create_todo` / `import_note_to_knowledge` / `generate_note` / `create_doc`）；`ToolPolicy` + 审批挂起/恢复端点；流式 `stream_with_tools`（`delta.tool_calls` 拼装）；SSE 事件类型（`step` / `tool_call` / `tool_result` / `approval` / `delta` / `final`）；`agent.run` 走 `TaskWorker`；`stage_progress` 硬编码清理。

**验收标准**：

- 提交「把这个链接做成笔记，然后入库到『学习』」→ 断言 run 内出现 `generate_note` → `import_note_to_knowledge` 且**顺序由模型决定**（FakeLLM 脚本化两种顺序都能跑通）。
- 审批拒绝：`reject` 后 run 正常 `succeeded`（模型换方案或说明未执行），且**数据库无新增笔记**。
- 幂等：同一 run 内重复 `create_note` 同参数 → 只落 1 条笔记。
- 中断恢复：模拟进程重启，`status=running` 的 run 被标 `interrupted`；`resume` 后从断点继续且不重复执行已完成工具。
- 浏览器断连：SSE 断开后 run 仍在跑，重连 `/api/agent/runs/{id}` 能拿到完整轨迹。

**能演示什么**：跨工作区一句话任务 + 审批卡片 + 时间轴回放 + "拒绝后它自己换了方案"。

### M3（第 6-9 周，可选）：LangGraph 长任务图 + 真 embedding

**范围**：把"批量多链接 → 笔记 → 入库 → 汇总"建成 LangGraph 图（`StateGraph` + SQLite checkpointer + `interrupt` 复用 M2 审批语义）；agent loop 保留处理对话式短任务；`/embeddings` 外部端点 + `embedding_model` 列 + 回退。

**验收标准**：

- 图执行可在任意节点中断，进程重启后 `resume` 从 checkpoint 继续，不重复已完成节点。
- 同一批 query 在哈希向量 vs 真 embedding 下的 `recall@5` 有对比数据（写进 README，有数字）。
- 两条执行路径（loop / graph）共用同一个 `ToolRegistry`，无重复实现（`grep` 验证）。

**能演示什么**：「一次处理这 5 个链接」→ 图上看到 5 条并行分支 + 汇总节点，中断后能续。

---

## 6. 风险与反模式警告

1. **为了 agent 而 agent（最大坑）**。判据很简单：**如果候选工具之间没有真实选择，就不要进 loop**。`parse→fetch→transcribe` 是强序的，交给 LLM 决策只会更慢更贵更不准。路线 A 的价值只在"代码复用"，不在"自主性"。
2. **工具爆炸**。把 60 个 REST 端点 1:1 包成工具 → 模型选不准、prompt 撑爆、延迟翻倍。**控制在 10-14 个「任务级」工具**，不是资源级 CRUD。`list_notes`/`get_note` 合并成带 `note_id` 可选的一个；`create_*` 五个合成一个 `create(kind, ...)` 是错的（参数会变复杂），但 `update/delete` 在 M1/M2 根本不要给。
3. **工具结果无脑全量回灌**。一次 `fetch_content` 十万字直接进 `messages` → 上下文爆、成本爆、模型抓不住重点。**必须**：结果落 `artifacts` + `tool_invocations`，回灌摘要（≤2000 字）+ 引用 id，需要细节让模型再调 `read_*`。
4. **流式 `tool_calls` 处理错误**（最常见的技术 bug）：逐片 `json.loads`（必失败）、`name` 用覆盖而非累加、`id` 丢失、多工具并行时 `index` 混淆、`[DONE]` 前没 flush。**必须写单测覆盖"参数分 3 片到达"和"两个工具并发"**。
5. **没有终止条件**。模型反复调同一工具是常态。`max_steps` + 重复检测 + token 预算，三者缺一不可；且兜底路径必须存在（强制收尾调用）。
6. **把 agent 塞进 SSE 请求线程**。现在 `chat_stream` 是裸 `threading.Thread`，浏览器断连 run 就没了。agent 模式必须走 `TaskWorker` + `TaskEventBus`（现有资产，别绕开）。
7. **让模型决定"写不写库"却不做幂等**。重试/重连/用户重复点击 → 重复笔记、重复待办。所有写工具强制 `dedupe_key`，这是硬性门禁。
8. **假装有记忆**。把 30000 字符笔记塞 system 是当前最大的隐性成本。改成工具按需读，否则 agent 越用越慢、越用越贵，你还以为是模型的问题。
9. **用了 LangGraph 但不用 checkpointer**。那只是多了一层抽象 + 一个依赖。要么用全（state + checkpoint + interrupt），要么别引入。M3 之前不要碰。
10. **演示靠运气**。agent 输出天然不确定。demo 前固定模型、`temperature=0.2`、准备脚本化 prompt；**失败时展示 trace 说明"它为什么这么决策"——这比成功更能证明它是 agent**。

---

## 结语

这个项目真正缺的不是 agent 框架，是三件事：**工具契约（ToolSpec + Registry）、决策环（Runtime loop + 终止条件）、步骤级 trace（runs/steps/invocations）**。这三件事做完，它就是 L2；框架（LangGraph）只是 M3 的可选编排层。

先做 M1。两周后你能拿出来的不是一个"用了 LangGraph 的项目"，而是一个"能证明模型在自主决策的项目"——后者在面试里值钱得多。
