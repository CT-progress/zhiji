"""笔记与待办 API 路由（阶段 C · 工作区② + 阶段 D 提醒 / 日历 / 习惯）。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from zhiji.habits import (
    HabitValidationError,
    checkin,
    habit_summaries,
    normalize_habit_key,
    uncheck,
    utc_day,
)
from zhiji.reminders import (
    ReminderService,
    collect_reminders,
    ensure_utc,
    normalize_recurrence,
)
from zhiji.storage import Database
from zhiji.storage.note_repository import (
    NoteRepository,
    TodoRepository,
    note_to_dict,
    todo_to_dict,
)
from zhiji.storage.tables import ConversationRow

#: 日历一次最多回看 / 前看的天数，防止前端传超大区间拖垮查询。
MAX_CALENDAR_DAYS = 400


class NoteCreate(BaseModel):
    title: str = "无标题"
    content: str = ""
    tags: str = ""
    pinned: bool = False
    remind_at: str | None = None
    recurrence: str | None = None


class NoteUpdate(BaseModel):
    title: str | None = None
    content: str | None = None
    tags: str | None = None
    pinned: bool | None = None
    remind_at: str | None = None
    recurrence: str | None = None


class TodoCreate(BaseModel):
    title: str
    priority: int = 0
    due_date: str | None = None
    note_id: str | None = None
    remind_at: str | None = None
    recurrence: str | None = None


class TodoUpdate(BaseModel):
    title: str | None = None
    done: bool | None = None
    priority: int | None = None
    due_date: str | None = None
    note_id: str | None = None
    remind_at: str | None = None
    recurrence: str | None = None


class NoteFromConversation(BaseModel):
    conversation_id: str = Field(min_length=1, max_length=36)
    title: str | None = Field(default=None, max_length=200)
    tags: str = Field(default="视频笔记", max_length=500)
    pinned: bool = False


class HabitCheckin(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    note: str = Field(default="", max_length=2000)
    day: str | None = None


def _parse_due_date(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.strip())
    except ValueError:
        return None


def _parse_instant(value: str | None, field: str = "时间") -> datetime | None:
    """解析提醒时间：接受 ISO 8601，naive 输入按 UTC 解释。"""

    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    candidate = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"{field}格式不正确") from exc
    return ensure_utc(parsed)


def _parse_rule(value: str | None) -> str | None:
    try:
        return normalize_recurrence(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _parse_day(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD") from exc


def create_notes_router(
    database: Database,
    scope_user: Callable[[Request], str | None],
    *,
    reminders: ReminderService | None = None,
) -> APIRouter:
    """构建笔记 + 待办 + 提醒 + 日历 + 习惯的 CRUD 路由。"""

    router = APIRouter()

    def _reminder_service() -> ReminderService | None:
        return reminders

    # ---- Notes ----

    @router.get("/api/notes")
    def list_notes(
        request: Request,
        q: str | None = None,
        tag: str | None = None,
        habit_key: str | None = None,
        include_habits: bool = False,
    ) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            repo = NoteRepository(session)
            notes = repo.list(
                q=q,
                tag=tag,
                habit_key=habit_key,
                include_habits=include_habits,
                user_id=scope,
            )
            return {"notes": [note_to_dict(n) for n in notes]}

    @router.post("/api/notes")
    def create_note(payload: NoteCreate, request: Request) -> dict:
        scope = scope_user(request)
        remind_at = _parse_instant(payload.remind_at, "提醒时间")
        recurrence = _parse_rule(payload.recurrence)
        with database.session_scope() as session:
            repo = NoteRepository(session)
            row = repo.create(
                title=payload.title,
                content=payload.content,
                tags=payload.tags,
                pinned=payload.pinned,
                remind_at=remind_at,
                recurrence=recurrence,
                user_id=scope,
            )
            return {"note": note_to_dict(row)}

    @router.post("/api/notes/from-conversation")
    def create_note_from_conversation(payload: NoteFromConversation, request: Request) -> dict:
        """把视频解析结果（会话里的成稿笔记）落成工作区笔记。"""

        scope = scope_user(request)
        with database.session_scope() as session:
            stmt = select(ConversationRow).where(ConversationRow.id == payload.conversation_id)
            if scope is None:
                stmt = stmt.where(ConversationRow.user_id.is_(None))
            else:
                stmt = stmt.where(ConversationRow.user_id == scope)
            conversation = session.scalars(stmt).first()
            if conversation is None:
                raise HTTPException(status_code=404, detail="会话不存在")
            content = (conversation.note_content or "").strip()
            if not content:
                raise HTTPException(status_code=400, detail="该会话还没有生成好的笔记")
            title = " ".join((payload.title or conversation.title or "").split())[:200]
            row = NoteRepository(session).create(
                title=title or "视频笔记",
                content=content,
                tags=payload.tags,
                pinned=payload.pinned,
                user_id=scope,
            )
            return {
                "note": note_to_dict(row),
                "conversation": {
                    "id": conversation.id,
                    "title": conversation.title,
                    "platform": conversation.platform,
                    "source_url": conversation.source_url,
                },
            }

    @router.get("/api/notes/{note_id}")
    def get_note(note_id: str, request: Request) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            repo = NoteRepository(session)
            row = repo.get(note_id, user_id=scope)
            if row is None:
                raise HTTPException(status_code=404, detail="笔记不存在")
            return {"note": note_to_dict(row)}

    @router.put("/api/notes/{note_id}")
    def update_note(note_id: str, payload: NoteUpdate, request: Request) -> dict:
        scope = scope_user(request)
        fields = payload.model_dump(exclude_unset=True)
        if "remind_at" in fields:
            fields["remind_at"] = _parse_instant(fields["remind_at"], "提醒时间")
        if "recurrence" in fields:
            fields["recurrence"] = _parse_rule(fields["recurrence"])
        with database.session_scope() as session:
            repo = NoteRepository(session)
            row = repo.update(note_id, user_id=scope, **fields)
            if row is None:
                raise HTTPException(status_code=404, detail="笔记不存在")
            return {"note": note_to_dict(row)}

    @router.delete("/api/notes/{note_id}")
    def delete_note(note_id: str, request: Request) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            repo = NoteRepository(session)
            ok = repo.delete(note_id, user_id=scope)
            if not ok:
                raise HTTPException(status_code=404, detail="笔记不存在")
            return {"ok": True}

    # ---- Todos ----

    @router.get("/api/todos")
    def list_todos(
        request: Request,
        done: bool | None = None,
        note_id: str | None = None,
    ) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            repo = TodoRepository(session)
            todos = repo.list(done=done, note_id=note_id, user_id=scope)
            return {"todos": [todo_to_dict(t) for t in todos]}

    @router.post("/api/todos")
    def create_todo(payload: TodoCreate, request: Request) -> dict:
        scope = scope_user(request)
        note_id = payload.note_id or None
        remind_at = _parse_instant(payload.remind_at, "提醒时间")
        recurrence = _parse_rule(payload.recurrence)
        with database.session_scope() as session:
            if note_id is not None:
                note = NoteRepository(session).get(note_id, user_id=scope)
                if note is None:
                    raise HTTPException(status_code=404, detail="关联笔记不存在")
            repo = TodoRepository(session)
            row = repo.create(
                title=payload.title,
                priority=payload.priority,
                due_date=_parse_due_date(payload.due_date),
                note_id=note_id,
                remind_at=remind_at,
                recurrence=recurrence,
                user_id=scope,
            )
            return {"todo": todo_to_dict(row)}

    @router.put("/api/todos/{todo_id}")
    def update_todo(todo_id: str, payload: TodoUpdate, request: Request) -> dict:
        scope = scope_user(request)
        fields = payload.model_dump(exclude_unset=True)
        if "due_date" in fields:
            fields["due_date"] = _parse_due_date(fields["due_date"])
        if "remind_at" in fields:
            fields["remind_at"] = _parse_instant(fields["remind_at"], "提醒时间")
        if "recurrence" in fields:
            fields["recurrence"] = _parse_rule(fields["recurrence"])
        if fields.get("note_id") == "":
            fields["note_id"] = None
        with database.session_scope() as session:
            if fields.get("note_id") is not None:
                note = NoteRepository(session).get(fields["note_id"], user_id=scope)
                if note is None:
                    raise HTTPException(status_code=404, detail="关联笔记不存在")
            repo = TodoRepository(session)
            row = repo.update(todo_id, user_id=scope, **fields)
            if row is None:
                raise HTTPException(status_code=404, detail="待办不存在")
            return {"todo": todo_to_dict(row)}

    @router.delete("/api/todos/{todo_id}")
    def delete_todo(todo_id: str, request: Request) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            repo = TodoRepository(session)
            ok = repo.delete(todo_id, user_id=scope)
            if not ok:
                raise HTTPException(status_code=404, detail="待办不存在")
            return {"ok": True}

    # ---- Reminders ----

    @router.get("/api/reminders")
    def list_reminders(request: Request) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            items = collect_reminders(session, user_id=scope)
        now = datetime.now(UTC).isoformat()
        for item in items:
            item["overdue"] = item["remind_at"] < now and not item["done"]
        return {"reminders": items, "count": len(items)}

    @router.post("/api/reminders/sync")
    def sync_reminders(request: Request) -> dict:
        service = _reminder_service()
        if service is None:
            return {"scheduled": 0, "enabled": False}
        scope = scope_user(request)
        scheduled = service.sync(user_id=scope)
        return {"scheduled": scheduled, "enabled": True}

    @router.get("/api/reminders/fired")
    def fired_reminders(request: Request, since: str | None = None, limit: int = 20) -> dict:
        service = _reminder_service()
        if service is None:
            return {"reminders": [], "enabled": False}
        moment = _parse_instant(since, "起始时间")
        scope = scope_user(request)
        items = service.fired(user_id=scope, since=moment, limit=limit)
        return {"reminders": items, "enabled": True}

    # ---- Calendar ----

    @router.get("/api/calendar")
    def calendar(
        request: Request,
        start: str | None = None,
        end: str | None = None,
    ) -> dict:
        """按天聚合笔记提醒、待办截止 / 提醒与习惯打卡。"""

        scope = scope_user(request)
        today = utc_day()
        begin = _parse_day(start) or (today - timedelta(days=7))
        finish = _parse_day(end) or (today + timedelta(days=21))
        if finish < begin:
            raise HTTPException(status_code=400, detail="结束日期不能早于开始日期")
        if (finish - begin).days > MAX_CALENDAR_DAYS:
            raise HTTPException(status_code=400, detail="日历区间过大，请控制在 400 天以内")

        buckets: dict[str, list[dict]] = {}
        with database.session_scope() as session:
            notes = NoteRepository(session).list(limit=500, user_id=scope)
            for note in notes:
                if note.remind_at is None:
                    continue
                day = ensure_utc(note.remind_at).date()
                if not (begin <= day <= finish):
                    continue
                buckets.setdefault(day.isoformat(), []).append(
                    {
                        "kind": "note",
                        "id": note.id,
                        "title": note.title,
                        "at": ensure_utc(note.remind_at).isoformat(),
                        "all_day": False,
                        "done": False,
                        "recurrence": note.recurrence,
                    }
                )
            todos = TodoRepository(session).list(limit=500, user_id=scope)
            for todo in todos:
                moments: list[tuple[datetime, bool]] = []
                if todo.due_date is not None:
                    due = todo.due_date
                    moments.append(
                        (
                            due if due.tzinfo else due.replace(tzinfo=UTC),
                            True,
                        )
                    )
                if todo.remind_at is not None:
                    moments.append((ensure_utc(todo.remind_at), False))
                seen: set[str] = set()
                for moment, all_day in moments:
                    day = moment.date()
                    if not (begin <= day <= finish):
                        continue
                    stamp = moment.isoformat()
                    if stamp in seen:
                        continue
                    seen.add(stamp)
                    buckets.setdefault(day.isoformat(), []).append(
                        {
                            "kind": "todo",
                            "id": todo.id,
                            "title": todo.title,
                            "at": stamp,
                            "all_day": all_day,
                            "done": todo.done,
                            "priority": todo.priority,
                            "recurrence": todo.recurrence,
                        }
                    )
            for summary in habit_summaries(session, user_id=scope, recent_days=MAX_CALENDAR_DAYS):
                for iso_day in summary["recent"]:
                    day = date.fromisoformat(iso_day)
                    if not (begin <= day <= finish):
                        continue
                    buckets.setdefault(iso_day, []).append(
                        {
                            "kind": "habit",
                            "id": summary["key"],
                            "title": summary["title"],
                            "at": f"{iso_day}T00:00:00+00:00",
                            "all_day": True,
                            "done": True,
                            "recurrence": "daily",
                        }
                    )

        days = []
        for iso_day in sorted(buckets):
            items = sorted(buckets[iso_day], key=lambda item: (not item["all_day"], item["at"]))
            days.append({"date": iso_day, "items": items})
        return {
            "start": begin.isoformat(),
            "end": finish.isoformat(),
            "today": today.isoformat(),
            "days": days,
            "count": sum(len(day["items"]) for day in days),
        }

    # ---- Habits ----

    @router.get("/api/habits")
    def list_habits(request: Request) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            items = habit_summaries(session, user_id=scope)
        return {"habits": items, "today": utc_day().isoformat()}

    @router.post("/api/habits/{habit_key}/checkin")
    def habit_checkin(habit_key: str, payload: HabitCheckin, request: Request) -> dict:
        scope = scope_user(request)
        try:
            key = normalize_habit_key(habit_key)
        except HabitValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        day = _parse_day(payload.day)
        moment = (
            datetime.combine(day, datetime.min.time(), tzinfo=UTC) if day else datetime.now(UTC)
        )
        with database.session_scope() as session:
            _, created = checkin(
                session,
                key,
                title=payload.title,
                note=payload.note,
                when=moment,
                user_id=scope,
            )
            items = habit_summaries(session, user_id=scope)
            habit = next((item for item in items if item["key"] == key), None)
            return {"created": created, "habit": habit, "today": utc_day().isoformat()}

    @router.delete("/api/habits/{habit_key}/checkin")
    def habit_uncheck(
        habit_key: str, request: Request, day: str | None = Query(default=None)
    ) -> dict:
        scope = scope_user(request)
        try:
            key = normalize_habit_key(habit_key)
        except HabitValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        target = _parse_day(day) or utc_day()
        with database.session_scope() as session:
            removed = uncheck(session, key, day=target, user_id=scope)
            if not removed:
                raise HTTPException(status_code=404, detail="该日期没有打卡记录")
            items = habit_summaries(session, user_id=scope)
            habit = next((item for item in items if item["key"] == key), None)
            return {"removed": True, "habit": habit, "today": utc_day().isoformat()}

    return router
