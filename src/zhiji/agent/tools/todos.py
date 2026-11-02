"""待办域工具：``create_todo``（写，批量）。

设计依据 ``docs/DESIGN_DOCS_AGENT.md`` §3.5，对应 PRD 用户故事 6（「把文末那三条结论
转成待办」）。

**先全量校验，再统一落库**：一条 due_date 写坏了就整批不写，而不是写进去两条半。
批量写操作的「部分成功」最难解释，用户也无法判断到底建了几条。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from zhiji.agent.tools.base import ToolContext, ToolResult, ToolSpec
from zhiji.agent.tools.registry import hash_args
from zhiji.agent.tools.session import SessionScope, arg_str, is_approved
from zhiji.storage.note_repository import TodoRepository

#: 单次最多创建的待办条数（防止模型把一整篇文档拆成几十条灌进来）
MAX_TODO_ITEMS = 10
#: 待办标题长度上限，与 ``todos.title`` 的列宽一致
_TODO_TITLE_LIMIT = 200


class TodoItemError(ValueError):
    """待办条目非法。转成 ``ok=False`` 回灌模型，绝不抛给 Runtime。"""


def parse_due_date(value: str) -> datetime:
    """解析 ISO 8601 截止时间，统一成带 UTC 时区的 ``datetime``。

    同时接受 ``2025-01-02``（只到日期）与 ``2025-01-02T18:00:00+08:00``：
    模型给日期型截止时间是常态，要求它必须写全时分秒只会换来一轮无意义的报错。
    """

    raw = value.strip()
    if not raw:
        raise TodoItemError("due_date 不能是空字符串；不设截止时间就不要传这个字段")
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise TodoItemError(
            f"due_date 不是合法的 ISO 8601 时间：{value!r}（示例：2025-01-02 或 "
            "2025-01-02T18:00:00+08:00）"
        ) from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _normalize_items(args: dict[str, Any]) -> list[dict[str, Any]]:
    """校验并规整 ``items``；任一条非法就整批拒绝。"""

    raw_items = args.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise TodoItemError("items 必须是非空数组，每项形如 {title, due_date?}。")
    if len(raw_items) > MAX_TODO_ITEMS:
        raise TodoItemError(
            f"一次最多创建 {MAX_TODO_ITEMS} 条待办，收到 {len(raw_items)} 条；请拆分或合并。"
        )

    normalized: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_items, start=1):
        if not isinstance(raw, dict):
            raise TodoItemError(f"第 {index} 条不是对象，应为 {{title, due_date?}}。")
        title = arg_str(raw, "title")
        if not title:
            raise TodoItemError(f"第 {index} 条缺少 title：每条待办必须是一句话可执行动作。")
        due_date: datetime | None = None
        raw_due = raw.get("due_date")
        if isinstance(raw_due, str) and raw_due.strip():
            due_date = parse_due_date(raw_due)
        priority = raw.get("priority")
        normalized.append(
            {
                "title": title[:_TODO_TITLE_LIMIT],
                "due_date": due_date,
                "priority": priority if isinstance(priority, int) and not isinstance(priority, bool) else 0,
            }
        )
    return normalized


class CreateTodoTool:
    """批量创建待办事项。"""

    spec = ToolSpec(
        name="create_todo",
        description=(
            "批量创建待办事项。items 是数组，每项含 title 与可选 due_date"
            "（ISO 8601，如 2025-01-02 或 2025-01-02T18:00:00+08:00），可选 priority。"
            f"一次最多 {MAX_TODO_ITEMS} 条。\n"
            "何时用：用户说「转成待办」「列个清单」「提醒我」时，把结论或行动项转成待办。\n"
            "何时不用：不要把一整段话塞进一条 todo——每条应是一句话可执行动作；"
            "不要用它写笔记（用 create_note）；不要用它改当前文档（用 update_document）。"
            "用户没要求建待办时不要自作主张创建。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "description": "待办条目列表，每条一句话可执行动作",
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string", "description": "待办标题"},
                            "due_date": {
                                "type": "string",
                                "description": "截止时间，ISO 8601；不设则不传",
                            },
                            "priority": {
                                "type": "integer",
                                "description": "优先级，数字越大越靠前；默认 0",
                            },
                        },
                        "required": ["title"],
                    },
                }
            },
            "required": ["items"],
            "additionalProperties": False,
        },
        side_effect="write",
        requires_approval=True,
        max_repeat=2,
    )

    def __init__(self, sessions: SessionScope) -> None:
        self._sessions = sessions

    def invoke(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        """预览或落库；异常内部降级。"""

        try:
            return self._invoke(args, ctx)
        except TodoItemError as exc:
            return ToolResult.failure(f"待办参数有误：{exc}")
        except Exception as exc:  # noqa: BLE001 - 工具边界，绝不外抛
            return ToolResult.failure(f"创建待办失败：{exc}")

    def _invoke(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        items = _normalize_items(args)
        scope_key = ctx.conversation_id or ctx.run_id
        dedupe_key = f"create_todo:{scope_key}:{hash_args({'titles': [i['title'] for i in items]})}"

        def _line(order: int, item: dict[str, Any]) -> str:
            due = item["due_date"]
            due_text = due.isoformat() if isinstance(due, datetime) else "未设截止时间"
            return f"{order}. {item['title']}（{due_text}）"

        if not is_approved(ctx):
            preview = "\n".join(_line(i, item) for i, item in enumerate(items, start=1))
            return ToolResult.success(
                f"将创建 {len(items)} 条待办，等待用户确认（不要声称已创建）：\n{preview}",
                data={"preview": {"count": len(items), "titles": [i["title"] for i in items]}},
                dedupe_key=dedupe_key,
            )

        created: list[dict[str, Any]] = []
        with self._sessions() as session:
            repo = TodoRepository(session)
            for item in items:
                row = repo.create(
                    title=item["title"],
                    priority=item["priority"],
                    due_date=item["due_date"],
                    user_id=ctx.user_id,
                )
                created.append({"id": row.id, "title": row.title})

        lines = [f"已创建 {len(created)} 条待办："]
        for order, item in enumerate(created, start=1):
            lines.append(f"{order}. {item['title']}（id={item['id']}）")
        return ToolResult.success(
            "\n".join(lines),
            data={
                "count": len(created),
                "todo_ids": [item["id"] for item in created],
                "applied": True,
                "artifact": {"kind": "todo", "items": created},
            },
            dedupe_key=dedupe_key,
        )
