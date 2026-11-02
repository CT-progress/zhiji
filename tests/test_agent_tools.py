"""工具契约 + 注册表测试（T03）。

覆盖：``ToolSpec`` 校验、``ToolResult`` 截断、``Tool`` 协议、``openai_specs``
的只读过滤（写工具**完全不出现**）、重名注册、``count_repeat`` 计数。

不引入 ``jsonschema`` 依赖（设计 §11 零新增）：schema 合法性用
``json`` 往返 + 结构化断言替代，校验项与 ``jsonschema.validate`` 的关键约束等价。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest
from pydantic import ValidationError

from zhiji.agent.tools.base import (
    TOOL_CONTENT_LIMIT,
    Tool,
    ToolContext,
    ToolResult,
    ToolSpec,
)
from zhiji.agent.tools.registry import ToolRegistry, hash_args, repeat_key

_ALLOWED_JSON_TYPES = frozenset(
    {"object", "array", "string", "number", "integer", "boolean", "null"}
)


def _assert_valid_json_schema(schema: dict[str, Any]) -> None:
    """最小可用的 JSON Schema 结构化校验（替代 ``jsonschema.validate``）。"""

    roundtrip = json.loads(json.dumps(schema, ensure_ascii=False))
    assert roundtrip == schema, "parameters 必须可无损 JSON 往返"
    assert roundtrip.get("type") == "object", "顶层必须是 object"

    properties = roundtrip.get("properties", {})
    assert isinstance(properties, dict)
    required = roundtrip.get("required", [])
    assert isinstance(required, list)
    for key in required:
        assert key in properties, f"required 里的 {key} 未在 properties 声明"

    for key, prop in properties.items():
        assert isinstance(prop, dict), f"properties.{key} 必须是对象"
        assert prop.get("type") in _ALLOWED_JSON_TYPES, f"properties.{key}.type 非法"
        if prop.get("type") == "array":
            assert isinstance(prop.get("items"), dict), f"properties.{key} 缺少 items"
        if "enum" in prop:
            assert isinstance(prop["enum"], list) and prop["enum"], "enum 必须是非空列表"


class _FakeTool:
    """最小工具实现：只记录被调用的参数，用来验证协议与注册表。"""

    def __init__(self, spec: ToolSpec) -> None:
        self.spec = spec
        self.calls: list[dict[str, Any]] = []

    def invoke(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        self.calls.append(args)
        return ToolResult.success(f"invoked:{self.spec.name}")


def _schema() -> dict[str, Any]:
    """一份真实形状的参数 schema（含 required / enum / array）。"""

    return {
        "type": "object",
        "properties": {
            "mode": {"type": "string", "enum": ["outline", "range", "full"]},
            "block_start": {"type": "integer"},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["mode"],
        "additionalProperties": False,
    }


def _spec(
    name: str = "read_document",
    *,
    side_effect: str = "read",
    max_repeat: int = 2,
) -> ToolSpec:
    return ToolSpec(
        name=name,
        description="读取文档内容；需要文档事实时必须先用它，不要凭空作答。",
        parameters=_schema(),
        side_effect=side_effect,  # type: ignore[arg-type]
        max_repeat=max_repeat,
    )


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(_FakeTool(_spec("read_document")))
    registry.register(_FakeTool(_spec("search_notes", side_effect="read")))
    registry.register(_FakeTool(_spec("update_document", side_effect="write")))
    return registry


# ---- ToolSpec ----------------------------------------------------------


def test_tool_spec_defaults() -> None:
    spec = ToolSpec(name="read_document", description="读文档", parameters=_schema())
    assert spec.side_effect == "read"
    assert spec.requires_approval is False
    assert spec.timeout_seconds == 30.0
    assert spec.max_repeat == 2


def test_tool_spec_parameters_are_valid_json_schema() -> None:
    _assert_valid_json_schema(_spec().parameters)


def test_tool_spec_empty_parameters_normalized_to_object_schema() -> None:
    spec = ToolSpec(name="list_notes", description="列出笔记", parameters={})
    assert spec.parameters == {"type": "object", "properties": {}, "required": []}
    _assert_valid_json_schema(spec.parameters)


def test_tool_spec_default_parameters_are_valid_object_schema() -> None:
    """默认值不经过 validator，必须自带合法 schema，否则部分 provider 直接 400。"""

    spec = ToolSpec(name="list_notes", description="列出笔记")
    _assert_valid_json_schema(spec.parameters)


def test_tool_spec_rejects_non_object_parameters() -> None:
    with pytest.raises(ValidationError):
        ToolSpec(
            name="read_document",
            description="读文档",
            parameters={"type": "array", "items": {"type": "string"}},
        )


def test_tool_spec_rejects_unknown_side_effect() -> None:
    with pytest.raises(ValidationError):
        ToolSpec(name="read_document", description="读文档", side_effect="delete")


def test_tool_spec_rejects_bad_name() -> None:
    with pytest.raises(ValidationError):
        ToolSpec(name="ReadDocument", description="读文档")
    with pytest.raises(ValidationError):
        # §12 明确禁止 get_ 前缀（与「只读」语义混淆）
        ToolSpec(name="get_document", description="读文档")


def test_tool_spec_rejects_empty_description() -> None:
    with pytest.raises(ValidationError):
        ToolSpec(name="read_document", description="   ")


def test_tool_spec_rejects_non_positive_timeout_and_max_repeat() -> None:
    with pytest.raises(ValidationError):
        ToolSpec(name="read_document", description="读文档", timeout_seconds=0)
    with pytest.raises(ValidationError):
        ToolSpec(name="read_document", description="读文档", max_repeat=0)


# ---- ToolResult --------------------------------------------------------


def test_tool_result_clips_long_content() -> None:
    result = ToolResult(ok=True, content="字" * (TOOL_CONTENT_LIMIT + 500))
    assert len(result.content) < TOOL_CONTENT_LIMIT + 100
    assert "内容已截断" in result.content
    assert result.content.startswith("字" * 100)


def test_tool_result_short_content_untouched() -> None:
    result = ToolResult.success("短文", data={"chars": 2}, dedupe_key="create_note:abc")
    assert result.content == "短文"
    assert result.data == {"chars": 2}
    assert result.dedupe_key == "create_note:abc"
    assert result.error is None
    assert result.proposal is None


def test_tool_result_failure_falls_back_to_error_text() -> None:
    result = ToolResult.failure("文档不存在")
    assert result.ok is False
    assert result.error == "文档不存在"
    assert result.content == "文档不存在"


# ---- Tool 协议 / ToolContext -------------------------------------------


def test_fake_tool_satisfies_tool_protocol() -> None:
    assert isinstance(_FakeTool(_spec()), Tool)


def test_tool_context_has_selection() -> None:
    ctx = ToolContext(run_id="r1")
    assert ctx.has_selection is False
    ctx_with_empty = ToolContext(run_id="r1", selection={"text": "  ", "start": 0, "end": 2})
    assert ctx_with_empty.has_selection is False
    ctx_with_text = ToolContext(
        run_id="r1",
        user_id="u1",
        conversation_id="c1",
        doc_id="d1",
        selection={"text": "第三段", "start": 10, "end": 13},
    )
    assert ctx_with_text.has_selection is True


# ---- 注册表：注册与查询 -------------------------------------------------


def test_register_duplicate_name_raises() -> None:
    registry = ToolRegistry()
    registry.register(_FakeTool(_spec("read_document")))
    with pytest.raises(ValueError, match="工具重名"):
        registry.register(_FakeTool(_spec("read_document")))


def test_get_unknown_returns_none() -> None:
    registry = _registry()
    assert registry.get("nope") is None
    assert registry.get("read_document") is not None
    assert "read_document" in registry
    assert "nope" not in registry
    assert len(registry) == 3
    assert registry.names() == ["read_document", "search_notes", "update_document"]


# ---- 注册表：openai_specs 只读过滤 -------------------------------------


def test_openai_specs_readonly_excludes_write_tools() -> None:
    specs = _registry().openai_specs(allow_write=False)
    names = [item["function"]["name"] for item in specs]
    assert names == ["read_document", "search_notes"]
    assert "update_document" not in names, "写工具在只读模式下必须完全不出现"


def test_openai_specs_allow_write_includes_all() -> None:
    specs = _registry().openai_specs(allow_write=True)
    names = [item["function"]["name"] for item in specs]
    assert names == ["read_document", "search_notes", "update_document"]


def test_openai_specs_shape_and_schema_validity() -> None:
    for item in _registry().openai_specs(allow_write=True):
        assert item["type"] == "function"
        function = item["function"]
        assert set(function) == {"name", "description", "parameters"}
        assert function["description"].strip()
        _assert_valid_json_schema(function["parameters"])
        # 整份 tools 列表必须能 JSON 序列化（SSE / 请求体都要用）
        assert json.loads(json.dumps(item, ensure_ascii=False)) == item


def test_openai_specs_readonly_default() -> None:
    registry = _registry()
    assert registry.openai_specs() == registry.openai_specs(allow_write=False)


# ---- 注册表：重复调用计数 ----------------------------------------------


def test_count_repeat_third_call_returns_three() -> None:
    registry = _registry()
    counts: dict[str, int] = {}
    args = {"mode": "full"}
    assert registry.count_repeat(counts, "read_document", args) == 1
    assert registry.count_repeat(counts, "read_document", args) == 2
    assert registry.count_repeat(counts, "read_document", args) == 3


def test_count_repeat_different_args_not_accumulated() -> None:
    registry = _registry()
    counts: dict[str, int] = {}
    assert registry.count_repeat(counts, "read_document", {"mode": "full"}) == 1
    assert registry.count_repeat(counts, "read_document", {"mode": "outline"}) == 1
    assert registry.count_repeat(counts, "search_notes", {"mode": "full"}) == 1
    # 参数 key 顺序不同视为同一参数（稳定哈希）
    assert registry.count_repeat(counts, "read_document", {"mode": "full"}) == 2


def test_count_repeat_by_run_id_uses_internal_bucket() -> None:
    registry = _registry()
    args = {"mode": "range"}
    assert registry.count_repeat("r1", "read_document", args) == 1
    assert registry.count_repeat("r1", "read_document", args) == 2
    # 不同 run 各自计数，互不影响
    assert registry.count_repeat("r2", "read_document", args) == 1
    registry.clear_run("r1")
    assert registry.count_repeat("r1", "read_document", args) == 1


def test_exceeded_repeat_respects_spec_max_repeat() -> None:
    registry = _registry()
    counts: dict[str, int] = {}
    args = {"mode": "full"}
    assert registry.exceeded_repeat(counts, "read_document", args) is False  # 1
    assert registry.exceeded_repeat(counts, "read_document", args) is False  # 2 == max_repeat
    assert registry.exceeded_repeat(counts, "read_document", args) is True  # 3 > max_repeat


def test_exceeded_repeat_unknown_tool_is_not_blocked() -> None:
    """未注册工具交给 TOOL_FAILED 处理，重复计数不该抢走错误归因。"""

    registry = _registry()
    counts: dict[str, int] = {}
    assert registry.exceeded_repeat(counts, "nope", {}) is False
    assert registry.exceeded_repeat(counts, "nope", {}) is False


def test_hash_args_stable_and_order_insensitive() -> None:
    assert hash_args({"a": 1, "b": 2}) == hash_args({"b": 2, "a": 1})
    assert hash_args({"a": 1}) != hash_args({"a": 2})
    assert hash_args(None) == hash_args({})
    assert repeat_key("read_document", {"a": 1}).startswith("read_document:")

    # 稳定哈希：同一输入在任何进程都必须一致（内置 hash() 带随机种子，不能用）
    expected = hashlib.sha1(
        json.dumps({"a": 1}, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:12]
    assert hash_args({"a": 1}) == expected
