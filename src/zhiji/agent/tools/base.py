"""工具契约：LLM 看到的部分（spec）与执行的部分（invoke）分离。

设计依据 ``docs/DESIGN_DOCS_AGENT.md`` §3.2。

一条铁律：**写工具在只读模式下根本不进 tools 列表**（见
:meth:`zhiji.agent.tools.registry.ToolRegistry.openai_specs`），不靠 prompt 约束。
"""

from __future__ import annotations

import re
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field, field_validator

#: 工具结果回灌 LLM 的文本上限（设计 §12 截断长度表 ``TOOL_CONTENT_LIMIT``）
TOOL_CONTENT_LIMIT = 2000
#: ``read_document(mode="full")`` 的字数上限，超出降级为 outline
DOC_INLINE_LIMIT = 20000
#: ``read_note`` 正文上限（超出取首尾各半）
NOTE_INLINE_LIMIT = 6000

#: 工具的副作用类别。``network`` 供 M2 跨工作区工具（媒体/视频）使用，
#: 只读模式下**不**被过滤（它不写用户数据），但 Runtime 可据此加超时。
SideEffect = Literal["read", "network", "write"]

#: 工具名规范：蛇形、小写、动词开头（``read_document`` / ``create_note``）
_TOOL_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")

#: JSON Schema 允许的 ``type`` 取值，用于 spec 自检
_JSON_SCHEMA_TYPES = frozenset(
    {"object", "array", "string", "number", "integer", "boolean", "null"}
)


def _empty_object_schema() -> dict[str, Any]:
    """无参工具的合法空对象 schema（部分 provider 缺省 ``parameters`` 会直接 400）。"""

    return {"type": "object", "properties": {}, "required": []}


def clip_text(text: str, limit: int = TOOL_CONTENT_LIMIT) -> str:
    """把长文本截断到 ``limit`` 字符，并在末尾标注原长度。

    截断而不是抛错：工具结果偏长是常态（长文档、搜索结果），把「被截断了」
    这件事明确告诉模型，它才会改用 ``outline`` / 分段读取，而不是基于残文瞎编。
    """

    if limit <= 0 or len(text) <= limit:
        return text
    return f"{text[:limit]}\n…（内容已截断，原文共 {len(text)} 字）"


class ToolSpec(BaseModel):
    """工具的对外声明，1:1 映射为 OpenAI ``tools[].function``。"""

    name: str
    description: str
    #: JSON Schema；默认值直接给合法的空对象 schema（validator 不作用于默认值）
    parameters: dict[str, Any] = Field(default_factory=_empty_object_schema)
    side_effect: SideEffect = "read"
    requires_approval: bool = False
    timeout_seconds: float = 30.0
    #: 同一 run 内同工具同参数允许出现的次数，超出由 Runtime 拦截（``REPEAT_BLOCKED``）
    max_repeat: int = 2

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        """工具名必须蛇形小写；``get_*`` 被禁用（与「只读」语义混淆）。"""

        if not _TOOL_NAME_PATTERN.match(value):
            raise ValueError(f"工具名必须是蛇形小写: {value!r}")
        if value.startswith("get_"):
            raise ValueError(f"工具名禁止使用 get_ 前缀（与只读语义混淆）: {value!r}")
        return value

    @field_validator("description")
    @classmethod
    def _check_description(cls, value: str) -> str:
        """描述是模型选对工具的唯一依据，空描述等于没注册。"""

        if not value.strip():
            raise ValueError("工具描述不能为空：模型靠它决定何时用/何时不用")
        return value

    @field_validator("parameters")
    @classmethod
    def _check_parameters(cls, value: dict[str, Any]) -> dict[str, Any]:
        """``parameters`` 必须是合法的 JSON Schema 对象（顶层 ``type: object``）。"""

        if not value:
            # 无参工具也必须给出合法的空对象 schema，否则部分 provider 直接 400
            return {"type": "object", "properties": {}, "required": []}
        if value.get("type") != "object":
            raise ValueError("parameters 顶层必须是 object 类型的 JSON Schema")
        properties = value.get("properties")
        if properties is not None and not isinstance(properties, dict):
            raise ValueError("parameters.properties 必须是对象")
        for prop_name, prop_schema in (properties or {}).items():
            # 这里故意用 ValueError：pydantic 只把 ValueError/AssertionError 包成
            # ValidationError，抛 TypeError 会直接穿透到调用方。
            if not isinstance(prop_schema, dict):
                raise ValueError(  # noqa: TRY004
                    f"parameters.properties.{prop_name} 必须是对象"
                )
            prop_type = prop_schema.get("type")
            if isinstance(prop_type, str) and prop_type not in _JSON_SCHEMA_TYPES:
                raise ValueError(
                    f"parameters.properties.{prop_name}.type 非法: {prop_type!r}"
                )
        return value

    @field_validator("timeout_seconds")
    @classmethod
    def _check_timeout(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("timeout_seconds 必须为正数")
        return value

    @field_validator("max_repeat")
    @classmethod
    def _check_max_repeat(cls, value: int) -> int:
        if value < 1:
            raise ValueError("max_repeat 至少为 1")
        return value

    def openai_dict(self) -> dict[str, Any]:
        """转成 OpenAI ``tools[]`` 里的单个元素。"""

        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class ToolResult(BaseModel):
    """执行结果。``content`` 回灌 LLM（构造时已截断），``data`` 给前端渲染。"""

    ok: bool
    content: str = ""
    data: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    #: 写工具的幂等键，格式 ``<tool>:<业务主键>``（设计 §12）
    dedupe_key: str | None = None
    #: 写工具挂起时返回的结构化 diff 提案；非 None 表示 run 需要审批
    proposal: dict[str, Any] | None = None

    @field_validator("content")
    @classmethod
    def _clip_content(cls, value: str) -> str:
        """在契约层统一截断，任何工具都无法把超长文本灌进上下文。"""

        return clip_text(value)

    @classmethod
    def success(
        cls,
        content: str = "",
        *,
        data: dict[str, Any] | None = None,
        dedupe_key: str | None = None,
        proposal: dict[str, Any] | None = None,
    ) -> ToolResult:
        """构造成功结果。"""

        return cls(
            ok=True,
            content=content,
            data=data or {},
            dedupe_key=dedupe_key,
            proposal=proposal,
        )

    @classmethod
    def failure(
        cls,
        error: str,
        *,
        content: str = "",
        data: dict[str, Any] | None = None,
    ) -> ToolResult:
        """构造失败结果：``error`` 给前端/日志，``content`` 给模型自我纠错。"""

        return cls(ok=False, content=content or error, data=data or {}, error=error)


class ToolContext(BaseModel):
    """一次工具调用的执行上下文，由 Runtime 注入。"""

    run_id: str
    user_id: str | None = None
    conversation_id: str | None = None
    doc_id: str | None = None
    doc_title: str = ""
    draft_version: int = 0
    #: 选区快照（``SelectionSnapshot.model_dump()``）；无选区时为 None
    selection: dict[str, Any] | None = None
    step_no: int = 0
    scratchpad: dict[str, Any] = Field(default_factory=dict)

    @property
    def has_selection(self) -> bool:
        """选区是否有实际内容（空串选区按「无选区」处理）。"""

        if not self.selection:
            return False
        return bool(str(self.selection.get("text") or "").strip())


@runtime_checkable
class Tool(Protocol):
    """工具协议：声明（``spec``）+ 执行（``invoke``）。

    ``invoke`` **不得**把异常抛给 Runtime 之外——内部尽量捕获并降级为
    ``ToolResult(ok=False)``；Runtime 侧仍有 ``except Exception`` 兜底。
    """

    spec: ToolSpec

    def invoke(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        """执行一次工具调用。"""
        ...
