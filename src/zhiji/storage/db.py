"""数据库引擎与会话管理。"""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event, inspect, insert, select
from sqlalchemy.exc import ArgumentError, NoSuchModuleError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from zhiji.errors import StorageError
from zhiji.knowledge import tokenize
from zhiji.storage.tables import Base, KnowledgeChunkRow, KnowledgePostingRow

#: 项目根目录。这里本地定义，避免 db <- config <- storage 的循环导入。
PROJECT_ROOT = Path(__file__).resolve().parents[3]

DEFAULT_DB_RELATIVE = Path("data") / "zhiji.db"
DATABASE_URL_ENV = "ZHIJI_DATABASE_URL"

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def lock_for_key(key: str) -> threading.RLock:
    """进程内按资源名复用可重入锁。

    SQLite 这类单写者数据库在「先读后写」的事务里容易撞上 database is locked，
    写操作外面套一把进程内锁即可避免；key 用数据库 URL，保证同一个库共锁。
    """

    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


def default_database_url() -> str:
    """返回数据库连接串：优先环境变量，否则使用项目内 data/zhiji.db。"""

    env_url = os.getenv(DATABASE_URL_ENV, "").strip()
    if env_url:
        return env_url
    path = PROJECT_ROOT / DEFAULT_DB_RELATIVE
    path.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{path.as_posix()}"


def _sqlite_on_connect(dbapi_connection: Any, _connection_record: Any) -> None:
    """SQLite 连接初始化：打开外键约束、放宽写锁等待、文件库启用 WAL。"""

    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=30000")
        database = str(getattr(dbapi_connection, "database", ""))
        if database and database != ":memory:":
            cursor.execute("PRAGMA journal_mode=WAL")
    finally:
        cursor.close()


def create_database_engine(url: str | None = None) -> Engine:
    """按连接串创建引擎；SQLite 自动放宽线程限制。"""

    resolved = url or default_database_url()
    kwargs: dict[str, Any] = {}
    if resolved.startswith("sqlite"):
        # FastAPI / 后台线程会跨线程复用连接，SQLite 默认禁止这一点。
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
        if ":memory:" in resolved:
            # 内存库必须复用同一连接，否则每次连接都是一个新的空库。
            kwargs["poolclass"] = StaticPool
    try:
        engine = create_engine(resolved, **kwargs)
    except (ArgumentError, NoSuchModuleError) as exc:
        raise StorageError("数据库连接串无效", hint=str(exc)) from exc
    if resolved.startswith("sqlite"):
        event.listen(engine, "connect", _sqlite_on_connect)
    return engine


class Database:
    """持有引擎与会话工厂，供上层按需获取 Session。"""

    def __init__(self, url: str | None = None) -> None:
        self.url = url or default_database_url()
        self.engine = create_database_engine(self.url)
        self._session_factory: sessionmaker[Session] = sessionmaker(
            bind=self.engine, expire_on_commit=False, future=True
        )

    def create_all(self) -> None:
        """按 ORM 定义建表（幂等），并为早期版本的库补上后续新增列与索引。"""

        had_postings = "knowledge_postings" in inspect(self.engine).get_table_names()
        Base.metadata.create_all(self.engine)
        self._ensure_added_columns()
        self._ensure_added_indexes()
        if not had_postings:
            self._backfill_knowledge_postings()

    def _backfill_knowledge_postings(self) -> None:
        """首次升级时为已有切片建立 BM25 倒排词项，事务失败可整体重试。"""

        columns = (
            KnowledgeChunkRow.id,
            KnowledgeChunkRow.text,
            KnowledgeChunkRow.heading_path,
            KnowledgeChunkRow.user_id,
        )
        last_id = 0
        with self.engine.begin() as conn:
            while True:
                rows = conn.execute(
                    select(*columns)
                    .where(KnowledgeChunkRow.id > last_id)
                    .order_by(KnowledgeChunkRow.id)
                    .limit(500)
                ).all()
                if not rows:
                    break
                postings: list[dict[str, Any]] = []
                for chunk_id, text, heading_path, user_id in rows:
                    frequencies: dict[str, int] = {}
                    terms = tokenize(f"{heading_path}\n{text}" if heading_path else text)
                    for term in terms:
                        frequencies[term] = frequencies.get(term, 0) + 1
                    postings.extend(
                        {
                            "chunk_id": chunk_id,
                            "user_id": user_id,
                            "term": term,
                            "frequency": frequency,
                            "token_count": len(terms),
                        }
                        for term, frequency in frequencies.items()
                    )
                if postings:
                    conn.execute(insert(KnowledgePostingRow), postings)
                last_id = rows[-1][0]

    #: 后续版本新增的「可空」列：建表无法补列，这里做幂等的轻量迁移。
    #: 元组含义为 (表名, 列名, 列类型, 是否建索引)。
    _ADDED_COLUMNS: tuple[tuple[str, str, str, bool], ...] = (
        ("conversations", "user_id", "VARCHAR(36)", True),
        ("tasks", "user_id", "VARCHAR(36)", True),
        # 阶段 4.4：凭据健康检查的检测时间与失败摘要。
        ("llm_credentials", "last_checked_at", "DATETIME", False),
        ("llm_credentials", "last_error", "VARCHAR(200)", False),
        ("platform_credentials", "last_checked_at", "DATETIME", False),
        ("platform_credentials", "last_error", "VARCHAR(200)", False),
        # 阶段 D：任务调度。scheduled_at 让任务到期才被认领，dedupe_key 保证
        # 跨工作区重复触发（视频产物转笔记、笔记入库）只入队一次。
        ("tasks", "scheduled_at", "DATETIME", False),
        ("tasks", "parent_id", "VARCHAR(36)", True),
        ("tasks", "dedupe_key", "VARCHAR(120)", False),
        # 阶段 D：笔记与待办的提醒、重复规则、习惯打卡。
        ("notes", "remind_at", "DATETIME", True),
        ("notes", "recurrence", "VARCHAR(32)", False),
        ("notes", "habit_key", "VARCHAR(64)", False),
        ("todos", "remind_at", "DATETIME", True),
        ("todos", "recurrence", "VARCHAR(32)", False),
        # 阶段 D：文档批处理把同一次提交的多篇文档归到一批。
        ("documents", "batch_id", "VARCHAR(36)", True),
        # 阶段 D：知识库资料的回流来源，用于笔记/视频产物自动入库的幂等。
        ("knowledge_documents", "source_type", "VARCHAR(24)", True),
        ("knowledge_documents", "source_id", "VARCHAR(36)", False),
        ("knowledge_documents", "original_file_key", "VARCHAR(80)", False),
        ("knowledge_documents", "tags_json", "TEXT", False),
        ("knowledge_chunks", "page_numbers_json", "TEXT", False),
        ("knowledge_chunks", "embedding_model", "VARCHAR(160)", False),
        ("knowledge_chunks", "heading_path", "TEXT", False),
        ("knowledge_index_builds", "max_chunk_id", "INTEGER", False),
        ("knowledge_index_builds", "document_ids_json", "TEXT", False),
    )

    #: 后续版本新增的索引。ORM 定义里的索引由 create_all 建好，这里补齐
    #: 早期版本遗留的库；``required`` 列出索引依赖的列，缺列时跳过，
    #: 避免在极简的旧表结构上建索引失败。
    #: 元组含义为 (索引名, 表名, 索引列段, 是否唯一, 依赖列)。
    _ADDED_INDEXES: tuple[tuple[str, str, str, bool, tuple[str, ...]], ...] = (
        # 任务认领的热路径：按状态过滤 + 按到期时间排序。
        (
            "ix_tasks_status_scheduled_at",
            "tasks",
            "(status, scheduled_at)",
            False,
            ("status", "scheduled_at"),
        ),
        # 幂等入队：dedupe_key 唯一。SQLite / PostgreSQL 的唯一索引都不把
        # NULL 当作重复值，所以未指定幂等键的任务不受限制。
        (
            "ux_tasks_dedupe_key",
            "tasks",
            "(dedupe_key)",
            True,
            ("dedupe_key",),
        ),
        # 待办提醒与日历视图都按到期时间扫。
        ("ix_todos_remind_at", "todos", "(remind_at)", False, ("remind_at",)),
        ("ix_notes_remind_at", "notes", "(remind_at)", False, ("remind_at",)),
    )

    #: 加列后的回填：旧库在该列上是 NULL，这里补成业务默认值，避免 ORM 里
    #: 声明为非空的列在历史数据上读到 None。
    #: 元组含义为 (表名, 列名, 回填值表达式)。
    _COLUMN_BACKFILLS: tuple[tuple[str, str, str], ...] = (
        ("knowledge_documents", "source_type", "'manual'"),
        ("knowledge_chunks", "embedding_json", "'[]'"),
        ("knowledge_chunks", "embedding_model", "''"),
    )

    def _ensure_added_columns(self) -> None:
        """给已存在的表补上缺失的可空列与索引（SQLite / PostgreSQL 通用）。"""

        inspector = inspect(self.engine)
        tables = set(inspector.get_table_names())
        with self.engine.begin() as conn:
            for table, column, ddl_type, _indexed in self._ADDED_COLUMNS:
                if table not in tables:
                    continue
                existing = {col["name"] for col in inspector.get_columns(table)}
                if column in existing:
                    continue
                conn.exec_driver_sql(
                    f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}"
                )
                # 列刚加上，清掉缓存，后面的索引检查才能看到它。
                inspector.clear_cache()
            for table, column, _ddl_type, indexed in self._ADDED_COLUMNS:
                if indexed and table in tables:
                    conn.exec_driver_sql(
                        f"CREATE INDEX IF NOT EXISTS ix_{table}_{column} "
                        f"ON {table} ({column})"
                    )
            for table, column, value in self._COLUMN_BACKFILLS:
                if table not in tables:
                    continue
                conn.exec_driver_sql(
                    f"UPDATE {table} SET {column} = {value} WHERE {column} IS NULL"
                )

    def _ensure_added_indexes(self) -> None:
        """补上 ``_ADDED_INDEXES`` 里登记的索引；依赖列缺失时跳过。"""

        inspector = inspect(self.engine)
        tables = set(inspector.get_table_names())
        with self.engine.begin() as conn:
            for name, table, columns, unique, required in self._ADDED_INDEXES:
                if table not in tables:
                    continue
                existing = {col["name"] for col in inspector.get_columns(table)}
                if not set(required).issubset(existing):
                    continue
                keyword = "CREATE UNIQUE INDEX" if unique else "CREATE INDEX"
                conn.exec_driver_sql(
                    f"{keyword} IF NOT EXISTS {name} ON {table} {columns}"
                )

    def drop_all(self) -> None:
        """删除所有表，仅用于测试。"""

        Base.metadata.drop_all(self.engine)

    def session(self) -> Session:
        """创建一个 Session；调用方负责 close。"""

        return self._session_factory()

    @contextmanager
    def session_scope(self) -> Iterator[Session]:
        """事务作用域：正常提交，异常回滚，最后必然关闭。"""

        session = self._session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def dispose(self) -> None:
        self.engine.dispose()


_default_database: Database | None = None


def get_database(url: str | None = None) -> Database:
    """获取进程级默认数据库；传入 url 时返回一个独立实例。"""

    global _default_database
    if url is not None:
        return Database(url)
    if _default_database is None:
        _default_database = Database()
    return _default_database


def reset_database() -> None:
    """释放并清空进程级默认实例，供测试隔离使用。"""

    global _default_database
    if _default_database is not None:
        _default_database.dispose()
    _default_database = None
