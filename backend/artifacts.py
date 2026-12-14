"""Plan artifact storage helpers, independent of business implementation tools."""
import hashlib
import json


def digest(value):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


async def artifact_visible(session, artifact):
    from fastapi import HTTPException

    from backend.models import AgentRun
    from backend.project_planning.checks import sources
    from backend.project_planning.schemas import KIND
    if not artifact.run_id:
        return False
    run = await session.get(AgentRun, artifact.run_id)
    if not run or run.workflow_kind != KIND:
        return False
    try:
        await sources(session, run)
        if (run.state.get("planning") or {}).get("governance_version"):
            from backend.project_planning.checks import current_review, state_for
            if run.status != "succeeded":
                return False
            await current_review(session, run, state_for(run), locked=False)
    except HTTPException:
        return False
    return True
