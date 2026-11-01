"""习惯打卡：用笔记行记录每日打卡，并按日计算连续天数。

为什么复用 ``notes`` 表：打卡本质就是「一天一条带内容的记录」，笔记表已有
标题、内容、标签与用户隔离，再加 ``habit_key`` 就能把同一习惯的所有打卡串起来，
不必为习惯单独建表。打卡行默认不出现在笔记列表里（见 ``NoteRepository.list``）。

日期口径统一用 **UTC 自然日**：跨时区的边界误差只影响零点附近的一次打卡归属，
换来的是与任务调度、数据库时区行为完全一致的实现。
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from zhiji.storage.scope import ANY_USER, UserScope
from zhiji.storage.tables import NoteRow

_HABIT_KEY_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
MAX_HABITS = 200
RECENT_DAYS = 30


class HabitValidationError(ValueError):
    """习惯参数不合法。"""


def normalize_habit_key(value: str) -> str:
    """习惯标识只允许字母、数字、下划线与连字符，便于做 URL 片段与幂等键。"""

    key = str(value or "").strip()
    if not key or not _HABIT_KEY_RE.match(key):
        raise HabitValidationError("习惯标识只能包含字母、数字、下划线和连字符（1-64 位）")
    return key


def utc_day(value: datetime | None = None) -> date:
    moment = value or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).date()


def _as_utc(value: datetime) -> datetime:
    """DB 读出的时间可能是 naive，统一成带 UTC 时区以便比较。"""

    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _habit_rows(
    session: Session, *, user_id: UserScope = ANY_USER, key: str | None = None
) -> list[NoteRow]:
    stmt = select(NoteRow).where(NoteRow.habit_key.is_not(None))
    if key is not None:
        stmt = stmt.where(NoteRow.habit_key == key)
    if user_id is None:
        stmt = stmt.where(NoteRow.user_id.is_(None))
    elif user_id is not ANY_USER:
        stmt = stmt.where(NoteRow.user_id == user_id)
    return list(session.scalars(stmt.order_by(NoteRow.created_at)))


def _streak(days: set[date], today: date) -> int:
    """从今天（或昨天）往回数连续打卡天数。"""

    cursor = today if today in days else today - timedelta(days=1)
    if cursor not in days:
        return 0
    count = 0
    while cursor in days:
        count += 1
        cursor -= timedelta(days=1)
    return count


def habit_summaries(
    session: Session,
    *,
    user_id: UserScope = ANY_USER,
    today: date | None = None,
    recent_days: int = RECENT_DAYS,
) -> list[dict[str, Any]]:
    """按习惯汇总打卡：连续天数、累计次数、最近打卡日与近况日历。"""

    current = today or utc_day()
    grouped: dict[str, list[NoteRow]] = {}
    for row in _habit_rows(session, user_id=user_id):
        assert row.habit_key is not None
        grouped.setdefault(row.habit_key, []).append(row)
    summaries: list[dict[str, Any]] = []
    for key, rows in grouped.items():
        days = {utc_day(row.created_at) for row in rows}
        latest = max(days)
        title = next(
            (
                row.title
                for row in sorted(
                    rows,
                    key=lambda item: _as_utc(item.created_at),
                    reverse=True,
                )
            ),
            key,
        )
        window_start = current - timedelta(days=max(1, recent_days) - 1)
        summaries.append(
            {
                "key": key,
                "title": title,
                "total": len(days),
                "streak": _streak(days, current),
                "done_today": current in days,
                "last_day": latest.isoformat(),
                "recent": [
                    (window_start + timedelta(days=offset)).isoformat()
                    for offset in range(max(1, recent_days))
                    if (window_start + timedelta(days=offset)) in days
                ],
            }
        )
    summaries.sort(key=lambda item: (not item["done_today"], -item["streak"], item["key"]))
    return summaries[:MAX_HABITS]


def find_checkin(
    session: Session, key: str, *, day: date, user_id: UserScope = ANY_USER
) -> NoteRow | None:
    """查某天是否已打卡；一个习惯一天最多一条记录。"""

    for row in _habit_rows(session, user_id=user_id, key=key):
        if utc_day(row.created_at) == day:
            return row
    return None


def checkin(
    session: Session,
    key: str,
    *,
    title: str | None = None,
    note: str = "",
    when: datetime | None = None,
    user_id: UserScope = ANY_USER,
) -> tuple[NoteRow, bool]:
    """打卡（幂等）；返回 ``(记录, 是否新建)``。"""

    moment = when or datetime.now(UTC)
    day = utc_day(moment)
    existing = find_checkin(session, key, day=day, user_id=user_id)
    if existing is not None:
        return existing, False
    rows = _habit_rows(session, user_id=user_id, key=key)
    display = " ".join(str(title or "").split())[:200]
    if not display:
        display = rows[-1].title if rows else key
    row = NoteRow(
        id=str(uuid4()),
        user_id=None if user_id is ANY_USER else user_id,
        title=display,
        content=str(note or "")[:2000],
        tags="习惯打卡",
        pinned=False,
        habit_key=key,
        created_at=moment,
        updated_at=moment,
    )
    session.add(row)
    session.flush()
    return row, True


def uncheck(
    session: Session, key: str, *, day: date, user_id: UserScope = ANY_USER
) -> bool:
    row = find_checkin(session, key, day=day, user_id=user_id)
    if row is None:
        return False
    session.delete(row)
    session.flush()
    return True
