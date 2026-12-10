"""API endpoint for the planner (POST /api/v1/plan)."""

import asyncio
import logging
from typing import Annotated

import anyio
import openai
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routers.knowledge import AI_NOT_CONFIGURED, AI_UNAVAILABLE
from app.config import LLM_PLAN_RESERVE_TOKENS, RATE_LIMIT_PLAN, SYNTHETIC_CALENDAR_ENABLED
from app.dependencies import get_db
from app.knowledge.assistant import AssistantNotConfiguredError
from app.knowledge.budget import (
    BudgetExceededError,
    reconcile_llm_usage,
    refund_llm_reservation,
    reserve_llm_budget,
)
from app.limiter import limiter
from app.models.user import User
from app.planner.connector import SyntheticCalendarConnector
from app.planner.service import create_plan
from app.schemas.plan import PlanRequest, PlanResponse
from app.security import get_confirmed_user

ROUTER_TAG = "plan"

router = APIRouter(
    tags=[ROUTER_TAG],
    responses={401: {"description": "Not authenticated"}},
)

logger = logging.getLogger(__name__)


@router.post(
    "/plan", response_model=PlanResponse, responses={503: {"description": AI_NOT_CONFIGURED}}
)
@limiter.limit(RATE_LIMIT_PLAN)
async def plan(
    plan_in: PlanRequest,
    request: Request,
    response: Response,
    current_user: Annotated[User, Depends(get_confirmed_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> PlanResponse:
    """Return a ranked, time-bucketed plan across the user's open tasks."""
    # Snapshot the user id: create_plan releases the pooled connection with a
    # rollback that expires every ORM instance — any later attribute access on
    # current_user (e.g. logging) would trigger a lazy refresh outside a
    # greenlet context (audit #27).
    user_id = current_user.id
    logger.info("POST /plan - %s", user_id)

    # Per-user daily spend cap (audit #29; ADR 0002): reserved atomically via
    # a conditional UPDATE that commits before any provider call, so
    # concurrent requests can never oversubscribe the cap.
    try:
        reserved_day = await reserve_llm_budget(db, user_id, LLM_PLAN_RESERVE_TOKENS)
    except BudgetExceededError as exc:
        raise HTTPException(
            status_code=429,
            detail="Daily AI usage limit reached. Try again tomorrow.",
        ) from exc

    try:
        # Ctor lives inside the try so a future raisable connector cannot
        # leak the reservation above.
        connector = SyntheticCalendarConnector() if SYNTHETIC_CALENDAR_ENABLED else None
        result = await create_plan(
            db,
            user_id,
            plan_in.available_minutes,
            plan_in.limit,
            connector,
        )
    except AssistantNotConfiguredError as exc:
        logger.warning("plan not configured for user=%s: %s", user_id, exc)
        await refund_llm_reservation(db, user_id, LLM_PLAN_RESERVE_TOKENS, day=reserved_day)
        raise HTTPException(status_code=503, detail=AI_NOT_CONFIGURED) from exc
    except openai.APIError as exc:
        logger.warning("plan unavailable for user=%s: %s", user_id, exc)
        await refund_llm_reservation(db, user_id, LLM_PLAN_RESERVE_TOKENS, day=reserved_day)
        raise HTTPException(status_code=503, detail=AI_UNAVAILABLE) from exc
    except RuntimeError as exc:
        # Embedding path raises RuntimeError when the OpenAI key is missing.
        logger.warning("plan not configured (embeddings) user=%s: %s", user_id, exc)
        await refund_llm_reservation(db, user_id, LLM_PLAN_RESERVE_TOKENS, day=reserved_day)
        raise HTTPException(status_code=503, detail=AI_NOT_CONFIGURED) from exc
    except asyncio.CancelledError:
        # Disconnect/shutdown skips `except Exception` entirely. The provider
        # call is usually already in flight (tokens consumed server-side), so
        # the estimate stands — release the pooled connection under a shield,
        # then let the cancellation propagate.
        try:
            with anyio.CancelScope(shield=True):
                await db.rollback()
        except Exception:
            logger.exception("plan cancellation cleanup failed for user=%s", user_id)
        raise
    except Exception:
        # Any other failure after the reserve would leak the prepaid tokens
        # until UTC rollover (phantom 429s) — refund before propagating. A
        # DB-originated failure poisons the session's transaction, so roll
        # back first; a failing refund must not mask the original error.
        logger.exception("plan failed for user=%s", user_id)
        try:
            await db.rollback()
            await refund_llm_reservation(db, user_id, LLM_PLAN_RESERVE_TOKENS, day=reserved_day)
        except Exception:
            logger.exception("plan reservation refund failed for user=%s", user_id)
        raise

    # Reconcile the reservation to actual spend (flush-only); the final
    # commit below persists it. A rule short-circuit never reached the
    # provider so the whole estimate refunds; a provider that omits usage
    # reconciles at the reserved amount (conservative, never under-bills).
    actual = 0 if result.model == "rule" else (result.total_tokens or LLM_PLAN_RESERVE_TOKENS)
    await reconcile_llm_usage(db, user_id, LLM_PLAN_RESERVE_TOKENS, actual, day=reserved_day)
    await db.commit()
    return result
