"""SSE 传输层小工具：帧序列化、阻塞队列取值、队列驱动的异步事件流。

设计依据 ``docs/DESIGN_DOCS_AGENT.md`` §8（``docs_api.py`` 第 70-78 行的 ``_sse`` /
``_queue_get`` 抽到本模块供复用）。

为什么需要这一层：业务生成器（``AgentRuntime.run`` / ``LLMClient.stream_chunks``）都是
**同步阻塞**的，直接放在 async 生成器里跑会把事件循环钉住——一个 30 秒的模型请求
期间，整个服务不再响应任何请求。标准做法是「工作线程 + 队列」，本模块把那套样板
代码收拢成 :func:`stream_from_queue`。

符号名 ``_sse`` / ``_queue_get`` 保持不变（§8 的搬迁要求），``docs_api`` 直接 import 复用。
"""

from __future__ import annotations

import asyncio
import json
import queue
import threading
from collections.abc import AsyncIterator
from typing import Any

from fastapi import Request

#: 队列空哨兵。不能用 ``None``（它表示「流结束」），也不能用 ``queue.Empty``
#: 实例（每次抛出的都是新对象，身份比较必然失败）。
QUEUE_EMPTY = object()

#: 默认轮询间隔（秒）：够小以保持打字机手感，够大以免空转占满线程池。
DEFAULT_POLL_INTERVAL = 0.5


def _sse(payload: dict[str, Any]) -> str:
    """把一个事件字典序列化成一条 SSE 帧（``data: {...}\\n\\n``）。

    ``default=str`` 兜底：工具结果里偶尔混进 ``datetime`` / ``Path``，序列化失败会让
    整个流断在一个已经产生过副作用的中间态上，不如转成字符串继续。
    """

    return f"data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"


def _queue_get(target: queue.Queue, timeout: float) -> Any:
    """带超时地从队列取一项；超时返回 :data:`QUEUE_EMPTY`。

    ``timeout`` 不能省：没有它，消费端就无法在执行期间检查客户端是否已断开。
    """

    try:
        return target.get(timeout=timeout)
    except queue.Empty:
        return QUEUE_EMPTY


async def stream_from_queue(
    request: Request,
    events: queue.Queue,
    *,
    cancelled: threading.Event | None = None,
    poll: float = DEFAULT_POLL_INTERVAL,
) -> AsyncIterator[str]:
    """把工作线程写入 ``events`` 的事件字典转成 SSE 帧。

    生产者约定：每项是一个事件 ``dict``；**结束时必须 put 一个 ``None``**（哨兵）。
    消费端在收到 ``None`` 时退出，因此「正常结束」与「静默断流」不会混淆。

    Args:
        request: 用于检测客户端断开（断开后置 ``cancelled``，让生产端停止干活）。
        events: 生产者线程写入的队列。
        cancelled: 可选的取消信号；客户端断开时会被置位。
        poll: 队列轮询间隔（秒）。

    Yields:
        已经带 ``data: `` 前缀的 SSE 帧字符串。
    """

    loop = asyncio.get_running_loop()
    try:
        while True:
            if await request.is_disconnected():
                if cancelled is not None:
                    cancelled.set()
                break
            item = await loop.run_in_executor(None, _queue_get, events, poll)
            if item is QUEUE_EMPTY:
                continue
            if item is None:
                break
            yield _sse(item)
    finally:
        # 无论正常收流还是客户端断开，都通知生产端「别再算了」
        if cancelled is not None:
            cancelled.set()
