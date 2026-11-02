# Agent API 手工冒烟清单

对应 `docs/DESIGN_DOCS_AGENT.md` §6（SSE 事件协议）与 §10 的 T10 / T11。
本文档只列**手工可验证**的最小请求集，自动化断言见 `tests/test_agent_api.py`。

- 基地址：`http://127.0.0.1:8000`
- 鉴权：开启账号鉴权时用 `Authorization: Bearer <token>`；本机模式（默认）可省略
- 所有 SSE 端点返回 `Content-Type: text/event-stream`，每帧形如 `data: {...}` + 空行

启动服务：

```bash
.venv\Scripts\python.exe -m uvicorn zhiji.web.app:create_app --factory --port 8000
```

（若开启了账号鉴权，先取 token：）

```bash
curl -s -X POST http://127.0.0.1:8000/api/auth/login \
  -H "Content-Type: application/json" \
  -d '{"username":"demo","password":"password123"}'
# → {"token":"<TOKEN>", "user":{...}}
```

下文用 `$TOKEN` 代表它，`$DOC` 代表一篇文档 id（`GET /api/docs` 里取）。

---

## 0. 准备：确认有可用模型与一篇文档

```bash
curl -s http://127.0.0.1:8000/api/agent/config -H "Authorization: Bearer $TOKEN"
```

```json
{ "todo_chip": false, "max_steps": 8, "model": "gpt-4o-mini" }
```

- `todo_chip: false` → 前端第 5 个 chip（转成待办）默认关闭
- `model: null` → 一个模型都没配，先到设置页加一个，否则 `POST /runs` 会 400

```bash
curl -s "http://127.0.0.1:8000/api/docs" -H "Authorization: Bearer $TOKEN"
# → {"documents":[{"id":"...","title":"周会纪要", ...}]}
```

---

## 1. `POST /api/agent/runs` — 新建 run 并流式返回

只读问答（M1 主路径）：

```bash
curl -N -X POST http://127.0.0.1:8000/api/agent/runs \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $TOKEN" \
  -d '{
        "goal": "这份文档讲了什么",
        "doc_id": "'"$DOC"'",
        "doc_title": "周会纪要",
        "draft_version": 17,
        "conversation_id": "c-0001",
        "allow_write": false
      }'
```

请求体字段：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `goal` | ✓ | 用户原话，1–4000 字 |
| `doc_id` | | 绑定的文档；给了就必须存在且属于当前用户，否则 404 |
| `doc_title` | | 面板展示用，不参与鉴权 |
| `draft_version` | | 前端文档版本号，挂起-续跑时用它判断提案是否过期 |
| `selection` | | `{start,end,text,block_index,block_count}`，无选区传 `null` |
| `conversation_id` | | 面板级 uuid，用于 `GET /runs?conversation_id=` 回放 |
| `model_name` | | 不传用默认模型（也接受 `model` 写法） |
| `allow_write` | | `false` 时写工具**不进** tools 列表，模型无法误调 |
| `source` | | `docs`（默认）/ `global`（M2 全局入口） |

期望响应（帧序，节选）：

```text
data: {"type":"run_start","run_id":"3f2c...","model":"gpt-4o-mini","doc_id":"doc_8f2c1a","draft_version":17,"max_steps":8}

data: {"type":"step","step_no":1,"kind":"llm","content":"我先看一下正文的段落索引。"}

data: {"type":"tool_call","step_no":1,"call_id":"call_1","name":"read_document","args_preview":"{\"mode\": \"outline\"}"}

data: {"type":"tool_result","call_id":"call_1","name":"read_document","ok":true,"summary":"9 段…","data":{"blocks":9},"latency_ms":18}

data: {"type":"step","step_no":2,"kind":"llm","content":"预算约 120 万…"}

data: {"type":"final","status":"succeeded","text":"这份文档讲的是本周周会安排…","run_id":"3f2c..."}

data: {"type":"done","run_id":"3f2c..."}
```

写操作（会挂起，等前端确认）：

```bash
curl -N -X POST http://127.0.0.1:8000/api/agent/runs \
  -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"goal":"开头那段太啰嗦了，帮我压一压","doc_id":"'"$DOC"'","draft_version":17,
       "selection":{"start":1240,"end":1386,"text":"我们预计在第三季度…","block_index":7,"block_count":9}}'
```

挂起场景的帧序是 `... → tool_result → diff_proposal → approval_required → done`，
**没有 `final`**，HTTP 流就此结束，`run.status` 落成 `waiting_approval`：

```text
data: {"type":"diff_proposal","call_id":"call_2","doc_id":"doc_8f2c1a","base_draft_version":17,"mode":"paragraph","blocks":[...],"stats":{"added_chars":38,"removed_chars":52,"changed_blocks":1,"old_lines":1,"new_lines":1}}

data: {"type":"approval_required","run_id":"3f2c...","pending":{"tool_name":"update_document","summary":"改第 7 段，+38 / −52 字","base_draft_version":17}}

data: {"type":"done","run_id":"3f2c..."}
```

---

## 2. `POST /api/agent/runs/{run_id}/decision` — 确认 / 拒绝后继续

```bash
curl -N -X POST http://127.0.0.1:8000/api/agent/runs/3f2c.../decision \
  -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"approved": true}'
```

期望响应：`run_start → tool_result(ok=true) → [artifact] → step → final → done`。
确认成功后正文才真正写库，前端随后走 `GET /api/docs/{doc_id}` 拉权威正文。

拒绝：

```bash
curl -N -X POST http://127.0.0.1:8000/api/agent/runs/3f2c.../decision \
  -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"approved": false}'
```

期望响应：`run_start → tool_result(ok=false) → step（询问方向） → final → done`，
正文**不变**，且不会自动重试同一个改法。

失败分支：

| 场景 | HTTP |
| --- | --- |
| run 不存在 / 不属于当前用户 | `404` |
| `status != waiting_approval`（已结束、运行中、重复确认） | `409` |
| `state_json` 里没有 `pending` | `409` |

```bash
# 第二次确认 → 409（幂等）
curl -s -o /dev/null -w "%{http_code}\n" -X POST \
  http://127.0.0.1:8000/api/agent/runs/3f2c.../decision \
  -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"approved": true}'
# → 409
```

---

## 3. `GET /api/agent/runs/{run_id}` — 回放轨迹

```bash
curl -s http://127.0.0.1:8000/api/agent/runs/3f2c... -H "Authorization: Bearer $TOKEN"
```

```json
{
  "run": {
    "id": "3f2c...",
    "conversation_id": "c-0001",
    "source": "docs",
    "status": "succeeded",
    "goal": "这份文档讲了什么",
    "doc_id": "doc_8f2c1a",
    "doc_title": "周会纪要",
    "draft_version": 17,
    "model": "gpt-4o-mini",
    "allow_write": false,
    "final_text": "这份文档讲的是本周周会安排…",
    "step_count": 2,
    "tool_call_count": 1,
    "tokens_used": 1873,
    "error": null,
    "pending": null,
    "created_at": "2026-11-01T10:00:00+00:00",
    "updated_at": "2026-11-01T10:00:06+00:00",
    "finished_at": "2026-11-01T10:00:06+00:00"
  },
  "steps": [
    {"id": "...", "run_id": "3f2c...", "step_no": 1, "kind": "llm",
     "summary": "我先看一下正文的段落索引。", "content": "我先看一下正文的段落索引。",
     "latency_ms": 0, "tokens": 0, "error": null, "created_at": "..."},
    {"id": "...", "run_id": "3f2c...", "step_no": 2, "kind": "tool",
     "summary": "read_document {\"mode\": \"outline\"}", "content": null,
     "latency_ms": 0, "tokens": 0, "error": null, "created_at": "..."}
  ],
  "invocations": [
    {"id": "...", "run_id": "3f2c...", "step_id": "...", "tool_call_id": "call_1",
     "tool_name": "read_document", "args": {"preview": "{\"mode\": \"outline\"}"},
     "result_summary": "9 段…", "ok": true, "error": null, "approval": "none",
     "dedupe_key": null, "latency_ms": 18, "created_at": "..."}
  ]
}
```

- `steps` 按 `step_no` 升序（时间轴顺序），`kind` 取 `llm` / `tool` / `approval`
- `invocations` 只记录**拿到结果**的调用；挂起中的那次调用也有一行（`approval` 为
  `none`，续跑后新的那次记为 `approved` / `rejected`）
- 挂起中的 run 这里能看到 `status: waiting_approval` 与 `pending`（确认卡所需字段）
- 越权（别人的 run）一律 `404`，不泄露存在性

---

## 4. `GET /api/agent/runs?conversation_id=` — 按会话列历史

```bash
curl -s "http://127.0.0.1:8000/api/agent/runs?conversation_id=c-0001&limit=20" \
  -H "Authorization: Bearer $TOKEN"
```

```json
{ "runs": [ { "id": "3f2c...", "status": "succeeded", "goal": "这份文档讲了什么", "...": "..." } ] }
```

省略 `conversation_id` 时返回当前用户最近的 run（`limit` 上限 200）。

---

## 5. `GET /api/agent/config` — 前端 chips 开关

```bash
curl -s http://127.0.0.1:8000/api/agent/config -H "Authorization: Bearer $TOKEN"
```

```json
{ "todo_chip": false, "max_steps": 8, "model": "gpt-4o-mini" }
```

---

## 附：错误帧与 HTTP 状态码

模型层失败（含 `stream_with_tools` 断流、上游 5xx、Key 无效）**不会**让连接静默断掉，
SSE 里一定有一帧 `error`，随后是 `done`：

```text
data: {"type":"error","code":"LLM_FAILED","message":"模型返回 500","retryable":true}

data: {"type":"done","run_id":"3f2c..."}
```

此时 `GET /runs/{id}` 的 `run.status` 是 `failed`、`run.error` 有原因文案。

| 错误码 | 含义 | 可重试 |
| --- | --- | --- |
| `LLM_FAILED` | 模型调用失败（网络 / 5xx / Key） | ✓ |
| `TOOL_UNSUPPORTED` | 该模型不支持 tools（会自动降级一次） | ✗ |
| `TOOL_TIMEOUT` / `TOOL_FAILED` | 工具执行失败 | ✓ |
| `MAX_STEPS` / `TOKEN_BUDGET` | 预算耗尽，已强制收尾（`final.status=truncated`） | ✗ |
| `REPEAT_BLOCKED` | 同工具同参数反复调用被拦截 | ✗ |
| `APPROVAL_EXPIRED` | 提案已过期（文档在别处被改过） | ✗ |
| `RUN_NOT_FOUND` / `RUN_STATE_CONFLICT` | 404 / 409 的 SSE 侧对应码 | ✗ |

HTTP 侧：`404` 不存在或越权，`409` 状态冲突，`422` 请求体非法，`400` 无可用模型。

---

## 附：轨迹语义（真实模型冒烟后补充）

这一节是跑通真实 provider 之后补的，前端（批次 4）渲染轨迹前务必看。

### `step_no` 跨请求连续

`agent_steps.step_no` 由记录器在**首次写入时**从库里已有的最大值接续，
因此「挂起 → 确认 → 续跑」之后序号是接着往上走的，不会从 1 重数。
SSE 帧里的 `step_no`（来自 `AgentState.step_no`）与落库值同源，可用于对齐。

### `step` 帧只在模型有文本输出时出现

`step` 事件代表「一轮 LLM 的**文本**产出」。如果模型这一轮直接发
`tool_calls` 而没说话，就不会有 `step` 帧。所以：

- **不要用 `step` 帧的数量去数轮次**，一轮工具调用可能完全没有 `step`；
- 需要轮次时用 `tool_call.step_no`。

真实冒烟里两种形态都出现过：

```
run_start -> tool_call -> tool_result -> step -> final -> done      # 模型直接调工具
run_start -> step -> tool_call -> tool_result -> step -> tool_call
          -> tool_result -> diff_proposal -> approval_required -> done  # 模型先说再做
```

### 一次写入会产生两条 `tool_invocations`

写工具是「先出提案、再落库」，两次都会真的调一次 `invoke`，因此：

| 时机 | `approval` | `ok` | 含义 |
| --- | --- | --- | --- |
| 首次调用 | `none` | `true` | 只生成了提案，**正文未变** |
| 确认后续跑 | `approved` | `true` | 真正写入 |
| 拒绝后续跑 | `rejected` | `false` | 用户拒绝，正文未变 |

所以 `agent_runs.tool_call_count` 会把提案也算进去。前端渲染轨迹时，
建议把 `approval=none` 的写工具行标成「提案」而不是「已执行」——
它的 `ok=true` 只表示提案生成成功，不表示已经改到文档。
