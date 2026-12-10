"""Regression tests for full-loop ponytail audit findings."""

from datetime import date, datetime, timedelta, timezone
from typing import Any

import numpy as np
import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.knowledge.budget import (
    reconcile_llm_usage,
    refund_llm_reservation,
    reserve_llm_budget,
)
from app.knowledge.retrieval import UserKnowledgeIndex
from app.models.breakdown import BreakdownAnswer
from app.models.budget import LlmUsageReservation
from app.models.knowledge import SourceType, TaskKnowledge
from app.models.task import SubTask, Task
from app.security import claim_reset_token, create_reset_token
from app.sync.lww import merge_payload
from app.tasks import _process_reminders_async, _redacted_endpoint
from tests.conftest import TestSessionLocal
from tests.test_sync_api import confirm_user, login_user, post_sync, register_user


@pytest.mark.anyio
async def test_delete_task_with_breakdown_and_subtasks_under_fk_constraints(
    db: AsyncSession, async_client: AsyncClient
) -> None:
    """Tasks with BreakdownAnswer and SubTask rows delete cleanly via REST, /sync, and project delete."""
    user = await register_user(db, async_client, "fk_del", "fk_del@example.com")
    await confirm_user(db, user)
    token = await login_user(async_client, user)
    headers = {"Authorization": f"Bearer {token}"}

    # Enable SQLite FK enforcement on the test session to catch Postgres-only FK errors.
    await db.execute(text("PRAGMA foreign_keys = ON"))

    t1 = (
        await async_client.post(
            "/api/v1/tasks/", json={"title": "Task with breakdown"}, headers=headers
        )
    ).json()
    db.add(
        BreakdownAnswer(
            user_id=user["id"],
            context_task_id=t1["id"],
            answer="{}",
            model="gpt",
            prompt_tokens=1,
            completion_tokens=1,
            total_tokens=2,
        )
    )
    await db.commit()

    del_resp = await async_client.delete(f"/api/v1/tasks/{t1['id']}", headers=headers)
    assert del_resp.status_code == 200

    # Bulk SQL delete via /sync on a task that has subtasks.
    t2 = (
        await async_client.post(
            "/api/v1/tasks/", json={"title": "Sync delete parent"}, headers=headers
        )
    ).json()
    sub = SubTask(user_id=user["id"], task_id=t2["id"], title="Child subtask")
    db.add(sub)
    await db.commit()

    future_ts = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    sync_resp = await post_sync(
        async_client,
        token,
        {
            "changes": [
                {
                    "entity": "task",
                    "id": t2["id"],
                    "op": "delete",
                    "payload": {},
                    "client_updated_at": future_ts,
                }
            ]
        },
    )
    assert len(sync_resp["applied"]) == 1
    assert (
        await db.execute(select(SubTask).where(SubTask.task_id == t2["id"]))
    ).scalar_one_or_none() is None

    # Project delete with delete_tasks=true cascades through Task -> BreakdownAnswer & SubTask.
    proj = (
        await async_client.post("/api/v1/projects/", json={"name": "CascadeProj"}, headers=headers)
    ).json()
    t3 = (
        await async_client.post(
            "/api/v1/tasks/",
            json={"title": "Project cascade parent", "project_id": proj["id"]},
            headers=headers,
        )
    ).json()
    db.add(SubTask(user_id=user["id"], task_id=t3["id"], title="Proj child subtask"))
    db.add(
        BreakdownAnswer(
            user_id=user["id"],
            context_task_id=t3["id"],
            answer="{}",
            model="gpt",
            prompt_tokens=1,
            completion_tokens=1,
            total_tokens=2,
        )
    )
    await db.commit()

    del_proj = await async_client.delete(
        f"/api/v1/projects/{proj['id']}?delete_tasks=true", headers=headers
    )
    assert del_proj.status_code == 200
    assert (await db.execute(select(Task).where(Task.id == t3["id"]))).scalar_one_or_none() is None
    assert (
        await db.execute(select(SubTask).where(SubTask.task_id == t3["id"]))
    ).scalar_one_or_none() is None
    assert (
        await db.execute(select(BreakdownAnswer).where(BreakdownAnswer.context_task_id == t3["id"]))
    ).scalar_one_or_none() is None


@pytest.mark.anyio
async def test_sync_and_delete_project_invalidate_task_cache(
    db: AsyncSession, async_client: AsyncClient, mocker: Any
) -> None:
    """Both POST /sync (when applied) and DELETE /projects/{id} invalidate task cache."""
    user = await register_user(db, async_client, "cache_inv", "cache_inv@example.com")
    await confirm_user(db, user)
    token = await login_user(async_client, user)
    headers = {"Authorization": f"Bearer {token}"}

    inv_sync = mocker.patch("app.api.routers.sync.invalidate_task_cache")
    inv_proj = mocker.patch("app.api.routers.project.invalidate_task_cache")
    del_keys_sync = mocker.patch("app.api.routers.sync.delete_cached_user_keys")

    task = (
        await async_client.post("/api/v1/tasks/", json={"title": "Cached"}, headers=headers)
    ).json()
    future_ts = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    await post_sync(
        async_client,
        token,
        {
            "changes": [
                {
                    "entity": "task",
                    "id": task["id"],
                    "op": "update",
                    "payload": {"title": "Updated via sync"},
                    "client_updated_at": future_ts,
                }
            ]
        },
    )
    inv_sync.assert_called_once_with(user["id"])
    del_keys_sync.assert_called_once()

    proj = (
        await async_client.post("/api/v1/projects/", json={"name": "TempProj"}, headers=headers)
    ).json()
    inv_proj.assert_not_called()

    upd_proj = await async_client.put(
        f"/api/v1/projects/{proj['id']}", json={"name": "TempProj2"}, headers=headers
    )
    assert upd_proj.status_code == 200
    inv_proj.assert_not_called()

    reorder_proj = await async_client.post(
        "/api/v1/projects/reorder", json=[proj["id"]], headers=headers
    )
    assert reorder_proj.status_code == 200
    inv_proj.assert_not_called()

    del_proj = await async_client.delete(
        f"/api/v1/projects/{proj['id']}?delete_tasks=true", headers=headers
    )
    assert del_proj.status_code == 200
    inv_proj.assert_called_once_with(user["id"])


@pytest.mark.anyio
async def test_project_duplicate_rename_returns_400_and_sync_conflict(
    db: AsyncSession, async_client: AsyncClient
) -> None:
    """Renaming a project to an existing name returns 400 in REST and conflict in /sync."""
    user = await register_user(db, async_client, "proj_dup", "proj_dup@example.com")
    await confirm_user(db, user)
    token = await login_user(async_client, user)
    headers = {"Authorization": f"Bearer {token}"}

    p1 = (
        await async_client.post("/api/v1/projects/", json={"name": "Alpha"}, headers=headers)
    ).json()
    p2 = (
        await async_client.post("/api/v1/projects/", json={"name": "Beta"}, headers=headers)
    ).json()

    put_resp = await async_client.put(
        f"/api/v1/projects/{p2['id']}", json={"name": "Alpha"}, headers=headers
    )
    assert put_resp.status_code == 400

    future_ts = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    sync_resp = await post_sync(
        async_client,
        token,
        {
            "changes": [
                {
                    "entity": "project",
                    "id": p2["id"],
                    "op": "update",
                    "payload": {"name": "Alpha"},
                    "client_updated_at": future_ts,
                }
            ]
        },
    )
    assert len(sync_resp["conflicts"]) == 1
    assert sync_resp["conflicts"][0]["id"] == p2["id"]
    assert p1["id"] != p2["id"]


def test_merge_payload_parses_due_date_string_to_datetime() -> None:
    """ISO due_date strings are converted to UTC-aware datetime objects for asyncpg compatibility."""
    merged = merge_payload(
        {"due_date": "2026-12-10T12:00:00Z", "title": "x"}, {"due_date", "title"}
    )
    assert isinstance(merged["due_date"], datetime)
    assert merged["due_date"].tzinfo == timezone.utc

    merged_naive = merge_payload({"due_date": "2026-12-10T12:00:00"}, {"due_date"})
    assert isinstance(merged_naive["due_date"], datetime)
    assert merged_naive["due_date"].tzinfo == timezone.utc


@pytest.mark.anyio
async def test_planner_batches_hint_embeddings_once(
    db: AsyncSession, async_client: AsyncClient, mocker: Any
) -> None:
    """Multiple unestimated tasks trigger at most one batched aembed_texts call."""
    user = await register_user(db, async_client, "plan_batch", "plan_batch@example.com")
    await confirm_user(db, user)
    token = await login_user(async_client, user)
    headers = {"Authorization": f"Bearer {token}"}

    # Seed one history chunk so the index is non-empty and exercises aembed_texts.
    hist_task = Task(
        title="Past work",
        completed=True,
        created_at=datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc),
        updated_at=datetime(2026, 1, 1, 10, 45, tzinfo=timezone.utc),
        user_id=user["id"],
    )
    db.add(hist_task)
    await db.flush()
    knowledge = TaskKnowledge(
        user_id=user["id"],
        task_id=hist_task.id,
        source_type=SourceType.HISTORY,
        title="Past work",
        content="Past work",
        extra_metadata={"duration_minutes": 45},
    )
    db.add(knowledge)
    await db.flush()
    await UserKnowledgeIndex().ingest_chunks(
        db,
        user_id=user["id"],
        task_id=hist_task.id,
        knowledge_id=knowledge.id,
        text_chunks=["Past work"],
        embeddings=np.ones((1, 4), dtype=np.float32),
    )
    await db.commit()

    for idx in range(3):
        resp = await async_client.post(
            "/api/v1/tasks/", json={"title": f"Open task {idx}"}, headers=headers
        )
        assert resp.status_code == 201

    embed_spy = mocker.patch(
        "app.knowledge.retrieval.aembed_texts",
        side_effect=lambda texts: np.ones((len(texts), 4), dtype=np.float32),
    )
    fake_msg = type("Msg", (), {"content": '{"buckets": []}'})()
    fake_choice = type("Choice", (), {"message": fake_msg})()
    fake_usage = type(
        "Usage", (), {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
    )()
    fake_resp = type("Resp", (), {"choices": [fake_choice], "usage": fake_usage})()
    fake_client = mocker.MagicMock()
    fake_client.chat.completions.create.return_value = fake_resp
    mocker.patch("app.knowledge.assistant._openai_client", return_value=fake_client)

    plan_resp = await async_client.post(
        "/api/v1/plan", json={"available_minutes": 120}, headers=headers
    )
    assert plan_resp.status_code == 200
    assert embed_spy.call_count == 1
    assert len(embed_spy.call_args[0][0]) == 3


@pytest.mark.anyio
async def test_budget_reconcile_and_refund_across_utc_midnight_rollover(
    db: AsyncSession, async_client: AsyncClient, mocker: Any
) -> None:
    """Reservations booked at 23:59 UTC reconcile and refund against reserved day at 00:01 UTC."""
    user = await register_user(db, async_client, "midnight", "midnight@example.com")
    user_id = user["id"]
    mocker.patch("app.knowledge.budget.LLM_DAILY_TOKEN_BUDGET", 10_000)

    day_one = date(2026, 12, 10)
    day_two = date(2026, 12, 11)
    mocker.patch("app.knowledge.budget._utc_today", return_value=day_one)
    reserved_day = await reserve_llm_budget(db, user_id, 500)
    assert reserved_day == day_one

    # Clock rolls over to day_two before reconcile / refund runs.
    mocker.patch("app.knowledge.budget._utc_today", return_value=day_two)
    await reconcile_llm_usage(db, user_id, 500, 350, day=reserved_day)
    await db.commit()

    await refund_llm_reservation(db, user_id, 50, day=reserved_day)

    async with TestSessionLocal() as fresh:
        row = (
            await fresh.execute(
                select(LlmUsageReservation).where(
                    LlmUsageReservation.user_id == user_id,
                    LlmUsageReservation.day == day_one,
                )
            )
        ).scalar_one()
        assert row.reserved_tokens == 300


@pytest.mark.anyio
async def test_process_reminders_closes_db_session_before_push_and_email(
    db: AsyncSession, confirmed_user: dict[str, Any], mocker: Any
) -> None:
    """Reminder sweep closes its DB session before dispatching push and email I/O."""
    now = datetime.now(timezone.utc)
    db.add(Task(title="Session release test", user_id=confirmed_user["id"], due_date=now))
    await db.commit()

    events: list[str] = []

    class _SpySession:
        def __init__(self) -> None:
            self._inner = TestSessionLocal()

        async def __aenter__(self) -> Any:
            events.append("db_open")
            return await self._inner.__aenter__()

        async def __aexit__(self, *exc: Any) -> Any:
            events.append("db_close")
            return await self._inner.__aexit__(*exc)

    mocker.patch("app.tasks.AsyncSessionLocal", new=lambda: _SpySession())
    mocker.patch(
        "app.tasks._send_push_notification_async",
        side_effect=lambda *a, **kw: events.append("push"),
    )
    mocker.patch(
        "app.tasks._send_confirmation_email_async",
        side_effect=lambda *a, **kw: events.append("email"),
    )

    await _process_reminders_async()
    assert events == ["db_open", "db_close", "push", "email"]


@pytest.mark.anyio
async def test_reset_password_token_cannot_be_replayed(
    db: AsyncSession, async_client: AsyncClient, mocker: Any
) -> None:
    """Password reset token is atomically claimed on first use and rejected on replay."""
    user = await register_user(db, async_client, "reset_once", "reset_once@example.com")
    token = create_reset_token(user["id"])

    claimed_tokens: set[str] = set()

    async def _fake_claim(tok: str, expires_in: int) -> bool:
        if tok in claimed_tokens:
            return False
        claimed_tokens.add(tok)
        return True

    mocker.patch("app.api.routers.user.claim_reset_token", side_effect=_fake_claim)

    first = await async_client.post(
        "/api/v1/users/reset-password",
        json={"token": token, "new_password": "NewPassword123!"},
    )
    assert first.status_code == 200

    replay = await async_client.post(
        "/api/v1/users/reset-password",
        json={"token": token, "new_password": "AnotherPassword123!"},
    )
    assert replay.status_code == 400


@pytest.mark.anyio
async def test_reset_password_fails_closed_on_redis_outage(
    db: AsyncSession, async_client: AsyncClient, mocker: Any
) -> None:
    """When Redis is unavailable, claim_reset_token fails closed and reset-password returns 503."""
    user = await register_user(db, async_client, "reset_down", "reset_down@example.com")
    token = create_reset_token(user["id"])

    mocker.patch("app.security.get_redis_client", return_value=None)
    with pytest.raises(RuntimeError):
        await claim_reset_token(token, expires_in=600)

    resp = await async_client.post(
        "/api/v1/users/reset-password",
        json={"token": token, "new_password": "NewPassword123!"},
    )
    assert resp.status_code == 503


@pytest.mark.anyio
async def test_reset_password_releases_claim_on_db_commit_failure(
    db: AsyncSession, async_client: AsyncClient, mocker: Any
) -> None:
    """A DB commit failure releases the Redis reset-token claim instead of burning the token."""
    user = await register_user(db, async_client, "reset_rel", "reset_rel@example.com")
    token = create_reset_token(user["id"])

    mocker.patch("app.api.routers.user.claim_reset_token", return_value=True)
    release_spy = mocker.patch("app.api.routers.user.release_reset_token")
    mocker.patch.object(AsyncSession, "commit", side_effect=RuntimeError("db boom"))

    with pytest.raises(RuntimeError, match="db boom"):
        await async_client.post(
            "/api/v1/users/reset-password",
            json={"token": token, "new_password": "NewPassword123!"},
        )
    release_spy.assert_awaited_once_with(token)


def test_redacted_endpoint_strips_userinfo_and_handles_malformed_urls() -> None:
    """Push endpoint redaction drops URL userinfo and never raises on malformed URLs."""
    assert (
        _redacted_endpoint("https://user:secret@fcm.googleapis.com/fcm/send/cap-token")
        == "https://fcm.googleapis.com/..."
    )
    assert _redacted_endpoint("https://[::1") == "<redacted>"
    assert _redacted_endpoint("not-a-url") == "<redacted>"


def test_openai_clients_disable_retries(mocker: Any) -> None:
    """All OpenAI/AsyncOpenAI constructors set max_retries=0 so timeout is a hard cap."""
    from app.knowledge import assistant, embeddings, voice

    mocker.patch.object(assistant, "LLM_PROVIDER", "openai")
    mocker.patch.object(assistant, "OPENAI_API_KEY", "sk-test")
    mocker.patch.object(assistant, "GROQ_API_KEY", "gsk-test")
    mocker.patch.object(embeddings, "OPENAI_API_KEY", "sk-test")
    mocker.patch.object(embeddings, "JINA_API_KEY", "jina-test")
    mocker.patch.object(voice, "GROQ_API_KEY", "gsk-test")
    voice._stt_client.cache_clear()

    assert assistant._openai_client().max_retries == 0
    assert assistant._async_openai_client().max_retries == 0
    mocker.patch.object(assistant, "LLM_PROVIDER", "groq")
    assert assistant._openai_client().max_retries == 0
    assert assistant._async_openai_client().max_retries == 0

    assert embeddings._openai_client().max_retries == 0
    assert embeddings._jina_client().max_retries == 0
    assert voice._stt_client().max_retries == 0
    voice._stt_client.cache_clear()
