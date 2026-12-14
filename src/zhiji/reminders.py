"""提醒与重复规则：把笔记 / 待办的提醒时间落到任务队列。

设计取舍：

* **复用任务表**：提醒不是独立调度器，而是一条带 ``scheduled_at`` 的任务。
  worker 只认领已到期的任务，因此提醒与媒体、文档任务共用同一套执行与重试路径，
  进程重启后未触发的提醒仍在库里。
* **幂等键**：``reminder:<kind>:<id>:<触发时刻>``。同一提醒时间重复同步只会入队一次；
  改了提醒时间会生成新的键，旧任务到期时发现时间已变就自行跳过。
* **重复规则**：只支持 daily / weekly / monthly / weekday 四种足够覆盖日程场景的
  规则，不做完整 RRULE 解析；触发后由处理器算出下一次并再入队。
"""

from __future__ import annotations

import calendar
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from zhiji.storage import Database
from zhiji.storage.scope import ANY_USER, UserScope
from zhiji.storage.tables import NoteRow, TaskRow, TodoRow
from zhiji.tasks import TaskContext, TaskWorker

REMINDER_TASK_TYPE = "reminder.fire"
RECURRENCE_RULES = ("daily", "weekly", "monthly", "weekday")
#: 重复提醒最多向后推演这么多次，防止脏数据导致死循环。
_MAX_ITERATIONS = 500


def normalize_recurrence(value: str | None) -> str | None:
    """校验重复规则；空值表示单次提醒。"""

    if value is None:
        return None
    rule = str(value).strip().lower()
    if not rule or rule in {"none", "once"}:
        return None
    if rule not in RECURRENCE_RULES:
        allowed = "、".join(RECURRENCE_RULES)
        raise ValueError(f"不支持的重复规则，可用值：{allowed}")
    return rule


def ensure_utc(value: datetime) -> datetime:
    """统一成带时区的 UTC 时间；库里读出来的 naive 值按 UTC 解释。"""

    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _add_month(base: datetime) -> datetime:
    month = base.month + 1
    year = base.year + (month - 1) // 12
    month = (month - 1) % 12 + 1
    day = min(base.day, calendar.monthrange(year, month)[1])
    return base.replace(year=year, month=month, day=day)


def _add_weekday(base: datetime) -> datetime:
    """下一个工作日：周五之后跳到周一。"""

    candidate = base + timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate += timedelta(days=1)
    return candidate


def next_occurrence(base: datetime, rule: str | None) -> datetime | None:
    """按规则算出 ``base`` 之后的下一次触发时间；单次提醒返回 ``None``。"""

    normalized = normalize_recurrence(rule)
    if normalized is None:
        return None
    moment = ensure_utc(base)
    if normalized == "daily":
        return moment + timedelta(days=1)
    if normalized == "weekly":
        return moment + timedelta(days=7)
    if normalized == "monthly":
        return _add_month(moment)
    return _add_weekday(moment)


def upcoming(remind_at: datetime, rule: str | None, *, now: datetime) -> datetime:
    """返回 ``now`` 之后（含）最近一次触发时间。

    过期很久的重复提醒不会补发历史，而是直接对齐到下一个未来时刻；
    单次提醒即使已过期也原样返回，交给 worker 立即补触发。
    """

    moment = ensure_utc(remind_at)
    current = ensure_utc(now)
    if normalize_recurrence(rule) is None:
        return moment
    if moment >= current:
        return moment
    candidate = moment
    for _ in range(_MAX_ITERATIONS):
        following = next_occurrence(candidate, rule)
        if following is None:
            return moment
        candidate = following
        if candidate >= current:
            return candidate
    return candidate


def reminder_dedupe_key(kind: str, target_id: str, when: datetime) -> str:
    """幂等键：同一目标的同一触发时刻只入队一次。"""

    stamp = ensure_utc(when).strftime("%Y%m%dT%H%M%S")
    return f"reminder:{kind}:{target_id}:{stamp}"


def _scope_filter(stmt, column, user_id: UserScope):
    if user_id is None:
        return stmt.where(column.is_(None))
    if user_id is not ANY_USER:
        return stmt.where(column == user_id)
    return stmt


def _reminder_item(
    *,
    kind: str,
    target_id: str,
    title: str,
    remind_at: datetime,
    recurrence: str | None,
    done: bool = False,
) -> dict[str, Any]:
    return {
        "kind": kind,
        "id": target_id,
        "title": title,
        "remind_at": ensure_utc(remind_at).isoformat(),
        "recurrence": recurrence,
        "done": done,
    }


def collect_reminders(
    session, *, user_id: UserScope = ANY_USER, now: datetime | None = None
) -> list[dict[str, Any]]:
    """列出当前生效的提醒（按最近触发时间排序），供日程面板展示。"""

    moment = ensure_utc(now or datetime.now(UTC))
    items: list[dict[str, Any]] = []
    notes = session.scalars(
        _scope_filter(
            select(NoteRow).where(NoteRow.remind_at.is_not(None)), NoteRow.user_id, user_id
        )
    )
    for row in notes:
        if row.remind_at is None:
            continue
        item = _reminder_item(
            kind="note",
            target_id=row.id,
            title=row.title,
            remind_at=upcoming(row.remind_at, row.recurrence, now=moment),
            recurrence=row.recurrence,
        )
        items.append(item)
    todos = session.scalars(
        _scope_filter(
            select(TodoRow).where(TodoRow.remind_at.is_not(None), TodoRow.done.is_(False)),
            TodoRow.user_id,
            user_id,
        )
    )
    for row in todos:
        if row.remind_at is None:
            continue
        items.append(
            _reminder_item(
                kind="todo",
                target_id=row.id,
                title=row.title,
                remind_at=upcoming(row.remind_at, row.recurrence, now=moment),
                recurrence=row.recurrence,
                done=row.done,
            )
        )
    items.sort(key=lambda item: item["remind_at"])
    return items


class ReminderService:
    """把提醒同步成任务，并在触发时回写结果。"""

    def __init__(self, database: Database) -> None:
        self.database = database
        self.worker: TaskWorker | None = None

    def install(self, worker: TaskWorker) -> None:
        self.worker = worker
        worker.handlers.setdefault(REMINDER_TASK_TYPE, self.handle)

    # ---- 同步 ---------------------------------------------------------

    def sync(self, *, user_id: UserScope = ANY_USER, now: datetime | None = None) -> int:
        """把所有生效提醒排进队列；返回本次新入队（或已存在）的任务数。"""

        worker = self.worker
        if worker is None:
            return 0
        moment = ensure_utc(now or datetime.now(UTC))
        with self.database.session_scope() as session:
            items = collect_reminders(session, user_id=user_id, now=moment)
        scheduled = 0
        for item in items:
            when = datetime.fromisoformat(item["remind_at"])
            worker.submit(
                task_type=REMINDER_TASK_TYPE,
                payload={
                    "kind": item["kind"],
                    "id": item["id"],
                    "title": item["title"],
                    "remind_at": item["remind_at"],
                    "recurrence": item["recurrence"],
                },
                priority=10,
                scheduled_at=when,
                dedupe_key=reminder_dedupe_key(item["kind"], item["id"], when),
                user_id=user_id if isinstance(user_id, str) else None,
            )
            scheduled += 1
        return scheduled

    # ---- 触发 ---------------------------------------------------------

    def handle(self, context: TaskContext) -> dict[str, Any]:
        """触发一次提醒：校验目标仍然有效，再算下一次（重复规则）。"""

        payload = context.payload
        kind = str(payload.get("kind") or "")
        target_id = str(payload.get("id") or "")
        remind_at_raw = str(payload.get("remind_at") or "")
        if kind not in {"note", "todo"} or not target_id or not remind_at_raw:
            raise ValueError("提醒任务参数不完整")
        when = ensure_utc(datetime.fromisoformat(remind_at_raw))
        recurrence = normalize_recurrence(payload.get("recurrence"))

        with self.database.session_scope() as session:
            row: NoteRow | TodoRow | None
            if kind == "note":
                row = session.get(NoteRow, target_id)
            else:
                row = session.get(TodoRow, target_id)
            if row is None or row.user_id != context.user_id:
                return {"skipped": True, "reason": "提醒目标已删除"}
            if row.remind_at is None:
                return {"skipped": True, "reason": "提醒已被清除"}
            current = ensure_utc(row.remind_at)
            if current != when:
                return {"skipped": True, "reason": "提醒时间已变更"}
            if kind == "todo" and getattr(row, "done", False):
                return {"skipped": True, "reason": "待办已完成"}
            title = row.title
            body = row.content if isinstance(row, NoteRow) else ""

        context.emit(
            {
                "reminder": {
                    "kind": kind,
                    "id": target_id,
                    "title": title,
                    "remind_at": when.isoformat(),
                }
            }
        )
        follow_up = next_occurrence(when, recurrence)
        if follow_up is not None and self.worker is not None:
            self.worker.submit(
                task_type=REMINDER_TASK_TYPE,
                payload={
                    "kind": kind,
                    "id": target_id,
                    "title": title,
                    "remind_at": follow_up.isoformat(),
                    "recurrence": recurrence,
                },
                priority=10,
                scheduled_at=follow_up,
                dedupe_key=reminder_dedupe_key(kind, target_id, follow_up),
                user_id=context.user_id,
            )
        return {
            "reminder": {
                "kind": kind,
                "id": target_id,
                "title": title,
                "remind_at": when.isoformat(),
                "recurrence": recurrence,
                "next": follow_up.isoformat() if follow_up else None,
                "excerpt": " ".join(str(body or "").split())[:120],
            }
        }

    # ---- 已触发列表 ---------------------------------------------------

    def fired(
        self,
        *,
        user_id: UserScope = ANY_USER,
        since: datetime | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """列出已触发的提醒，前端据此弹提醒条。"""

        import json

        stmt = (
            select(TaskRow)
            .where(
                TaskRow.type == REMINDER_TASK_TYPE,
                TaskRow.status == "succeeded",
            )
            .order_by(TaskRow.finished_at.desc(), TaskRow.id)
            .limit(max(1, min(limit, 200)))
        )
        stmt = _scope_filter(stmt, TaskRow.user_id, user_id)
        if since is not None:
            stmt = stmt.where(TaskRow.finished_at >= ensure_utc(since))
        fired: list[dict[str, Any]] = []
        with self.database.session_scope() as session:
            for row in session.scalars(stmt):
                try:
                    result = json.loads(row.result_json or "{}")
                except json.JSONDecodeError:
                    continue
                reminder = result.get("reminder") if isinstance(result, dict) else None
                if not isinstance(reminder, dict):
                    continue
                reminder = dict(reminder)
                reminder["task_id"] = row.id
                reminder["fired_at"] = (
                    ensure_utc(row.finished_at).isoformat() if row.finished_at else None
                )
                fired.append(reminder)
        return fired
