"""ORM 表定义。"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from zhiji.models import TaskStatus


class Base(DeclarativeBase):
    """所有 ORM 表的基类。"""


def _utcnow() -> datetime:
    return datetime.now(UTC)


class TaskRow(Base):
    """任务表：一次抓取 / 转写 / 生成请求的执行记录。

    状态流转（由仓储层约束写入，见 repository.update_status）：
    PENDING -> RUNNING -> SUCCEEDED / FAILED / CANCELLED
    """

    __tablename__ = "tasks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    #: 数据归属用户；None 表示本机默认作用域（未开启账号鉴权时的历史数据）
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None
    )
    type: Mapped[str] = mapped_column(String(64), index=True)
    platform: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    status: Mapped[str] = mapped_column(String(16), index=True, default=TaskStatus.PENDING.value)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    progress: Mapped[int] = mapped_column(Integer, default=0)
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    result_json: Mapped[str | None] = mapped_column(Text, default=None)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    #: 到期时间；None 表示立即可执行。提醒、批量文档与批量媒体靠它延后执行。
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    #: 父任务 id：批量处理时子任务指向批次主任务，便于聚合整体进度。
    parent_id: Mapped[str | None] = mapped_column(String(36), default=None, index=True)
    #: 幂等键：同一个键只会存在一个任务，用于跨工作区重复触发去重。
    dedupe_key: Mapped[str | None] = mapped_column(String(120), default=None)

    __table_args__ = (
        # 任务认领的热路径：按状态过滤后按到期时间排序。
        Index("ix_tasks_status_scheduled_at", "status", "scheduled_at"),
        # 幂等入队。唯一索引不把 NULL 视为重复值，未指定幂等键的任务不受限制。
        Index("ux_tasks_dedupe_key", "dedupe_key", unique=True),
    )

    def __repr__(self) -> str:
        return f"<TaskRow id={self.id!r} type={self.type!r} status={self.status!r}>"


class UserRow(Base):
    """用户表：密码只存 bcrypt 哈希，任何地方都不保存明文。

    用户名统一小写后入库，保证大小写不敏感的唯一性。
    """

    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    display_name: Mapped[str | None] = mapped_column(String(120), default=None)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

    def __repr__(self) -> str:
        return f"<UserRow id={self.id!r} username={self.username!r} active={self.is_active!r}>"


class ConversationRow(Base):
    """会话主表：字段与 zhiji.chat.Conversation 一一对应。"""

    __tablename__ = "conversations"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    #: 数据归属用户；None 表示本机默认作用域（未开启账号鉴权时的历史数据）
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None
    )
    title: Mapped[str] = mapped_column(String(200), default="新对话")
    model_name: Mapped[str | None] = mapped_column(String(64), default=None)
    platform: Mapped[str | None] = mapped_column(String(32), default=None)
    source_url: Mapped[str | None] = mapped_column(Text, default=None)
    note_content: Mapped[str | None] = mapped_column(Text, default=None)
    note_path: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, index=True
    )
    messages: Mapped[list[ConversationMessageRow]] = relationship(
        back_populates="conversation",
        cascade="all, delete-orphan",
        order_by="ConversationMessageRow.id",
        lazy="selectin",
    )

    def __repr__(self) -> str:
        return f"<ConversationRow id={self.id!r} title={self.title!r}>"


class ConversationMessageRow(Base):
    """会话消息表：每次 append 只插入一行，天然并发安全，不会互相覆盖。"""

    __tablename__ = "conversation_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(16))
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    conversation: Mapped[ConversationRow] = relationship(back_populates="messages")

    def __repr__(self) -> str:
        return f"<ConversationMessageRow id={self.id!r} role={self.role!r}>"


#: app_settings 是单行表，固定使用这一行的主键。
SETTINGS_ROW_ID = 1


class ModelConfigRow(Base):
    """模型配置表：字段与 zhiji.models.LLMModelConfig 一一对应。"""

    __tablename__ = "model_configs"

    name: Mapped[str] = mapped_column(String(120), primary_key=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    base_url: Mapped[str] = mapped_column(String(500), default="")
    api_key: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[str] = mapped_column(String(120), default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

    def __repr__(self) -> str:
        return f"<ModelConfigRow name={self.name!r}>"


#: 凭据状态：active = 有可用密文（未检测或检测正常）；expired = 检测确认已失效；
#: error = 检测异常（网络/接口问题，不等于凭据失效）；unset = 未设置或已清空。
CREDENTIAL_ACTIVE = "active"
CREDENTIAL_UNSET = "unset"
CREDENTIAL_EXPIRED = "expired"
CREDENTIAL_ERROR = "error"


class LLMCredentialRow(Base):
    """LLM API Key 密文表：明文只在写入瞬间存在，读取时才解密。

    唯一键是 ``(user_id, name)``；SQLite 下 ``NULL`` 不参与唯一约束比较，
    因此本机作用域（``user_id IS NULL``）的去重由仓储层保证。
    """

    __tablename__ = "llm_credentials"
    __table_args__ = (UniqueConstraint("user_id", "name", name="uq_llm_credential_user_name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    #: 凭据归属用户；None 表示本机默认作用域（与全局模型配置对应）
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None
    )
    name: Mapped[str] = mapped_column(String(120), index=True)
    #: ``v1.<nonce>.<ciphertext>`` 形式的密文，绝不含明文
    key_cipher: Mapped[str] = mapped_column(Text, default="")
    #: 不可逆尾号提示，供界面显示（如 ``sk-1****7890``）
    key_hint: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(16), default=CREDENTIAL_ACTIVE)
    #: 最近一次健康检查时间与失败摘要（阶段 4.4）；摘要不含任何 Key / Cookie 片段
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    last_error: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

    def __repr__(self) -> str:
        return f"<LLMCredentialRow name={self.name!r} status={self.status!r}>"


class PlatformCredentialRow(Base):
    """平台登录态（Cookie + UA）密文表（阶段 4.3）。

    整份登录态字典（cookie / user_agent / saved_at / verified）序列化成 JSON 后
    整体加密，库里只有 ``v1.<nonce>.<ciphertext>`` 密文与零泄露的提示
    （形如 ``6 项``，只报 Cookie 字段个数，不含任何值）。

    唯一键是 ``(user_id, platform)``；``user_id IS NULL`` 表示本机作用域，
    与全局配置一一对应。SQLite 下 ``NULL`` 不参与唯一约束比较，本机作用域的
    去重由仓储层保证。
    """

    __tablename__ = "platform_credentials"
    __table_args__ = (
        UniqueConstraint("user_id", "platform", name="uq_platform_credential_user_platform"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    #: 凭据归属用户；None 表示本机默认作用域
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None
    )
    #: 平台标识：douyin / bilibili / zhihu / xiaohongshu
    platform: Mapped[str] = mapped_column(String(32), index=True)
    #: 整份登录态的密文，绝不含明文 Cookie
    payload_cipher: Mapped[str] = mapped_column(Text, default="")
    #: 零泄露提示（如 ``6 项``），供界面显示
    hint: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(16), default=CREDENTIAL_ACTIVE)
    #: 最近一次健康检查时间与失败摘要（阶段 4.4）；摘要不含任何 Key / Cookie 片段
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    last_error: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

    def __repr__(self) -> str:
        return f"<PlatformCredentialRow platform={self.platform!r} status={self.status!r}>"


class AppSettingsRow(Base):
    """全局设置表（单行）：字段与 zhiji.models.AppSettings 对应。"""

    __tablename__ = "app_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=SETTINGS_ROW_ID)
    output_dir: Mapped[str] = mapped_column(String(500), default="output")
    whisper_model: Mapped[str] = mapped_column(String(64), default="small")
    whisper_device: Mapped[str] = mapped_column(String(32), default="cpu")
    keep_audio: Mapped[bool] = mapped_column(Boolean, default=False)
    platforms_json: Mapped[str] = mapped_column(Text, default="{}")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

    def __repr__(self) -> str:
        return f"<AppSettingsRow id={self.id!r} output_dir={self.output_dir!r}>"


class NoteRow(Base):
    """笔记表：独立于会话的纯文本笔记，支持标签和置顶。"""

    __tablename__ = "notes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None
    )
    title: Mapped[str] = mapped_column(String(200), default="无标题")
    content: Mapped[str] = mapped_column(Text, default="")
    tags: Mapped[str] = mapped_column(String(500), default="")
    pinned: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    #: 提醒时间；None 表示不提醒。日历视图按它聚合。
    remind_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    #: 重复规则（如 daily / weekly / 自定义 RRULE 片段）；None 表示单次提醒。
    recurrence: Mapped[str | None] = mapped_column(String(32), default=None)
    #: 习惯打卡标识：同一个 key 的笔记视为同一条习惯记录。
    habit_key: Mapped[str | None] = mapped_column(String(64), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, index=True
    )

    def __repr__(self) -> str:
        return f"<NoteRow id={self.id!r} title={self.title!r}>"


class TodoRow(Base):
    """待办表：可关联笔记，支持优先级和截止日期。"""

    __tablename__ = "todos"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None
    )
    title: Mapped[str] = mapped_column(String(200))
    done: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    due_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    note_id: Mapped[str | None] = mapped_column(
        ForeignKey("notes.id", ondelete="SET NULL"), default=None, index=True
    )
    #: 提醒时间；None 表示不提醒。与 due_date 分离，截止日不等于提醒时刻。
    remind_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    #: 重复规则（如 daily / weekly / 自定义 RRULE 片段）；None 表示单次待办。
    recurrence: Mapped[str | None] = mapped_column(String(32), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

    def __repr__(self) -> str:
        return f"<TodoRow id={self.id!r} title={self.title!r} done={self.done!r}>"


class DocRow(Base):
    """文档助手主表：保存可编辑的 Markdown 文档与素材来源。"""

    __tablename__ = "documents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None
    )
    title: Mapped[str] = mapped_column(String(240), default="无标题文档")
    content: Mapped[str] = mapped_column(Text, default="")
    format: Mapped[str] = mapped_column(String(16), default="markdown")
    source_type: Mapped[str] = mapped_column(String(24), default="blank", index=True)
    source_id: Mapped[str | None] = mapped_column(String(36), default=None)
    #: 批处理批次号：同一次提交的多篇文档共用一个批次，便于聚合进度。
    batch_id: Mapped[str | None] = mapped_column(String(36), default=None, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, index=True
    )

    def __repr__(self) -> str:
        return f"<DocRow id={self.id!r} title={self.title!r}>"


class MediaItemRow(Base):
    """媒体工坊素材：原文件元数据、探测结果与受控存储路径。"""

    __tablename__ = "media_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None
    )
    title: Mapped[str] = mapped_column(String(240), default="未命名媒体")
    filename: Mapped[str] = mapped_column(String(255))
    media_type: Mapped[str] = mapped_column(String(16), index=True)
    mime_type: Mapped[str] = mapped_column(String(120), default="application/octet-stream")
    extension: Mapped[str] = mapped_column(String(16), default="")
    size: Mapped[int] = mapped_column(Integer, default=0)
    sha256: Mapped[str] = mapped_column(String(64), default="")
    duration_ms: Mapped[int | None] = mapped_column(Integer, default=None)
    width: Mapped[int | None] = mapped_column(Integer, default=None)
    height: Mapped[int | None] = mapped_column(Integer, default=None)
    video_codec: Mapped[str | None] = mapped_column(String(64), default=None)
    audio_codec: Mapped[str | None] = mapped_column(String(64), default=None)
    status: Mapped[str] = mapped_column(String(20), default="ready", index=True)
    error: Mapped[str] = mapped_column(Text, default="")
    storage_path: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, index=True
    )

    def __repr__(self) -> str:
        return f"<MediaItemRow id={self.id!r} type={self.media_type!r}>"


class MediaArtifactRow(Base):
    """媒体产物：转码、抽音轨、裁剪、字幕或封面。"""

    __tablename__ = "media_artifacts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    media_id: Mapped[str] = mapped_column(
        ForeignKey("media_items.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None
    )
    kind: Mapped[str] = mapped_column(String(24), index=True)
    filename: Mapped[str] = mapped_column(String(255))
    mime_type: Mapped[str] = mapped_column(String(120), default="application/octet-stream")
    size: Mapped[int] = mapped_column(Integer, default=0)
    storage_path: Mapped[str] = mapped_column(Text)
    task_id: Mapped[str | None] = mapped_column(
        ForeignKey("tasks.id", ondelete="SET NULL"), index=True, default=None
    )
    metadata_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    def __repr__(self) -> str:
        return f"<MediaArtifactRow id={self.id!r} kind={self.kind!r}>"


class KnowledgeLibraryRow(Base):
    """知识库资料库：按项目或主题组织资料。"""

    __tablename__ = "knowledge_libraries"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None
    )
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(Text, default="")
    color: Mapped[str] = mapped_column(String(16), default="accent")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

    def __repr__(self) -> str:
        return f"<KnowledgeLibraryRow id={self.id!r} name={self.name!r}>"


class KnowledgeDocumentRow(Base):
    """知识库资料：保留原文、规范化文本与索引状态。"""

    __tablename__ = "knowledge_documents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    library_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_libraries.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None
    )
    title: Mapped[str] = mapped_column(String(240))
    filename: Mapped[str] = mapped_column(String(255))
    mime_type: Mapped[str] = mapped_column(String(120), default="text/plain")
    size: Mapped[int] = mapped_column(Integer, default=0)
    content_text: Mapped[str] = mapped_column(Text, default="")
    content_markdown: Mapped[str] = mapped_column(Text, default="")
    tags_json: Mapped[str] = mapped_column(Text, default="[]")
    status: Mapped[str] = mapped_column(String(20), default="indexed", index=True)
    error: Mapped[str] = mapped_column(Text, default="")
    #: 回流来源：manual / note / media / doc。配合 source_id 实现自动入库的幂等。
    source_type: Mapped[str] = mapped_column(String(24), default="manual", index=True)
    #: 来源对象 id（笔记 id、视频任务 id 或文档 id）；manual 时为 None。
    source_id: Mapped[str | None] = mapped_column(String(36), default=None)
    original_file_key: Mapped[str | None] = mapped_column(String(80), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

    def __repr__(self) -> str:
        return f"<KnowledgeDocumentRow id={self.id!r} title={self.title!r}>"


class KnowledgeImportRow(Base):
    __tablename__ = "knowledge_imports"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    library_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_libraries.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None
    )
    filename: Mapped[str] = mapped_column(String(255))
    title: Mapped[str] = mapped_column(String(240), default="")
    mime_type: Mapped[str] = mapped_column(String(120), default="text/plain")
    size: Mapped[int] = mapped_column(Integer, default=0)
    content_text: Mapped[str] = mapped_column(Text, default="")
    content_markdown: Mapped[str] = mapped_column(Text, default="")
    tags_json: Mapped[str] = mapped_column(Text, default="[]")
    status: Mapped[str] = mapped_column(String(20), default="parsing", index=True)
    error_code: Mapped[str] = mapped_column(String(40), default="")
    error: Mapped[str] = mapped_column(Text, default="")
    original_file_key: Mapped[str | None] = mapped_column(String(80), default=None)
    document_id: Mapped[str | None] = mapped_column(String(36), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class KnowledgeChunkRow(Base):
    """资料切片：保存检索文本、原文位置及版本化语义向量。"""

    __tablename__ = "knowledge_chunks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    document_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_documents.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None
    )
    ordinal: Mapped[int] = mapped_column(Integer, default=0)
    text: Mapped[str] = mapped_column(Text)
    embedding_json: Mapped[str] = mapped_column(Text, default="[]")
    embedding_model: Mapped[str] = mapped_column(String(160), default="")
    heading_path: Mapped[str] = mapped_column(Text, default="")
    char_count: Mapped[int] = mapped_column(Integer, default=0)
    start_offset: Mapped[int] = mapped_column(Integer, default=0)
    end_offset: Mapped[int] = mapped_column(Integer, default=0)
    page_numbers_json: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    def __repr__(self) -> str:
        return f"<KnowledgeChunkRow id={self.id!r} document_id={self.document_id!r}>"


class KnowledgePostingRow(Base):
    """BM25 倒排索引中的一个切片词项。"""

    __tablename__ = "knowledge_postings"
    __table_args__ = (UniqueConstraint("chunk_id", "term", name="uq_knowledge_posting"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chunk_id: Mapped[int] = mapped_column(
        ForeignKey("knowledge_chunks.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[str | None] = mapped_column(String(36), index=True, default=None)
    term: Mapped[str] = mapped_column(String(80), index=True)
    frequency: Mapped[int] = mapped_column(Integer, default=1)
    token_count: Mapped[int] = mapped_column(Integer, default=0)


class KnowledgeIndexBuildRow(Base):
    """Persisted vector-index rebuild progress."""

    __tablename__ = "knowledge_index_builds"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str | None] = mapped_column(String(36), index=True, default=None)
    library_id: Mapped[str | None] = mapped_column(String(36), index=True, default=None)
    document_ids_json: Mapped[str] = mapped_column(Text, default='[]')
    model_id: Mapped[str] = mapped_column(String(160))
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    total: Mapped[int] = mapped_column(Integer, default=0)
    completed: Mapped[int] = mapped_column(Integer, default=0)
    max_chunk_id: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class KnowledgeStagedEmbeddingRow(Base):
    """Staged vectors do not affect searches until the build commits."""

    __tablename__ = "knowledge_staged_embeddings"

    chunk_id: Mapped[int] = mapped_column(
        ForeignKey("knowledge_chunks.id", ondelete="CASCADE"), primary_key=True
    )
    build_id: Mapped[str] = mapped_column(String(36), index=True)
    model_id: Mapped[str] = mapped_column(String(160))
    embedding_json: Mapped[str] = mapped_column(Text)


class AgentRunRow(Base):
    """一次 agent 运行。M2 全局入口复用同一张表，只多一个 source 字段区分入口。

    字段定义见 ``docs/DESIGN_DOCS_AGENT.md`` §4。三条设计要点：

    - ``state_json`` 存整个 ``AgentState.model_dump(mode="json")``，是「挂起-确认-
      续跑」的唯一依据；必须包含完整 ``messages``（含 assistant ``tool_calls``），
      否则续跑时模型看不到自己上一步要调什么工具；
    - ``source`` 区分入口（``docs`` / ``global``），M2 全局入口复用本表的关键；
    - ``doc_id`` 可空，M2 全局入口没有绑定文档。
    """

    __tablename__ = "agent_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None
    )
    #: 会话 id：M1 由前端生成一个 panel 级 uuid，M2 复用全局会话 id
    conversation_id: Mapped[str | None] = mapped_column(String(36), index=True, default=None)
    #: 入口来源：docs（M1）/ global（M2）。M2 全局入口复用本表的关键
    source: Mapped[str] = mapped_column(String(24), default="docs", index=True)
    #: running / waiting_approval / succeeded / failed / cancelled / interrupted
    status: Mapped[str] = mapped_column(String(20), index=True, default="running")
    #: 用户原始输入
    goal: Mapped[str] = mapped_column(Text, default="")
    #: 绑定文档上下文（M2 全局入口为 None）
    doc_id: Mapped[str | None] = mapped_column(String(36), index=True, default=None)
    doc_title: Mapped[str] = mapped_column(String(240), default="")
    draft_version: Mapped[int] = mapped_column(Integer, default=0)
    model: Mapped[str | None] = mapped_column(String(80), default=None)
    allow_write: Mapped[bool] = mapped_column(Boolean, default=True)
    #: AgentState 全量 JSON。「挂起-确认-续跑」与 M2 断点恢复的唯一依据
    state_json: Mapped[str] = mapped_column(Text, default="{}")
    final_text: Mapped[str | None] = mapped_column(Text, default=None)
    step_count: Mapped[int] = mapped_column(Integer, default=0)
    tool_call_count: Mapped[int] = mapped_column(Integer, default=0)
    tokens_used: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)

    __table_args__ = (Index("ix_agent_runs_user_created", "user_id", "created_at"),)

    def __repr__(self) -> str:
        return f"<AgentRunRow id={self.id!r} status={self.status!r} source={self.source!r}>"


class AgentStepRow(Base):
    """决策环的一步：一次 LLM 调用 / 一次工具调用 / 一次审批。构成可回放时间轴。"""

    __tablename__ = "agent_steps"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        ForeignKey("agent_runs.id", ondelete="CASCADE"), index=True
    )
    step_no: Mapped[int] = mapped_column(Integer, default=0)
    #: llm / tool / approval
    kind: Mapped[str] = mapped_column(String(16), default="llm")
    #: 摘要，不是全文
    summary: Mapped[str] = mapped_column(Text, default="")
    #: LLM 文本输出
    content: Mapped[str | None] = mapped_column(Text, default=None)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    tokens: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    __table_args__ = (Index("ix_agent_steps_run_step", "run_id", "step_no"),)

    def __repr__(self) -> str:
        return f"<AgentStepRow run={self.run_id!r} no={self.step_no!r} kind={self.kind!r}>"


class ToolInvocationRow(Base):
    """一次工具调用明细：参数、结果摘要、审批结果、幂等键。用于成本核算与复现。"""

    __tablename__ = "tool_invocations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        ForeignKey("agent_runs.id", ondelete="CASCADE"), index=True
    )
    step_id: Mapped[str | None] = mapped_column(String(36), index=True, default=None)
    tool_call_id: Mapped[str] = mapped_column(String(64), default="")
    tool_name: Mapped[str] = mapped_column(String(64), index=True)
    args_json: Mapped[str] = mapped_column(Text, default="{}")
    result_summary: Mapped[str] = mapped_column(Text, default="")
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    #: none / approved / rejected / auto（同 run 内同参数第二次起自动放行）
    approval: Mapped[str] = mapped_column(String(16), default="none")
    dedupe_key: Mapped[str | None] = mapped_column(String(120), default=None)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    __table_args__ = (Index("ix_tool_invocations_run_tool", "run_id", "tool_name"),)

    def __repr__(self) -> str:
        return f"<ToolInvocationRow run={self.run_id!r} tool={self.tool_name!r}>"
