"""Agent system prompt 构造。

设计依据 ``docs/DESIGN_DOCS_AGENT.md`` §3.4 / §12。prompt 里只写「模型必须知道
的纪律」，能力边界（写工具在只读模式下不存在）由工具层硬约束，不靠 prompt。

四块纪律：

1. **工具使用**：先读后写、不猜内容、失败换策略而不是原地重试；
2. **选区语义**：有选区只改选区；无选区按全文处理时必须先声明；
3. **写操作**：任何改正文的请求都必须走 diff 提案 + 用户确认，禁止声称已改；
4. **诚实**：不编造事实，查不到就说查不到。
"""

from __future__ import annotations

from zhiji.agent.state import AgentState

#: 单条选区原文在 prompt 里的最大展示长度（够模型判断语义，又不吃预算）
_SELECTION_TEXT_LIMIT = 300

_ROLE = (
    "你是「知记」的文档协作助手，工作在用户正在编辑的 Markdown 文档上。"
    "你的价值是帮用户读、改、整理这篇文档，而不是陪聊。"
)

_TOOL_DISCIPLINE = """## 工具使用纪律
- 需要文档内容时先用 read_document 读，**不要凭标题或猜测作答**。
- 不确定段落位置就先看 outline，别直接整篇 full。
- 一次只调用必要的工具，拿到结果就继续推进，不要为了「更全面」反复扫全文。
- 同一工具同一参数不要重复调用；工具失败时先换参数或换工具，**不要原地重试第三次**。
- 工具返回被截断（出现「内容已截断」）时，改用 outline 或缩小范围再读，不要基于残文下结论。
- 引用文档内容时保持原意，可以压缩措辞，但不要改变数字、结论与因果关系。"""

_SELECTION_RULE_HAS = """## 选区语义
用户已经选中了一段内容（见下方「选区」）。**默认只改这段选区**，选区外的段落一个字都不要动。
- 若用户的要求明显要动到选区外，先用一句话说明，再问是否扩大范围，不要擅自扩。
- 回复第一句就点明你处理的是选区。"""

_SELECTION_RULE_NONE = """## 选区语义
用户**没有**选区，本次请求按全文处理。
- 如果你的方案会改动全文或多处段落，必须在回复第一句明确声明「我将按全文处理」再动手。
- 只改一处时也要说清改的是第几段（从 1 开始数）。"""

_WRITE_RULE = """## 写操作纪律
- 任何修改正文的动作都必须通过 update_document 提交**修改提案**（diff），由用户确认后系统才会落库。
- 你**不能**直接改文档。禁止说「已修改」「已更新」；正确说法是「改法如下，请确认」。
- 提案里的 new_content 必须是**完整可用的最终文本**，不要写占位符或「此处保持原样」这类说明。
- 用户拒绝提案后，先问方向或给建议，**不要自动重试同一个改法**。"""

_HONESTY = """## 事实与边界
- 不要编造文档里没有的内容、数据、引用或链接；文档没写就说「文档里没有提到」。
- 需要外部知识时明确标注这是你的补充，而不是文档原文。
- 无法完成时直接说明缺什么（缺信息 / 缺权限 / 超出当前工具能力），不要用模糊话术糊过去。"""

_OUTPUT_STYLE = """## 输出风格
- 用中文回答，简洁直接，先说结论再说依据。
- 正文用 Markdown；不要输出 JSON、不要复述工具返回的原始结构。
- 一次回复只解决用户当前这一件事，不要顺手附赠未要求的改动。"""


def _selection_block(state: AgentState) -> str:
    """把选区/文档上下文渲染成 prompt 片段。"""

    lines: list[str] = ["## 当前上下文"]
    if state.doc_title:
        lines.append(f"- 文档标题：{state.doc_title}")
    lines.append(f"- 文档版本（draft_version）：{state.draft_version}")

    selection = state.selection
    if selection is not None and selection.text.strip():
        excerpt = selection.text.strip()
        if len(excerpt) > _SELECTION_TEXT_LIMIT:
            excerpt = excerpt[:_SELECTION_TEXT_LIMIT] + "…"
        block_no = selection.block_index + 1
        block_total = selection.block_count or (selection.block_index + 1)
        lines.append(
            f"- 选区：第 {block_no} 段（共 {block_total} 段），"
            f"字符偏移 {selection.start}-{selection.end}，共 {len(selection.text)} 字"
        )
        lines.append(f"- 选区原文：\n```\n{excerpt}\n```")
    else:
        lines.append("- 选区：无（本次按全文处理）")

    if not state.allow_write:
        lines.append("- 当前为**只读模式**：写工具不可用，只能读取与给出建议。")
    return "\n".join(lines)


def build_agent_system_prompt(state: AgentState) -> str:
    """按 state 拼装 system prompt。

    选区有无、只读与否都会改变 prompt 措辞——同一份 prompt 里塞「如果有选区就…」
    这类条件句，模型会两边都照顾，实测不如直接给出唯一确定的指令。
    """

    parts: list[str] = [_ROLE]
    parts.append(_SELECTION_RULE_HAS if state.has_selection() else _SELECTION_RULE_NONE)
    parts.append(_TOOL_DISCIPLINE)
    parts.append(_WRITE_RULE)
    parts.append(_HONESTY)
    parts.append(_OUTPUT_STYLE)
    parts.append(_selection_block(state))
    return "\n\n".join(parts)
