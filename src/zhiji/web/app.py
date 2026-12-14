"""FastAPI 本地配置服务。"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import re
import threading
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from zhiji.auth import SESSION_COOKIE_NAME, AuthService
from zhiji.chat import (
    DEFAULT_TITLE,
    JSON_BACKEND,
    ChatNotFoundError,
    ChatStore,
    Conversation,
    build_chat_messages,
    extract_supported_links,
    resolve_database,
)
from zhiji.config import ConfigManager, mask_api_key
from zhiji.errors import (
    AuthError,
    ConfigError,
    DuplicateUserError,
    GenerationCancelledError,
    InputUnsupportedError,
    LLMError,
    TaskNotFoundError,
    TaskTransitionError,
    ZhijiError,
    error_response,
)
from zhiji.health import (
    HEALTH_UNCONFIGURED,
    PLATFORM_META,
    PLATFORM_PROBE_SOURCES,
    SOURCE_LOCAL,
    SOURCE_REMOTE,
    CheckResult,
    check_llm,
    check_platform,
    now_iso,
    summarize,
)
from zhiji.llm.client import LLMClient
from zhiji.media_service import MediaJobService, MediaStorage
from zhiji.models import LLMModelConfig, TaskStatus
from zhiji.platforms.cookies import profile_repository, set_profile_database
from zhiji.reminders import ReminderService
from zhiji.storage import TaskRepository
from zhiji.storage.knowledge_repository import KnowledgeRepository
from zhiji.storage.scope import ANY_USER, UserScope
from zhiji.storage.tables import TaskRow, UserRow
from zhiji.tasks import TaskContext, TaskWorker, get_worker
from zhiji.web.agent_api import create_agent_router
from zhiji.web.docs_api import create_docs_router
from zhiji.web.knowledge_api import create_knowledge_router
from zhiji.web.media_api import create_media_router
from zhiji.web.notes_api import create_notes_router

STATIC_DIR = Path(__file__).resolve().parent / "static"
CONFIG_HTML = STATIC_DIR / "config.html"
# Vue 3 前端产物目录（frontend/dist），由 `npm run build` 生成
FRONTEND_DIST = Path(__file__).resolve().parents[3] / "frontend" / "dist"

# 异步生成器轮询队列超时的哨兵值（区别于队列里的 None 结束标记）
_QUEUE_EMPTY = object()
NOTE_TASK_TYPE = "note.generate"

#: 账号鉴权开关；默认关闭以保持本机零配置可直接使用。
REQUIRE_AUTH_ENV = "ZHIJI_REQUIRE_AUTH"

#: 账号鉴权模式下无需登录即可访问的接口（状态 / 注册 / 登录 / 登出 / 健康检查）。
PUBLIC_API_PATHS = frozenset(
    {
        "/api/health",
        "/api/auth/status",
        "/api/auth/register",
        "/api/auth/login",
        "/api/auth/logout",
    }
)


def _env_flag(name: str) -> bool:
    """读取布尔型环境变量：1 / true / yes / on 视为开启。"""

    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _queue_get(q: queue.Queue, timeout: float):
    """带超时地取队列；超时返回哨兵，便于 async 生成器之间穿插断连检查。"""

    try:
        return q.get(timeout=timeout)
    except queue.Empty:
        return _QUEUE_EMPTY


class CreateConversationRequest(BaseModel):
    title: str | None = None
    model_name: str | None = None


class UpdateConversationRequest(BaseModel):
    title: str | None = None
    model_name: str | None = None


class ChatRequest(BaseModel):
    conversation_id: str
    message: str = Field(min_length=1)
    model_name: str | None = None


class SubmitTaskRequest(BaseModel):
    type: str = Field(min_length=1)
    platform: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    priority: int = 0


class CredentialCheckRequest(BaseModel):
    """手动触发一次凭据健康检查的请求体。"""

    kind: str = Field(min_length=1, description="platform 或 llm")
    name: str = Field(min_length=1)


class GenerateNoteRequest(BaseModel):
    url: str = Field(min_length=1)
    model: str | None = None
    conversation_id: str | None = None


class RegisterRequest(BaseModel):
    username: str = Field(min_length=1)
    password: str = Field(min_length=1)
    display_name: str | None = None


class LoginRequest(BaseModel):
    username: str = Field(min_length=1)
    password: str = Field(min_length=1)


def _user_public(user: UserRow) -> dict:
    return {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "is_active": user.is_active,
        "created_at": user.created_at.isoformat() if user.created_at else None,
    }


def _session_token(request: Request) -> str | None:
    """从 Cookie 或 ``Authorization: Bearer`` 取会话令牌。"""

    cookie = request.cookies.get(SESSION_COOKIE_NAME)
    if cookie:
        return cookie
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[len("bearer ") :].strip() or None
    return None


def _access_token(request: Request) -> str | None:
    """从 Bearer 头、``?token=`` 或 ``zhiji_token`` Cookie 取旧版访问令牌。"""

    header = request.headers.get("authorization", "").strip()
    if header.lower().startswith("bearer "):
        bearer = header[len("bearer ") :].strip()
    else:
        bearer = ""
    return (
        bearer
        or request.query_params.get("token")
        or request.cookies.get("zhiji_token")
    )


def _conv_summary(conversation: Conversation) -> dict:
    return {
        "id": conversation.id,
        "title": conversation.title,
        "model_name": conversation.model_name,
        "platform": conversation.platform,
        "has_note": bool(conversation.note_content),
        "message_count": len(conversation.messages),
        "updated_at": conversation.updated_at.isoformat(),
    }


def _conv_public(conversation: Conversation) -> dict:
    data = conversation.model_dump(mode="json")
    data["message_count"] = len(conversation.messages)
    return data


def _task_public(row: TaskRow) -> dict:
    def _iso(value: Any) -> str | None:
        return value.isoformat() if value is not None else None

    return {
        "id": row.id,
        "type": row.type,
        "platform": row.platform,
        "status": row.status,
        "priority": row.priority,
        "progress": row.progress,
        "payload": json.loads(row.payload_json or "{}"),
        "result": json.loads(row.result_json) if row.result_json else None,
        "error": row.error,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
        "started_at": _iso(row.started_at),
        "finished_at": _iso(row.finished_at),
    }


def _load_task(
    worker: TaskWorker, task_id: str, *, user_id: UserScope = ANY_USER
) -> TaskRow:
    with worker.database.session_scope() as session:
        row = TaskRepository(session).find(task_id, user_id=user_id)
    if row is None:
        raise HTTPException(
            status_code=404,
            detail=error_response(TaskNotFoundError(f"任务不存在: {task_id}")),
        )
    return row


def _http_error(status_code: int, exc: ZhijiError) -> HTTPException:
    return HTTPException(status_code=status_code, detail=error_response(exc))


def _get_or_404(
    store: ChatStore, conversation_id: str, *, user_id: UserScope = ANY_USER
) -> Conversation:
    try:
        return store.get(conversation_id, user_id=user_id)
    except ChatNotFoundError as exc:
        raise HTTPException(status_code=404, detail=error_response(exc)) from exc


def _resolve_model(config: ConfigManager, model_name: str | None):
    model = None
    if model_name:
        model = config.get_model(model_name)
        if model is None or not model.enabled:
            model = config.get().default_model()
    else:
        model = config.get().default_model()
    if model is None:
        raise LLMError("还没有可用模型", hint="请先到设置中添加一个模型")
    return model


def _sse(data: dict) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


def _strip_frontmatter(markdown: str) -> str:
    """去掉 Markdown 文件顶部的 YAML frontmatter，用于页面展示和对话上下文。"""
    text = markdown.lstrip()
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            return text[end + 4:].lstrip("\n")
    return markdown


def create_app(
    config_manager: ConfigManager | None = None,
    data_dir: str | Path | None = None,
    token: str | None = None,
    worker: TaskWorker | None = None,
    secret_key: str | None = None,
    require_auth: bool | None = None,
) -> FastAPI:
    config = config_manager or ConfigManager()
    store = ChatStore(data_dir)
    # 认证始终落在数据库：会话后端走同一库；JSON 回退时单独解析一个库。
    auth_database = store.database or resolve_database(data_dir)
    auth = AuthService(auth_database, secret=secret_key)
    # 平台登录态（Cookie）与账号、配置同库：密文落在这里，明文文件不再是权威存储。
    set_profile_database(auth_database)
    media_storage = MediaStorage(store.data_dir / "media")
    media_service = MediaJobService(auth_database, media_storage, config)
    reminder_service = ReminderService(auth_database)
    # 显式工作区必须使用独立 worker，避免任务写入进程级默认数据库。
    task_worker = worker or (
        TaskWorker(database=auth_database) if data_dir is not None else None
    )
    # 账号鉴权开关：显式参数优先，其次读取环境变量，默认关闭。
    require_auth = _env_flag(REQUIRE_AUTH_ENV) if require_auth is None else bool(require_auth)
    if require_auth and store.backend_name == JSON_BACKEND:
        raise ZhijiError(
            "账号鉴权模式不支持 JSON 会话后端",
            hint="请改用数据库后端（去掉 ZHIJI_CHAT_BACKEND=json），或关闭鉴权。",
        )

    def _current_user(request: Request) -> UserRow | None:
        """解析当前登录用户；没有会话、验签失败或用户被禁用都返回 None。"""

        token_value = _session_token(request)
        if not token_value:
            return None
        user_id = auth.read_session(token_value)
        if user_id is None:
            return None
        return auth.get_user(user_id)

    def _scope_user(request: Request) -> str | None:
        """当前请求的数据作用域：开启账号鉴权时返回用户 id，否则为本机默认作用域。"""

        if not require_auth:
            return None
        user = _current_user(request)
        return user.id if user else None

    def _generate_note_result(
        *,
        url: str,
        model_name: str | None,
        conversation_id: str | None,
        user_id: str | None = None,
        on_delta: Callable[[str], None] | None,
        on_progress: Callable[[str, str, str], None] | None,
        cancel_callback: Callable[[], bool] | None,
    ) -> dict[str, Any]:
        """执行一次笔记流水线，返回前端与任务表共用的结果结构。"""

        from zhiji.pipeline import NotePipeline

        receipt = NotePipeline(config).run(
            url,
            model_name=model_name,
            stream_callback=on_delta,
            progress_callback=on_progress,
            cancel_callback=cancel_callback,
        )
        markdown = receipt.note_path.read_text(encoding="utf-8")
        note_body = _strip_frontmatter(markdown)
        if conversation_id:
            _get_or_404(store, conversation_id, user_id=user_id)
            conversation = store.attach_note(
                conversation_id,
                user_id=user_id,
                platform=receipt.platform,
                source_url=url,
                note_content=note_body,
                note_path=str(receipt.note_path),
                title=receipt.title,
            )
        else:
            conversation = store.create(
                title=(receipt.title or DEFAULT_TITLE)[:60], user_id=user_id
            )
            conversation = store.attach_note(
                conversation.id,
                user_id=user_id,
                platform=receipt.platform,
                source_url=url,
                note_content=note_body,
                note_path=str(receipt.note_path),
            )
        return {
            "done": True,
            "note": {
                "title": receipt.title,
                "path": str(receipt.note_path),
                "markdown": note_body,
                "transcript_path": (
                    str(receipt.transcript_path) if receipt.transcript_path else None
                ),
                "platform": receipt.platform,
                "source_url": url,
            },
            "conversation": _conv_public(conversation),
            "warnings": receipt.warnings,
        }

    def _note_progress(context: TaskContext, stage: str, message: str, status: str) -> None:
        """把流水线阶段映射为任务进度，并向前端转发阶段事件。"""

        start_progress = {
            "parse": 5,
            "fetch": 20,
            "transcribe": 45,
            "generate": 70,
            "save": 95,
        }
        done_progress = {
            "parse": 15,
            "fetch": 40,
            "transcribe": 65,
            "generate": 90,
            "save": 100,
        }
        progress = done_progress.get(stage, 99) if status == "ok" else start_progress.get(stage, 1)
        context.report(progress)
        context.emit({"stage": stage, "status": status, "message": message})

    def _note_handler(context: TaskContext) -> dict[str, Any]:
        """``note.generate`` 任务处理器：页面断开也继续执行到终态。"""

        url = str(context.payload.get("url") or "").strip()
        if not url:
            raise ValueError("URL 不能为空")
        model_name = context.payload.get("model") or context.payload.get("model_name")
        conversation_id = context.payload.get("conversation_id")

        def on_progress(stage: str, message: str, status: str = "start") -> None:
            _note_progress(context, stage, message, status)

        def on_delta(chunk: str) -> None:
            context.emit({"delta": chunk})

        return _generate_note_result(
            url=url,
            model_name=str(model_name) if model_name else None,
            conversation_id=str(conversation_id) if conversation_id else None,
            user_id=context.user_id,
            on_delta=on_delta,
            on_progress=on_progress,
            cancel_callback=context.is_cancelled,
        )

    def _install_note_handler(active: TaskWorker) -> None:
        """安装默认笔记处理器，同时允许测试或扩展方覆盖它。"""

        if NOTE_TASK_TYPE not in active.handlers:
            active.handlers[NOTE_TASK_TYPE] = _note_handler

    def _resolve_worker() -> TaskWorker:
        nonlocal task_worker
        if task_worker is None:
            task_worker = get_worker()
        _install_note_handler(task_worker)
        media_service.install(task_worker)
        reminder_service.install(task_worker)
        return task_worker

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        with auth_database.session_scope() as session:
            KnowledgeRepository(session).fail_interrupted_embedding_builds()
        active = _resolve_worker()
        active.start()
        try:
            yield
        finally:
            active.stop()

    app = FastAPI(
        title="知记本地配置", version="0.1.0", docs_url="/docs", lifespan=lifespan
    )
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    if (FRONTEND_DIST / "index.html").exists():
        app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="assets")

    # 只有启用「旧版访问令牌」或「账号鉴权」时才挂中间件，本机零配置保持原有开放行为。
    if token or require_auth:

        @app.middleware("http")
        async def auth_middleware(request: Request, call_next):
            """统一鉴权：旧版访问令牌与账号会话二选一放行受保护接口。

            - 配置了 ``token`` 时沿用旧行为：保护全部 ``/api/``（含健康检查）；
            - 开启 ``require_auth`` 时：注册 / 登录 / 登出 / 健康检查公开，
              其余 ``/api/`` 接口要求有效账号会话；
            - 两者同时开启时任一凭证有效即放行，方便本地过渡。
            """

            path = request.url.path
            if path.startswith("/api/"):
                session_ok = bool(require_auth) and _current_user(request) is not None
                if token:
                    token_ok = _access_token(request) == token
                    allowed = token_ok or session_ok
                else:
                    allowed = path in PUBLIC_API_PATHS or session_ok
                if not allowed:
                    return JSONResponse(
                        status_code=401,
                        content=error_response(
                            ZhijiError(
                                "缺少或无效的登录凭证",
                                hint="请先登录，或使用配置的访问令牌访问",
                            )
                        ),
                    )
            response = await call_next(request)
            if token and path == "/" and request.query_params.get("token") == token:
                response.set_cookie("zhiji_token", token, httponly=True, samesite="strict")
            return response

    @app.exception_handler(ZhijiError)
    async def zhiji_error_handler(request, exc: ZhijiError):
        return JSONResponse(status_code=400, content=error_response(exc))

    @app.get("/api/health")
    def health() -> dict:
        return {"ok": True, "config": str(config.path)}

    @app.get("/api/auth/status")
    def auth_status(request: Request) -> dict:
        """返回前端启动所需的最小鉴权状态，不暴露敏感信息。"""

        user = _current_user(request) if require_auth else None
        return {
            "require_auth": require_auth,
            "user": _user_public(user) if user is not None else None,
        }

    @app.get("/")
    def index() -> FileResponse:
        vue_index = FRONTEND_DIST / "index.html"
        if vue_index.exists():
            return FileResponse(vue_index)
        return FileResponse(CONFIG_HTML)

    @app.post("/api/auth/register")
    def auth_register(payload: RegisterRequest) -> dict:
        try:
            user = auth.register(
                payload.username, payload.password, display_name=payload.display_name
            )
        except (AuthError, DuplicateUserError) as exc:
            raise _http_error(400, exc) from exc
        return {"user": _user_public(user)}

    @app.post("/api/auth/login")
    def auth_login(payload: LoginRequest, response: Response) -> dict:
        try:
            user = auth.authenticate(payload.username, payload.password)
        except AuthError as exc:
            raise _http_error(401, exc) from exc
        token_value = auth.create_session(user.id)
        response.set_cookie(
            SESSION_COOKIE_NAME,
            token_value,
            max_age=auth.session_ttl,
            httponly=True,
            samesite="strict",
        )
        return {"user": _user_public(user), "token": token_value}

    @app.post("/api/auth/logout")
    def auth_logout(response: Response) -> dict:
        response.delete_cookie(SESSION_COOKIE_NAME)
        return {"ok": True}

    @app.get("/api/auth/me")
    def auth_me(request: Request) -> dict:
        user = _current_user(request)
        if user is None:
            raise _http_error(401, AuthError("未登录或会话已过期", hint="请先登录"))
        return {"user": _user_public(user)}

    @app.get("/api/models")
    def list_models() -> dict:
        statuses = _llm_status_rows(config)
        return {
            "models": [
                {
                    **_public(model),
                    "health": _health_payload(
                        configured=_llm_configured(config, model.name, statuses),
                        row=statuses.get(model.name),
                    ),
                }
                for model in config.get().models
            ]
        }

    @app.post("/api/models")
    def create_model(model: LLMModelConfig) -> dict:
        return {"model": _public(config.add_model(model))}

    @app.put("/api/models/{name}")
    def update_model(name: str, data: dict[str, Any]) -> dict:
        return {"model": _public(config.update_model(name, data))}

    @app.delete("/api/models/{name}")
    def delete_model(name: str) -> dict:
        config.delete_model(name)
        return {"ok": True}

    @app.post("/api/models/{name}/set-default")
    def set_default(name: str) -> dict:
        return {"model": _public(config.set_default_model(name))}

    @app.post("/api/models/{name}/test")
    def test_model(name: str) -> dict:
        model = config.get_model(name)
        if model is None:
            raise ConfigError(f"模型不存在: {name}")
        reply = LLMClient(model).test_connection()
        return {"ok": True, "reply": reply}

    @app.get("/api/settings")
    def get_settings() -> dict:
        return config.get().settings.model_dump(mode="json")

    @app.put("/api/settings")
    def put_settings(data: dict[str, Any]) -> dict:
        return config.update_settings(data).model_dump(mode="json")

    @app.get("/api/conversations")
    def list_conversations(request: Request) -> dict:
        scope = _scope_user(request)
        return {"conversations": [_conv_summary(c) for c in store.list(user_id=scope)]}

    @app.post("/api/conversations")
    def create_conversation(payload: CreateConversationRequest, request: Request) -> dict:
        scope = _scope_user(request)
        return {
            "conversation": _conv_public(
                store.create(payload.title or DEFAULT_TITLE, payload.model_name, user_id=scope)
            )
        }

    @app.get("/api/conversations/{conversation_id}")
    def get_conversation(conversation_id: str, request: Request) -> dict:
        scope = _scope_user(request)
        return {
            "conversation": _conv_public(
                _get_or_404(store, conversation_id, user_id=scope)
            )
        }

    @app.patch("/api/conversations/{conversation_id}")
    def update_conversation(
        conversation_id: str, payload: UpdateConversationRequest, request: Request
    ) -> dict:
        scope = _scope_user(request)
        _get_or_404(store, conversation_id, user_id=scope)
        return {
            "conversation": _conv_public(
                store.update(
                    conversation_id,
                    user_id=scope,
                    title=payload.title,
                    model_name=payload.model_name,
                )
            )
        }

    @app.delete("/api/conversations/{conversation_id}")
    def delete_conversation(conversation_id: str, request: Request) -> dict:
        scope = _scope_user(request)
        _get_or_404(store, conversation_id, user_id=scope)
        store.delete(conversation_id, user_id=scope)
        return {"ok": True}

    @app.get("/api/conversations/{conversation_id}/export")
    def export_conversation(conversation_id: str, request: Request) -> dict:
        conversation = _get_or_404(store, conversation_id, user_id=_scope_user(request))
        lines = [f"# {conversation.title}\n"]
        for msg in conversation.messages:
            role = "**我**" if msg.role == "user" else "**知记**"
            lines.append(f"## {role}\n")
            lines.append(f"{msg.content}\n")
        return {"markdown": "\n".join(lines)}

    @app.post("/api/note/save")
    def save_note(payload: dict, request: Request) -> dict:
        content = payload.get("content", "")
        path_str = payload.get("path")
        conversation_id = payload.get("conversation_id")
        scope = _scope_user(request)
        conversation = (
            _get_or_404(store, conversation_id, user_id=scope)
            if conversation_id
            else None
        )
        output_root = config.resolve_output_dir().resolve()
        if path_str:
            # 覆盖已有笔记文件（“设为当前笔记”场景），仅允许写入输出目录内
            path = Path(path_str).resolve()
            if path.suffix.lower() != ".md":
                raise HTTPException(status_code=400, detail="仅支持 Markdown 文件")
            if not path.is_relative_to(output_root):
                raise HTTPException(status_code=400, detail="只能覆盖输出目录内的笔记文件")
            if scope is not None:
                user_notes_dir = (output_root / "notes" / str(scope)).resolve()
                owned_path = (
                    Path(conversation.note_path).resolve()
                    if conversation is not None and conversation.note_path
                    else None
                )
                if not path.is_relative_to(user_notes_dir) and path != owned_path:
                    raise HTTPException(status_code=404, detail="笔记文件不存在")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        else:
            title = payload.get("title", "未命名笔记")
            safe_title = re.sub(r'[\\/:*?"<>|]', "_", title)[:80]
            notes_dir = output_root / "notes"
            if scope is not None:
                notes_dir = notes_dir / str(scope)
            notes_dir.mkdir(parents=True, exist_ok=True)
            path = notes_dir / f"{safe_title}.md"
            path.write_text(content, encoding="utf-8")
        if conversation_id:
            store.attach_note(
                conversation_id,
                user_id=scope,
                note_content=_strip_frontmatter(content),
                note_path=str(path),
            )
        return {"ok": True, "path": str(path)}

    @app.post("/api/note/generate")
    def generate_note(payload: GenerateNoteRequest, request: Request) -> dict:
        scope = _scope_user(request)
        url = payload.url.strip()
        if not url:
            raise HTTPException(status_code=400, detail="URL 不能为空")
        if payload.conversation_id:
            _get_or_404(store, payload.conversation_id, user_id=scope)
        task_payload: dict[str, Any] = {"url": url}
        if payload.model:
            task_payload["model"] = payload.model
        if payload.conversation_id:
            task_payload["conversation_id"] = payload.conversation_id
        active = _resolve_worker()
        # 生成接口必须使用当前应用配置的处理器；低层任务 API 仍允许外部覆盖。
        active.handlers[NOTE_TASK_TYPE] = _note_handler
        task_id = active.submit(
            task_type=NOTE_TASK_TYPE, payload=task_payload, user_id=scope
        )
        return {"task": _task_public(_load_task(active, task_id, user_id=scope))}

    @app.post("/api/note/generate/stream")
    def generate_note_stream(payload: dict, request: Request) -> StreamingResponse:
        scope = _scope_user(request)
        url = (payload.get("url") or "").strip()
        model_name = payload.get("model")
        conversation_id = payload.get("conversation_id")
        if conversation_id:
            _get_or_404(store, str(conversation_id), user_id=scope)
        if not url:
            raise HTTPException(status_code=400, detail="URL 不能为空")

        async def event_source():
            events: queue.Queue = queue.Queue()
            cancelled = threading.Event()
            loop = asyncio.get_running_loop()

            def on_delta(chunk: str) -> None:
                events.put({"delta": chunk})

            def on_progress(stage: str, message: str, status: str = "start") -> None:
                events.put({"stage": stage, "status": status, "message": message})

            def work() -> None:
                try:
                    events.put(
                        _generate_note_result(
                            url=url,
                            model_name=model_name,
                            conversation_id=conversation_id,
                            user_id=scope,
                            on_delta=on_delta,
                            on_progress=on_progress,
                            cancel_callback=cancelled.is_set,
                        )
                    )
                except GenerationCancelledError:
                    # 客户端已断连，生成的中间态无需回传
                    pass
                except Exception as exc:  # noqa: BLE001
                    events.put({"error": error_response(exc)["error"]})
                finally:
                    events.put(None)

            threading.Thread(target=work, daemon=True).start()
            try:
                while True:
                    if await request.is_disconnected():
                        cancelled.set()
                        break
                    item = await loop.run_in_executor(None, _queue_get, events, 0.5)
                    if item is _QUEUE_EMPTY:
                        continue
                    if item is None:
                        break
                    yield _sse(item)
            finally:
                # 生成器被提前关闭（客户端断开）时，通知后台线程尽早停止
                cancelled.set()

        return StreamingResponse(
            event_source(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/platforms")
    def list_platforms() -> dict:
        from zhiji.platforms.bilibili_cookies import load_profile as load_bilibili_profile
        from zhiji.platforms.douyin_cookies import load_profile as load_douyin_profile
        from zhiji.platforms.xiaohongshu_cookies import load_profile as load_xiaohongshu_profile
        from zhiji.platforms.zhihu_cookies import load_profile as load_zhihu_profile

        enabled = config.get().settings.platforms
        statuses = _platform_status_rows()
        profiles = {
            "douyin": load_douyin_profile(),
            "bilibili": load_bilibili_profile(),
            "zhihu": load_zhihu_profile(),
            "xiaohongshu": load_xiaohongshu_profile(),
        }

        def card(
            key: str,
            name: str,
            desc: str,
            placeholder: str,
            is_enabled: bool,
        ) -> dict[str, Any]:
            """一张平台卡片：开关、登录态是否已配置、最近一次健康检查结果。"""

            configured = bool(profiles[key])
            return {
                "key": key,
                "name": name,
                "desc": desc,
                "placeholder": placeholder,
                "enabled": is_enabled,
                "cookie_configured": configured,
                "health": _health_payload(configured=configured, row=statuses.get(key)),
            }

        cards = [
            card(
                "douyin",
                "抖音",
                "短视频 → 音频拦截 + 本地转写",
                "https://v.douyin.com/xxxx/ 或视频页链接",
                enabled.douyin,
            ),
            card(
                "bilibili",
                "B 站",
                "官方字幕（可选登录）/ 音频转写笔记",
                "https://www.bilibili.com/video/BV…",
                enabled.bilibili,
            ),
            card(
                "zhihu",
                "知乎",
                "文章 / 回答 → 图文笔记",
                "https://zhuanlan.zhihu.com/p/…",
                enabled.zhihu,
            ),
            card(
                "xiaohongshu",
                "小红书",
                "图文 / 视频笔记 → 正文与媒体信息",
                "https://www.xiaohongshu.com/explore/… 或 https://xhslink.com/…",
                enabled.xiaohongshu,
            ),
        ]
        return {"platforms": cards}

    @app.get("/api/credentials/health")
    def credentials_health() -> dict:
        """凭据健康一览：只读数据库，不发任何第三方请求。"""

        platform_rows = _platform_status_rows()
        configured_platforms = set(platform_rows)
        model_rows = _llm_status_rows(config)
        return {
            "platforms": [
                {
                    "key": key,
                    "name": name,
                    "configured": key in configured_platforms,
                    "probe": PLATFORM_PROBE_SOURCES.get(key, SOURCE_LOCAL),
                    "health": _health_payload(
                        configured=key in configured_platforms, row=platform_rows.get(key)
                    ),
                }
                for key, name in PLATFORM_META
            ],
            "models": [
                {
                    "name": model.name,
                    "configured": _llm_configured(config, model.name, model_rows),
                    "probe": SOURCE_REMOTE,
                    "health": _health_payload(
                        configured=_llm_configured(config, model.name, model_rows),
                        row=model_rows.get(model.name),
                    ),
                }
                for model in config.get().models
            ],
        }

    @app.post("/api/credentials/check")
    def check_credential(payload: CredentialCheckRequest) -> dict:
        """手动触发一次凭据检测：探测 + 结果写回凭据行 + 返回界面。

        不引入任何后台轮询；探测异常一律在 ``zhiji.health`` 内部兜住，
        因此这里不会因为某个平台/模型不可用而打断主流程。
        """

        kind = payload.kind.strip().lower()
        name = payload.name.strip()
        if kind == "platform":
            return _check_platform_credential(name)
        if kind == "llm":
            return _check_llm_credential(name, config=config)
        raise InputUnsupportedError(
            f"不支持的检测类型: {payload.kind}", hint="可选值：platform / llm"
        )


    @app.get("/api/cookies/douyin")
    def get_douyin_cookie() -> dict:
        from zhiji.platforms.douyin_cookies import load_profile
        profile = load_profile()
        if profile:
            return {
                "configured": True,
                "saved_at": profile.saved_at,
                "cookie_length": len(profile.cookie),
            }
        return {"configured": False}

    @app.post("/api/cookies/douyin")
    def save_douyin_cookie(payload: dict) -> dict:
        from zhiji.platforms.douyin_cookies import save_profile
        cookie = payload.get("cookie", "")
        if not cookie:
            raise HTTPException(status_code=400, detail="Cookie 不能为空")
        save_profile(cookie, payload.get("user_agent", ""))
        return {"ok": True}

    @app.delete("/api/cookies/douyin")
    def delete_douyin_cookie() -> dict:
        from zhiji.platforms.douyin_cookies import delete_profile

        delete_profile()
        return {"ok": True}

    @app.get("/api/cookies/zhihu")
    def get_zhihu_cookie() -> dict:
        from zhiji.platforms.zhihu_cookies import load_profile
        profile = load_profile()
        if profile:
            return {
                "configured": True,
                "saved_at": profile.saved_at,
                "cookie_length": len(profile.cookie),
            }
        return {"configured": False}

    @app.post("/api/cookies/zhihu")
    def save_zhihu_cookie(payload: dict) -> dict:
        from zhiji.platforms.zhihu_cookies import save_profile
        cookie = payload.get("cookie", "")
        if not cookie:
            raise HTTPException(status_code=400, detail="Cookie 不能为空")
        if "d_c0" not in cookie:
            raise HTTPException(status_code=400, detail="Cookie 需包含 d_c0 字段")
        save_profile(cookie, payload.get("user_agent", ""))
        return {"ok": True}

    @app.delete("/api/cookies/zhihu")
    def delete_zhihu_cookie() -> dict:
        from zhiji.platforms.zhihu_cookies import delete_profile

        delete_profile()
        return {"ok": True}

    @app.get("/api/cookies/bilibili")
    def get_bilibili_cookie() -> dict:
        from zhiji.platforms.bilibili_cookies import load_profile
        profile = load_profile()
        if profile:
            return {
                "configured": True,
                "saved_at": profile.saved_at,
                "cookie_length": len(profile.cookie),
            }
        return {"configured": False}

    @app.post("/api/cookies/bilibili")
    def save_bilibili_cookie(payload: dict) -> dict:
        from zhiji.platforms.bilibili_cookies import save_profile
        cookie = payload.get("cookie", "")
        if not cookie:
            raise HTTPException(status_code=400, detail="Cookie 不能为空")
        if "SESSDATA" not in cookie:
            raise HTTPException(status_code=400, detail="Cookie 需包含 SESSDATA 字段")
        save_profile(cookie, payload.get("user_agent", ""))
        return {"ok": True}

    @app.delete("/api/cookies/bilibili")
    def delete_bilibili_cookie() -> dict:
        from zhiji.platforms.bilibili_cookies import delete_profile

        delete_profile()
        return {"ok": True}

    @app.get("/api/cookies/xiaohongshu")
    def get_xiaohongshu_cookie() -> dict:
        from zhiji.platforms.xiaohongshu_cookies import load_profile
        profile = load_profile()
        if profile:
            return {
                "configured": True,
                "saved_at": profile.saved_at,
                "cookie_length": len(profile.cookie),
            }
        return {"configured": False}

    @app.post("/api/cookies/xiaohongshu")
    def save_xiaohongshu_cookie(payload: dict) -> dict:
        from zhiji.platforms.xiaohongshu_cookies import save_profile
        cookie = payload.get("cookie", "")
        if not cookie:
            raise HTTPException(status_code=400, detail="Cookie 不能为空")
        if "web_session=" not in cookie:
            raise HTTPException(status_code=400, detail="Cookie 需包含 web_session 字段")
        save_profile(cookie, payload.get("user_agent", ""))
        return {"ok": True}

    @app.delete("/api/cookies/xiaohongshu")
    def delete_xiaohongshu_cookie() -> dict:
        from zhiji.platforms.xiaohongshu_cookies import delete_profile

        delete_profile()
        return {"ok": True}

    @app.post("/api/chat")
    def chat(payload: ChatRequest, request: Request) -> dict:
        scope = _scope_user(request)
        conversation_id = payload.conversation_id
        _get_or_404(store, conversation_id, user_id=scope)
        model = _resolve_model(config, payload.model_name)
        store.update(conversation_id, user_id=scope, model_name=model.name)
        message = payload.message.strip()
        source_context = extract_supported_links(message)
        store.append_message(conversation_id, "user", message, user_id=scope)
        conversation = store.get(conversation_id, user_id=scope)
        reply = LLMClient(model).complete(build_chat_messages(conversation, source_context))
        conversation = store.append_message(
            conversation_id, "assistant", reply, user_id=scope
        )
        return {"reply": reply, "conversation": _conv_public(conversation)}

    @app.post("/api/chat/stream")
    def chat_stream(payload: ChatRequest, request: Request) -> StreamingResponse:
        scope = _scope_user(request)
        conversation_id = payload.conversation_id
        _get_or_404(store, conversation_id, user_id=scope)
        model = _resolve_model(config, payload.model_name)
        store.update(conversation_id, user_id=scope, model_name=model.name)
        message = payload.message.strip()
        source_context = extract_supported_links(message)
        store.append_message(conversation_id, "user", message, user_id=scope)
        messages = build_chat_messages(
            store.get(conversation_id, user_id=scope), source_context
        )

        async def event_source():
            events: queue.Queue = queue.Queue()
            cancelled = threading.Event()
            loop = asyncio.get_running_loop()

            def work() -> None:
                collected: list[str] = []
                try:
                    events.put({"meta": {"conversation_id": conversation_id, "model": model.name}})
                    for chunk in LLMClient(model).stream_chunks(messages):
                        if cancelled.is_set():
                            break
                        collected.append(chunk)
                        events.put({"delta": chunk})
                except ZhijiError as exc:
                    events.put({"error": error_response(exc)["error"]})
                except Exception as exc:  # noqa: BLE001
                    events.put({"error": error_response(exc)["error"]})
                finally:
                    if collected:
                        store.append_message(
                            conversation_id, "assistant", "".join(collected), user_id=scope
                        )
                    events.put({
                        "done": True,
                        "conversation": _conv_public(
                            store.get(conversation_id, user_id=scope)
                        ),
                    })
                    events.put(None)

            threading.Thread(target=work, daemon=True).start()
            try:
                while True:
                    if await request.is_disconnected():
                        cancelled.set()
                        break
                    item = await loop.run_in_executor(None, _queue_get, events, 0.5)
                    if item is _QUEUE_EMPTY:
                        continue
                    if item is None:
                        break
                    yield _sse(item)
            finally:
                cancelled.set()

        return StreamingResponse(
            event_source(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ---- 任务 API（阶段 2.3）-------------------------------------

    @app.post("/api/tasks")
    def submit_task(payload: SubmitTaskRequest, request: Request) -> dict:
        active = _resolve_worker()
        scope = _scope_user(request)
        task_id = active.submit(
            task_type=payload.type,
            platform=payload.platform,
            payload=payload.payload,
            priority=payload.priority,
            user_id=scope,
        )
        return {"task": _task_public(_load_task(active, task_id, user_id=scope))}

    @app.get("/api/tasks")
    def list_tasks(
        request: Request,
        status: str | None = None,
        platform: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict:
        active = _resolve_worker()
        status_filter: TaskStatus | None = None
        if status:
            try:
                status_filter = TaskStatus(status)
            except ValueError as exc:
                raise HTTPException(
                    status_code=400, detail=f"未知的任务状态: {status}"
                ) from exc
        with active.database.session_scope() as session:
            rows = TaskRepository(session).list(
                status=status_filter,
                platform=platform,
                limit=max(1, min(limit, 200)),
                offset=max(0, offset),
                user_id=_scope_user(request),
            )
        return {"tasks": [_task_public(row) for row in rows]}

    @app.get("/api/tasks/{task_id}")
    def get_task(task_id: str, request: Request) -> dict:
        return {
            "task": _task_public(
                _load_task(_resolve_worker(), task_id, user_id=_scope_user(request))
            )
        }

    @app.post("/api/tasks/{task_id}/cancel")
    def cancel_task(task_id: str, request: Request) -> dict:
        active = _resolve_worker()
        try:
            row = active.cancel(task_id, user_id=_scope_user(request))
        except TaskNotFoundError as exc:
            raise _http_error(404, exc) from exc
        except TaskTransitionError as exc:
            raise _http_error(409, exc) from exc
        return {"task": _task_public(row)}

    @app.get("/api/tasks/{task_id}/events")
    def task_events(task_id: str, request: Request) -> StreamingResponse:
        active = _resolve_worker()
        scope = _scope_user(request)
        _load_task(active, task_id, user_id=scope)

        async def event_source():
            channel = active.bus.subscribe(task_id)
            loop = asyncio.get_running_loop()
            last: dict | None = None
            terminal = False
            try:
                while True:
                    if await request.is_disconnected():
                        break
                    row = _load_task(active, task_id, user_id=scope)
                    snapshot = _task_public(row)
                    if snapshot != last:
                        yield _sse({"task": snapshot})
                        last = snapshot

                    while True:
                        try:
                            item = channel.get_nowait()
                        except queue.Empty:
                            break
                        yield _sse(item)

                    if TaskStatus(row.status).is_terminal():
                        terminal = True
                        break
                    item = await loop.run_in_executor(None, _queue_get, channel, 0.3)
                    if item is _QUEUE_EMPTY:
                        continue
                    yield _sse(item)
            finally:
                active.bus.unsubscribe(task_id, channel, clear_history=terminal)

        return StreamingResponse(
            event_source(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ---- 笔记与待办 API（阶段 C · 工作区② / 阶段 D 提醒与习惯）-----------
    app.include_router(
        create_notes_router(auth_database, _scope_user, reminders=reminder_service)
    )
    app.include_router(
        create_knowledge_router(
            auth_database,
            _scope_user,
            config=config,
            resolve_model=_resolve_model,
            original_files_dir=store.data_dir / "knowledge-files",
        )
    )
    app.include_router(
        create_docs_router(
            auth_database,
            _scope_user,
            config=config,
            resolve_model=_resolve_model,
            resolve_worker=_resolve_worker,
        )
    )
    app.include_router(
        create_media_router(
            auth_database,
            _scope_user,
            storage=media_storage,
            resolve_worker=_resolve_worker,
        )
    )
    # ---- Agent 面板 API（阶段 E · 工作区④ 的 chips 与 diff 确认）---------
    # 与 /api/docs/* 无前缀冲突；注册在 docs 之后，便于对照阅读改造清单。
    app.include_router(
        create_agent_router(
            auth_database,
            _scope_user,
            config=config,
            resolve_model=_resolve_model,
        )
    )
    return app


def _public(model: LLMModelConfig) -> dict:
    data = model.model_dump(mode="json")
    data["api_key"] = mask_api_key(data.get("api_key", ""))
    return data


def _platform_status_rows() -> dict[str, dict[str, Any]]:
    """一次读出所有平台凭据行的健康字段；读库异常时退化为「没有凭据行」。"""

    try:
        return profile_repository().statuses()
    except ZhijiError:
        return {}


def _llm_status_rows(config: ConfigManager) -> dict[str, dict[str, Any]]:
    """读出所有模型凭据行的健康字段；JSON 文件后端没有这一层，返回空表。"""

    credentials = config.credentials
    if credentials is None:
        return {}
    try:
        return credentials.statuses()
    except ZhijiError:
        return {}


def _llm_configured(
    config: ConfigManager, name: str, rows: Mapping[str, Any] | None = None
) -> bool:
    """模型是否已配置 Key：凭据行存在，或全局兜底的 ``LLM_API_KEY`` 非空。"""

    statuses = _llm_status_rows(config) if rows is None else rows
    if name in statuses:
        return True
    return bool(os.getenv("LLM_API_KEY", "").strip())


def _health_payload(configured: bool, row: Mapping[str, Any] | None) -> dict[str, str]:
    """把凭据行的健康字段翻译成界面状态：未配置 / 未检测 / 正常 / 已失效 / 检测异常。"""

    data = row or {}
    return summarize(
        configured=configured,
        status=str(data.get("status") or ""),
        last_checked_at=str(data.get("last_checked_at") or ""),
        last_error=str(data.get("last_error") or ""),
    )


def _check_platform_credential(platform: str) -> dict[str, Any]:
    """探测一次平台登录态并把结果写回凭据行；没有凭据行时不新建行。"""

    result = check_platform(platform)
    stored = False
    try:
        stored = profile_repository().record_check(platform, result.status, result.detail)
    except ZhijiError:
        stored = False
    return {"result": result.as_dict(), "stored": stored}


def _check_llm_credential(name: str, *, config: ConfigManager) -> dict[str, Any]:
    """探测一次模型 Key 的连通性并把结果写回凭据行；未配置 Key 时不发请求。"""

    model = config.get_model(name)
    if model is None:
        raise ConfigError(f"模型不存在: {name}")
    if _llm_configured(config, name):
        result = check_llm(name, lambda: LLMClient(model).test_connection())
    else:
        result = CheckResult(
            kind="llm",
            name=name,
            status=HEALTH_UNCONFIGURED,
            detail="未配置 Key",
            checked_at=now_iso(),
        )
    credentials = config.credentials
    stored = False
    if credentials is not None:
        try:
            stored = credentials.record_check(name, result.status, result.detail)
        except ZhijiError:
            stored = False
    return {"result": result.as_dict(), "stored": stored}
