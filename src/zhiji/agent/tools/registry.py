"""工具注册表：注册、按策略过滤、重复调用计数、转 OpenAI schema。

设计依据 ``docs/DESIGN_DOCS_AGENT.md`` §3.2。
"""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any

from zhiji.agent.tools.base import Tool

#: 归一化后用于表示「这个参数没有提供」的哨兵（``None`` 与空串都归到它）
_DROPPED = object()


def _as_number(text: str) -> int | float | None:
    """把「看起来是数字」的字符串转成数字；不像数字时返回 ``None``。"""

    candidate = text.lstrip("+-")
    if candidate.isdigit():
        try:
            return int(text)
        except ValueError:  # 超长数字串（``int`` 理论上不会失败，防御性保留）
            return None
    try:
        number = float(text)
    except ValueError:
        return None
    # ``nan`` / ``inf`` 这类不是模型会传的合法参数，按普通字符串处理
    if not math.isfinite(number):
        return None
    return int(number) if number.is_integer() else number


def _normalize(value: Any) -> Any:
    """递归归一化一个参数值，让「同一个参数的不同写法」落到同一个哈希上。

    规则（与工具层 ``arg_str`` / ``arg_int`` 的取值口径保持一致）：

    - 字符串 ``strip()``；``"5"`` 与 ``5`` 归一（模型经常把数字写成字符串）；
    - 整数值的浮点归一成 ``int``（``5.0`` 与 ``5`` 是同一个参数）；
    - ``None`` 与空串视为「未提供」，直接丢弃——否则 ``{"limit": ""}`` 与
      ``{}`` 会被当成两组不同参数，``max_repeat`` 白给；
    - ``dict`` 由 ``json.dumps(sort_keys=True)`` 保证 key 顺序无关，这里递归处理值。

    ``bool`` 必须在 ``int`` 之前判断：``True`` 也是 ``int`` 的子类，归一成 ``1``
    会让 ``{"flag": true}`` 与 ``{"flag": 1}`` 混淆。
    """

    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return _DROPPED
        number = _as_number(text)
        return text if number is None else number
    if isinstance(value, float):
        return int(value) if value.is_integer() else value
    if isinstance(value, dict):
        normalized: dict[str, Any] = {}
        for key, item in value.items():
            cooked = _normalize(item)
            if cooked is _DROPPED:
                continue
            normalized[str(key)] = cooked
        return normalized
    if isinstance(value, (list, tuple)):
        items: list[Any] = []
        for item in value:
            cooked = _normalize(item)
            if cooked is _DROPPED:
                continue
            items.append(cooked)
        return items
    return value


def hash_args(args: dict[str, Any] | None) -> str:
    """对工具参数做**稳定**哈希（跨进程一致，且对写法差异不敏感）。

    不能用内置 ``hash()``：字符串哈希带随机种子，同一参数在不同进程得到不同
    值，去重与 ``max_repeat`` 计数会失效（重启后重复写操作又能通过）。

    也不能直接 ``json.dumps`` 原参数：``{"query": "RAG 评测"}`` 与
    ``{"query": "RAG 评测 "}`` 会得到两个哈希，模型原地重试时随手多打一个空格
    就绕过了 ``max_repeat``——而工具层 ``arg_str`` 会 ``strip()``，它看到的明明是
    同一组参数。归一化后再哈希，计数才和工具真正看到的东西对齐。
    """

    normalized = _normalize(args or {})
    payload = json.dumps(
        normalized if isinstance(normalized, dict) else {},
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]


def repeat_key(name: str, args: dict[str, Any] | None) -> str:
    """重复调用计数的 key：``<tool>:<args_hash>``。"""

    return f"{name}:{hash_args(args)}"


class ToolRegistry:
    """工具的唯一入口；Runtime 只通过它拿工具与 tools schema。"""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}
        #: 按 run_id 维护的重复调用计数（``count_repeat(run_id, ...)`` 形态使用）
        self._run_counts: dict[str, dict[str, int]] = {}

    # ---- 注册与查询 ----------------------------------------------------

    def register(self, tool: Tool) -> None:
        """注册工具；重名直接抛 ``ValueError``（重名会让模型选错工具）。"""

        name = tool.spec.name
        if name in self._tools:
            raise ValueError(f"工具重名: {name}")
        self._tools[name] = tool

    def get(self, name: str) -> Tool | None:
        """按名字取工具；未注册返回 ``None``（Runtime 转 ``TOOL_FAILED``）。"""

        return self._tools.get(name)

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name in self._tools

    def __len__(self) -> int:
        return len(self._tools)

    def names(self) -> list[str]:
        """已注册工具名（按注册顺序），用于日志与测试断言。"""

        return list(self._tools)

    # ---- 给 LLM 的 schema ----------------------------------------------

    def openai_specs(self, *, allow_write: bool = False) -> list[dict[str, Any]]:
        """转成 OpenAI ``tools`` 列表。

        ``allow_write=False`` 时写工具**完全不出现**——这是硬约束，不靠 prompt：
        模型看不到写工具就不可能误调，越权入口在协议层被关掉。
        """

        return [
            tool.spec.openai_dict()
            for tool in self._tools.values()
            if allow_write or tool.spec.side_effect != "write"
        ]

    # ---- 重复调用防护 --------------------------------------------------

    def count_repeat(
        self,
        counts: dict[str, int] | str,
        name: str,
        args: dict[str, Any] | None = None,
    ) -> int:
        """同工具同参数出现次数 +1 并返回。

        两种调用形态都支持：

        - ``count_repeat(state.repeat_counts, name, args)``：设计 §3.2 原签名，
          计数落在调用方（``AgentState``）的字典里，随状态一起持久化；
        - ``count_repeat(run_id, name, args)``：计数落在注册表内部，用
          :meth:`clear_run` 在 run 结束时释放。
        """

        key = repeat_key(name, args)
        bucket: dict[str, int]
        if isinstance(counts, str):
            bucket = self._run_counts.setdefault(counts, {})
        else:
            bucket = counts
        bucket[key] = bucket.get(key, 0) + 1
        return bucket[key]

    def exceeded_repeat(
        self,
        counts: dict[str, int] | str,
        name: str,
        args: dict[str, Any] | None = None,
    ) -> bool:
        """本次调用是否已超出 ``spec.max_repeat``（调用方据此转 ``REPEAT_BLOCKED``）。

        未注册的工具一律返回 ``False``：那是 ``TOOL_FAILED`` 的范畴，重复计数
        没有意义，也不该在这里抢走错误归因。
        """

        count = self.count_repeat(counts, name, args)
        tool = self._tools.get(name)
        if tool is None:
            return False
        return count > tool.spec.max_repeat

    def clear_run(self, run_id: str) -> None:
        """释放某个 run 的内部计数（run 结束后调用，避免字典无限增长）。"""

        self._run_counts.pop(run_id, None)
