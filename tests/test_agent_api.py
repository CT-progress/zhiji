"""Agent API 五端点 + SSE 帧序列测试（T10 / T11）。

用脚本化的 :class:`FakeLLM` 替换 ``zhiji.web.agent_api.LLMClient``，其余全部走真实
链路：真实 FastAPI 应用、真实 SQLite、真实 ``AgentRuntime``、真实工具。

覆盖点（对应设计 §10 的 T10 验收标准）：

- ``POST /api/agent/runs`` 返回 ``text/event-stream`` 且**首帧**是 ``run_start``；
- 只读链路的事件帧序列完整（``run_start → step → tool_call → tool_result → step →
  final → done``），``GET /runs/{id}`` 能回放同一条轨迹；
- 写操作挂起 → ``/decision`` 确认后正文才变；拒绝后正文不变；重复决策 409；
- ``/decision`` 对非 ``waiting_approval`` 的 run 返回 409；
- Runtime 抛 ``LLMError`` 时 SSE 必须补 ``error`` 帧（不能让连接静默断掉）；
- 越权 404。
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from zhiji.config import ConfigManager
from zhiji.errors import LLMError
from zhiji.llm.client import LLMReply, ToolCall
from zhiji.models import LLMModelConfig
from zhiji.web import agent_api
from zhiji.web.app import create_app

PASSWORD = "password123"
MODEL_NAME = "测试模型"

#: 测试文档：4 段，第 3 段含数字（沿用 Runtime 测试的样本）
SAMPLE_DOC = (
    "## 周会纪要\n\n"
    "本周完成三件事：接入向量检索、补齐评测集、修复登录态过期问题。\n\n"
    "预算：本季度 120 万，比第二版方案上涨 15%。\n\n"
    "下周计划：补齐 RAG 评测指标，输出对比报告。"
)


# ---- 基础设施 ----------------------------------------------------------


@pytest.fixture(autouse=True)
def _fast_bcrypt(monkeypatch: pytest.MonkeyPatch) -> None:
    """bcrypt 降到最低轮数：注册/登录在测试里只关心结果，不关心耗时。"""

    monkeypatch.setenv("ZHIJI_BCRYPT_ROUNDS", "4")


@pytest.fixture()
def client(tmp_path: Path) -> Iterator[TestClient]:
    """带鉴权的真实应用（一个已配置好的模型，但 LLM 客户端会被替换）。"""

    cm = ConfigManager(tmp_path / "zhiji.json")
    cm.add_model(
        LLMModelConfig(
            name=MODEL_NAME,
            api_key="test-key",
            model="test-model",
            base_url="http://127.0.0.1:9/v1",
        )
    )
    app = create_app(
        cm,
        data_dir=tmp_path / "data",
        secret_key="test-secret",
        require_auth=True,
    )
    with TestClient(app) as value:
        yield value


@pytest.fixture()
def bare_client(tmp_path: Path) -> Iterator[TestClient]:
    """没有任何模型的客户端：``/config`` 要能渲染引导态，``/runs`` 要 400。"""

    cm = ConfigManager(tmp_path / "zhiji-bare.json")
    app = create_app(
        cm,
        data_dir=tmp_path / "data-bare",
        secret_key="test-secret",
        require_auth=True,
    )
    with TestClient(app) as value:
        yield value


def _fake_stream(reply: LLMReply, chunks: int = 3) -> Iterator[dict[str, Any]]:
    """把一条完整回复切成若干片，模拟 ``stream_with_tools`` 的帧序列。"""

    text = reply.content or ""
    if text:
        size = max(1, len(text) // chunks)
        for index in range(0, len(text), size):
            yield {"type": "delta", "content": text[index : index + size]}
    yield {"type": "done", "reply": reply}


class FakeLLM:
    """脚本化 LLM：按顺序吐 ``LLMReply``，脚本耗尽后重复最后一个。

    ``raises`` 非空时，第一次调用就抛对应异常——用来验证 SSE 的 ``error`` 兜底帧。
    """

    def __init__(
        self,
        replies: list[LLMReply] | None = None,
        *,
        raises: Exception | None = None,
        final_text: str = "已停止调用工具，以下是最终答复。",
    ) -> None:
        self._replies = list(replies or [])
        self._raises = raises
        self._final_text = final_text
        self._lock = threading.Lock()
        #: 每次 ``complete_with_tools`` 收到的请求（跨线程访问，统一加锁）
        self.calls: list[dict[str, Any]] = []

    def complete_with_tools(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = "auto",
        temperature: float = 0.3,
        max_tokens: int = 8000,
    ) -> LLMReply:
        with self._lock:
            self.calls.append({"messages": [dict(item) for item in messages], "tools": tools})
            if self._raises is not None:
                raise self._raises
            if not self._replies:
                return LLMReply(content=self._final_text)
            if len(self._replies) == 1:
                return self._replies[0]
            return self._replies.pop(0)

    def stream_with_tools(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = "auto",
        temperature: float = 0.3,
        max_tokens: int = 8000,
    ) -> Iterator[dict[str, Any]]:
        """流式版本：复用 ``complete_with_tools`` 的脚本、记录与异常注入。"""

        reply = self.complete_with_tools(
            messages,
            tools=tools,
            tool_choice=tool_choice,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        yield from _fake_stream(reply)

    def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float = 0.3,
        max_tokens: int = 8000,
        response_format: dict[str, Any] | None = None,
    ) -> str:
        return self._final_text


@pytest.fixture()
def install_llm(monkeypatch: pytest.MonkeyPatch) -> Callable[..., FakeLLM]:
    """把 ``agent_api`` 里的 ``LLMClient`` 换成返回 :class:`FakeLLM` 的工厂。"""

    def install(**kwargs: Any) -> FakeLLM:
        fake = FakeLLM(**kwargs)
        monkeypatch.setattr(agent_api, "LLMClient", lambda _model: fake)
        return fake

    return install


def _register_and_login(client: TestClient, username: str) -> tuple[str, str]:
    registered = client.post(
        "/api/auth/register", json={"username": username, "password": PASSWORD}
    )
    assert registered.status_code == 200
    logged_in = client.post(
        "/api/auth/login", json={"username": username, "password": PASSWORD}
    )
    assert logged_in.status_code == 200
    payload = logged_in.json()
    client.cookies.clear()
    return payload["user"]["id"], payload["token"]


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_doc(client: TestClient, token: str, content: str = SAMPLE_DOC) -> dict:
    response = client.post(
        "/api/docs",
        json={"title": "周会纪要", "content": content, "source_type": "blank"},
        headers=_headers(token),
    )
    assert response.status_code == 200
    return response.json()["document"]


def _frames(text: str) -> list[dict[str, Any]]:
    """把 SSE 响应正文拆成事件字典列表（并校验 ``data: `` 前缀）。"""

    frames: list[dict[str, Any]] = []
    for block in text.strip().split("\n\n"):
        block = block.strip()
        if not block:
            continue
        assert block.startswith("data: "), block
        frames.append(json.loads(block[len("data: ") :]))
    return frames


def _types(frames: list[dict[str, Any]]) -> list[str]:
    return [str(frame.get("type")) for frame in frames]


def _start_run(
    client: TestClient,
    token: str,
    *,
    goal: str = "这份文档讲了什么",
    doc_id: str | None = None,
    selection: dict[str, Any] | None = None,
    draft_version: int = 0,
    conversation_id: str | None = "conv-1",
    allow_write: bool = True,
) -> list[dict[str, Any]]:
    """发起一次 run 并把 SSE 响应解析成帧列表。"""

    response = client.post(
        "/api/agent/runs",
        json={
            "goal": goal,
            "doc_id": doc_id,
            "doc_title": "周会纪要",
            "draft_version": draft_version,
            "selection": selection,
            "conversation_id": conversation_id,
            "allow_write": allow_write,
        },
        headers=_headers(token),
    )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    return _frames(response.text)


def _decide(
    client: TestClient, token: str, run_id: str, *, approved: bool
) -> tuple[int, list[dict[str, Any]]]:
    response = client.post(
        f"/api/agent/runs/{run_id}/decision",
        json={"approved": approved},
        headers=_headers(token),
    )
    if response.status_code != 200:
        return response.status_code, []
    assert response.headers["content-type"].startswith("text/event-stream")
    return response.status_code, _frames(response.text)


def _get_run(client: TestClient, token: str, run_id: str) -> dict[str, Any]:
    response = client.get(f"/api/agent/runs/{run_id}", headers=_headers(token))
    assert response.status_code == 200, response.text
    return response.json()


# ---- ① GET /config -----------------------------------------------------


def test_config_endpoint(client: TestClient) -> None:
    """``/config`` 返回 chips 开关、步数上限与默认模型名。"""

    _, token = _register_and_login(client, "cfg-user")
    response = client.get("/api/agent/config", headers=_headers(token))
    assert response.status_code == 200
    payload = response.json()
    assert payload["todo_chip"] is False
    assert payload["max_steps"] == 8
    assert payload["model"] == MODEL_NAME


def test_config_without_model(bare_client: TestClient) -> None:
    """一个模型都没配时 ``/config`` 仍返回 200，``model`` 为 ``None``。"""

    _, token = _register_and_login(bare_client, "bare-user")
    payload = bare_client.get("/api/agent/config", headers=_headers(token)).json()
    assert payload["model"] is None
    assert payload["todo_chip"] is False


def test_run_without_model_returns_400(bare_client: TestClient) -> None:
    """没有可用模型时 ``POST /runs`` 直接 400，不建出跑不起来的 run。"""

    _, token = _register_and_login(bare_client, "bare-user-2")
    response = bare_client.post(
        "/api/agent/runs",
        json={"goal": "这份文档讲了什么"},
        headers=_headers(token),
    )
    assert response.status_code == 400


# ---- ② POST /runs：只读链路 --------------------------------------------


def test_start_run_streams_read_only_chain(
    client: TestClient, install_llm: Callable[..., FakeLLM]
) -> None:
    """首帧是 ``run_start``，只读链路的事件帧序列完整且以 ``done`` 收尾。"""

    _, token = _register_and_login(client, "read-user")
    doc = _create_doc(client, token)
    install_llm(
        replies=[
            LLMReply(
                content="我先看一下正文的段落索引。",
                tool_calls=[ToolCall(id="call_1", name="read_document", arguments={"mode": "outline"})],
            ),
            LLMReply(content="这份文档讲的是本周周会安排，预算 120 万。"),
        ]
    )

    frames = _start_run(client, token, doc_id=doc["id"])
    types = _types(frames)

    assert types[0] == "run_start"
    assert frames[0]["doc_id"] == doc["id"]
    assert frames[0]["model"] == MODEL_NAME
    assert frames[0]["max_steps"] == 8
    assert "tool_call" in types
    assert "tool_result" in types
    assert types[-1] == "done"

    tool_call = next(frame for frame in frames if frame["type"] == "tool_call")
    assert tool_call["name"] == "read_document"
    assert tool_call["call_id"] == "call_1"
    assert "outline" in tool_call["args_preview"]

    tool_result = next(frame for frame in frames if frame["type"] == "tool_result")
    assert tool_result["ok"] is True
    assert tool_result["name"] == "read_document"

    final = next(frame for frame in frames if frame["type"] == "final")
    assert final["status"] == "succeeded"
    assert "120 万" in final["text"]
    assert final["run_id"] == frames[0]["run_id"]

    # 事件顺序：run_start 之后才有 step，tool_call 在 tool_result 之前
    assert types.index("step") > types.index("run_start")
    assert types.index("tool_call") < types.index("tool_result")
    assert types.index("final") < types.index("done")


def test_get_run_replays_trajectory(
    client: TestClient, install_llm: Callable[..., FakeLLM]
) -> None:
    """``GET /runs/{id}`` 返回 run + steps + invocations，且状态是终态。"""

    _, token = _register_and_login(client, "replay-user")
    doc = _create_doc(client, token)
    install_llm(
        replies=[
            LLMReply(
                content="我先读一下正文。",
                tool_calls=[
                    ToolCall(id="call_1", name="read_document", arguments={"mode": "outline"})
                ],
            ),
            LLMReply(content="文档讲的是周会安排。"),
        ]
    )

    frames = _start_run(client, token, doc_id=doc["id"])
    run_id = frames[0]["run_id"]
    payload = _get_run(client, token, run_id)

    assert payload["run"]["status"] == "succeeded"
    assert payload["run"]["doc_id"] == doc["id"]
    assert payload["run"]["final_text"] == "文档讲的是周会安排。"
    assert payload["run"]["step_count"] >= 2
    assert payload["run"]["finished_at"] is not None
    assert payload["run"]["pending"] is None

    kinds = [step["kind"] for step in payload["steps"]]
    assert kinds == ["llm", "tool", "llm"]
    assert [step["step_no"] for step in payload["steps"]] == [1, 2, 3]

    assert len(payload["invocations"]) == 1
    invocation = payload["invocations"][0]
    assert invocation["tool_name"] == "read_document"
    assert invocation["ok"] is True
    assert invocation["approval"] == "none"
    assert invocation["step_id"] == payload["steps"][1]["id"]


def test_list_runs_by_conversation(
    client: TestClient, install_llm: Callable[..., FakeLLM]
) -> None:
    """``GET /runs?conversation_id=`` 只返回该会话的 run。"""

    _, token = _register_and_login(client, "list-user")
    install_llm(replies=[LLMReply(content="直接回答。")])

    _start_run(client, token, goal="第一问", conversation_id="conv-a")
    _start_run(client, token, goal="第二问", conversation_id="conv-b")

    response = client.get(
        "/api/agent/runs", params={"conversation_id": "conv-a"}, headers=_headers(token)
    )
    assert response.status_code == 200
    runs = response.json()["runs"]
    assert len(runs) == 1
    assert runs[0]["goal"] == "第一问"
    assert runs[0]["conversation_id"] == "conv-a"


# ---- ③ 写操作：挂起 → 确认 / 拒绝 --------------------------------------


def _write_replies() -> list[LLMReply]:
    """挂起用的脚本：先提案 ``update_document``，续跑后再给最终答复。"""

    return [
        LLMReply(
            content="我把这段压缩一下。",
            tool_calls=[
                ToolCall(
                    id="call_2",
                    name="update_document",
                    arguments={"mode": "append", "new_text": "\n\n补充：下周补齐评测指标。"},
                )
            ],
        ),
        LLMReply(content="已经按你的要求改好了。"),
    ]


def test_write_run_suspends_then_approve(
    client: TestClient, install_llm: Callable[..., FakeLLM]
) -> None:
    """写操作先挂起（正文不变），确认后正文才变，且轨迹记录 ``approval=approved``。"""

    _, token = _register_and_login(client, "write-user")
    doc = _create_doc(client, token)
    install_llm(replies=_write_replies())

    frames = _start_run(client, token, goal="文末补一句下周计划", doc_id=doc["id"])
    types = _types(frames)
    run_id = frames[0]["run_id"]

    assert "diff_proposal" in types
    assert "approval_required" in types
    assert types[-1] == "done"
    assert "final" not in types  # 挂起场景没有 final，只有 approval_required + done

    approval = next(frame for frame in frames if frame["type"] == "approval_required")
    assert approval["pending"]["tool_name"] == "update_document"
    assert approval["run_id"] == run_id

    suspended = _get_run(client, token, run_id)
    assert suspended["run"]["status"] == "waiting_approval"
    assert suspended["run"]["finished_at"] is None
    assert suspended["run"]["pending"]["tool_name"] == "update_document"

    # 挂起期间正文没变
    current = client.get(f"/api/docs/{doc['id']}", headers=_headers(token)).json()
    assert current["document"]["content"] == SAMPLE_DOC

    status, resumed = _decide(client, token, run_id, approved=True)
    assert status == 200
    resumed_types = _types(resumed)
    assert resumed_types[0] == "run_start"
    assert "tool_result" in resumed_types
    assert "final" in resumed_types
    assert resumed_types[-1] == "done"

    applied = client.get(f"/api/docs/{doc['id']}", headers=_headers(token)).json()
    assert "补充：下周补齐评测指标。" in applied["document"]["content"]

    replay = _get_run(client, token, run_id)
    assert replay["run"]["status"] == "succeeded"
    assert replay["run"]["finished_at"] is not None
    assert replay["run"]["pending"] is None
    approvals = [item["approval"] for item in replay["invocations"]]
    assert "approved" in approvals

    # 幂等：同一个 run 不能确认两次
    again, _ = _decide(client, token, run_id, approved=True)
    assert again == 409


def test_write_run_rejected_keeps_content(
    client: TestClient, install_llm: Callable[..., FakeLLM]
) -> None:
    """拒绝后正文不变，run 正常收尾，轨迹记录 ``approval=rejected``。"""

    _, token = _register_and_login(client, "reject-user")
    doc = _create_doc(client, token)
    install_llm(replies=_write_replies())

    frames = _start_run(client, token, goal="文末补一句", doc_id=doc["id"])
    run_id = frames[0]["run_id"]

    status, resumed = _decide(client, token, run_id, approved=False)
    assert status == 200
    types = _types(resumed)
    assert "final" in types
    assert types[-1] == "done"

    current = client.get(f"/api/docs/{doc['id']}", headers=_headers(token)).json()
    assert current["document"]["content"] == SAMPLE_DOC

    replay = _get_run(client, token, run_id)
    assert replay["run"]["status"] == "succeeded"
    assert "rejected" in [item["approval"] for item in replay["invocations"]]


def test_decision_conflicts_when_not_waiting(
    client: TestClient, install_llm: Callable[..., FakeLLM]
) -> None:
    """对已经结束（非 ``waiting_approval``）的 run 做决策返回 409。"""

    _, token = _register_and_login(client, "conflict-user")
    install_llm(replies=[LLMReply(content="直接回答。")])

    frames = _start_run(client, token)
    run_id = frames[0]["run_id"]

    status, _ = _decide(client, token, run_id, approved=True)
    assert status == 409


def test_decision_unknown_run_returns_404(
    client: TestClient, install_llm: Callable[..., FakeLLM]
) -> None:
    """不存在的 run 做决策返回 404。"""

    _, token = _register_and_login(client, "missing-user")
    install_llm(replies=[LLMReply(content="直接回答。")])
    status, _ = _decide(client, token, "not-a-run", approved=True)
    assert status == 404


# ---- ④ 异常兜底 --------------------------------------------------------


def test_llm_error_becomes_error_frame(
    client: TestClient, install_llm: Callable[..., FakeLLM]
) -> None:
    """``runtime.run()`` 抛 ``LLMError`` 时 SSE 必须有 ``error`` 帧（不能静默断流）。"""

    _, token = _register_and_login(client, "error-user")
    install_llm(raises=LLMError("模型返回 500", code="LLM_FAILED"))

    frames = _start_run(client, token)
    types = _types(frames)
    assert types[0] == "run_start"
    assert "error" in types, types
    assert types[-1] == "done"

    error = next(frame for frame in frames if frame["type"] == "error")
    assert error["code"] == "LLM_FAILED"
    assert "模型返回 500" in error["message"]
    assert error["retryable"] is True

    replay = _get_run(client, token, frames[0]["run_id"])
    assert replay["run"]["status"] == "failed"
    assert replay["run"]["error"]


def test_unexpected_exception_becomes_error_frame(
    client: TestClient, install_llm: Callable[..., FakeLLM]
) -> None:
    """非 ``LLMError`` 的意外异常同样补 ``error`` 帧，run 落 ``failed``。"""

    _, token = _register_and_login(client, "boom-user")
    install_llm(raises=RuntimeError("连接被重置"))

    frames = _start_run(client, token)
    types = _types(frames)
    assert "error" in types
    assert types[-1] == "done"
    replay = _get_run(client, token, frames[0]["run_id"])
    assert replay["run"]["status"] == "failed"


# ---- ⑤ 越权与参数校验 --------------------------------------------------


def test_missing_doc_returns_404(
    client: TestClient, install_llm: Callable[..., FakeLLM]
) -> None:
    """``doc_id`` 不存在（或不属于当前用户）时 404，不建 run。"""

    _, token = _register_and_login(client, "nodoc-user")
    install_llm(replies=[LLMReply(content="直接回答。")])
    response = client.post(
        "/api/agent/runs",
        json={"goal": "这份文档讲了什么", "doc_id": "does-not-exist"},
        headers=_headers(token),
    )
    assert response.status_code == 404


def test_cross_user_access_returns_404(
    client: TestClient, install_llm: Callable[..., FakeLLM]
) -> None:
    """别人的 run 读不到、也决策不了（一律 404，不泄露存在性）。"""

    _, token_a = _register_and_login(client, "user-a")
    _, token_b = _register_and_login(client, "user-b")
    install_llm(replies=[LLMReply(content="直接回答。")])

    frames = _start_run(client, token_a, goal="A 的问题")
    run_id = frames[0]["run_id"]

    assert (
        client.get(f"/api/agent/runs/{run_id}", headers=_headers(token_b)).status_code == 404
    )
    status, _ = _decide(client, token_b, run_id, approved=True)
    assert status == 404

    # A 自己仍然读得到
    assert _get_run(client, token_a, run_id)["run"]["id"] == run_id


def test_empty_goal_rejected(
    client: TestClient, install_llm: Callable[..., FakeLLM]
) -> None:
    """``goal`` 为空是 422（Pydantic 校验），不进业务逻辑。"""

    _, token = _register_and_login(client, "empty-user")
    install_llm(replies=[LLMReply(content="直接回答。")])
    response = client.post(
        "/api/agent/runs", json={"goal": ""}, headers=_headers(token)
    )
    assert response.status_code == 422


def test_selection_is_pinned_into_state(
    client: TestClient, install_llm: Callable[..., FakeLLM]
) -> None:
    """选区快照进 ``AgentState`` 后，``run_start`` 带上文档版本，工具能拿到选区。"""

    _, token = _register_and_login(client, "sel-user")
    doc = _create_doc(client, token)
    fake = install_llm(
        replies=[
            LLMReply(
                tool_calls=[ToolCall(id="call_1", name="read_document", arguments={"mode": "outline"})]
            ),
            LLMReply(content="这段讲的是预算。"),
        ]
    )

    frames = _start_run(
        client,
        token,
        goal="这段太啰嗦了，帮我压一压",
        doc_id=doc["id"],
        draft_version=17,
        selection={
            "start": 0,
            "end": 18,
            "text": "## 周会纪要\n\n本周完成三件事",
            "block_index": 0,
            "block_count": 4,
        },
    )
    assert frames[0]["draft_version"] == 17
    replay = _get_run(client, token, frames[0]["run_id"])
    assert replay["run"]["draft_version"] == 17
    # 模型确实收到了带 tools 的请求（说明注册表与写权限正常）
    assert fake.calls and fake.calls[0]["tools"]


def test_step_no_continues_after_resume(
    client: TestClient, install_llm: Callable[..., FakeLLM]
) -> None:
    """续跑后 ``agent_steps.step_no`` 必须接着上一段继续，不能从 1 重数。

    挂起与续跑是两个 HTTP 请求，各自新建一个 ``_RunRecorder``。记录器若把
    ``_step_no`` 初始化成 0，同一个 run 的轨迹就会出现两个「第 1 步」，
    前端按 ``step_no`` 排序回放时会乱序；同时 SSE 帧里的 ``step_no``（来自
    ``AgentState.step_no``，跨请求连续）与落库值也会对不上，轨迹无法重放。
    """

    _, token = _register_and_login(client, "stepno-user")
    doc = _create_doc(client, token)
    install_llm(replies=_write_replies())

    frames = _start_run(client, token, goal="文末补一句", doc_id=doc["id"])
    run_id = frames[0]["run_id"]

    before = _get_run(client, token, run_id)
    before_steps = [int(step["step_no"]) for step in before["steps"]]
    assert before_steps == sorted(before_steps)
    assert len(set(before_steps)) == len(before_steps), f"挂起前 step_no 已重复: {before_steps}"

    status, _ = _decide(client, token, run_id, approved=True)
    assert status == 200

    after = _get_run(client, token, run_id)
    after_steps = [int(step["step_no"]) for step in after["steps"]]
    assert after_steps == sorted(after_steps), f"step_no 未按时间递增: {after_steps}"
    assert len(set(after_steps)) == len(after_steps), f"续跑后 step_no 重复: {after_steps}"
    # 续跑新增的步骤必须严格大于挂起前的最大值
    assert max(after_steps) > max(before_steps), (
        f"续跑步骤没有接续: 挂起前 {before_steps} -> 全部 {after_steps}"
    )
