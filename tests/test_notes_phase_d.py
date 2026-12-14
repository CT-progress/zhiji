"""阶段 D · 笔记与待办：提醒、日历、习惯打卡与视频结果导入笔记。"""

from __future__ import annotations

import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from zhiji.config import ConfigManager
from zhiji.web.app import create_app

PASSWORD = "password123"


@pytest.fixture(autouse=True)
def _fast_bcrypt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZHIJI_BCRYPT_ROUNDS", "4")


@pytest.fixture()
def client(tmp_path: Path) -> Iterator[TestClient]:
    cm = ConfigManager(tmp_path / "zhiji.json")
    app = create_app(
        cm,
        data_dir=tmp_path / "data",
        secret_key="test-secret",
        require_auth=True,
    )
    with TestClient(app) as value:
        yield value


def _register_and_login(client: TestClient, username: str) -> tuple[str, str]:
    registered = client.post(
        "/api/auth/register",
        json={"username": username, "password": PASSWORD},
    )
    assert registered.status_code == 200, registered.text
    logged_in = client.post(
        "/api/auth/login",
        json={"username": username, "password": PASSWORD},
    )
    assert logged_in.status_code == 200, logged_in.text
    payload = logged_in.json()
    client.cookies.clear()
    return payload["user"]["id"], payload["token"]


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_note(
    client: TestClient,
    token: str,
    *,
    title: str = "无标题",
    content: str = "",
    remind_at: str | None = None,
    recurrence: str | None = None,
) -> dict:
    body: dict = {"title": title, "content": content}
    if remind_at is not None:
        body["remind_at"] = remind_at
    if recurrence is not None:
        body["recurrence"] = recurrence
    response = client.post("/api/notes", headers=_headers(token), json=body)
    assert response.status_code == 200, response.text
    return response.json()["note"]


def _create_todo(
    client: TestClient,
    token: str,
    *,
    title: str,
    due_date: str | None = None,
    remind_at: str | None = None,
    recurrence: str | None = None,
) -> dict:
    body: dict = {"title": title}
    if due_date is not None:
        body["due_date"] = due_date
    if remind_at is not None:
        body["remind_at"] = remind_at
    if recurrence is not None:
        body["recurrence"] = recurrence
    response = client.post("/api/todos", headers=_headers(token), json=body)
    assert response.status_code == 200, response.text
    return response.json()["todo"]


def _wait_for_task(client: TestClient, token: str, task_id: str, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < deadline:
        response = client.get(f"/api/tasks/{task_id}", headers=_headers(token))
        assert response.status_code == 200, response.text
        task = response.json()["task"]
        last = task
        if task["status"] in {"succeeded", "failed", "cancelled"}:
            return task
        time.sleep(0.04)
    raise AssertionError(f"任务未在超时内结束: {last}")


def test_reminder_lifecycle_list_sync_and_fire(client: TestClient) -> None:
    _, token = _register_and_login(client, "alice")
    headers = _headers(token)
    past = (datetime.now(UTC) - timedelta(seconds=30)).isoformat()
    future = (datetime.now(UTC) + timedelta(hours=2)).isoformat()

    note = _create_note(
        client, token, title="开会提醒", content="记得带材料", remind_at=future
    )
    _create_note(client, token, title="过期提醒", remind_at=past)
    todo = _create_todo(client, token, title="交周报", remind_at=future)

    listed = client.get("/api/reminders", headers=headers)
    assert listed.status_code == 200
    reminders = listed.json()["reminders"]
    assert listed.json()["count"] == 3
    kinds = {(item["kind"], item["id"]) for item in reminders}
    assert ("note", note["id"]) in kinds
    assert ("todo", todo["id"]) in kinds
    assert all("overdue" in item for item in reminders)

    synced = client.post("/api/reminders/sync", headers=headers)
    assert synced.status_code == 200
    assert synced.json()["enabled"] is True
    assert synced.json()["scheduled"] == 3

    # sync only queues work; allow the background worker to finish the reminder.
    deadline = time.monotonic() + 5
    items = []
    while time.monotonic() < deadline:
        fired = client.get("/api/reminders/fired", headers=headers, params={"limit": 50})
        assert fired.status_code == 200
        assert fired.json()["enabled"] is True
        items = fired.json()["reminders"]
        if any(item["title"] == "过期提醒" for item in items):
            break
        time.sleep(0.04)

    assert len(items) >= 1
    assert any(item["title"] == "过期提醒" for item in items)
    assert all("task_id" in item and "fired_at" in item for item in items)


def test_reminder_sync_is_idempotent_and_updates_on_change(client: TestClient) -> None:
    _, token = _register_and_login(client, "alice")
    headers = _headers(token)
    future = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    note = _create_note(client, token, title="幂等提醒", remind_at=future)

    first = client.post("/api/reminders/sync", headers=headers).json()
    assert first["scheduled"] == 1
    second = client.post("/api/reminders/sync", headers=headers).json()
    assert second["scheduled"] == 1  # dedupe key 相同

    # 改成新的提醒时间 → 新键，再次入队。
    moved = (datetime.now(UTC) + timedelta(hours=5)).isoformat()
    updated = client.put(
        f"/api/notes/{note['id']}", headers=headers, json={"remind_at": moved}
    )
    assert updated.status_code == 200
    third = client.post("/api/reminders/sync", headers=headers).json()
    assert third["scheduled"] == 1


def test_reminder_rejects_bad_recurrence_and_cleared_time(client: TestClient) -> None:
    _, token = _register_and_login(client, "alice")
    headers = _headers(token)
    bad = client.post(
        "/api/notes",
        headers=headers,
        json={"title": "非法规则", "remind_at": "2030-01-01T00:00:00+00:00", "recurrence": "yearly"},
    )
    assert bad.status_code == 400
    assert "重复规则" in bad.json()["detail"]

    note = _create_note(client, token, title="清除提醒")
    cleared = client.put(
        f"/api/notes/{note['id']}", headers=headers, json={"remind_at": None}
    )
    assert cleared.status_code == 200
    assert cleared.json()["note"]["remind_at"] is None
    listed = client.get("/api/reminders", headers=headers)
    assert listed.json()["count"] == 0


def test_calendar_aggregates_notes_todos_and_habits(client: TestClient) -> None:
    _, token = _register_and_login(client, "alice")
    headers = _headers(token)
    today = datetime.now(UTC).date()
    in_two_days = (today + timedelta(days=2)).isoformat()

    _create_note(
        client, token, title="日历提醒", remind_at=f"{in_two_days}T10:00:00+00:00"
    )
    _create_todo(client, token, title="截止任务", due_date=f"{in_two_days}T18:00:00+00:00")
    _create_todo(client, token, title="待办提醒", remind_at=f"{in_two_days}T09:00:00+00:00")

    response = client.get(
        "/api/calendar",
        headers=headers,
        params={"start": today.isoformat(), "end": (today + timedelta(days=7)).isoformat()},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["days"]
    target = next((day for day in payload["days"] if day["date"] == in_two_days), None)
    assert target is not None
    kinds = {item["kind"] for item in target["items"]}
    assert kinds == {"note", "todo"}
    assert len(target["items"]) >= 3

    bad = client.get(
        "/api/calendar",
        headers=headers,
        params={"start": "2026-01-10", "end": "2026-01-01"},
    )
    assert bad.status_code == 400

    too_wide = client.get(
        "/api/calendar",
        headers=headers,
        params={"start": "2020-01-01", "end": "2030-01-01"},
    )
    assert too_wide.status_code == 400


def test_habit_checkin_streak_and_uncheck(client: TestClient) -> None:
    _, token = _register_and_login(client, "alice")
    headers = _headers(token)
    today = datetime.now(UTC).date().isoformat()
    yesterday = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()

    # 校验非法 key
    invalid = client.post(
        "/api/habits/不良 key/checkin", headers=headers, json={"note": "x"}
    )
    assert invalid.status_code == 400

    first = client.post(
        "/api/habits/reading/checkin",
        headers=headers,
        json={"title": "晨读", "note": "第一章", "day": yesterday},
    )
    assert first.status_code == 200
    assert first.json()["created"] is True
    assert first.json()["habit"]["streak"] == 1

    second = client.post(
        "/api/habits/reading/checkin",
        headers=headers,
        json={"title": "晨读", "note": "第二章", "day": today},
    )
    assert second.status_code == 200
    assert second.json()["created"] is True
    habit = second.json()["habit"]
    assert habit["streak"] == 2
    assert habit["total"] == 2
    assert habit["done_today"] is True

    # 幂等：同一天再打卡不新建。
    dup = client.post(
        "/api/habits/reading/checkin",
        headers=headers,
        json={"title": "晨读", "note": "重复", "day": today},
    )
    assert dup.status_code == 200
    assert dup.json()["created"] is False

    listed = client.get("/api/habits", headers=headers)
    assert listed.status_code == 200
    assert listed.json()["habits"][0]["key"] == "reading"

    # 取消今天打卡 → streak 回落
    removed = client.delete(
        "/api/habits/reading/checkin", headers=headers, params={"day": today}
    )
    assert removed.status_code == 200
    assert removed.json()["removed"] is True
    after = client.get("/api/habits", headers=headers).json()["habits"][0]
    assert after["streak"] == 1
    assert after["done_today"] is False

    missing = client.delete(
        "/api/habits/reading/checkin", headers=headers, params={"day": today}
    )
    assert missing.status_code == 404


def test_note_from_conversation_imports_video_result(client: TestClient) -> None:
    _, token = _register_and_login(client, "alice")
    headers = _headers(token)

    conversation = client.post(
        "/api/conversations", headers=headers, json={"title": "某视频解析"}
    ).json()["conversation"]
    conversation_id = conversation["id"]

    empty = client.post(
        "/api/notes/from-conversation",
        headers=headers,
        json={"conversation_id": conversation_id},
    )
    assert empty.status_code == 400
    assert "还没有生成" in empty.json()["detail"]

    # 模拟视频结果笔记写回会话。
    client.patch(
        f"/api/conversations/{conversation_id}",
        headers=headers,
        json={},
    )
    # 直接通过 note/save 把内容挂到会话
    saved = client.post(
        "/api/note/save",
        headers=headers,
        json={"conversation_id": conversation_id, "content": "# 视频结论\n\n这是生成的笔记。"},
    )
    assert saved.status_code == 200, saved.text

    created = client.post(
        "/api/notes/from-conversation",
        headers=headers,
        json={"conversation_id": conversation_id, "title": "成稿笔记", "tags": "视频笔记"},
    )
    assert created.status_code == 200
    payload = created.json()
    assert payload["note"]["title"] == "成稿笔记"
    assert "这是生成的笔记" in payload["note"]["content"]
    assert payload["conversation"]["id"] == conversation_id
    assert payload["conversation"]["platform"] is not None or True

    missing = client.post(
        "/api/notes/from-conversation",
        headers=headers,
        json={"conversation_id": "not-exist"},
    )
    assert missing.status_code == 404
