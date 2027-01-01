"""Authenticated evolution review API: proposals, artifacts, approval and rollback."""
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from multiclaw.api.dependencies import tenant_context
from multiclaw.evolution.errors import EvolutionConflict, EvolutionNotFound
from multiclaw.evolution.runners import validate_verifier_command
from multiclaw.security.redaction import redact

router = APIRouter(prefix="/api/evolution")


class ApproveBody(BaseModel):
    expected_version: int = Field(ge=1)
    expected_digest: str = Field(min_length=71, max_length=71)


class VersionBody(BaseModel):
    expected_version: int = Field(ge=1)


def _service(request: Request):
    service = getattr(request.app.state, "evolution", None)
    if service is None or not service.enabled:
        raise HTTPException(503, "Evolution is disabled")
    return service


def _failure(error: Exception) -> HTTPException:
    # Cross-tenant and missing resources are indistinguishable (404).
    if isinstance(error, EvolutionNotFound):
        return HTTPException(404, "evolution resource not found")
    return HTTPException(409, str(error))


@router.get("/overview")
async def overview(request: Request, context=Depends(tenant_context)):
    settings = request.app.state.settings.evolution
    base = {"enabled": settings.enabled, "mode": settings.mode, "allowed_tiers": settings.allowed_tiers}
    service = getattr(request.app.state, "evolution", None)
    if service is None or not service.enabled:
        return base | {"enabled": False, "pending": 0, "active_artifacts": 0}
    registry = service.registry
    proposals = await registry.list_proposals(context, "verified", 200)
    active = await registry.list_artifacts(context, active_only=True)
    anchors = await registry.list_anchors(context, status="active")
    return base | {"pending": len(proposals), "active_artifacts": len(active),
                   "active_anchors": len(anchors),
                   "search_tokens_today": await registry.search_tokens_today(context),
                   "daily_token_budget": settings.daily_token_budget}


@router.get("/proposals")
async def list_proposals(request: Request, status: str | None = None, context=Depends(tenant_context)):
    return {"proposals": redact(await _service(request).registry.list_proposals(context, status))}


@router.get("/proposals/{proposal_id}")
async def get_proposal(proposal_id: str, request: Request, context=Depends(tenant_context)):
    registry = _service(request).registry
    try:
        proposal = await registry.get_proposal(context, proposal_id)
    except EvolutionNotFound as error:
        raise _failure(error) from None
    return redact(proposal | {"verifications": await registry.verifications(context, proposal_id)})


@router.post("/proposals/{proposal_id}/approve")
async def approve(proposal_id: str, body: ApproveBody, request: Request, context=Depends(tenant_context)):
    try:
        artifact = await _service(request).approve(
            context, proposal_id, expected_version=body.expected_version, expected_digest=body.expected_digest)
    except (EvolutionNotFound, EvolutionConflict) as error:
        raise _failure(error) from None
    return redact(artifact)


@router.post("/proposals/{proposal_id}/reject")
async def reject(proposal_id: str, body: VersionBody, request: Request, context=Depends(tenant_context)):
    try:
        return redact(await _service(request).reject(context, proposal_id, expected_version=body.expected_version))
    except (EvolutionNotFound, EvolutionConflict) as error:
        raise _failure(error) from None


@router.get("/artifacts")
async def list_artifacts(request: Request, tier: str | None = None, context=Depends(tenant_context)):
    return {"artifacts": redact(await _service(request).registry.list_artifacts(context, tier=tier))}


@router.post("/artifacts/{artifact_id}/rollback")
async def rollback(artifact_id: str, body: VersionBody, request: Request, context=Depends(tenant_context)):
    try:
        return redact(await _service(request).rollback(context, artifact_id, expected_version=body.expected_version))
    except (EvolutionNotFound, EvolutionConflict) as error:
        raise _failure(error) from None


class PreferenceBody(BaseModel):
    content: str = Field(min_length=1, max_length=500)
    trigger_signature: str = Field(default="general", max_length=80)


def _tier2(request: Request):
    service = _service(request)
    if not service.tier2_enabled:
        raise HTTPException(503, "Tier 2 experiences are disabled")
    return service


@router.get("/experiences")
async def list_experiences(request: Request, status: str | None = None, context=Depends(tenant_context)):
    service = _service(request)
    if not service.tier2_enabled:
        return {"experiences": []}
    return {"experiences": redact(await service.experiences.list(context, status=status))}


@router.post("/experiences")
async def add_preference(body: PreferenceBody, request: Request, context=Depends(tenant_context)):
    """Users may only declare preferences; verified lessons require objective run evidence."""
    try:
        return redact(await _tier2(request).experiences.add(
            context, kind="preference", trigger_signature=body.trigger_signature, content=body.content))
    except EvolutionConflict as error:
        raise _failure(error) from None


@router.post("/experiences/{experience_id}/retire")
async def retire_experience(experience_id: str, body: VersionBody, request: Request,
                            context=Depends(tenant_context)):
    try:
        return redact(await _tier2(request).experiences.retire(
            context, experience_id, expected_version=body.expected_version))
    except (EvolutionNotFound, EvolutionConflict) as error:
        raise _failure(error) from None


class AnchorBody(BaseModel):
    task_prompt: str = Field(min_length=1, max_length=2000)
    verifier_command: str = Field(min_length=1, max_length=500)
    domain_tag: str = Field(default="general", max_length=48)
    source_run_id: str | None = Field(default=None, max_length=64)


@router.get("/anchors")
async def list_anchors(request: Request, status: str | None = None, context=Depends(tenant_context)):
    return {"anchors": redact(await _service(request).registry.list_anchors(context, status=status))}


@router.post("/anchors")
async def create_anchor(body: AnchorBody, request: Request, context=Depends(tenant_context)):
    """Register a golden regression anchor owned by the human operator (never generated by proposer)."""
    try:
        cmd = validate_verifier_command(body.verifier_command)
        return redact(await _service(request).registry.add_anchor(
            context, task_prompt=body.task_prompt, verifier_command=cmd,
            domain_tag=body.domain_tag, source_run_id=body.source_run_id))
    except (EvolutionNotFound, EvolutionConflict) as error:
        raise _failure(error) from None


@router.post("/anchors/{anchor_id}/retire")
async def retire_anchor(anchor_id: str, request: Request, context=Depends(tenant_context)):
    try:
        return redact(await _service(request).registry.retire_anchor(context, anchor_id))
    except (EvolutionNotFound, EvolutionConflict) as error:
        raise _failure(error) from None


class ParamsBody(BaseModel):
    trace_id: str = Field(min_length=1, max_length=64)
    params: dict[str, int]
    rationale: str = Field(default="", max_length=1000)


@router.get("/params/specs")
async def param_specs(request: Request, context=Depends(tenant_context)):
    del context
    from multiclaw.evolution.harness_params import param_specs_metadata

    _service(request)
    return {"specs": param_specs_metadata(request.app.state.settings)}


@router.post("/params/proposals")
async def propose_params(body: ParamsBody, request: Request, context=Depends(tenant_context)):
    """Submit a Tier 3a harness-parameter candidate; gated by the external benchmark, manual approval only."""
    try:
        return redact(await _service(request).propose_params(
            context, trace_id=body.trace_id, params=body.params, rationale=body.rationale))
    except (EvolutionNotFound, EvolutionConflict) as error:
        raise _failure(error) from None
