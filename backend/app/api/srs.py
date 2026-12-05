"""SRS Spaced Repetition active recall flashcard routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from app.config import settings
from app.core.limiter import limiter
from app.dependencies import ServiceContainer, get_container_async
from services.auth_service import get_current_user_from_supabase
from services.personalization.restore_fence import require_restore_replay_complete

# Restore fence (section 26.5.6): SRS cards are derived from personal memory,
# so they stay unserved until erasure replay after a restore is verified.
router = APIRouter(tags=["SRS"], dependencies=[Depends(require_restore_replay_complete)])


class ReviewRequest(BaseModel):
    card_id: str
    rating: int


class GenerateRequest(BaseModel):
    notebook_item_id: str
    query: str
    answer: str


@router.get("/srs/due")
async def get_due_cards(
    limit: int = 20,
    user: dict = Depends(get_current_user_from_supabase),
    container: ServiceContainer = Depends(get_container_async),
):
    """Retrieve due flashcards for the current user."""
    return await container.srs_service.list_due_cards(user["id"], limit=limit)


@router.post("/srs/review")
async def review_card(
    req: ReviewRequest,
    user: dict = Depends(get_current_user_from_supabase),
    container: ServiceContainer = Depends(get_container_async),
):
    """Submit a card review rating (0-5) to update its SM-2 scheduling."""
    card = await container.srs_service.review_card(req.card_id, user["id"], req.rating)
    if not card:
        raise HTTPException(status_code=400, detail="Failed to process card review")
    return card


@router.post("/srs/generate")
@limiter.limit(settings.srs_generation_rate_limit)
async def generate_cards(
    request: Request,
    req: GenerateRequest,
    user: dict = Depends(get_current_user_from_supabase),
    container: ServiceContainer = Depends(get_container_async),
):
    """Generate 2 flashcards from a saved study notebook item."""
    cards = await container.srs_service.generate_cards_from_notebook_item(
        user["id"], query=req.query, answer=req.answer, source_id=req.notebook_item_id
    )
    return {"cards_generated": len(cards), "cards": cards}
