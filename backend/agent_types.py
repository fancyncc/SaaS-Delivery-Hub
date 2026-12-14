"""Cumulative generation budget shared by the seven planning agents."""
from pydantic import BaseModel, ConfigDict


class AgentState(BaseModel):
    model_config = ConfigDict(extra="ignore")
    rounds: int = 0
    tokens_reserved: int = 0
    tokens_estimated: int = 0
    tokens_actual: int = 0
    tokens_unsettled: int = 0
    resume_count: int = 0
