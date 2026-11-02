"""一次 agent run 的全部可变状态（可完整序列化，支持「挂起-确认-续跑」）。

设计依据 ``docs/DESIGN_DOCS_AGENT.md`` §3.3，并按 PRD 增补 ``conversation_id``
（前端生成 UUID，落 ``agent_runs.conversation_id`` 供审计）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

#: run 步数上限（设计 §12）
MAX_STEPS = 8
#: run token 预算（设计 §12）
TOKEN_BUDGET = 60_000


class SelectionSnapshot(BaseModel):
    """PRD §7 的选区快照；``start``/``end`` 是字符偏移，``block_index`` 是段落下标。"""

    start: int = 0
    end: int = 0
    text: str = ""
    block_index: int = 0
    block_count: int = 0


class PendingApproval(BaseModel):
    """等待人工确认的写操作。``args`` 存全量，UI 只看 ``summary`` 与 ``proposal``。"""

    tool_call_id: str
    tool_name: str
    args: dict[str, Any] = Field(default_factory=dict)
    summary: str = ""
    #: ``build_diff()`` 的返回值（挂起-续跑要重放同一份提案）
    proposal: dict[str, Any] | None = None
    doc_id: str | None = None
    base_draft_version: int = 0
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class AgentState(BaseModel):
    """一次 run 的全部可变状态。"""

    # ---- 身份 ---------------------------------------------------------
    run_id: str
    user_id: str | None = None
    conversation_id: str | None = None

    # ---- 文档上下文（M1 文档面板） -------------------------------------
    doc_id: str | None = None
    doc_title: str = ""
    draft_version: int = 0
    selection: SelectionSnapshot | None = None
    #: 只有两种取值；用户语言与选区冲突时以用户语言为准，但回复首句须声明范围
    scope_hint: Literal["selection", "document"] = "document"

    # ---- 对话与预算 ---------------------------------------------------
    #: OpenAI 格式消息（含 assistant tool_calls 与 role="tool" 的回复）
    messages: list[dict[str, Any]] = Field(default_factory=list)
    step_no: int = 0
    max_steps: int = MAX_STEPS
    tool_calls_total: int = 0
    token_budget: int = TOKEN_BUDGET
    tokens_used: int = 0

    # ---- 策略与挂起 ---------------------------------------------------
    allow_write: bool = True
    pending: PendingApproval | None = None
    #: 同工具同参数的调用计数，用于 ``max_repeat`` 防护
    repeat_counts: dict[str, int] = Field(default_factory=dict)
    scratchpad: dict[str, Any] = Field(default_factory=dict)
    #: 已应用的写操作快照（M1 只留最近一次，供前端撤销条兜底）
    last_applied: dict[str, Any] | None = None

    # ---- 便捷判定（Runtime 主循环用） ----------------------------------

    def steps_exhausted(self) -> bool:
        """步数是否已用尽（再进一轮就超预算）。"""

        return self.step_no >= self.max_steps

    def token_budget_exhausted(self) -> bool:
        """token 预算是否已用尽。"""

        return self.tokens_used >= self.token_budget

    @property
    def waiting_approval(self) -> bool:
        """当前 run 是否挂在等待人工确认上。"""

        return self.pending is not None

    def has_selection(self) -> bool:
        """选区是否有实际内容（空串选区按「无选区」处理）。"""

        if self.selection is None:
            return False
        return bool(self.selection.text.strip())
