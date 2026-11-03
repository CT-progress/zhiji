"""``AgentRuntime``：模型思考 → 调工具 → 观察结果 → 再思考的决策环。

设计依据 ``docs/DESIGN_DOCS_AGENT.md`` §3.4（主循环伪代码）与 §5.2（挂起-确认-续跑）。

**三个终止条件**（缺一个就会出现死循环或误写）：

1. 模型不再请求工具 → 产出 ``final``，run 正常结束；
2. 需要人工确认的写操作 → 写 ``state.pending`` 后产出 ``diff_proposal`` /
   ``approval_required`` 并结束本轮（生成器结束，HTTP 流随之结束，run 落
   ``waiting_approval``）；
3. 步数 / 工具调用总数 / token 预算耗尽 → **直接**走
   :meth:`AgentRuntime._force_finish`，产出 ``final(status="truncated")``。
   预算耗尽的处理与步数耗尽完全同一条路径：只往 messages 里塞一句提示然后继续
   循环，等于没有预算——实测 ``token_budget=100``、每步 500 tokens 会跑满 8 步。

**三条兜底**：同工具同参数超 ``max_repeat`` 不执行、只回灌一条错误消息让模型换
路子；工具抛异常转 ``ToolResult(ok=False)`` 回灌，run 不崩；每一步都检查取消。

**协议完整性靠结构化收口，不靠手写**：一轮 ``tool_calls`` 里每个 ``id`` 都必须有
一条 ``role="tool"`` 回复，否则下一轮请求直接被 provider 判 400。取消 / 挂起 /
异常三条路径都可能在循环中间 ``return``，所以补消息的动作集中在
:meth:`AgentRuntime._run_tool_calls` 的 ``finally`` 里按 ``reply.tool_calls`` 的
原始顺序统一完成——以后任何新增的提前退出分支都不会再漏。

**确认开关的唯一主人是本类**：``scratchpad["approved"]`` 只由
:meth:`resume` 用**局部副本**注入一次，``run`` / ``resume`` 入口都会把它从持久化
的 ``state.scratchpad`` 里清掉（``state_json`` 会整份落盘，残留一个 ``True`` 就
等于这个 run 永久免确认）。

**为什么是同步生成器**：run 跑在请求线程内，挂起就是结束生成器，续跑就是新请求
从 ``state_json`` 恢复后调 :meth:`resume`。M2 换成 ``TaskWorker`` 时本文件不用改。
"""

from __future__ import annotations

import time
from collections.abc import Callable, Generator, Iterator, Sequence
from typing import Any, Protocol, cast

from zhiji.agent.events import (
    ArtifactKind,
    ErrorCode,
    approval_required_event,
    artifact_event,
    delta_event,
    diff_proposal_event,
    error_event,
    final_event,
    step_event,
    summarize,
    tool_call_event,
    tool_result_event,
)
from zhiji.agent.prompts import build_agent_system_prompt
from zhiji.agent.state import AgentState, PendingApproval
from zhiji.agent.tools.base import Tool, ToolContext, ToolResult
from zhiji.agent.tools.registry import ToolRegistry
from zhiji.agent.tools.session import APPROVED_KEY, is_approved
from zhiji.errors import LLMError
from zhiji.llm.client import LLMReply, ToolCall

#: 模型不支持 tools 时注入的降级指令（§3.1）
_DEGRADED_HINT = (
    "你当前无法调用工具，请直接基于已知信息回答；"
    "无法读取文档或笔记时如实说明，不要编造内容。"
)
#: 预算耗尽时的收尾指令
_BUDGET_HINT = "工具调用次数或 token 已达上限，请基于已有信息直接回答，不要再调用工具。"
#: 步数耗尽时追加的收尾指令
_FINAL_HINT = "请用已有信息给出最终答复，不要再调用工具。"
#: 重复调用拦截后回灌给模型的话术
_REPEAT_HINT = (
    "错误：{name} 用相同参数已调用 {count} 次，结果不会变化。"
    "请换参数、换工具，或直接基于已知信息回答，不要原地重试。"
)
#: 用户拒绝提案后回灌给模型的话术（§5.3：不许自动重试同一个改法）
_REJECTED_HINT = (
    "用户拒绝了这个操作，没有写入任何内容。请询问用户想换什么方向，"
    "或只给建议不动正文，不要自动重试同一个改法。"
)
#: 拒绝分支 ``tool_result`` 的可读说明。
#:
#: ``ok=False`` 的行前端会整行标红并展示 ``error``；这里留空会让用户看到一条
#: 「没有理由的红行」，而「用户自己拒绝」本来不是故障。事件结构不变（仍是
#: ``tool_result``），只是把 ``error`` 填成人话，并在 ``data.rejected`` 里留一个
#: 机器可判的标志，供前端/回放区分「拒绝」与「工具失败」。
_REJECTED_NOTICE = "用户拒绝了该操作，没有写入任何内容。"
#: 挂起时同轮后续调用未执行 → 补的 tool 回复（每个 id 都必须有回复，§5.2）
_SUSPENDED_HINT = "本次运行已挂起等待用户确认，该工具未执行；如需继续请重新发起。"
#: 取消时未执行的调用 → 补的 tool 回复
_CANCELLED_HINT = "本次运行已取消，该工具未执行。"
#: 其他提前退出（异常 / 未知原因）时未执行的调用 → 补的 tool 回复
_NOT_RUN_HINT = "本轮运行提前结束，该工具未执行。"
#: 挂起期间正文被别处改过（stale）→ 提案作废
_STALE_HINT = (
    "文档在你确认之前已经被修改，这份提案基于旧版本，没有写入任何内容。"
    "请重新读取正文后再生成修改提案。"
)
#: 挂起期间策略被改成只读 → 写操作不执行
_READONLY_HINT = "当前是只读模式，该写操作没有执行，正文未改动。"
#: 预算收尾指令只注入一次的标志位（落在 ``scratchpad`` 里，随 state 一起持久化）
_BUDGET_HINT_FLAG = "_budget_hint_sent"
#: SSE ``tool_result.data`` 里单个字符串字段的上限（正文不进事件帧，§5.2）
_DATA_TEXT_LIMIT = 200
#: 合法产物类型，用于把 ``data["artifact"]["kind"]`` 收窄成 ``ArtifactKind``
_ARTIFACT_KINDS = frozenset({"note", "todo", "knowledge_doc"})


def _never_cancelled() -> bool:
    """默认取消检查：永不取消。"""

    return False


class LLMProvider(Protocol):
    """Runtime 需要的最小 LLM 能力；:class:`zhiji.llm.client.LLMClient` 直接满足。"""

    def complete_with_tools(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = "auto",
        temperature: float = 0.3,
        max_tokens: int = 8000,
    ) -> LLMReply:
        """带工具的一次补全（非流式）。"""

        ...

    def stream_with_tools(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = "auto",
        temperature: float = 0.3,
        max_tokens: int = 8000,
    ) -> Iterator[dict[str, Any]]:
        """带工具的流式补全。

        产出 ``{"type": "delta", "content": str}`` 增量帧，最后以
        ``{"type": "done", "reply": LLMReply}`` 收尾。
        """

        ...

    def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float = 0.3,
        max_tokens: int = 8000,
        response_format: dict[str, Any] | None = None,
    ) -> str:
        """纯文本补全（降级模式与强制收尾用）。"""
        ...


def _tool_message(call_id: str, content: str) -> dict[str, Any]:
    """构造回灌给模型的 ``role="tool"`` 消息。"""

    return {"role": "tool", "tool_call_id": call_id, "content": content or "（无内容）"}


def _clip_deep(value: Any) -> Any:
    """递归压掉超长字符串（``dict`` / ``list`` 里的也要压）。

    只压顶层等于没压：M2 的媒体类工具会把 URL / 路径 / 片段放进 ``items[]``，
    一个 5 万字的 ``snippet`` 就能把 SSE 帧撑到 50046 字。
    """

    if isinstance(value, str):
        if len(value) <= _DATA_TEXT_LIMIT:
            return value
        return value[: _DATA_TEXT_LIMIT - 1] + "…"
    if isinstance(value, dict):
        return {str(key): _clip_deep(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clip_deep(item) for item in value]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    # 未知类型统一转字符串并截断：直接留着会让 SSE 序列化在 web 层炸掉
    return _clip_deep(str(value))


def _public_data(data: dict[str, Any]) -> dict[str, Any]:
    """压掉超长字段，避免正文把 SSE 帧撑爆（§5.2 同一理由）。

    工具已经保证 ``data`` 里只放小对象，这里再兜一层：**递归**遍历 ``dict`` /
    ``list``，任何字符串超过 :data:`_DATA_TEXT_LIMIT` 一律截断。正文永远走
    ``GET /api/docs/{id}`` 拉取。
    """

    public: dict[str, Any] = {}
    for key, value in data.items():
        if key == "artifact":
            # 产物单独走 ``artifact`` 事件，留在 data 里会让前端渲染两份
            continue
        public[key] = _clip_deep(value)
    return public


class AgentRuntime:
    """决策环。一个实例可服务多个 run，全部可变状态都在 :class:`AgentState` 里。"""

    def __init__(
        self,
        llm_factory: Callable[[str | None], LLMProvider],
        registry: ToolRegistry,
        *,
        runs: Any = None,
        bus: Any = None,
    ) -> None:
        """构造 Runtime。

        Args:
            llm_factory: ``model_name -> LLMProvider``；每次 run 调一次，便于按模型切换。
            registry: 工具注册表，写工具是否可见由 ``openai_specs(allow_write=…)`` 决定。
            runs: ``agent_runs`` 仓储（T09 建表后注入）。M1 之前允许为 ``None``，
                Runtime 不依赖它完成决策环。
            bus: 事件总线（M2 的 ``TaskEventBus``）。同样允许为 ``None``。
        """

        self._llm_factory = llm_factory
        self._registry = registry
        self._runs = runs
        self._bus = bus

    @property
    def registry(self) -> ToolRegistry:
        """当前注册表（T10 需要它渲染工具清单）。"""

        return self._registry

    # ---- 主循环 --------------------------------------------------------

    def run(
        self,
        state: AgentState,
        *,
        model_name: str | None = None,
        allow_write: bool | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """跑一次决策环，产出 SSE 事件字典流。

        Args:
            state: 本次 run 的全部可变状态；函数会原地修改它（``step_no`` /
                ``messages`` / ``pending`` 等），调用方负责把它落盘。
            model_name: 传给 ``llm_factory`` 的模型名。
            allow_write: 显式覆盖写权限。``None``（默认）表示沿用
                ``state.allow_write``——**不设成 False 默认值**，否则会与已经落盘的
                ``state_json`` 里的策略互相矛盾，续跑时更容易出错。
            is_cancelled: 取消检查，每一步与每次工具调用前都会调用一次。

        Yields:
            ``step`` / ``tool_call`` / ``tool_result`` / ``diff_proposal`` /
            ``approval_required`` / ``artifact`` / ``final`` / ``error`` 事件。
        """

        cancelled = is_cancelled or _never_cancelled
        if allow_write is not None:
            state.allow_write = allow_write
        # 确认开关只能由 resume(approved=True) 用局部副本注入。``state_json`` 会整份
        # 持久化（含 scratchpad），只要有任何一条路径把 True 写进 state，这个 run 之后
        # 的所有写工具都会免确认——入口先 strip 掉是最省事的根治办法。
        state.scratchpad.pop(APPROVED_KEY, None)

        client = self._llm_factory(model_name)
        tools = self._registry.openai_specs(allow_write=state.allow_write)
        degraded = False
        self._ensure_system_prompt(state)

        while True:
            # ① 每步先查取消与步数预算（取消优先：用户已经不想等了，没必要再问模型）
            if cancelled():
                yield final_event(state.run_id, "已取消本次运行。", status="cancelled")
                return
            if state.steps_exhausted():
                yield from self._force_finish(client, state)
                return

            state.step_no += 1

            # ② 思考（流式：deltas 边收边推，返回值是拼装好的完整回复）
            try:
                reply = yield from self._think(client, state, tools, degraded=degraded)
            except LLMError as exc:
                if exc.code == "TOOL_UNSUPPORTED" and not degraded:
                    # 用户会配各种中转模型，这条降级分支必须存在（§3.1）
                    degraded = True
                    state.messages.append({"role": "system", "content": _DEGRADED_HINT})
                    state.step_no -= 1
                    continue
                yield error_event(exc.code or ErrorCode.LLM_FAILED, str(exc), retryable=True)
                return

            state.tokens_used += reply.usage_total
            if reply.content:
                yield step_event(state.step_no, reply.content)

            # ③ 终止条件 1：不再要工具 = 最终答复
            if not reply.tool_calls:
                state.messages.append(reply.as_message())
                yield final_event(state.run_id, reply.content or "")
                return

            # tool_calls 必须原样回填，否则下一轮请求会被 provider 判为协议错误
            state.messages.append(reply.as_message())

            # ④ 执行本轮调用（取消 / 挂起时返回 True，本轮后 run 结束）
            stop = yield from self._run_tool_calls(state, reply, cancelled=cancelled)
            if stop:
                return

            # ⑤ 预算兜底：工具总数或 token 超限 → 与步数耗尽走同一条收尾路径。
            # 只注入一句提示然后继续循环等于没有预算（实测超支 40 倍还挂了新提案）。
            if state.tool_calls_total > state.max_steps * 3 or state.token_budget_exhausted():
                self._note_budget_hint(state)
                yield from self._force_finish(client, state)
                return

    # ---- 续跑 ----------------------------------------------------------

    def resume(
        self,
        state: AgentState,
        *,
        approved: bool,
        model_name: str | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """用户点了「确认」或「拒绝」之后续跑。

        ``approved=True`` 时把 ``scratchpad["approved"] = True`` 注入**局部副本**后
        重跑同一个工具（args 原样来自 ``pending``），因此不需要模型重新生成提案，也
        不会因为模型改写措辞导致「确认的和写入的不一致」。

        两条前置校验（任一不满足就只报错、不执行）：

        - ``pending.base_draft_version`` 必须等于 ``state.draft_version``。多标签页 /
          断线重连时正文可能已经被改过，把旧提案重放到新正文上会在错的位置写入并
          覆盖用户输入，而且 ``ok=True`` 看起来一切正常——静默改错比报错贵得多。
        - 写工具要求 ``state.allow_write`` 仍为真。挂起期间策略可能被改成只读。
        """

        # 与 run() 同理：确认开关绝不从持久化的 state 里读
        state.scratchpad.pop(APPROVED_KEY, None)

        pending = state.pending
        if pending is None:
            yield error_event(
                ErrorCode.RUN_STATE_CONFLICT,
                "当前 run 没有待确认的操作，无法续跑。",
            )
            return

        state.pending = None

        if pending.base_draft_version != state.draft_version:
            # 补一条 tool 回复，否则 messages 里留下一个没有回复的 id（下一轮 400）
            state.messages.append(_tool_message(pending.tool_call_id, _STALE_HINT))
            yield error_event(
                ErrorCode.RUN_STATE_CONFLICT,
                f"文档已在别处被修改（提案基于版本 {pending.base_draft_version}，"
                f"当前版本 {state.draft_version}），这份提案已作废，请重新生成修改提案。",
            )
            return

        tool = self._registry.get(pending.tool_name)
        if tool is None:
            state.messages.append(
                _tool_message(
                    pending.tool_call_id,
                    f"错误：工具 {pending.tool_name} 已不存在，本次操作未执行。",
                )
            )
            yield error_event(
                ErrorCode.TOOL_UNSUPPORTED,
                f"待确认的工具已不存在：{pending.tool_name}",
            )
            return

        if tool.spec.side_effect == "write" and not state.allow_write:
            state.messages.append(_tool_message(pending.tool_call_id, _READONLY_HINT))
            yield error_event(
                ErrorCode.RUN_STATE_CONFLICT,
                "当前是只读模式，不能执行写操作；这次确认已取消，正文未改动。",
            )
            return

        if approved:
            ctx = self._ctx(state, extra={APPROVED_KEY: True})
            started = time.monotonic()
            result = self._invoke(tool, pending.args, ctx)
            latency = int((time.monotonic() - started) * 1000)
            state.tool_calls_total += 1
            state.messages.append(
                _tool_message(
                    pending.tool_call_id,
                    result.content or ("已写入" if result.ok else "写入失败"),
                )
            )
            yield tool_result_event(
                pending.tool_call_id,
                pending.tool_name,
                result.ok,
                content=result.content,
                data=_public_data(result.data),
                latency_ms=latency,
                error=None if result.ok else ErrorCode.TOOL_FAILED.value,
            )
            yield from self._artifact_events(result)
            if result.ok:
                state.last_applied = {
                    "tool": pending.tool_name,
                    "doc_id": self._pending_doc_id(state, result),
                    "base_draft_version": pending.base_draft_version,
                }
        else:
            state.messages.append(_tool_message(pending.tool_call_id, _REJECTED_HINT))
            yield tool_result_event(
                pending.tool_call_id,
                pending.tool_name,
                False,
                content=_REJECTED_NOTICE,
                data={"rejected": True},
                error=_REJECTED_NOTICE,
            )

        yield from self.run(state, model_name=model_name, is_cancelled=is_cancelled)

    # ---- 内部工具方法 --------------------------------------------------

    def _think(
        self,
        client: LLMProvider,
        state: AgentState,
        tools: list[dict[str, Any]],
        *,
        degraded: bool,
    ) -> Generator[dict[str, Any], None, LLMReply]:
        """一轮思考，**边收边推** ``delta`` 事件。

        走流式的理由：非流式要等整段生成完才拿到 ``reply.content``，用户看到的
        「打字机」只能是客户端把整段文本逐字揭示，首字延迟等于整段生成时间。
        流式之后首字延迟降到首个 chunk 的往返时间。

        降级模式（模型不支持工具调用）仍走 ``complete()``：那条路径本来就只产出
        一段纯文本，没有工具分片要拼，再套一层流式没有收益。

        Yields:
            ``delta`` 事件（文本增量）。

        Returns:
            拼装好的完整回复。若流在没有 ``done`` 的情况下结束（provider 提前断流），
            用已收到的增量兜底，避免把已经显示给用户的文字丢掉。
        """

        if degraded:
            return LLMReply(content=client.complete(state.messages))

        parts: list[str] = []
        for item in client.stream_with_tools(state.messages, tools=tools or None):
            kind = item.get("type")
            if kind == "delta":
                text = item.get("content") or ""
                if text:
                    parts.append(text)
                    yield delta_event(text)
                continue
            if kind == "done":
                reply = item.get("reply")
                if isinstance(reply, LLMReply):
                    return reply
        # 没有 done 帧：按已收到的增量收尾，主循环会据此走「最终答复」分支
        return LLMReply(content="".join(parts))

    def _run_tool_calls(
        self,
        state: AgentState,
        reply: LLMReply,
        *,
        cancelled: Callable[[], bool],
    ) -> Generator[dict[str, Any], None, bool]:
        """执行一轮 ``tool_calls``，产出事件；返回值表示「本轮后 run 必须结束」。

        协议完整性由 ``finally`` 里的 :meth:`_close_tool_calls` 统一收口：任何
        ``break`` / ``return`` / 异常都不会留下没有 ``role="tool"`` 回复的 ``id``。
        这里刻意**不**在每个分支手写补消息——手写才是漏消息的根源。

        Returns:
            ``True`` 表示已取消或已挂起，调用方应结束本次 run；``False`` 表示可以
            继续下一轮思考。
        """

        answered: set[str] = set()
        pending_id: str | None = None
        reason = _NOT_RUN_HINT
        stop = False
        try:
            for call in reply.tool_calls:
                if cancelled():
                    # 取消优先于一切：剩下的调用不再执行，但它们的 id 必须有回复
                    reason = _CANCELLED_HINT
                    stop = True
                    yield final_event(state.run_id, "已取消本次运行。", status="cancelled")
                    break

                tool = self._registry.get(call.name)
                if tool is None:
                    state.messages.append(
                        _tool_message(
                            call.id,
                            f"错误：不存在工具 {call.name}，请只使用已提供的工具。",
                        )
                    )
                    answered.add(call.id)
                    yield tool_result_event(
                        call.id,
                        call.name,
                        False,
                        content=f"不存在的工具：{call.name}",
                        error=ErrorCode.TOOL_UNSUPPORTED.value,
                    )
                    continue

                yield tool_call_event(state.step_no, call.id, call.name, call.arguments)

                # 终止条件 2 的前置：同工具同参数超限 → 不执行，回灌错误让模型换路
                repeats = self._registry.count_repeat(
                    state.repeat_counts, call.name, call.arguments
                )
                if repeats > tool.spec.max_repeat:
                    state.messages.append(
                        _tool_message(
                            call.id, _REPEAT_HINT.format(name=call.name, count=repeats)
                        )
                    )
                    answered.add(call.id)
                    yield tool_result_event(
                        call.id,
                        call.name,
                        False,
                        content=f"重复调用已拦截（第 {repeats} 次）",
                        error=ErrorCode.REPEAT_BLOCKED.value,
                    )
                    continue

                ctx = self._ctx(state)
                started = time.monotonic()
                result = self._invoke(tool, call.arguments, ctx)
                latency = int((time.monotonic() - started) * 1000)
                state.tool_calls_total += 1

                # 终止条件 2：需要审批且未确认 → 挂起（首次调用零副作用）
                if tool.spec.requires_approval and not is_approved(ctx):
                    yield tool_result_event(
                        call.id,
                        call.name,
                        result.ok,
                        content=result.content,
                        data=_public_data(result.data),
                        latency_ms=latency,
                        error=None if result.ok else ErrorCode.TOOL_FAILED.value,
                    )
                    if not result.ok:
                        state.messages.append(_tool_message(call.id, result.content))
                        answered.add(call.id)
                        continue
                    pending = PendingApproval(
                        tool_call_id=call.id,
                        tool_name=call.name,
                        args=dict(call.arguments),
                        summary=summarize(result.content),
                        proposal=result.proposal,
                        doc_id=self._pending_doc_id(state, result),
                        base_draft_version=state.draft_version,
                    )
                    state.pending = pending
                    # pending 那一个 id **故意**不在这里补回复：它由 resume() 补上
                    # （挂起期间暂时没有回复是设计如此），其余 id 由 finally 统一补。
                    pending_id = call.id
                    reason = _SUSPENDED_HINT
                    stop = True
                    if result.proposal is not None:
                        yield diff_proposal_event(
                            call.id,
                            pending.doc_id,
                            state.draft_version,
                            result.proposal,
                        )
                    yield approval_required_event(state.run_id, pending)
                    break

                # 只读工具 / 已确认的写工具：结果回灌，继续下一轮
                state.messages.append(
                    _tool_message(call.id, result.content or ("执行成功" if result.ok else "执行失败"))
                )
                answered.add(call.id)
                yield tool_result_event(
                    call.id,
                    call.name,
                    result.ok,
                    content=result.content,
                    data=_public_data(result.data),
                    latency_ms=latency,
                    error=None if result.ok else ErrorCode.TOOL_FAILED.value,
                )
                yield from self._artifact_events(result)
                if result.ok and tool.spec.side_effect == "write":
                    state.last_applied = {
                        "tool": call.name,
                        "doc_id": self._pending_doc_id(state, result),
                        "base_draft_version": state.draft_version,
                    }
        finally:
            self._close_tool_calls(
                state,
                reply.tool_calls,
                answered,
                pending_id=pending_id,
                reason=reason,
            )
        return stop

    @staticmethod
    def _close_tool_calls(
        state: AgentState,
        calls: Sequence[ToolCall],
        answered: set[str],
        *,
        pending_id: str | None,
        reason: str,
    ) -> None:
        """给本轮「仍未回复」的 ``tool_call_id`` 补 ``role="tool"`` 消息。

        按 ``reply.tool_calls`` 的**原始顺序**遍历，保证同轮内多个补位消息的顺序与
        模型请求的顺序一致（部分国产中转对顺序严格，OpenAI 只按 id 匹配）。

        Args:
            state: 就地追加 ``messages``。
            calls: 本轮模型请求的全部 ``tool_calls``（顺序即原始顺序）。
            answered: 已经有 ``role="tool"`` 回复的 id 集合。
            pending_id: 挂起等待确认的那一个 id；**跳过**，由 ``resume()`` 补。
            reason: 补位消息的话术（取消 / 挂起 / 其他）。
        """

        for call in calls:
            if call.id in answered or call.id == pending_id:
                continue
            state.messages.append(_tool_message(call.id, reason))
            answered.add(call.id)

    def _force_finish(
        self,
        client: LLMProvider,
        state: AgentState,
    ) -> Iterator[dict[str, Any]]:
        """预算耗尽后的强制收尾：让模型只做一次纯文本回答。"""

        messages = [*state.messages, {"role": "system", "content": _FINAL_HINT}]
        try:
            text = client.complete(messages)
        except LLMError as exc:
            yield error_event(exc.code or ErrorCode.LLM_FAILED, str(exc), retryable=True)
            return
        except Exception as exc:  # noqa: BLE001 - 收尾也不能把 run 抛崩
            yield error_event(ErrorCode.LLM_FAILED, f"收尾失败：{exc}", retryable=True)
            return
        yield final_event(state.run_id, text, status="truncated")

    def _invoke(self, tool: Tool, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        """调用工具并把任何异常转成 ``ok=False``（工具边界，run 不崩）。"""

        try:
            return tool.invoke(args, ctx)
        except Exception as exc:  # noqa: BLE001 - 设计 §12 的兜底要求
            return ToolResult.failure(f"工具执行失败：{exc}")

    def _ctx(self, state: AgentState, *, extra: dict[str, Any] | None = None) -> ToolContext:
        """按 state 构造工具上下文。

        ``scratchpad`` 用副本合并 ``extra``：确认开关只对**本次调用**生效，不会被
        写回 ``state.scratchpad`` 而影响同一 run 里后续的写工具（那等于免确认）。
        """

        scratchpad: dict[str, Any] = dict(state.scratchpad)
        if extra:
            scratchpad.update(extra)
        return ToolContext(
            run_id=state.run_id,
            user_id=state.user_id,
            conversation_id=state.conversation_id,
            doc_id=state.doc_id,
            doc_title=state.doc_title,
            draft_version=state.draft_version,
            selection=state.selection.model_dump() if state.selection is not None else None,
            step_no=state.step_no,
            scratchpad=scratchpad,
        )

    @staticmethod
    def _pending_doc_id(state: AgentState, result: ToolResult) -> str | None:
        """挂起时记录的文档 id：优先用工具回报的，其次用 run 绑定的文档。"""

        value = result.data.get("doc_id")
        if isinstance(value, str) and value:
            return value
        return state.doc_id

    @staticmethod
    def _artifact_events(result: ToolResult) -> Iterator[dict[str, Any]]:
        """工具在 ``data["artifact"]`` 里放了产物时，转成 ``artifact`` 事件。"""

        artifact = result.data.get("artifact")
        if not isinstance(artifact, dict):
            return
        kind = artifact.get("kind")
        items = artifact.get("items")
        if isinstance(kind, str) and kind in _ARTIFACT_KINDS and isinstance(items, list):
            yield artifact_event(cast(ArtifactKind, kind), items)

    @staticmethod
    def _note_budget_hint(state: AgentState) -> None:
        """注入预算收尾指令，最多一次。

        判重靠 ``scratchpad`` 里的标志位，**不能**靠 ``messages[-1]``：两次注入之间
        必然插入了 tool 消息，``messages[-1]`` 永远不是那句 system 提示，实测 8 步
        会注入 8 次，白把上下文撑大。
        """

        if state.scratchpad.get(_BUDGET_HINT_FLAG):
            return
        state.scratchpad[_BUDGET_HINT_FLAG] = True
        state.messages.append({"role": "system", "content": _BUDGET_HINT})

    @staticmethod
    def _ensure_system_prompt(state: AgentState) -> None:
        """消息列表开头没有 system 时补上 system prompt（T10 已放则不重复）。"""

        if state.messages and state.messages[0].get("role") == "system":
            return
        state.messages.insert(
            0,
            {"role": "system", "content": build_agent_system_prompt(state)},
        )
