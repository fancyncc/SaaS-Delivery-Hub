"""Read-only material checks, with customer and project authorization."""

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from backend.chat_routes import customer
from backend.tools.materials import check_brief

router = APIRouter(prefix="/api", tags=["implementation-tools"])


class BriefRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    draft: dict = Field(max_length=30)


@router.post("/project-briefs/check")
async def check(payload: BriefRequest, user=Depends(customer)):
    return {"data": check_brief(payload.draft)}
