# 系统设计：知记 M1 · 文档 Agent 助手

> 版本 v1.0 ｜ 作者：高见远（架构师）｜ 状态：待评审
> 上游基线：`docs/PRD_DOCS_AGENT.md`（v1.0）、`docs/AGENT_EVOLUTION.md` §3
> 交付范围：文档助手工作区右侧操作轨 → Agent 面板；其余 4 个工作区零改动

---

## 1. 实现方案与选型

### 1.1 一句话架构

**`AgentRuntime` 是一个纯 Python 的同步生成器，跑在 `POST /api/agent/runs` 的 `StreamingResponse` 请求线程内；工具通过 `ToolRegistry` 注册（写工具在 `allow_write=False` 时根本不出现在 tools 列表里）；`update_document` 不落库，只返回结构化 diff 并挂起 run，前端在编辑区上方渲染对比层，用户点确认后打 `/decision` 接口续跑并真正落库。**

### 1.2 明确不引入什么

| 不引入 | 理由 |
| --- | --- |
| LangGraph / 任何 agent 框架 | M1 的工具调用深度 ≤ 4 步，纯 while 循环 + 终止条件足够；框架只在 M3 做「批量多链接 → 笔记 → 入库」的并行图时才值回抽象成本 |
| Celery / RabbitMQ | 已有 `TaskWorker`（DB 即队列）。M1 的 agent run 甚至不走它（见 1.3） |
| 向量库（pgvector/faiss） | 现有 `knowledge_chunks` + 纯 Python `cosine()` 在 10 万 chunk 内够用；agent 的瓶颈不在这里 |
| Pinia / Vuex | 会话状态只被 `AgentPanel` 一棵子树消费，`composable + provide/inject` 足够；引入状态库会让「一次 run 的生命周期」这个本就局部的概念被全局化 |
| 新增 Python 依赖 | diff 用标准库 `difflib`，SSE 复用 `StreamingResponse`，schema 用已有 Pydantic v2 |

### 1.3 关键判断：同步 SSE 生成器，不走 TaskWorker

**决策：agent run 在请求线程内跑完（同步生成器），`state_json` 每步落库。**

`AGENT_EVOLUTION.md` §4.3 曾建议走 `TaskWorker`。M1 我改判，理由如下：

1. **线程饥饿是真实风险**。`DEFAULT_MAX_WORKERS=2`。agent run 占一个线程 30–60 秒，同时来两个 run 就把笔记生成/文档转换饿死。走 TaskWorker 就必须另起一个 `TaskWorker` 实例（`max_workers=2`）+ 改 `worker/service.py`，M1 不值得。
2. **审批挂起在同步生成器里天然成立**。生成器 `return` → 请求结束 → run 落 `waiting_approval`；`/decision` 是新请求，从 `state_json` 恢复。走 TaskWorker 反而要「挂起时线程退出 → 再 submit 一个 resume 任务」，多一层状态机。
3. **断线重连 M1 不需要**。PRD 明确「不做后台无人值守运行」，且 P1 才要求「面板关闭重开后续上」。而**轨迹不丢**这点已经满足：每步先落库再推事件，`GET /api/agent/runs/{id}` 能完整回放，P1 的「续上」只需前端重新拉一次轨迹 + 让用户重发。
4. **取消有现成手段**。`request.is_disconnected()` + 前端 `AbortController`，与现有 `assist_stream`（`docs_api.py:299-337`）完全一致，不新造机制。
5. FastAPI 同步生成器跑在 anyio 线程池（默认 40 线程），不阻塞事件循环。

**代价**：断线后 run 停在当前步（不继续跑）。这与「不做后台运行」的产品定位一致，可接受。
**M2 迁移路径**：把 `agent_api.py` 里「驱动生成器」的 15 行换成 `worker.submit(task_type="agent.run")` + 订阅 `TaskEventBus`，`AgentRuntime` 一行不改。

---

## 2. 分层架构图

```mermaid
flowchart TB
  subgraph FE["前端（Vue 3）"]
    DW["DocsWorkspace.vue<br/>文档列表 / 编辑区 / 批量导出"]
    AP["AgentPanel.vue<br/>会话流 + chips + 输入区"]
    DO["DiffOverlay.vue<br/>覆盖编辑区的对比层"]
    UR["useAgentRun.js<br/>SSE 消费 / draft_version / pending"]
    UU["useAgentUndo.js<br/>单槽位撤销"]
    DW --> AP
    DW --> DO
    AP --> UR
    DW --> UU
  end

  subgraph WEB["接入层（FastAPI）"]
    AR["POST /api/agent/runs<br/>POST /runs/{id}/decision<br/>POST /runs/{id}/cancel<br/>GET /runs/{id}<br/>GET /api/agent/config"]
    SSE["web/sse.py<br/>_sse / _queue_get（从 docs_api 抽出）"]
  end

  subgraph RT["Runtime 层（zhiji/agent/）"]
    LOOP["AgentRuntime.run()<br/>决策环 / 终止条件 / 挂起"]
    REG["ToolRegistry<br/>allow_write 过滤 / max_repeat 计数"]
    DIFF["diff.py<br/>段落级 diff（纯函数）"]
    PR["prompts.py<br/>system prompt"]
  end

  subgraph TL["工具层（8 个）"]
    T1["read_document"]
    T2["update_document ⚠write"]
    T3["search_knowledge"]
    T4["list_notes / read_note"]
    T5["create_note ⚠write"]
    T6["create_todo ⚠write"]
    T7["import_note_to_knowledge ⚠write"]
  end

  subgraph ST["存储层（复用）"]
    REPO["DocRepository / NoteRepository<br/>TodoRepository / KnowledgeRepository"]
    ARepo["AgentRunRepository<br/>（新增）"]
    DB[("SQLite<br/>+ agent_runs / agent_steps / tool_invocations")]
  end

  LLM["外部 OpenAI 兼容 API<br/>chat/completions（+ tools）"]

  UR -->|"HTTP + SSE"| AR
  AR --> SSE
  AR --> LOOP
  LOOP --> PR
  LOOP --> REG
  LOOP --> DIFF
  REG --> T1 & T2 & T3 & T4 & T5 & T6 & T7
  T1 & T2 --> REPO
  T3 & T7 --> REPO
  T4 & T5 & T6 --> REPO
  LOOP --> ARepo --> DB
  LOOP <-->|"complete_with_tools"| LLM
```

**依赖方向**：前端 → HTTP/SSE → Runtime → Registry → Tool → Repository → DB。单向，无回指。工具**不绕 HTTP 自调用**现有 REST 端点（省一次序列化，也避免鉴权死循环）。

---

## 3. 数据结构与接口

### 3.1 LLMClient 扩展（`src/zhiji/llm/client.py`）

现有 `complete()` / `stream_chunks()` 签名与行为**完全不变**，只抽 `_payload()` 复用。

```python
# 追加到 src/zhiji/llm/client.py
from __future__ import annotations
import json as _json
from typing import Any, Literal
from pydantic import BaseModel, Field


class ToolCall(BaseModel):
    """模型请求的一次工具调用；arguments 已解析为 dict。"""

    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    raw_arguments: str = ""


class LLMReply(BaseModel):
    """一次非流式（或流式收尾）模型回复的统一形状。"""

    content: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage_total: int = 0
    finish_reason: str | None = None

    def as_message(self) -> dict[str, Any]:
        """转成可回填 messages 的 assistant 消息；tool_calls 必须原样保留。"""
        message: dict[str, Any] = {"role": "assistant", "content": self.content or None}
        if self.tool_calls:
            message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": call.raw_arguments or _json.dumps(call.arguments, ensure_ascii=False),
                    },
                }
                for call in self.tool_calls
            ]
        return message


class ToolCallBuffer:
    """流式 tool_calls 增量累加器。

    三条铁律（写错就是线上 bug）：
    1. ``arguments`` 是字符串分片，**禁止**逐片 json.loads，只在 finish() 时解析一次；
    2. ``id`` 只在首片出现，后续分片没有；
    3. 并发多工具靠 ``index`` 区分，不能只用一个 buffer。
    """

    def __init__(self) -> None:
        self._slots: dict[int, dict[str, str]] = {}

    def feed(self, piece: dict[str, Any]) -> None:
        index = int(piece.get("index") or 0)
        slot = self._slots.setdefault(index, {"id": "", "name": "", "arguments": ""})
        if piece.get("id"):
            slot["id"] = str(piece["id"])
        function = piece.get("function") or {}
        if function.get("name"):
            slot["name"] += str(function["name"])       # name 也可能分片，必须累加
        if function.get("arguments"):
            slot["arguments"] += str(function["arguments"])

    def finish(self) -> list[ToolCall]:
        calls: list[ToolCall] = []
        for index in sorted(self._slots):
            slot = self._slots[index]
            raw = slot["arguments"].strip() or "{}"
            try:
                parsed = _json.loads(raw)
            except _json.JSONDecodeError:
                parsed = {"_raw": raw}                  # 解析失败降级，让模型自己纠错
            calls.append(
                ToolCall(
                    id=slot["id"] or f"call_{index}",
                    name=slot["name"],
                    arguments=parsed if isinstance(parsed, dict) else {"_raw": raw},
                    raw_arguments=raw,
                )
            )
        return calls


class LLMClient:
    def _payload(self, messages: list[dict], **overrides: Any) -> dict[str, Any]:
        """统一构造请求体；三个方法共用，避免参数漂移。"""
        payload: dict[str, Any] = {
            "model": self.model.model,
            "messages": messages,
            "temperature": overrides.get("temperature", 0.3),
            "max_tokens": overrides.get("max_tokens", 8000),
        }
        for key in ("response_format", "tools", "tool_choice", "stream"):
            value = overrides.get(key)
            if value:
                payload[key] = value
        return payload

    def complete_with_tools(
        self,
        messages: list[dict],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Literal["auto", "none"] = "auto",
        temperature: float = 0.3,
        max_tokens: int = 8000,
    ) -> LLMReply:
        """带工具的非流式补全。模型不支持 tools 时抛 LLMError(code="TOOL_UNSUPPORTED")。"""
        ...

    def stream_with_tools(
        self,
        messages: list[dict],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Literal["auto", "none"] = "auto",
        temperature: float = 0.3,
        max_tokens: int = 8000,
    ) -> Iterator[dict[str, Any]]:
        """带工具的流式补全，产出**事件 dict**（已实现，以此为准）：

        - ``{"type": "delta", "content": str}``  文本增量，可多次
        - ``{"type": "done", "reply": LLMReply}`` 流结束时一次性给出拼装好的 reply

        沿用现有 ``started`` 语义：一旦吐过内容**或收到任何工具分片**就不再重试，
        避免重复输出与参数被喂两遍。
        """
        ...
```

> **实现修订（2026-11-01，批次 1 落地后回写）**
> 原设计写的是 `Iterable[str | LLMReply]`（先吐 str、最后一个是 reply），实现改为 `Iterator[dict]` 事件流——Runtime 不必用 `isinstance` 猜类型，且后续要加 `{"type": "usage"}` 之类事件时不用破坏契约。**批次 2 的 Runtime 按事件 dict 消费，不要按旧签名写。**
> 同时 `LLMReply.content` / `finish_reason` 由 `str = ""` 改为 `str | None = None`：tool_calls 场景下 provider 返回的 content 就是 `null`，用 `""` 会让"无内容"与"空串"不可区分。
>
> **断流约定**：若流中途 HTTP 异常，`stream_with_tools` 直接抛 `LLMError`，**不会补发 `done` 事件**，已进 buffer 的工具分片随之丢弃。T10 的 SSE 层必须显式 `except` 并补一个 `final`/`error` 事件，否则前端会一直卡在 loading。


`complete_with_tools` 收到 400 且 body 含 `tools`/`function` 关键词 → `raise LLMError("...", code="TOOL_UNSUPPORTED")`。`AgentRuntime` 捕获后降级为纯文本模式（在 system 末尾追加「你当前无法调用工具，请直接回答」）。**这条降级分支必须有测试**——用户会配各种中转模型。

### 3.2 工具层（`src/zhiji/agent/tools/`）

```python
# src/zhiji/agent/tools/base.py
"""工具契约：LLM 看到的部分（spec）与执行的部分（invoke）分离。"""

from __future__ import annotations
from typing import Any, Literal, Protocol
from pydantic import BaseModel, Field


class ToolSpec(BaseModel):
    """工具的对外声明，1:1 映射为 OpenAI tools[].function。"""

    name: str                          # 蛇形、动词开头、全局唯一
    description: str                   # 必须写清「何时用 / 何时不用」，这是模型选对工具的唯一依据
    parameters: dict[str, Any]         # JSON Schema
    side_effect: Literal["read", "write"] = "read"
    requires_approval: bool = False
    timeout_seconds: float = 30.0
    max_repeat: int = 2                # 同一 run 内同工具同参数的允许次数


class ToolResult(BaseModel):
    """执行结果。content 回灌给 LLM（已截断），data 给前端渲染。"""

    ok: bool
    content: str
    data: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    dedupe_key: str | None = None
    #: 写工具挂起时返回的结构化 diff 提案；非 None 表示 run 需要审批
    proposal: dict[str, Any] | None = None


class ToolContext(BaseModel):
    """一次工具调用的执行上下文，由 Runtime 注入。"""

    run_id: str
    user_id: str | None = None
    doc_id: str | None = None
    doc_title: str = ""
    draft_version: int = 0
    selection: dict[str, Any] | None = None
    step_no: int = 0
    scratchpad: dict[str, Any] = Field(default_factory=dict)


class Tool(Protocol):
    spec: ToolSpec

    def invoke(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult: ...
```

```python
# src/zhiji/agent/tools/registry.py
class ToolRegistry:
    """注册、按策略过滤、重复调用计数、转 OpenAI schema。"""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        if tool.spec.name in self._tools:
            raise ValueError(f"工具重名: {tool.spec.name}")
        self._tools[tool.spec.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def openai_specs(self, *, allow_write: bool = False) -> list[dict[str, Any]]:
        """写工具在只读模式下**完全不出现**在 tools 列表里（硬约束，不靠 prompt）。"""
        return [
            {"type": "function", "function": {
                "name": t.spec.name,
                "description": t.spec.description,
                "parameters": t.spec.parameters,
            }}
            for t in self._tools.values()
            if allow_write or t.spec.side_effect != "write"
        ]

    def count_repeat(self, counts: dict[str, int], name: str, args: dict[str, Any]) -> int:
        """同工具同参数出现次数 +1 并返回；超过 spec.max_repeat 由 Runtime 拒绝。"""
        key = f"{name}:{hash_args(args)}"
        counts[key] = counts.get(key, 0) + 1
        return counts[key]
```

### 3.3 AgentState / PendingApproval（`src/zhiji/agent/state.py`）

```python
class SelectionSnapshot(BaseModel):
    """PRD §7 的选区快照；start/end 是字符偏移，block_index 是段落下标。"""

    start: int = 0
    end: int = 0
    text: str = ""
    block_index: int = 0
    block_count: int = 0


class PendingApproval(BaseModel):
    """等待人工确认的写操作。args 存全量，UI 只看 summary 与 proposal。"""

    tool_call_id: str
    tool_name: str
    args: dict[str, Any] = Field(default_factory=dict)
    summary: str = ""
    proposal: dict[str, Any] | None = None   # DiffProposal.model_dump()
    doc_id: str | None = None
    base_draft_version: int = 0
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class AgentState(BaseModel):
    """一次 run 的全部可变状态；可完整序列化，用于「挂起-确认-续跑」。"""

    run_id: str
    user_id: str | None = None
    doc_id: str | None = None
    doc_title: str = ""
    draft_version: int = 0
    selection: SelectionSnapshot | None = None
    scope_hint: Literal["selection", "document"] = "document"

    messages: list[dict[str, Any]] = Field(default_factory=list)   # OpenAI 格式，含 tool 消息
    step_no: int = 0
    max_steps: int = 8
    tool_calls_total: int = 0
    token_budget: int = 60_000
    tokens_used: int = 0

    allow_write: bool = True
    pending: PendingApproval | None = None
    #: 同工具同参数的调用计数，用于 max_repeat 防护
    repeat_counts: dict[str, int] = Field(default_factory=dict)
    scratchpad: dict[str, Any] = Field(default_factory=dict)
    #: 已应用的写操作快照（M1 只留最近一次，供前端撤销条兜底）
    last_applied: dict[str, Any] | None = None
```

### 3.4 AgentRuntime 主循环

```python
# src/zhiji/agent/runtime.py
class AgentRuntime:
    """决策环：模型思考 → 调工具 → 观察结果 → 再思考，直到产出最终答复。"""

    def run(self, state: AgentState, *, model_name: str | None = None) -> Iterator[dict[str, Any]]:
        """产出 SSE 事件字典流。挂起时 return，由 /decision 从 state_json 续跑。"""
        client = self.llm_factory(model_name)
        tools = self.registry.openai_specs(allow_write=state.allow_write)
        degraded = False

        while state.step_no < state.max_steps:
            if self._is_cancelled(state.run_id):
                yield ev.final(state, status="cancelled")
                return
            state.step_no += 1

            # ① 思考（流式；模型不支持 tools 时降级为纯文本）
            try:
                reply = self._think(client, state, tools, degraded)
            except LLMError as exc:
                if exc.code == "TOOL_UNSUPPORTED" and not degraded:
                    degraded = True
                    state.messages.append({"role": "system",
                                           "content": "你当前无法调用工具，请直接基于已知信息回答。"})
                    state.step_no -= 1
                    continue
                yield ev.error(exc.code or "LLM_FAILED", str(exc))
                return

            state.tokens_used += reply.usage_total
            self._record_step(state, kind="llm", content=reply.content, tokens=reply.usage_total)
            if reply.content:
                yield ev.step(state, content=reply.content)

            # ② 终止条件 1：不再要工具 = 最终答复
            if not reply.tool_calls:
                state.messages.append(reply.as_message())
                yield ev.final(state, status="succeeded", text=reply.content)
                return

            state.messages.append(reply.as_message())      # tool_calls 必须原样回填

            # ③ 逐个执行工具
            for call in reply.tool_calls:
                if self._is_cancelled(state.run_id):
                    yield ev.final(state, status="cancelled")
                    return
                tool = self.registry.get(call.name)
                if tool is None:
                    state.messages.append(_tool_msg(call.id, f"错误：不存在工具 {call.name}"))
                    continue
                yield ev.tool_call(state, call)

                # 终止条件 2：重复调用防护
                repeats = self.registry.count_repeat(state.repeat_counts, call.name, call.arguments)
                if repeats > tool.spec.max_repeat:
                    state.messages.append(_tool_msg(
                        call.id, f"错误：{call.name} 用相同参数已调用 {repeats} 次，请换思路或直接回答。"))
                    yield ev.tool_result(state, call, ok=False, summary="重复调用已拦截")
                    continue

                # 终止条件 3：写操作 → 挂起（不阻塞线程，state 已可序列化）
                if tool.spec.requires_approval:
                    result = tool.invoke(call.arguments, self._ctx(state))
                    if result.proposal is not None:
                        state.pending = PendingApproval(
                            tool_call_id=call.id, tool_name=call.name, args=call.arguments,
                            summary=result.content[:200], proposal=result.proposal,
                            doc_id=state.doc_id, base_draft_version=state.draft_version,
                        )
                        yield ev.diff_proposal(state, call, result.proposal)
                        yield ev.approval_required(state)
                        return                                # run 落 waiting_approval

                # ④ 只读工具：直接执行；异常不终止 run，转成 tool 消息让模型换路
                started = time.monotonic()
                try:
                    result = tool.invoke(call.arguments, self._ctx(state))
                except Exception as exc:  # noqa: BLE001
                    result = ToolResult(ok=False, content=f"工具执行失败：{exc}", error=str(exc))
                state.tool_calls_total += 1
                self._record_invocation(state, call, result, time.monotonic() - started)
                state.messages.append(_tool_msg(call.id, _clip(result.content, 2000)))
                if result.data.get("artifact"):
                    yield ev.artifact(state, result.data["artifact"])
                yield ev.tool_result(state, call, ok=result.ok,
                                     summary=result.content[:160], data=_public(result.data))

            # ⑤ 预算兜底：超出工具总数或 token 预算 → 注入收尾指令
            if state.tool_calls_total > state.max_steps * 3 or state.tokens_used > state.token_budget:
                state.messages.append({"role": "system",
                                       "content": "工具调用或 token 已达上限，请基于已有信息直接回答，不要再调用工具。"})

        # ⑥ 步数耗尽：强制收尾（绝不允许无限循环）
        final = client.complete(state.messages + [
            {"role": "system", "content": "请用已有信息给出最终答复，不要再调用工具。"}])
        yield ev.final(state, status="succeeded", text=final, truncated=True)
```

`resume(state, approved: bool)` 复用同一个循环：approved 时执行 `state.pending` 对应的写工具（真正落库），把结果作为 tool 消息回填；rejected 时回填「用户拒绝该修改，请询问用户想换什么方向，不要自动重试」。然后继续 `while`。

### 3.5 工具清单（8 个，按 PRD 用户故事反推）

| # | name | side_effect | 审批 | 服务的故事 | description 摘要（**完整版写入代码**） |
| --- | --- | --- | --- | --- | --- |
| 1 | `read_document` | read | — | 1,3,4,5,6,7 | 读取当前文档。三种模式：`outline` 只给段落索引+每段首 60 字；`full` 给全文（>20000 字时自动降级为 outline 并提示）；`range` 精读指定段落区间。当用户问"这份文档讲了什么"、需要基于正文回答或改写时用；如果只是想知道标题/字数，用 `outline` 更快。**不要**在还没确定改哪一段时用 `full`。 |
| 2 | `update_document` | write | ✓ | 3,5,7,8 | 修改当前文档正文并生成 diff 预览。支持 `range`（按字符偏移或段落下标替换，必须来自选区或 `read_document` 的段落索引）、`append`（文末追加）、`whole`（全文替换，仅当用户明确说"重写全文"）。**不会立即写库**——返回 diff 供用户确认。不要用它改标题（M1 不支持改标题）。 |
| 3 | `search_knowledge` | read | — | 5 | 在知识库中按关键词+向量混合检索片段。返回 chunk 文本摘要、所属资料标题与 id。当用户问"知识库里有没有讲过 X"、或需要引用外部资料补充正文时用。**不要**用它查当前文档内容（用 `read_document`），也不要用它找笔记（用 `list_notes`）。 |
| 4 | `list_notes` | read | — | 2 | 按标题/关键词模糊列出笔记（最多 20 条，只返回 id/标题/摘要/更新时间）。当用户用不精确的标题指代一篇笔记（"上周那篇向量检索入门"）时先用它定位；命中多条时把候选列给用户选。**不要**用它读正文（用 `read_note`）。 |
| 5 | `read_note` | read | — | 2 | 按 note_id 读取笔记正文（截断 6000 字，超出给首尾）。仅在已从 `list_notes` 拿到 id 后使用；需要把笔记内容整理成新文档或导入知识库时用。 |
| 6 | `create_note` | write | ✓ | 1 | 新建一篇独立笔记（标题+正文+可选标签），不修改当前文档。正文由你自己撰写后传入。当用户说"整理成一篇笔记""存成笔记"时用；如果用户要的是在当前文档里插入内容，用 `update_document`。 |
| 7 | `create_todo` | write | ✓ | 6 | 批量创建待办事项。`items` 数组每项含 title 与可选 due_date（ISO 8601）。用于把结论/行动项转成待办。**不要**把一整段话塞进一条 todo，每条应是一句话可执行动作。 |
| 8 | `import_note_to_knowledge` | write | ✓ | 2 | 把笔记导入指定知识库并切片索引（幂等：同笔记同库重复导入只更新不新增）。必须先有 note_id（来自 `list_notes`）和 library_id（来自用户指定或知识库列表）。返回切片数。 |

**刻意不做的工具**：`generate_note`（模型拿到 `read_document` 的正文后可自己撰写，少一个工具少一份不确定性）、`list_docs`（M1 面板绑定当前文档）、`get_task_status`（M1 无长任务工具）、`update/delete_*`（M1/M2 不给删除能力）。

---

## 4. 数据表设计

在 `src/zhiji/storage/tables.py` 追加 3 张表，沿用现有 `Mapped` + `Index` 风格。

```python
class AgentRunRow(Base):
    """一次 agent 运行。M2 全局入口复用同一张表，只多一个 source 字段区分入口。"""

    __tablename__ = "agent_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None)
    #: 会话 id：M1 由前端生成一个 panel 级 uuid，M2 复用全局会话 id
    conversation_id: Mapped[str | None] = mapped_column(String(36), index=True, default=None)
    #: 入口来源：docs（M1）/ global（M2）。M2 全局入口复用本表的关键
    source: Mapped[str] = mapped_column(String(24), default="docs", index=True)
    #: running / waiting_approval / succeeded / failed / cancelled / interrupted
    status: Mapped[str] = mapped_column(String(20), index=True, default="running")
    goal: Mapped[str] = mapped_column(Text, default="")            # 用户原始输入
    #: 绑定文档上下文（M2 全局入口为 None）
    doc_id: Mapped[str | None] = mapped_column(String(36), index=True, default=None)
    doc_title: Mapped[str] = mapped_column(String(240), default="")
    draft_version: Mapped[int] = mapped_column(Integer, default=0)
    model: Mapped[str | None] = mapped_column(String(80), default=None)
    allow_write: Mapped[bool] = mapped_column(Boolean, default=True)
    #: AgentState 全量 JSON。「挂起-确认-续跑」与 M2 断点恢复的唯一依据
    state_json: Mapped[str] = mapped_column(Text, default="{}")
    final_text: Mapped[str | None] = mapped_column(Text, default=None)
    step_count: Mapped[int] = mapped_column(Integer, default=0)
    tool_call_count: Mapped[int] = mapped_column(Integer, default=0)
    tokens_used: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)

    __table_args__ = (Index("ix_agent_runs_user_created", "user_id", "created_at"),)


class AgentStepRow(Base):
    """决策环的一步：一次 LLM 调用 / 一次工具调用 / 一次审批。构成可回放时间轴。"""

    __tablename__ = "agent_steps"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        ForeignKey("agent_runs.id", ondelete="CASCADE"), index=True)
    step_no: Mapped[int] = mapped_column(Integer, default=0)
    kind: Mapped[str] = mapped_column(String(16), default="llm")   # llm / tool / approval
    summary: Mapped[str] = mapped_column(Text, default="")          # 摘要，不是全文
    content: Mapped[str | None] = mapped_column(Text, default=None) # LLM 文本输出
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    tokens: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    __table_args__ = (Index("ix_agent_steps_run_step", "run_id", "step_no"),)


class ToolInvocationRow(Base):
    """一次工具调用明细：参数、结果摘要、审批结果、幂等键。用于成本核算与复现。"""

    __tablename__ = "tool_invocations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        ForeignKey("agent_runs.id", ondelete="CASCADE"), index=True)
    step_id: Mapped[str | None] = mapped_column(String(36), index=True, default=None)
    tool_call_id: Mapped[str] = mapped_column(String(64), default="")
    tool_name: Mapped[str] = mapped_column(String(64), index=True)
    args_json: Mapped[str] = mapped_column(Text, default="{}")
    result_summary: Mapped[str] = mapped_column(Text, default="")
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    #: none / approved / rejected / auto（同 run 内同参数第二次起自动放行）
    approval: Mapped[str] = mapped_column(String(16), default="none")
    dedupe_key: Mapped[str | None] = mapped_column(String(120), default=None)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    __table_args__ = (Index("ix_tool_invocations_run_tool", "run_id", "tool_name"),)
```

**`state_json` 存什么**：整个 `AgentState.model_dump(mode="json")`，含 `messages`（OpenAI 格式，含 tool 消息）、`pending`（含完整 `proposal`）、`repeat_counts`、`scratchpad`、`draft_version`。
**怎么支持挂起-续跑**：写工具返回 `proposal` 时 → `state.pending` 赋值 → `agent_runs.state_json` 写入 + `status="waiting_approval"` → 生成器 `return`。`/decision` 读 `state_json` → `AgentState.model_validate_json` → `resume()` → 沿用同一份 `messages` 继续循环。**这就是为什么必须把完整 `messages` 落盘**：续跑时模型要看到自己上一步的 tool_calls。
**怎么支持 M2 复用**：表里已有 `source` / `conversation_id` / `doc_id`（可空）。M2 全局入口只是 `source="global"`、`doc_id=None`，Runtime 与表结构零改动。

**撤销要不要后端表？结论：不要。**
PRD 只要「最近一次」，且保留窗口是「10 秒或至下一次编辑」——本质是**前端交互态**，不是业务数据。后端建表要新增迁移 + 权限过滤 + 过期清理策略，换来的是跨会话撤销（PRD 明确不做）。撤销实现为前端单槽位内存快照（见 §7.4）。若 M2 需要跨会话撤销，那时新增 `agent_edits` 表，接口形状不变。

---

## 5. 程序调用流程

### 5.1 正常只读问答

```mermaid
sequenceDiagram
    participant U as 用户
    participant P as AgentPanel
    participant R as useAgentRun
    participant A as agent_api
    participant RT as AgentRuntime
    participant T as ToolRegistry
    participant DB as SQLite

    U->>P: "这份方案里预算是多少"（无选区）
    P->>R: submit(text, {docId, draftVersion, selection:null})
    R->>A: POST /api/agent/runs (SSE)
    A->>DB: 建 agent_runs(status=running)
    A-->>R: event: run_start {run_id, model}
    A->>RT: run(state)
    RT->>DB: agent_steps#1 (kind=llm)
    RT-->>R: event: step {step_no:1, content:"我先读一下正文"}
    RT-->>R: event: tool_call {name:"read_document", args:{mode:"outline"}}
    RT->>T: get("read_document").invoke(args)
    T->>DB: DocRepository.get(doc_id)
    T-->>RT: ToolResult(ok, content=段落索引)
    RT->>DB: tool_invocations + agent_steps#2 (kind=tool)
    RT-->>R: event: tool_result {ok:true, latency_ms:18}
    RT->>DB: agent_steps#3 (kind=llm)
    RT-->>R: event: delta "预算约 120 万…"（流式）
    RT-->>R: event: final {status:"succeeded", text}
    RT->>DB: agent_runs(status=succeeded, final_text)
    R-->>P: 渲染气泡 + 工具轨迹条
    P-->>U: 回答含数字 + 「引自第 4 段」
```

### 5.2 写操作 + diff 确认（挂起 → approve → 续跑）

```mermaid
sequenceDiagram
    participant U as 用户
    participant O as DiffOverlay
    participant R as useAgentRun
    participant A as agent_api
    participant RT as AgentRuntime
    participant T as update_document
    participant DB as SQLite

    U->>R: "开头那段太啰嗦了，帮我压一压"（选区 1240-1386）
    R->>A: POST /api/agent/runs {selection, draft_version:17}
    A->>RT: run(state)
    RT->>T: invoke({mode:"range", range:{start:1240,end:1386}, new_text:"…"})
    T-->>RT: ToolResult(proposal=DiffProposal)  %% 不落库
    RT->>DB: agent_runs.state_json + status=waiting_approval
    RT-->>R: event: diff_proposal {blocks, stats, base_draft_version:17}
    RT-->>R: event: approval_required {pending}
    Note over R: 生成器 return，HTTP 流结束
    R->>O: 打开对比层（覆盖编辑区）
    U->>O: 点「确认应用」
    O->>R: decision(approve=true)
    R->>A: POST /api/agent/runs/{id}/decision {approve:true}
    A->>DB: 读 state_json → AgentState
    A->>RT: resume(state, approved=true)
    RT->>T: apply(state.pending.args)  %% 此时才真正 update
    T->>DB: DocRepository.update(content)
    RT->>DB: tool_invocations(approval=approved)
    RT-->>R: event: tool_result {ok:true, data:{content_sha, chars}}
    R->>A: GET /api/docs/{id}  %% 拉回权威正文
    A-->>R: {document.content}
    R->>O: 关闭对比层
    R-->>U: 编辑区更新 + 「已应用 Agent 修改 · 撤销」条
    RT-->>R: event: final
```

**为什么确认后才 GET 正文**：`new_content` 可能有 100KB，塞进 SSE 会撑爆事件帧；走现有 `GET /api/docs/{id}` 复用既有契约，零新协议。

### 5.3 拒绝 diff 后的分支

```mermaid
sequenceDiagram
    participant U as 用户
    participant R as useAgentRun
    participant A as agent_api
    participant RT as AgentRuntime

    U->>R: 点「拒绝」
    R->>A: POST /decision {approve:false}
    A->>RT: resume(state, approved=false)
    RT->>RT: messages += tool_msg("用户拒绝该修改，请询问方向，不要自动重试")
    RT-->>R: event: step {content:"这段先不改。要我换个方向，还是只给建议不动正文？"}
    RT-->>R: event: final
    Note over R: diff 卡标「已拒绝」<br/>附「换个方向」「只给建议」两个按钮<br/>**不自动重试**
    U->>R: 点「换个方向」
    R->>A: POST /api/agent/runs（新 run，带上拒绝上下文）
```

---

## 6. SSE 事件协议

事件名常量集中在 `src/zhiji/agent/events.py`（`class EventType(StrEnum)`），前端 `agentChips.js` 同侧硬编码同名常量，**两侧唯一来源就是这份表**。

| 事件 | 字段 | 前端用途 |
| --- | --- | --- |
| `run_start` | `run_id`, `model`, `doc_id`, `draft_version`, `max_steps` | 面板状态点 → 思考中；记录 base 版本 |
| `step` | `step_no`, `kind:"llm"`, `content` | 追加一条 agent 气泡（或合并到上一条） |
| `delta` | `text` | 流式追加到当前气泡（打字机） |
| `tool_call` | `step_no`, `call_id`, `name`, `args_preview`（≤120 字） | 轨迹条新增一行，状态 `running` |
| `tool_result` | `call_id`, `name`, `ok`, `summary`（≤160 字）, `data`, `latency_ms`, `error` | 轨迹条该行状态改 `ok`/`failed`，可展开看 data |
| `diff_proposal` | `call_id`, `doc_id`, `base_draft_version`, `mode`, `blocks[]`, `stats{added_chars,removed_chars,changed_blocks,old_lines,new_lines}` | 面板出摘要卡 + 打开 `DiffOverlay` |
| `approval_required` | `run_id`, `pending{tool_name, summary, base_draft_version}` | 锁定确认按钮、状态点 → 等待确认 |
| `artifact` | `kind:"note"\|"todo"\|"knowledge_doc"`, `items[{id,title,hint}]` | 产物卡片（可点跳转） |
| `final` | `status:"succeeded"\|"cancelled"\|"truncated"`, `text`, `run_id` | 状态点 → 就绪；结束 loading |
| `error` | `code`, `message`, `retryable` | 轨迹条标红 + 一句话说明 + `重试` 按钮 |
| `done` | `run_id` | 兜底收流（等价于 `[DONE]`） |

> ✅ **实现状态**：`delta` 事件**已由后端真流式发出**。`runtime.py` 的 `_think()` 改为
> 走 `LLMProvider.stream_with_tools()`：每收到一个文本增量分片就 `yield delta_event(text)`，
> 主循环再补一个 `step_event`（带完整 `reply.content`）以满足「拿到完整段落即可做 diff/引用」
> 的语义。前端 `useAgentRun.onDelta` 直接把 `delta` 追加进气泡并标 `streamed`，`onStep` 在
> 收到同内容的 `step` 时消费掉 `streamed` 标记、不再重复打字——真正的边收边显，首字延迟降到
> 首个 chunk 的往返时间，而非整段生成时间。`stream_with_tools` 在 `llm/client.py` 已落地，
> `tests/test_llm_tools.py` 覆盖分片累加与断流；`tests/test_agent_runtime.py` 的
> `test_readonly_chain_streams_deltas_before_step` 断言「每轮 step 之前的 delta 拼接 == step 文本」。
>
> 降级路径（模型不支持 tools → `LLMError(code="TOOL_UNSUPPORTED"`）仍走非流式 `complete()`，
> 该分支本就只有一段纯文本、无工具分片，不套流式无收益。

`blocks[]` 元素结构（`DiffBlock.model_dump()`）：

```json
{
  "kind": "replace",
  "old_start": 7, "new_start": 7,
  "old_text": "我们预计在第三季度把获客成本压到 40 元以下，主要通过……",
  "new_text": "Q3 目标：获客成本 ≤40 元，主要靠……",
  "segments": [
    {"text": "Q3 目标：", "changed": true},
    {"text": "获客成本 ", "changed": false},
    {"text": "≤40 元", "changed": true}
  ]
}
```

**完整事件序列示例**（换行分隔的 SSE 帧）：

```text
data: {"type":"run_start","run_id":"r_8f2c","model":"gpt-4o-mini","doc_id":"doc_8f2c1a","draft_version":17,"max_steps":8}

data: {"type":"step","step_no":1,"kind":"llm","content":"我先看一下选区上下文。"}

data: {"type":"tool_call","step_no":1,"call_id":"call_1","name":"read_document","args_preview":"{\"mode\":\"range\",\"block_start\":7,\"block_end\":7}"}

data: {"type":"tool_result","call_id":"call_1","name":"read_document","ok":true,"summary":"第 7 段 146 字：我们预计在第三季度…","data":{"chars":146},"latency_ms":18}

data: {"type":"tool_call","step_no":2,"call_id":"call_2","name":"update_document","args_preview":"{\"mode\":\"range\",\"range\":{\"start\":1240,\"end\":1386}}"},

data: {"type":"diff_proposal","call_id":"call_2","doc_id":"doc_8f2c1a","base_draft_version":17,"mode":"paragraph","blocks":[{"kind":"replace","old_start":7,"new_start":7,"old_text":"我们预计在第三季度把获客成本压到 40 元以下，主要通过加大内容投放、优化投放结构以及提高自然流量占比三条路径实现。","new_text":"Q3 目标：获客成本压到 40 元以下，靠内容投放、投放结构优化与自然流量三条路径。","segments":[{"text":"Q3 目标：","changed":true},{"text":"获客成本","changed":false}]}],"stats":{"added_chars":38,"removed_chars":52,"changed_blocks":1,"old_lines":1,"new_lines":1}}

data: {"type":"approval_required","run_id":"r_8f2c","pending":{"tool_name":"update_document","summary":"改第 7 段，+38 / −52 字","base_draft_version":17}}

data: {"type":"done","run_id":"r_8f2c"}
```

（`done` 前若已 `final`，`final` 里带 `text`；挂起场景只有 `approval_required` + `done`。）

---

## 7. 前端改造设计

### 7.1 `DocsWorkspace.vue`（1975 行）怎么拆

**不重写、不整体抽 composable**（风险太高）。策略是「删一块、加两块、留其余」：

- **删**：右侧 assist 面板模板（约 `actionMeta` 起的模板段）+ `runAssist` / `insertAssistOutput` / `replaceAssistSelection` / `replaceAssistWhole` / `copyAssistOutput` / `stopAssist` / `selectAction` 共约 150 行脚本。`assist` reactive 对象整体移除。
- **加**：`<AgentPanel>`（右栏 360px，占原位置）+ `<DiffOverlay>`（`position:absolute` 覆盖编辑区）。
- **留**：文档列表、`draft` / `markDirty` / `saveCurrent` / `applyContent` / `captureSelection`、批量转换、导出、`useSplit`。全部不动。
- **改 3 处**：① `editVersion`（第 106 行）改为 `const draftVersion = ref(0)`，`markDirty()` 里 `draftVersion.value += 1`；② `applyContent(nextContent, caret)` 增加一个可选参数 `{ fromAgent: false }`，agent 应用时记录撤销快照；③ 模板右栏替换。

### 7.2 组件树与职责

```
DocsWorkspace.vue
├── 左栏：文档列表（不动）
├── 中栏：编辑区（不动）
│   └── DiffOverlay.vue        ← 新增，覆盖层
└── 右栏：AgentPanel.vue       ← 新增，替换旧操作轨
    ├── PromptChips.vue        ← 新增
    ├── 会话流 v-for AgentMessage.vue
    │   ├── ToolTrace.vue      ← 工具轨迹条
    │   ├── DiffCard.vue       ← diff 摘要卡
    │   └── ArtifactCard.vue   ← 产物卡
    └── 输入区（选区提示条 + textarea + 发送）
```

| 组件 | 职责 | props | emits |
| --- | --- | --- | --- |
| `AgentPanel.vue` | 会话生命周期宿主：持有 `useAgentRun()`，渲染四段布局 | `docId`, `docTitle`, `content`, `draftVersion`, `selection`, `model` | `apply-diff(proposal)`, `reject-diff(runId)`, `regenerate(runId)`, `open-artifact({kind,id})`, `undo()` |
| `PromptChips.vue` | 渲染 5 个 chips，点击填模板（**不发送**） | `selection`, `chips` | `pick(text)` |
| `AgentMessage.vue` | 单条气泡：user 右侧 / agent 左侧，插槽挂卡片 | `message`（`{role, text, cards[]}`）, `expanded` | `toggle`, `open-card` |
| `ToolTrace.vue` | 轨迹条：折叠态「读了文档 · 检索知识库 3 条」，展开态逐行 | `steps[]`, `defaultOpen` | — |
| `DiffCard.vue` | 面板内摘要卡：「改 1 段，+38 / −52 字」+ 状态徽标 | `proposal`, `stats`, `state`（pending/applied/rejected/stale/superseded）, `baseDraftVersion`, `currentDraftVersion` | `reopen`, `regenerate` |
| `DiffOverlay.vue` | 编辑区对比层：变更块 + 字符级高亮 + 折叠未变区 + 底部固定条 | `open`, `blocks`, `stats`, `mode`, `stale` | `confirm`, `reject`, `regenerate`, `close` |
| `ArtifactCard.vue` | 产物卡（笔记/待办/资料），点击跳转对应工作区 | `kind`, `items` | `open(item)` |

### 7.3 diff 渲染方案

**结论：后端算 diff，前端只渲染。**
理由：① diff 必须与「实际会写入的文本」严格一致，后端是唯一真相源；② diff 结果要落 `state_json`（挂起-续跑要重放同一份提案），前端算的东西没法回放；③ 后端只需 `difflib.SequenceMatcher`（标准库），约 120 行；④ 前端省掉一套算法和它的测试。

**算法**（`src/zhiji/agent/diff.py`）：
1. 按 `\n\n` 切段落（`split_blocks`），段落数不等时用 `SequenceMatcher(None, old_blocks, new_blocks)` 对齐 → 得到 `equal/replace/insert/delete` 块；
2. `replace` 块内再跑一次 `SequenceMatcher(None, old_text, new_text).get_opcodes()` → 生成 `segments[{text, changed}]`（字符级高亮）；
3. 只返回变更块（`equal` 块折算为 `omitted_lines` 计数），前端据此渲染「… 省略 42 行 …」；
4. `changed_blocks > 8` 或 `mode == "whole"` → 自动切全文视图（`mode: "full"`），未变块默认折叠。

**高亮**：`segments` 直接 `v-for` 渲染 `<span :class="{'is-changed': seg.changed}">`，删/增分别用 `--danger` / `--success` 底色，**不做 HTML 拼接**（避免 `v-html` 注入）。新增行/删除行双列布局，移动端单列上下叠。

**对比层覆盖编辑区**：`DiffOverlay` 用 `position:absolute; inset:0` 挂在编辑区容器上（容器加 `position:relative`），`z-index` 高于 textarea。关闭时 `v-if` 卸载，编辑区回到正常编辑态，`draft.content` 一字未动。这也天然满足「未确认前正文一字不变」。

### 7.4 撤销机制

**结论：前端内存快照，单槽位。**
`useAgentUndo.js` 维护 `snapshot = { docId, before, after, appliedAt }`（`before` 是应用前全文，`after` 是应用后全文）。
- 应用时：`applyContent` 前 `undo.capture({docId, before: draft.content, after: nextContent})`。
- 撤销时：校验 `draft.content === snapshot.after`；若不等（用户中途手改过）→ 弹二次确认「会一并丢弃你的手动修改」（PRD 待确认 1 的推荐答案：仍允许 + 提示）；确认后 `applyContent(snapshot.before)` 并清空槽位（**只能撤一次**）。
- 失效条件：切换文档、10 秒超时、下一次 `capture` 覆盖。

### 7.5 `draft_version` 落在哪

`DocsWorkspace.vue` 的 `draftVersion = ref(0)`（替代原 `editVersion` 计数器）。自增点：`markDirty()` 内（覆盖用户键入、粘贴、agent 应用三种来源）。
`useAgentRun` 发送时把 `draftVersion.value` 打进请求体；`diff_proposal.base_draft_version` 回传后与之比对：不等 → 卡片 `state="stale"`、确认按钮文案改为 `重新生成后再确认`、`DiffOverlay` 禁用 `confirm`。**比对只在前端做**（后端已落 `agent_runs.draft_version` 供审计，不做拦截——拦截逻辑在前端更准确，因为后端不知道用户此刻的编辑器状态）。

---

### 7.6 选区钉住与重映射

> 对应 PRD §7.1 / §7.2。**核心差异**：发送时不能读 textarea 的瞬时选区，必须读钉住的独立状态。

**新增 `frontend/src/lib/useDocSelection.js`（约 80 行）**

```js
// 钉住的选区：跨多轮存活，与编辑器光标解耦
// { start, end, text, blockIndex, blockCount, pinnedDraftVersion, pinnedAt }
const pinned = ref(null)

/** 编辑器 mouseup / keyup 且 start !== end 时调用；写入即覆盖旧选区 */
function pin(from, to, content, blockMeta) { ... }

/** 点 × / 重新选择 / docId 变化 / 重映射失败时调用 */
function clear() { ... }

/** 发送时取：优先 pinned，其次瞬时选区（首次选完立刻发送的场景） */
function current(content) { ... }
```

- `captureSelection()` 保留现有实现，但**发送路径改为读 `pinned`**。瞬时选区只用于「选完立刻发」的兜底。
- 清除触发：点 ×、重新选择、`watch(docId)`、重映射返回 null。

**重映射 `remapSelection(pinned, blocks, oldContent, newContent, mode)`**

> ⚠️ **本节初版（T15 施工前）的伪代码是错的，已按实现修正。** 初版把 `blocks[].old_range` /
> `new_range` 当成**字符偏移**直接做 `start += delta`。但 `diff.py` 第 148-168 行的
> `i1/i2/j1/j2` 来自 `SequenceMatcher(None, old_blocks, new_blocks)`，是**段落下标**。
> 照初版实现会把选区钉到完全不相干的文字上。**不要改回去。**

必须先把段落下标换成字符偏移，再按字符区间平移：

```js
// 与后端 split_blocks（diff.py:51-63）语义严格一致，额外记录每段的 [start, end)
//   text.replace(/\r\n/g,'\n').replace(/\r/g,'\n').replace(/^\n+/,'').replace(/\n+$/,'')
//       .split('\n\n').filter(b => b.trim())
function splitBlocksWithSpans(text) { /* → [{start, end, text}] */ }

function remapSelection(pinned, blocks, oldContent, newContent, mode = 'blocks') {
  if (!pinned) return null
  if (mode === 'full') return null                                  // 全文重写 → 不可靠
  const spans = splitBlocksWithSpans(oldContent)
  if (!spans.length) return null

  // 段落下标 → 字符区间 + 长度差
  const changed = blocks
    .filter(b => b.kind !== 'equal')
    .map(b => toCharChange(b, spans, oldContent.length))
    .filter(Boolean)
    .sort((a, b) => a.oldCharStart - b.oldCharStart)

  // 门槛按【变更块数】判，不能按 blocks 总数——equal 块不影响可映射性。
  // 12 段里改 6 处时 blocks 总数可能已达 12，但后端 mode 仍是 blocks，完全可映射。
  if (!changed.length || changed.length > DIFF_FULL_MODE_THRESHOLD) return null
  if (changed.some(c => c.kind === 'delete' &&
      c.oldCharStart < pinned.start && c.oldCharEnd > pinned.end)) return null

  // 累计位移，不要边算边改 start/end：两个变更块都在选区之前且 delta 为负时，
  // 用「已平移过的 start」去比「未平移的 oldCharEnd」会误判成重叠。
  let before = 0, inside = 0, overlap = false
  for (const c of changed) {
    if (c.oldCharEnd <= pinned.start) { before += c.delta; continue }
    if (c.oldCharStart >= pinned.end) continue
    inside += c.delta
    overlap = true
  }
  const start = clamp(pinned.start + before, 0, newContent.length)
  const end = clamp(pinned.end + before + inside, start, newContent.length)
  // 未重叠时校验文本一致；对不上则只在 indexOf 唯一命中时采纳，否则返回 null
  // （调用方据此清除选区并提示「文档已大幅改动」）
}
```

**`delta` 的算法（T15 修正，容易漏）**：`diff.py:151-152` 用 `'\n\n'.join(slice)` 构造块文本，
所以 `old_text` / `new_text` **不含**与左右邻居之间的那个分隔符。

| 块类型 | 旧侧段数 | 新侧段数 | `delta` |
| --- | --- | --- | --- |
| `replace` | n > 0 | m > 0 | `len(new_text) - len(old_text)`（内部分隔符已含在文本里） |
| `insert` | 0 | m > 0 | `len(new_text) + 2` |
| `delete` | n > 0 | 0 | `-len(old_text) - 2` |

少算这 2 个字符，`insert` / `delete` 之后的选区会偏 2 格：要么靠 `indexOf` 兜回来但
`updated` 被误标成 `true`（输入区无端亮「已更新」），要么直接判不可靠把选区清掉。

- **调用点**：`applyContent(nextContent, caret, { fromAgent: true })` 内部，顺序为「`undo.capture` → 覆盖正文 → `remapSelection` → `draftVersion.value += 1`」。放错顺序会导致下一轮发送带旧坐标。
- 后端**零改动**：`diff_proposal.blocks` 已含 `old_range` / `new_range` 与 `old_text` / `new_text`，重映射纯前端计算。
- 回归护栏：`frontend/scripts/check-remap.mjs`（零依赖，`node scripts/check-remap.mjs`，20 条断言）。

**组件契约变化**

| 组件 | 变化 |
| --- | --- |
| `AgentPanel.vue` | `selection` prop 语义改为「钉住的选区」（可为 null），不再是瞬时选区 |
| 输入区 | 新增选区标记条：`第 7 段 · 146 字 ×`，`updated` 时显示「已更新」徽标 |
| `PromptChips.vue` | 模板拼接改用钉住选区，与 `AgentPanel` 同源 |

**任务影响**：T15 验收增加「选区钉住跨多轮」与「应用后重映射」两项；新增文件 `useDocSelection.js`（见 §9）。

---

## 8. 必须改造的现有文件

| 文件 | 函数 / 区块 | 改什么 | 风险 |
| --- | --- | --- | --- |
| `src/zhiji/llm/client.py`（157 行） | 全文 | 抽 `_payload()`；新增 `ToolCall` / `LLMReply` / `ToolCallBuffer` / `complete_with_tools()` / `stream_with_tools()`；400+`tools` 关键词 → `LLMError(code="TOOL_UNSUPPORTED")` | **中**。`complete()` / `stream_chunks()` 必须行为不变（有 429/5xx 退避 + `started` 防重试的既有测试）；只抽 payload，不改重试逻辑 |
| `src/zhiji/web/docs_api.py`（563 行） | 第 70-78 行 `_sse` / `_queue_get` | 移到 `web/sse.py`，此处改为 import 复用（供 `agent_api.py` 共享） | **低**。纯搬迁，符号名不变 |
| `src/zhiji/web/docs_api.py` | 第 271-337 行 `assist_stream` | **保留不动**（旧 4 动作的 REST 契约不能破；chips 走新 agent 路径） | **低** |
| `src/zhiji/storage/tables.py`（492 行） | 文件末尾 | 追加 `AgentRunRow` / `AgentStepRow` / `ToolInvocationRow` | **低**。新表，`create_all()` 自动建；无 ALTER |
| `src/zhiji/storage/__init__.py` | 导出区 | 导出 `AgentRunRepository` / `AgentStepRepository` / `ToolInvocationRepository` | **低** |
| `src/zhiji/web/app.py` | 第 1252 行 `include_router(create_docs_router(...))` 之后 | 追加 `app.include_router(create_agent_router(auth_database, _scope_user, config=config, resolve_model=_resolve_model))` | **低**。注意路由注册顺序：`/api/agent/*` 与 `/api/docs/*` 无前缀冲突 |
| `frontend/src/workspaces/DocsWorkspace.vue`（1975 行） | 第 71-102 行 `actionMeta` / `assist` | 删除 `actionMeta` 与 `assist`，替换为 `const draftVersion = ref(0)` | **中**。`actionMeta` 在模板多处引用，需同步删干净 |
| 同上 | 第 106 行 `let editVersion = 0` | 改为 `const draftVersion = ref(0)`；`markDirty()` 内 `draftVersion.value += 1` | **中**。`editVersion` 被 `openDocument` 用作并发保护，需保留一个独立的 `loadVersion`（已存在） |
| 同上 | 第 392-399 行 `applyContent` | 增加 `options.fromAgent`；agent 应用前调 `undo.capture()`，应用后调 `selection.remap()`（必须在 `draftVersion += 1` **之前**） | **中**。顺序错了下一轮会带旧坐标 |
| 同上 | 第 373-378 行 `captureSelection` | 保留原实现；发送路径改为读 `useDocSelection` 的 `pinned`；`mouseup`/`keyup` 且非空选区时 `pin()` | **中**。瞬时选区在用户点进输入框后失效，不能作多轮依据（见 §7.6） |
| 同上 | 第 627-767 行 assist 脚本段（约 140 行） | 整段删除 | **中**。`onKeydown`（第 774 行）里 `runAssist` 的 Ctrl+Enter 分支要改指向 `AgentPanel` 的暴露方法 |
| 同上 | 模板右栏（`assist` 面板整块，约 200 行） | 替换为 `<AgentPanel>` + `<DiffOverlay>` | **高**（改动最大的一块）。建议先加新组件、跑通、再删旧模板 |
| 同上 | 中栏编辑区容器 | 加 `position:relative`（供 `DiffOverlay` 定位） | **低** |
| `frontend/src/lib/api.js` | — | **零改动**。现有 `streamSSE(path, body, onEvent, {signal})` + `api(path, opts)` 已满足全部需求（SSE 帧解析 `data: ` 前缀、401 处理、AbortController） | 无 |

---

## 9. 新增文件清单

### 后端

| 路径 | 职责 | 预估行数 |
| --- | --- | --- |
| `src/zhiji/agent/__init__.py` | 导出 `AgentRuntime` / `build_default_registry` | 20 |
| `src/zhiji/agent/state.py` | `AgentState` / `PendingApproval` / `SelectionSnapshot` | 90 |
| `src/zhiji/agent/events.py` | `EventType` 常量 + `ev.step/tool_call/...` 构造器（**SSE 协议唯一来源**） | 110 |
| `src/zhiji/agent/prompts.py` | `build_agent_system_prompt(state)`，含工具使用纪律与选区语义说明 | 80 |
| `src/zhiji/agent/diff.py` | `split_blocks` / `build_diff_proposal` / `DiffBlock` / `DiffProposal`（纯函数） | 160 |
| `src/zhiji/agent/runtime.py` | `AgentRuntime.run()` / `resume()` / `_think()` / 记录落库 | 260 |
| `src/zhiji/agent/tools/__init__.py` | `build_default_registry()` | 40 |
| `src/zhiji/agent/tools/base.py` | `ToolSpec` / `ToolResult` / `ToolContext` / `Tool` | 90 |
| `src/zhiji/agent/tools/registry.py` | `ToolRegistry`（含 `allow_write` 过滤、`count_repeat`） | 80 |
| `src/zhiji/agent/tools/document.py` | `read_document` / `update_document` | 230 |
| `src/zhiji/agent/tools/knowledge.py` | `search_knowledge` / `import_note_to_knowledge` | 170 |
| `src/zhiji/agent/tools/notes.py` | `list_notes` / `read_note` / `create_note` | 190 |
| `src/zhiji/agent/tools/todos.py` | `create_todo`（批量 + dedupe） | 100 |
| `src/zhiji/storage/agent_repository.py` | 3 个 Repository + `run_to_dict` / `step_to_dict` | 200 |
| `src/zhiji/web/sse.py` | `_sse` / `_queue_get` / `stream_from_queue`（从 docs_api 抽出） | 60 |
| `src/zhiji/web/agent_api.py` | 5 个端点 + Pydantic 请求模型 + 生成器驱动 | 280 |

### 前端

| 路径 | 职责 | 预估行数 |
| --- | --- | --- |
| `frontend/src/workspaces/docs/AgentPanel.vue` | 面板宿主（四段布局 + SSE 生命周期） | 320 |
| `frontend/src/workspaces/docs/AgentMessage.vue` | 单条气泡 + 卡片插槽 | 110 |
| `frontend/src/workspaces/docs/ToolTrace.vue` | 工具轨迹条（折叠/展开、失败标红） | 140 |
| `frontend/src/workspaces/docs/DiffCard.vue` | diff 摘要卡 + 状态徽标（5 态） | 130 |
| `frontend/src/workspaces/docs/DiffOverlay.vue` | 编辑区对比层 + 底部操作条 | 260 |
| `frontend/src/workspaces/docs/ArtifactCard.vue` | 产物卡（笔记/待办/资料） | 100 |
| `frontend/src/workspaces/docs/PromptChips.vue` | 5 chips（第 5 个可开关） | 90 |
| `frontend/src/workspaces/docs/useAgentRun.js` | SSE 消费、消息状态机、pending、draft_version 比对 | 280 |
| `frontend/src/workspaces/docs/useAgentUndo.js` | 单槽位撤销 | 60 |
| `frontend/src/workspaces/docs/useDocSelection.js` | 选区钉住（跨多轮）+ 应用后重映射 | 80 |
| `frontend/src/workspaces/docs/agentChips.js` | chips 模板 + 事件名常量 + `todoChip` 开关 | 70 |
| `frontend/src/lib/diffRender.js` | `blocks` → 渲染行（含省略行计算、段落折叠） | 110 |

### 测试

| 路径 | 覆盖 | 预估行数 |
| --- | --- | --- |
| `tests/test_llm_tools.py` | tool_calls 非流式解析、3 片 arguments 累加、2 个并发 index、name 分片、`TOOL_UNSUPPORTED` 降级 | 200 |
| `tests/test_agent_diff.py` | 段落级 diff、字符级 segments、>8 块切全文、空文档 | 140 |
| `tests/test_agent_tools.py` | 8 个工具的 schema 合法性、`allow_write` 过滤、写工具 proposal 不落库、dedupe | 220 |
| `tests/test_agent_runtime.py` | FakeLLM 脚本化：只读链路、挂起→approve 续跑、reject 续跑、max_steps 兜底、max_repeat 拦截、工具异常不崩 | 320 |
| `tests/test_agent_api.py` | 端点契约、SSE 帧序列、`/decision` 幂等、越权 404 | 200 |

风格约定：`from __future__ import annotations`、全量类型标注、中文 docstring、Pydantic v2（`Field(default_factory=...)`、`model_dump(mode="json")`）。

---

## 10. 任务列表

### 批次 1：LLM 层工具调用能力（可独立跑测试）

| ID | 标题 | 涉及文件 | 依赖 | 验收标准 |
| --- | --- | --- | --- | --- |
| T01 | `_payload` 抽取 + `ToolCall`/`LLMReply` + 非流式 `complete_with_tools` | `llm/client.py`, `tests/test_llm_tools.py` | — | 现有 429/5xx 重试测试全绿；`complete_with_tools` 能解析单工具/多工具；400 含 `tools` → `LLMError(code="TOOL_UNSUPPORTED")` |
| T02 | `ToolCallBuffer` + `stream_with_tools` | `llm/client.py`, `tests/test_llm_tools.py` | T01 | 断言：arguments 分 3 片到达后拼装结果与完整 JSON 等价；2 个并发 index 不串槽；`name` 分 2 片累加；`id` 只在首片不丢；`[DONE]` 前 flush；坏 JSON 降级 `{"_raw":...}` |

### 批次 2：工具层 + Runtime（FakeLLM 可跑通）

| ID | 标题 | 涉及文件 | 依赖 | 验收标准 |
| --- | --- | --- | --- | --- |
| T03 | 工具契约 + 注册表 | `agent/tools/base.py`, `registry.py`, `tests/test_agent_tools.py` | — | `openai_specs(allow_write=False)` 不含写工具；`count_repeat` 第 3 次返回 3；重名注册抛错 |
| T04 | 段落级 diff 引擎 | `agent/diff.py`, `tests/test_agent_diff.py` | — | 单段替换 → 1 个 `replace` 块 + 字符级 segments；插入/删除块正确；`changed_blocks>8` → `mode="full"`；空文档不崩 |
| T05 | 只读工具（4 个） | `agent/tools/document.py`(read), `notes.py`(list/read), `knowledge.py`(search) | T03 | 每个 spec 的 `parameters` 能被 `jsonschema` 校验；对真实 SQLite fixture 返回 ok；`read_document(mode="full")` 超 20000 字自动降级 outline 并提示 |
| T06 | 写工具（4 个）+ dedupe | `agent/tools/document.py`(update), `notes.py`(create), `todos.py`, `knowledge.py`(import) | T03, T04 | `update_document` 返回 `proposal` 且**数据库正文未变**；同 `dedupe_key` 二次调用返回已有 id 不新增；`create_todo` 批量 3 条落 3 行 |
| T07 | `AgentState` + 事件构造器 + system prompt | `agent/state.py`, `events.py`, `prompts.py` | — | `AgentState.model_validate_json(state.model_dump_json())` 往返等价（含 `pending`）；`EventType` 11 个常量与 §6 表格一致 |
| T08 | `AgentRuntime` 主循环 + FakeLLM 测试 | `agent/runtime.py`, `agent/tools/__init__.py`, `tests/test_agent_runtime.py` | T05, T06, T07 | FakeLLM 脚本 `[read_document] → 文本` 断言 `step_count==2`、`agent_steps` 2 行、`tool_invocations` 1 行；`[update_document]` → 挂起并 yield `diff_proposal`+`approval_required`；approve 续跑后正文变更；reject 后正文不变且 run `succeeded`；FakeLLM 永返 tool_call → 必出 `final` |

### 批次 3：后端 API + 数据表（curl 可验证）

| ID | 标题 | 涉及文件 | 依赖 | 验收标准 |
| --- | --- | --- | --- | --- |
| T09 | 3 张表 + Agent Repository | `storage/tables.py`, `storage/agent_repository.py`, `storage/__init__.py` | — | `create_all()` 建表成功；旧库启动自动补表；`AgentRunRepository.create/get/update_state/finish` 有测试；`state_json` 可完整往返 |
| T10 | SSE 工具函数抽取 + `agent_api.py` 五端点 | `web/sse.py`, `web/agent_api.py` | T08, T09 | `POST /api/agent/runs` 返回 `text/event-stream` 且首帧是 `run_start`；`/decision` 对非 `waiting_approval` 的 run 返回 409；`GET /runs/{id}` 返回 run+steps+invocations；`GET /config` 返回 `todo_chip`；**`stream_with_tools` 抛 `LLMError` 时必须补 `error` 帧，不能让连接静默断掉** |
| T11 | `app.py` 挂载 + 端到端 curl 冒烟 | `web/app.py`, `docs/system_design.md` 附 curl 清单 | T10 | 用真实模型 curl「这份文档讲了什么」→ 收到 `tool_call: read_document` + `final`；`GET /runs/{id}` 能回放同一轨迹；`pytest` 429 passed 不回归；`mypy` + `ruff` 零错误 |

### 批次 4：前端面板 + diff（浏览器可验证）

| ID | 标题 | 涉及文件 | 依赖 | 验收标准 |
| --- | --- | --- | --- | --- |
| T12 | chips + 对比层（静态可渲染） | `agentChips.js`, `PromptChips.vue`, `DiffOverlay.vue`, `lib/diffRender.js` | — | 用 mock `blocks` 渲染：变更块高亮、未变区折叠「… 省略 N 行 …」、底部 `+38 / −52 字` 正确；chips 点击填入输入框**不发送**；第 5 个 chip 受 `todoChip` 开关控制 |
| T13 | 会话流三件套 | `AgentMessage.vue`, `ToolTrace.vue`, `ArtifactCard.vue` | T12 | mock 数据下 user 右/agent 左；轨迹条默认展开可折叠；失败行标红可展开；产物卡可点 |
| T14 | `useAgentRun` + `DiffCard` | `useAgentRun.js`, `DiffCard.vue`, `AgentPanel.vue` | T11, T13 | 接真实后端：流式打字机；`tool_call` 1 秒内出行；`diff_proposal` 唤起对比层；`base_draft_version != draftVersion` → 卡片 `stale` + 按钮文案变更 |
| T15 | 撤销 + 选区钉住/重映射 + `DocsWorkspace` 接线 | `useAgentUndo.js`, `useDocSelection.js`, `DocsWorkspace.vue` | T14 | 删除旧 assist 右栏与脚本，页面无残留引用；确认应用后正文更新 + 撤销条出现；点撤销回到应用前；手改后再撤销弹二次确认；**切换文档/10 秒后撤销条消失**；**选中一段连发 3 条消息均携带同一选区，点 × 后失效**；**应用 diff 后「再改改这段」仍指向同一块内容；全文重写后选区清除并提示** |
| T16 | 全链路验收 | 全部 | T15 | PRD 9 个用户故事逐条手测通过；拒绝 diff 后 agent 追问且不自动重试；编辑期手改文档 → 旧 diff 禁用确认；`ruff`/`mypy`/`pytest` 全绿 |

### 依赖图

```mermaid
graph TD
  T01 --> T02
  T03 --> T05
  T03 --> T06
  T04 --> T06
  T05 --> T08
  T06 --> T08
  T07 --> T08
  T08 --> T10
  T09 --> T10
  T10 --> T11
  T12 --> T13
  T13 --> T14
  T11 --> T14
  T14 --> T15
  T15 --> T16
  T02 --> T08
```

---

## 11. 依赖包

**零新增。** `pyproject.toml` 不需要改。

| 能力 | 方案 | 已有依赖 |
| --- | --- | --- |
| diff | `difflib.SequenceMatcher` | 标准库 |
| SSE | `StreamingResponse` + `queue.Queue` + `asyncio` | `fastapi` / `uvicorn` 已有 |
| Schema / 状态序列化 | Pydantic v2 | `pydantic>=2.7` 已有 |
| 表结构 | SQLAlchemy 2.0 `Mapped` | `sqlalchemy>=2.0` 已有 |
| HTTP 调用 | `httpx` | `httpx>=0.27` 已有 |
| 测试 | `pytest` | `pytest>=8.2` 已有 |

前端同样零新增（Vue 3 + 现有 `api.js` 已够）。

---

## 12. 共享知识（跨文件约定）

**命名**
- 工具名：`动词_名词` 蛇形，动词限定 `read / list / search / create / update / import`。禁止 `get_*`（与"只读"混淆）。
- 事件名：`snake_case` 单数，全量清单见 §6，**代码里只能用 `EventType.XXX`，禁止裸字符串**。
- 前端文件：`PascalCase.vue`（组件）、`camelCase.js`（composable 以 `use` 开头）、`camelCase.js`（配置常量）。

**错误码**（`agent/events.py` 的 `ErrorCode`）
`LLM_FAILED` / `TOOL_UNSUPPORTED` / `TOOL_TIMEOUT` / `TOOL_FAILED` / `MAX_STEPS` / `TOKEN_BUDGET` / `REPEAT_BLOCKED` / `APPROVAL_EXPIRED` / `RUN_NOT_FOUND` / `RUN_STATE_CONFLICT`（`/decision` 撞到非 `waiting_approval`）。
HTTP 侧：404 = run/doc 不存在或越权；409 = 状态冲突；422 = 参数非法。

**`draft_version` 语义**
前端本地自增整数，起点 0，**每次内容变更 +1**（用户键入、粘贴、agent 应用均算）。它标识"用户此刻看到的文本状态"，不落库为版本号，只作为 `agent_runs.draft_version` 的审计字段。`diff_proposal.base_draft_version != 当前 draftVersion` ⇒ 提案过期。

**选区语义**
- 发送时携带的是**钉住的选区**（`useDocSelection.pinned`），不是 textarea 瞬时选区。瞬时选区只用于「选完立刻发」的兜底。
- `pinned` 的生命周期：非空选择时写入 → 跨多轮存活 → 点 × / 重新选择 / 切文档 / 重映射失败时清除。
- 应用 diff 后必须 `remap()`，且顺序为「覆盖正文 → remap → `draftVersion += 1`」。
- `scope_hint` 取值只有 `"selection"` / `"document"` 两种；用户语言与选区冲突时以用户语言为准，但 agent 必须在回复首句声明实际处理范围。

**时间**：一律 ISO 8601 UTC（`2025-01-01T00:00:00+00:00`），DB 存 `DateTime(timezone=True)`，API 输出用 `_iso()`。

**截断长度**
| 常量 | 值 | 用途 |
| --- | --- | --- |
| `TOOL_CONTENT_LIMIT` | 2000 | 工具结果回灌 LLM 的上限（`_clip`） |
| `DOC_INLINE_LIMIT` | 20000 | `read_document(mode="full")` 上限，超出降级 outline |
| `NOTE_INLINE_LIMIT` | 6000 | `read_note` 正文上限（超首尾各半） |
| `ARGS_PREVIEW_LIMIT` | 120 | SSE `tool_call.args_preview` |
| `SUMMARY_LIMIT` | 160 | SSE `tool_result.summary` |
| `MAX_STEPS` | 8 | run 步数上限 |
| `TOKEN_BUDGET` | 60000 | run token 预算 |
| `DIFF_FULL_MODE_THRESHOLD` | 8 | 变更块数超过则切全文视图 |

**其它**
- `allow_write=False` 时写工具**不进 tools 列表**（硬约束），不靠 prompt。
- 所有写工具必须返回 `dedupe_key`，格式 `<tool>:<业务主键>`（如 `create_note:{conversation_id}:{title_hash}`）。
- 工具 `invoke()` **不得抛异常**给 Runtime 之外（Runtime 兜底 `except Exception` 转 `ok=False`），但内部应尽量自己捕获并降级。
- `AgentState` 只放可 JSON 序列化的值；`datetime` 一律 `model_dump(mode="json")`。
- 新增代码必须过 `ruff`（line-length 100）与 `mypy`（`check_untyped_defs=true`）。

---

## 13. 待明确事项（已全部采纳推荐答案）

> 2026-11-01 拍板：以下 8 条按推荐答案执行，作为实现依据，不再逐条确认。

| # | 问题 | 采纳的答案 |
| --- | --- | --- |
| 1 | 第 5 个 chip「转待办」是否上线？ | **按 5 个实现，M1 收尾阶段已正式开启（默认开启）**。`GET /api/agent/config` 返回 `todo_chip: true`，前端 `agentChips.js` 里 `TODO_CHIP_ENABLED` 双开关同步为 `true`（见 `src/zhiji/web/agent_api.py`）。如需下线改一个常量即可，不需要改代码结构 |
| 2 | 多意图 3 个写操作：逐次确认还是合并？ | **M1 逐次**（PRD 建议）。实现上无需额外设计：每次挂起一个 `pending`，`/decision` 后续跑会再次挂起。M2 再合并为一张卡 |
| 3 | 工具轨迹默认展开还是折叠？ | **默认展开前 3 步，之后折叠为「… 还有 2 步」**。理由是演示叙事需要"看得见 agent 在思考"，但长轨迹全展开会把输入区挤出视口 |
| 4 | 撤销时用户已手改文档，是否允许？ | **允许 + 二次确认**（PRD 建议）。实现：`draft.content !== snapshot.after` 时弹 `confirm` 提示「会一并丢弃你的手动修改」 |
| 5 | 长文档（>3 万字）怎么处理？ | **M1 只做降级提示，不做分段确认**。`read_document(mode="full")` 超 `DOC_INLINE_LIMIT` 返回 outline + 明确文案「文档较长，我先看段落索引，需要精读哪几段请告诉我」。PRD 的"逐段生成逐段确认"是 P1，M1 不做 |
| 6 | `update_document` 的 `range` 用字符偏移还是段落下标？ | **两者都支持，段落下标优先**。字符偏移来自选区快照（精确）；段落下标来自 `read_document(outline)`（模型可读）。冲突时以 `range` 为准，`block_*` 仅作校验；不一致则返回 `ok=False` 让模型重读 |
| 7 | agent 面板是否需要 `conversation_id` 落库？ | **需要，但前端生成**（panel 挂载时 `crypto.randomUUID()`）。M1 不建 `agent_conversations` 表，只把 id 存 `agent_runs.conversation_id`；M2 全局入口换成真实会话 id 时无需迁移 |
| 8 | 模型不支持 tools 时是否隐藏写工具入口？ | **不隐藏，降级后仍可用 chips**。降级模式下 chips 走旧的 `/api/docs/{id}/assist/stream`（该端点保留），保证功能不丢失。这是保留旧端点的主要理由 |

---

## 附录：M1 / M2 边界

| 能力 | M1 | M2 |
| --- | --- | --- |
| 文档面板入口 | ✅ | 复用 |
| 全局悬浮入口 | ❌ | ✅（`agent_runs.source="global"`） |
| 工具数量 | 8 个（文档域） | +跨工作区工具（媒体/视频） |
| run 执行位置 | 同步 SSE 生成器 | 换 `TaskWorker` + `TaskEventBus`（Runtime 零改动） |
| 断线续跑 | 只回放轨迹（`GET /runs/{id}`） | 真续跑（`POST /runs/{id}/resume`） |
| 撤销 | 前端单槽位 | 可选 `agent_edits` 表 |
| 长期记忆 | ❌ | 可选（`scratchpad` + 会话摘要） |
| LangGraph | ❌ | ❌（推到 M3） |
