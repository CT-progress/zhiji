"""工具访问仓储层的统一入口与参数取值小工具。

设计依据 ``docs/DESIGN_DOCS_AGENT.md`` §3.2 / §12。三条约定：

1. **工具不持有 Session**：:class:`~zhiji.agent.tools.base.ToolContext` 只放可
   JSON 序列化的值（它要随 ``state_json`` 落盘），所以数据库访问由工具在构造时
   注入的 :data:`SessionScope` 提供，每次 ``invoke`` 开一个短事务。工具因此无状态、
   可跨 run 复用，也不会把半截事务留给 Runtime。
2. **写操作的确认开关**放在 ``ToolContext.scratchpad["approved"]``：未置严格
   ``True`` 时工具只产出预览/提案，**绝不落库**。Runtime 在 approve 续跑时把它
   塞进 scratchpad 重跑同一个工具，因此「首次调用零副作用」与「确认后不需要模型
   重新生成」两条同时成立。
3. **归属过滤**直接用 ``ctx.user_id``：``None`` 即本机默认作用域，与 ``web`` 层
   ``_scope_user()`` 的语义完全一致，工具不需要知道鉴权是否开启。
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

from sqlalchemy.orm import Session

from zhiji.agent.tools.base import ToolContext

#: 写工具的确认开关键名；Runtime 在 approve 续跑时置为 ``True``
APPROVED_KEY = "approved"

#: 每次工具调用打开一个短事务的工厂；``Database.session_scope`` 直接满足该类型
SessionScope = Callable[[], AbstractContextManager[Session]]


def is_approved(ctx: ToolContext) -> bool:
    """本次调用是否已获得用户确认（只有严格 ``True`` 才算，避免 "false" 字符串误判）。"""

    return ctx.scratchpad.get(APPROVED_KEY) is True


def arg_str(args: dict[str, Any], key: str) -> str:
    """取字符串参数并去空白；非字符串或空白一律视为「未提供」。"""

    value = args.get(key)
    if isinstance(value, str):
        return value.strip()
    return ""


def arg_int(args: dict[str, Any], key: str) -> int | None:
    """取整数参数。

    模型偶尔把数字写成字符串（``"12"``），这里一并接受——为一个格式小错重跑整轮
    不值得；``bool`` 要显式排除，因为 ``True`` 也是 ``int`` 的子类。
    """

    value = args.get(key)
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.lstrip("-").isdigit():
            return int(text)
    return None


def arg_str_list(args: dict[str, Any], key: str) -> list[str]:
    """取字符串列表参数；同时容忍模型传单条字符串或逗号分隔串。"""

    value = args.get(key)
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str):
        normalized = value.replace("，", ",").replace("、", ",")
        return [part.strip() for part in normalized.split(",") if part.strip()]
    return []
