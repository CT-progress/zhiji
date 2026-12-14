"""工具层：契约 + 注册表 + 8 个业务工具。

设计依据 ``docs/DESIGN_DOCS_AGENT.md`` §3.2 / §3.5。对外只暴露两样东西：

- 8 个工具类（测试与定制场景按需单独注册）；
- :func:`build_default_registry`：Runtime 一次性拿到全部工具的唯一入口。

**注册顺序就是 tools 列表顺序**，先只读后写。模型看 tools 时通常按顺序扫，
把读工具排在前面能轻微提高「先读后写」的倾向；真正的越权防护仍在
:meth:`~zhiji.agent.tools.registry.ToolRegistry.openai_specs` 的 ``allow_write`` 过滤。
"""

from __future__ import annotations

from zhiji.agent.tools.base import (
    DOC_INLINE_LIMIT,
    NOTE_INLINE_LIMIT,
    TOOL_CONTENT_LIMIT,
    Tool,
    ToolContext,
    ToolResult,
    ToolSpec,
)
from zhiji.agent.tools.document import ReadDocumentTool, UpdateDocumentTool
from zhiji.agent.tools.knowledge import ImportNoteToKnowledgeTool, SearchKnowledgeTool
from zhiji.agent.tools.notes import CreateNoteTool, ListNotesTool, ReadNoteTool
from zhiji.agent.tools.registry import ToolRegistry, hash_args, repeat_key
from zhiji.agent.tools.session import APPROVED_KEY, SessionScope, is_approved
from zhiji.agent.tools.todos import CreateTodoTool

__all__ = [
    "APPROVED_KEY",
    "DOC_INLINE_LIMIT",
    "NOTE_INLINE_LIMIT",
    "TOOL_CONTENT_LIMIT",
    "CreateNoteTool",
    "CreateTodoTool",
    "ImportNoteToKnowledgeTool",
    "ListNotesTool",
    "ReadDocumentTool",
    "ReadNoteTool",
    "SearchKnowledgeTool",
    "SessionScope",
    "Tool",
    "ToolContext",
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "UpdateDocumentTool",
    "build_default_registry",
    "hash_args",
    "is_approved",
    "repeat_key",
]


def build_default_registry(sessions: SessionScope) -> ToolRegistry:
    """按设计 §3.5 的顺序注册全部 8 个工具。

    Args:
        sessions: 打开短事务的工厂，通常直接传 ``Database.session_scope``。

    Returns:
        已注册 8 个工具的注册表；写工具是否出现在 tools 列表里由
        ``openai_specs(allow_write=…)`` 决定，与注册无关。
    """

    registry = ToolRegistry()
    tools: list[Tool] = [
        ReadDocumentTool(sessions),
        ListNotesTool(sessions),
        ReadNoteTool(sessions),
        SearchKnowledgeTool(sessions),
        UpdateDocumentTool(sessions),
        CreateNoteTool(sessions),
        CreateTodoTool(sessions),
        ImportNoteToKnowledgeTool(sessions),
    ]
    for tool in tools:
        registry.register(tool)
    return registry
