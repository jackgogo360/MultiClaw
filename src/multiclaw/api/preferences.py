"""Authenticated endpoints for model catalog, tenant preferences, capabilities, and usage summary."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from multiclaw.api.dependencies import tenant_context, tenant_uow
from multiclaw.planner.models import PlanningMode
from multiclaw.storage.repositories.preferences import (
    _UNSET,
    PromptTemplateRecord,
    TenantPreferencesRecord,
)
from multiclaw.storage.schema import memory_entries
from multiclaw.storage.uow import TenantUnitOfWork
from multiclaw.tenancy import TenantContext

router = APIRouter(prefix="/api")


class PromptTemplateInput(BaseModel):
    id: str | None = Field(default=None, max_length=64)
    name: str = Field(..., min_length=1, max_length=48)
    title: str | None = Field(default=None, max_length=80)
    content: str = Field(..., min_length=1, max_length=4000)
    description: str = Field(default="", max_length=200)


class PreferencesUpdateRequest(BaseModel):
    default_model: str | None = Field(default=None, max_length=128)
    default_planning_mode: PlanningMode | None = None
    fallback_models: list[str] = Field(default_factory=list, max_length=16)
    disabled_mcp_servers: list[str] = Field(default_factory=list, max_length=64)
    disabled_skills: list[str] = Field(default_factory=list, max_length=128)
    custom_instructions: str | None = Field(default=None, max_length=4000)
    prompt_templates: list[PromptTemplateInput] | None = Field(default=None, max_length=30)


def configured_model_ids(settings) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for candidate in (
        settings.llm.default_model,
        *settings.llm.capability_tags.keys(),
        *settings.llm.model_providers.keys(),
        *getattr(settings.llm, "fallback_models", ()),
    ):
        if isinstance(candidate, str):
            trimmed = candidate.strip()
            if trimmed and trimmed not in seen:
                seen.add(trimmed)
                ordered.append(trimmed)
    return ordered


def _provider_for_model(settings, model_id: str) -> str:
    explicit = getattr(settings.llm, "model_providers", {}) or {}
    if model_id in explicit:
        return str(explicit[model_id])
    return str(settings.llm.default_provider)


def _template_payload(item: PromptTemplateRecord) -> dict[str, Any]:
    return {
        "id": item.id,
        "name": item.name,
        "title": item.title,
        "content": item.content,
        "description": item.description,
    }


def _preferences_payload(record: TenantPreferencesRecord) -> dict[str, Any]:
    return {
        "default_model": record.default_model,
        "default_planning_mode": record.default_planning_mode,
        "fallback_models": list(record.fallback_models),
        "disabled_mcp_servers": list(record.disabled_mcp_servers),
        "disabled_skills": list(record.disabled_skills),
        "custom_instructions": record.custom_instructions,
        "prompt_templates": [_template_payload(item) for item in record.prompt_templates],
        "updated_at": record.updated_at,
    }


@router.get("/models")
async def list_models(
    request: Request,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    settings = request.app.state.settings
    secret_entries = await uow.secrets.list_metadata()
    configured_providers = {
        entry.provider_name
        for entry in secret_entries
        if entry.provider_kind == "llm" and entry.secret_name == "api_key"
    }
    allow_platform = bool(getattr(getattr(settings, "secrets", None), "allow_platform_fallback", False))
    platform_providers = {
        name
        for name, cfg in (getattr(settings.llm, "providers", {}) or {}).items()
        if isinstance(cfg, dict) and str(cfg.get("api_key", "")).strip()
    }
    prefs = await uow.preferences.get()
    active_default = prefs.default_model or settings.llm.default_model
    models = []
    for model_id in configured_model_ids(settings):
        provider = _provider_for_model(settings, model_id)
        available = (
            provider in configured_providers
            or (allow_platform and provider in platform_providers)
        )
        models.append(
            {
                "id": model_id,
                "provider": provider,
                "capability_tags": list((settings.llm.capability_tags or {}).get(model_id, [])),
                "available": available,
                "is_default": model_id == active_default,
            }
        )
    return {
        "default_model": active_default,
        "models": models,
    }


@router.get("/preferences")
async def get_preferences(
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    record = await uow.preferences.get()
    return _preferences_payload(record)


@router.put("/preferences")
async def update_preferences(
    body: PreferencesUpdateRequest,
    request: Request,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    settings = request.app.state.settings
    valid_models = set(configured_model_ids(settings))

    default_model = body.default_model.strip() if isinstance(body.default_model, str) and body.default_model.strip() else None
    if default_model is not None and default_model not in valid_models:
        raise HTTPException(status_code=422, detail=f"Unknown model: {default_model}")

    fallbacks: list[str] = []
    for candidate in body.fallback_models:
        trimmed = candidate.strip()
        if not trimmed:
            continue
        if trimmed not in valid_models:
            raise HTTPException(status_code=422, detail=f"Unknown fallback model: {trimmed}")
        if trimmed not in fallbacks:
            fallbacks.append(trimmed)

    planning_mode = body.default_planning_mode.value if body.default_planning_mode is not None else None
    instructions_arg = body.custom_instructions if "custom_instructions" in body.model_fields_set else _UNSET
    templates_arg = (
        [item.model_dump() for item in (body.prompt_templates or [])]
        if "prompt_templates" in body.model_fields_set
        else _UNSET
    )
    updated = await uow.preferences.upsert(
        default_model=default_model,
        default_planning_mode=planning_mode,
        fallback_models=fallbacks,
        disabled_mcp_servers=body.disabled_mcp_servers,
        disabled_skills=body.disabled_skills,
        custom_instructions=instructions_arg,
        prompt_templates=templates_arg,
    )
    return _preferences_payload(updated)


@router.get("/prompt-templates")
async def list_prompt_templates(uow: TenantUnitOfWork = Depends(tenant_uow)):
    record = await uow.preferences.get()
    return {"prompt_templates": [_template_payload(item) for item in record.prompt_templates]}


@router.post("/prompt-templates", status_code=201)
async def create_prompt_template(
    body: PromptTemplateInput,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    current = await uow.preferences.get()
    slug = body.name.strip().lower().lstrip("/")
    existing_list = [
        {
            "id": item.id,
            "name": item.name,
            "title": item.title,
            "content": item.content,
            "description": item.description,
        }
        for item in current.prompt_templates
        if item.name != slug and (not body.id or item.id != body.id)
    ]
    created_payload = {
        "id": body.id,
        "name": slug,
        "title": body.title or slug,
        "content": body.content,
        "description": body.description,
    }
    updated = await uow.preferences.upsert(
        default_model=current.default_model,
        default_planning_mode=current.default_planning_mode,
        fallback_models=current.fallback_models,
        disabled_mcp_servers=current.disabled_mcp_servers,
        disabled_skills=current.disabled_skills,
        prompt_templates=[created_payload, *existing_list],
    )
    created = next(
        (item for item in updated.prompt_templates if item.name == slug or (body.id and item.id == body.id)),
        None,
    )
    if created is None:
        raise HTTPException(status_code=422, detail="Invalid prompt template name or content")
    return _template_payload(created)


@router.delete("/prompt-templates/{template_id}")
async def delete_prompt_template(
    template_id: str,
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    current = await uow.preferences.get()
    remaining = [item for item in current.prompt_templates if item.id != template_id]
    if len(remaining) == len(current.prompt_templates):
        raise HTTPException(status_code=404, detail="Prompt template not found")
    await uow.preferences.upsert(
        default_model=current.default_model,
        default_planning_mode=current.default_planning_mode,
        fallback_models=current.fallback_models,
        disabled_mcp_servers=current.disabled_mcp_servers,
        disabled_skills=current.disabled_skills,
        prompt_templates=remaining,
    )
    return {"deleted": True, "id": template_id}


@router.get("/runtime/capabilities")
async def get_runtime_capabilities(
    request: Request,
    context: TenantContext = Depends(tenant_context),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    prefs = await uow.preferences.get()
    disabled_mcp = set(prefs.disabled_mcp_servers)
    disabled_skills = set(prefs.disabled_skills)
    runtime = await request.app.state.runtime_pool.acquire(context)

    skills_payload = []
    skill_manager = getattr(runtime, "skill_manager", None)
    if skill_manager is not None:
        for name, skill in sorted(getattr(skill_manager, "skills", {}).items()):
            skills_payload.append(
                {
                    "name": name,
                    "description": str(getattr(skill, "description", "") or ""),
                    "enabled": name not in disabled_skills,
                }
            )

    mcp_payload = []
    mcp_manager = getattr(runtime, "mcp_manager", None)
    if mcp_manager is not None:
        states = mcp_manager.get_server_states()
        for name, state in sorted(states.items()):
            status_value = getattr(getattr(state, "status", None), "value", str(getattr(state, "status", "unknown")))
            tools = getattr(state, "tools", ()) or ()
            mcp_payload.append(
                {
                    "name": name,
                    "status": status_value,
                    "tool_count": len(tools),
                    "enabled": name not in disabled_mcp,
                }
            )

    from multiclaw.server import _sanitize_public_readiness

    readiness = getattr(runtime, "sandbox_readiness", None) or getattr(request.app.state, "sandbox_readiness", None)
    sandbox_payload = None
    if readiness is not None:
        safe = _sanitize_public_readiness(
            readiness,
            workspace_root=getattr(runtime, "workspace_root", None),
        )
        sandbox_payload = {
            "ready": safe.ready,
            "mode": safe.mode,
            "backend_name": safe.backend_name,
            "profiles": dict(safe.profiles),
            "reason": safe.probe.reason,
        }

    computer_payload = None
    computer_manager = getattr(runtime, "computer_session_manager", None) or getattr(
        request.app.state, "computer_sessions", None
    )
    if computer_manager is not None and hasattr(computer_manager, "get_capability_status"):
        computer_payload = computer_manager.get_capability_status().to_dict()
    else:
        computer_caps = getattr(request.app.state, "computer_capabilities", None)
        if computer_caps is not None and hasattr(computer_caps, "to_dict"):
            computer_payload = computer_caps.to_dict()

    hb_cfg = getattr(getattr(request.app.state, "settings", None), "heartbeat", None)
    heartbeat_payload = {
        "enabled": bool(getattr(hb_cfg, "enabled", False)),
        "poll_interval_seconds": float(getattr(hb_cfg, "poll_interval_seconds", 30.0)),
    }

    return {
        "skills": skills_payload,
        "mcp_servers": mcp_payload,
        "sandbox": sandbox_payload,
        "computer_use": computer_payload,
        "heartbeat": heartbeat_payload,
    }


@router.get("/usage/summary")
async def get_usage_summary(
    request: Request,
    context: TenantContext = Depends(tenant_context),
    uow: TenantUnitOfWork = Depends(tenant_uow),
):
    settings = request.app.state.settings.runtime
    today = datetime.now(UTC).date().isoformat()
    rows = (
        await uow.conn.execute(
            select(memory_entries.c.type, memory_entries.c.metadata_json)
            .where(
                memory_entries.c.tenant_id == context.tenant_id,
                memory_entries.c.workspace_id == context.workspace_id,
                memory_entries.c.type.in_(("run_usage", "tenant_usage")),
            )
            .order_by(memory_entries.c.created_at.desc())
            .limit(500)
        )
    ).mappings().all()

    daily_tokens = 0
    total_input = 0
    total_output = 0
    total_tokens = 0
    total_calls = 0
    total_cost = 0.0
    priced_calls = 0
    run_count = 0
    total_cache_read = 0
    total_cache_write = 0
    by_model: dict[str, dict[str, Any]] = {}

    for row in rows:
        try:
            meta = json.loads(str(row["metadata_json"]))
        except (TypeError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue
        if row["type"] == "tenant_usage":
            if meta.get("date") == today:
                daily_tokens = max(daily_tokens, int(meta.get("total_tokens", 0)))
            continue
        run_count += 1
        total_input += int(meta.get("input_tokens", 0))
        total_output += int(meta.get("output_tokens", 0))
        total_tokens += int(meta.get("total_tokens", 0))
        total_calls += int(meta.get("model_calls", 0))
        priced_calls += int(meta.get("priced_calls", 0))
        total_cache_read += int(meta.get("cache_read_tokens", 0))
        total_cache_write += int(meta.get("cache_write_tokens", 0))
        if meta.get("estimated_cost") is not None:
            total_cost += float(meta["estimated_cost"])
        raw_by_model = meta.get("by_model")
        if isinstance(raw_by_model, dict):
            for model_id, stats in raw_by_model.items():
                if not isinstance(stats, dict):
                    continue
                bucket = by_model.setdefault(
                    str(model_id),
                    {
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "total_tokens": 0,
                        "model_calls": 0,
                        "estimated_cost": 0.0,
                        "cache_read_tokens": 0,
                        "cache_write_tokens": 0,
                        "cache_hit_rate": 0.0,
                    },
                )
                bucket["input_tokens"] += int(stats.get("input_tokens", 0))
                bucket["output_tokens"] += int(stats.get("output_tokens", 0))
                bucket["total_tokens"] += int(stats.get("total_tokens", 0))
                bucket["model_calls"] += int(stats.get("model_calls", 0))
                bucket["cache_read_tokens"] += int(stats.get("cache_read_tokens", 0))
                bucket["cache_write_tokens"] += int(stats.get("cache_write_tokens", 0))
                if stats.get("estimated_cost") is not None:
                    bucket["estimated_cost"] += float(stats["estimated_cost"])
                denom = bucket["input_tokens"] + bucket["cache_read_tokens"]
                bucket["cache_hit_rate"] = round(bucket["cache_read_tokens"] / denom, 4) if denom > 0 else 0.0

    total_cache_denom = total_input + total_cache_read
    cache_hit_rate = round(total_cache_read / total_cache_denom, 4) if total_cache_denom > 0 else 0.0

    return {
        "date": today,
        "daily_tokens": daily_tokens,
        "daily_limit": settings.tenant_daily_token_limit,
        "totals": {
            "runs": run_count,
            "input_tokens": total_input,
            "output_tokens": total_output,
            "total_tokens": total_tokens,
            "model_calls": total_calls,
            "estimated_cost": total_cost if priced_calls else None,
            "cost_complete": priced_calls == total_calls,
            "cache_read_tokens": total_cache_read,
            "cache_write_tokens": total_cache_write,
            "cache_hit_rate": cache_hit_rate,
        },
        "by_model": by_model,
    }
