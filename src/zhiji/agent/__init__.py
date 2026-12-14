"""Agent 域：工具层、diff 引擎、状态与事件协议、决策环。

模块职责与阅读顺序（对应 ``docs/DESIGN_DOCS_AGENT.md``）：

- :mod:`zhiji.agent.tools`：工具契约 + 注册表 + 8 个业务工具（§3.2 / §3.5）；
- :mod:`zhiji.agent.diff`：段落级 diff 引擎，纯函数（§7.3）；
- :mod:`zhiji.agent.state`：一次 run 的全部可变状态，可完整序列化（§3.3）；
- :mod:`zhiji.agent.events`：SSE 事件与错误码，前后端唯一契约（§6）；
- :mod:`zhiji.agent.prompts`：system prompt 构造；
- :mod:`zhiji.agent.runtime`：决策环、三个终止条件、挂起与续跑（§3.4 / §5.2）。

这里不做聚合导出：``agent`` 是底层域，``web`` 层按需从子模块显式导入，
避免包级 ``__init__`` 变成隐式的依赖枢纽（改一个工具就连带重编整棵导入树）。
"""

from __future__ import annotations

__all__: list[str] = []
