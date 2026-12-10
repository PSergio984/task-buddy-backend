"""API endpoint for the task-breakdown bot (POST /api/v1/breakdown)."""

import asyncio
import logging
from typing import Annotated, Optional

import anyio
import openai
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routers.knowledge import AI_NOT_CONFIGURED, AI_UNAVAILABLE
from app.config import BREAKDOWN_ENABLED, LLM_BREAKDOWN_RESERVE_TOKENS, RATE_LIMIT_BREAKDOWN
from app.crud.breakdown import create_breakdown_answer
from app.dependencies import get_db
from app.knowledge.assistant import AssistantNotConfiguredError
from app.knowledge.breakdown import (
    build_breakdown_prompt,
    fetch_memory_hints,
    generate_breakdown,
)
from app.knowledge.budget import (
    BudgetExceededError,
    reconcile_llm_usage,
    refund_llm_reservation,
    reserve_llm_budget,
)
from app.limiter import limiter
from app.models.task import Task
from app.models.user import User
from app.schemas.breakdown import BreakdownRequest, BreakdownResponse
from app.security import get_confirmed_user

ROUTER_TAG = "breakdown"

router = APIRouter(
    tags=[ROUTER_TAG],
    responses={401: {"description": "Not authenticated"}},
)

logger = logging.getLogger(__name__)


async def _load_context_fields(
    db: AsyncSession, user_id: int, context_task_id: Optional[int]
) -> tuple[Optional[int], Optional[str], Optional[str]]:
    """Snapshot the optional context task's fields for the prompt."""
    if context_task_id is None:
        return None, None, None
    result = await db.execute(
        select(Task).where(Task.id == context_task_id, Task.user_id == user_id)
    )
    context_task = result.scalar_one_or_none()
    if context_task is None:
        return None, None, None
    return context_task.id, context_task.title, context_task.description


@router.post(
    "/breakdown",
    response_model=BreakdownResponse,
    responses={
        404: {"description": "Breakdown feature is disabled"},
        503: {"description": AI_NOT_CONFIGURED},
    },
)
@limiter.limit(RATE_LIMIT_BREAKDOWN)
async def breakdown(
    breakdown_in: BreakdownRequest,
    request: Request,
    response: Response,
    current_user: Annotated[User, Depends(get_confirmed_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> BreakdownResponse:
    """Propose a task/subtask breakdown for the given text (stateless)."""
    if not BREAKDOWN_ENABLED:
        raise HTTPException(status_code=404, detail="Breakdown feature is disabled")

    # Snapshot the user id before the LLM call releases the pooled connection
    # with a rollback that expires every ORM instance (audit #27).
    user_id = current_user.id
    logger.info("POST /breakdown - %s", user_id)

    # Per-user daily spend cap (audit #29; ADR 0002): reserved atomically via
    # a conditional UPDATE that commits before any provider call, so
    # concurrent requests can never oversubscribe the cap.
    try:
        reserved_day = await reserve_llm_budget(db, user_id, LLM_BREAKDOWN_RESERVE_TOKENS)
    except BudgetExceededError as exc:
        raise HTTPException(
            status_code=429,
            detail="Daily AI usage limit reached. Try again tomorrow.",
        ) from exc

    provider_started = False
    try:
        # Kept inside the try: a failure between the reserve and the provider
        # call would leak the reserved tokens until UTC rollover (phantom
        # 429s) — same reservation-window discipline as the import router.
        context_task_id, context_title, context_description = await _load_context_fields(
            db, user_id, breakdown_in.context_task_id
        )

        memory_hints = await fetch_memory_hints(db, user_id, breakdown_in.text)
        prompt = build_breakdown_prompt(
            breakdown_in.text,
            context_title=context_title,
            context_description=context_description,
            memory_hints=memory_hints,
            focus_task_title=breakdown_in.focus_task_title,
            focus_task_number=breakdown_in.focus_task_number,
        )

        # Release the pooled connection before the seconds-long LLM call: the
        # rollback expires ORM instances, which is why user_id/context fields
        # were snapshotted above (audit #27 pattern, mirrors planner service).
        await db.rollback()

        provider_started = True
        proposal, record, answer_text = await generate_breakdown(prompt)
    except (AssistantNotConfiguredError, openai.APIError) as exc:
        import os

        if os.getenv("ENABLE_DEV_MOCK_LLM") == "1" and isinstance(exc, AssistantNotConfiguredError):
            import json

            from app.knowledge.breakdown import (
                BreakdownProposal,
                BreakdownSubtaskProposal,
                BreakdownTaskProposal,
            )
            from app.knowledge.records import LLMCallRecord

            mock_proposal = BreakdownProposal(
                tasks=[
                    BreakdownTaskProposal(
                        title=context_title or "Finalize Q3 Infrastructure Audit",
                        estimated_effort_minutes=60,
                        subtasks=[
                            BreakdownSubtaskProposal(
                                title="Review AWS billing and cost allocations"
                            ),
                            BreakdownSubtaskProposal(
                                title="Identify idle compute and unattached EBS volumes"
                            ),
                            BreakdownSubtaskProposal(
                                title="Draft cost-saving remediation proposal"
                            ),
                        ],
                    )
                ],
                reason=None,
            )
            record = LLMCallRecord.zeroed(model="mock-gpt", response_time=0.20)
            record.prompt = prompt
            record.answer = json.dumps(mock_proposal.model_dump(mode="json"))
            answer_text = record.answer
            actual = record.total_tokens or LLM_BREAKDOWN_RESERVE_TOKENS
            await reconcile_llm_usage(
                db, user_id, LLM_BREAKDOWN_RESERVE_TOKENS, actual, day=reserved_day
            )
            await create_breakdown_answer(
                db,
                user_id=user_id,
                answer_text=answer_text,
                record=record,
                input_chars=len(breakdown_in.text),
                context_task_id=context_task_id,
            )
            await db.commit()
            return BreakdownResponse(tasks=mock_proposal.tasks, reason=mock_proposal.reason)
        logger.warning("breakdown unavailable for user=%s: %s", user_id, exc)
        await refund_llm_reservation(db, user_id, LLM_BREAKDOWN_RESERVE_TOKENS, day=reserved_day)
        raise HTTPException(
            status_code=503,
            detail=AI_UNAVAILABLE if isinstance(exc, openai.APIError) else AI_NOT_CONFIGURED,
        ) from exc
    except asyncio.CancelledError:
        # Disconnect/shutdown skips `except Exception` entirely. Before the
        # provider call nothing was consumed — refund; once the call is in
        # flight the tokens are spent server-side — the estimate stands and
        # only the pooled connection needs releasing (under a shield).
        try:
            with anyio.CancelScope(shield=True):
                await db.rollback()
                if not provider_started:
                    await refund_llm_reservation(
                        db, user_id, LLM_BREAKDOWN_RESERVE_TOKENS, day=reserved_day
                    )
        except Exception:
            logger.exception("breakdown cancellation cleanup failed for user=%s", user_id)
        raise
    except Exception:
        # Any other failure after the reserve would leak the prepaid tokens
        # until UTC rollover (phantom 429s) — refund before propagating. A
        # DB-originated failure poisons the session's transaction, so roll
        # back first; a failing refund must not mask the original error.
        logger.exception("breakdown failed for user=%s", user_id)
        try:
            await db.rollback()
            await refund_llm_reservation(
                db, user_id, LLM_BREAKDOWN_RESERVE_TOKENS, day=reserved_day
            )
        except Exception:
            logger.exception("breakdown reservation refund failed for user=%s", user_id)
        raise

    # Reconcile the reservation to actual spend (flush-only); the final
    # commit below persists it. A provider that omits usage reconciles at the
    # reserved amount (conservative, never under-bills).
    actual = record.total_tokens or LLM_BREAKDOWN_RESERVE_TOKENS
    await reconcile_llm_usage(db, user_id, LLM_BREAKDOWN_RESERVE_TOKENS, actual, day=reserved_day)
    await create_breakdown_answer(
        db,
        user_id=user_id,
        answer_text=answer_text,
        record=record,
        input_chars=len(breakdown_in.text),
        context_task_id=context_task_id,
    )
    await db.commit()
    return BreakdownResponse(tasks=proposal.tasks, reason=proposal.reason)
