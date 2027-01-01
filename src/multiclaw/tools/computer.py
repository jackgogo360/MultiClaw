"""Isolated Xvfb container desktop Computer Use tools."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from multiclaw.computer.models import (
    ComputerUseError,
    current_computer_context,
    redact_computer_text,
)
from multiclaw.computer.session_manager import ComputerSessionManager
from multiclaw.events import EventRouter
from multiclaw.runtime.inference import current_inference_budget
from multiclaw.runtime.run_control import current_run_control
from multiclaw.tenancy.context import TenantContext
from multiclaw.tools._common import _error, _success
from multiclaw.tools.base import ToolBuilder, ToolExecutionResult, ToolInvocation
from multiclaw.workflow.models import RecoveryStrategy


def _resolve_active_context(fallback: TenantContext | None) -> TenantContext:
    explicit = current_computer_context()
    if explicit is not None and explicit.session_id:
        return explicit
    budget = current_inference_budget()
    if budget is not None and budget.context.session_id:
        return budget.context
    control = current_run_control.get()
    if control is not None and control.context.session_id:
        return control.context
    if fallback is not None and fallback.session_id:
        return fallback
    raise ComputerUseError("Desktop tools require an active session context")


class ComputerScreenshotParams(BaseModel):
    pass


class ComputerActionParams(BaseModel):
    action: Literal[
        "left_click",
        "double_click",
        "right_click",
        "move",
        "drag",
        "type",
        "key",
        "scroll",
        "open_app",
    ]
    x: int | None = Field(default=None, ge=0, le=3840)
    y: int | None = Field(default=None, ge=0, le=2160)
    end_x: int | None = Field(default=None, ge=0, le=3840)
    end_y: int | None = Field(default=None, ge=0, le=2160)
    text: str | None = Field(default=None, max_length=4000)
    key: str | None = Field(default=None, max_length=48)
    direction: Literal["up", "down", "left", "right"] | None = None
    amount: int | None = Field(default=None, ge=1, le=20)
    app: str | None = Field(default=None, max_length=64)


class _ComputerScreenshotInvocation(ToolInvocation[ComputerScreenshotParams]):
    def __init__(
        self,
        *,
        params: ComputerScreenshotParams,
        session_manager: ComputerSessionManager,
        workspace_root: Path,
        default_context: TenantContext | None = None,
        event_router: EventRouter | None = None,
    ) -> None:
        super().__init__(name="computer_screenshot", params=params)
        self.session_manager = session_manager
        self.workspace_root = workspace_root
        self.default_context = default_context
        self.event_router = event_router

    async def execute(self) -> ToolExecutionResult:
        try:
            ctx = _resolve_active_context(self.default_context)
            runtime = await self.session_manager.acquire_desktop(
                ctx, workspace_root=self.workspace_root
            )
            await self.session_manager.check_and_increment_action(
                ctx,
                action="computer_screenshot",
                count_towards_limit=False,
            )
            obs = await runtime.screenshot()
            frame = await self.session_manager.publish_desktop_observation(
                ctx,
                obs,
                event_router=self.event_router,
            )
            return _success(
                obs.format_tool_output(),
                data={
                    "image_ref": obs.artifact.to_image_ref(),
                    "frame": frame.to_dict(),
                },
            )
        except Exception as exc:
            return _error(f"computer_screenshot failed: {redact_computer_text(str(exc))}")


class _ComputerActionInvocation(ToolInvocation[ComputerActionParams]):
    def __init__(
        self,
        *,
        params: ComputerActionParams,
        session_manager: ComputerSessionManager,
        workspace_root: Path,
        default_context: TenantContext | None = None,
        event_router: EventRouter | None = None,
    ) -> None:
        super().__init__(name="computer_action", params=params)
        self.session_manager = session_manager
        self.workspace_root = workspace_root
        self.default_context = default_context
        self.event_router = event_router

    async def execute(self) -> ToolExecutionResult:
        try:
            ctx = _resolve_active_context(self.default_context)
            runtime = await self.session_manager.acquire_desktop(
                ctx, workspace_root=self.workspace_root
            )
            await self.session_manager.check_and_increment_action(
                ctx,
                action=f"computer:{self.params.action}",
            )
            obs = await runtime.perform_action(
                action=self.params.action,
                x=self.params.x,
                y=self.params.y,
                end_x=self.params.end_x,
                end_y=self.params.end_y,
                text=self.params.text,
                key=self.params.key,
                direction=self.params.direction,
                amount=self.params.amount,
                app=self.params.app,
            )
            frame = await self.session_manager.publish_desktop_observation(
                ctx,
                obs,
                event_router=self.event_router,
            )
            return _success(
                obs.format_tool_output(),
                data={
                    "image_ref": obs.artifact.to_image_ref(),
                    "frame": frame.to_dict(),
                },
            )
        except Exception as exc:
            return _error(f"computer_action failed: {redact_computer_text(str(exc))}")


class ComputerScreenshotToolBuilder(ToolBuilder[ComputerScreenshotParams]):
    name = "computer_screenshot"
    description = "Capture the current screen of the isolated desktop container sandbox."
    parameters_schema = ComputerScreenshotParams
    recovery_strategy = RecoveryStrategy.READ_ONLY_REPLAY
    read_only = True

    def __init__(
        self,
        *,
        session_manager: ComputerSessionManager,
        workspace_root: Path,
        default_context: TenantContext | None = None,
        event_router: EventRouter | None = None,
    ) -> None:
        self.session_manager = session_manager
        self.workspace_root = workspace_root
        self.default_context = default_context
        self.event_router = event_router

    def validate(self, params: dict[str, Any]) -> ComputerScreenshotParams:
        return ComputerScreenshotParams(**params)

    def build(self, params: ComputerScreenshotParams) -> ToolInvocation[ComputerScreenshotParams]:
        return _ComputerScreenshotInvocation(
            params=params,
            session_manager=self.session_manager,
            workspace_root=self.workspace_root,
            default_context=self.default_context,
            event_router=self.event_router,
        )


class ComputerActionToolBuilder(ToolBuilder[ComputerActionParams]):
    name = "computer_action"
    description = (
        "Perform a validated GUI input action (click, move, drag, type, key, scroll, open_app) "
        "inside the isolated desktop container and return the updated screenshot."
    )
    parameters_schema = ComputerActionParams
    recovery_strategy = RecoveryStrategy.MANUAL_UNCERTAIN
    read_only = False

    def __init__(
        self,
        *,
        session_manager: ComputerSessionManager,
        workspace_root: Path,
        default_context: TenantContext | None = None,
        event_router: EventRouter | None = None,
    ) -> None:
        self.session_manager = session_manager
        self.workspace_root = workspace_root
        self.default_context = default_context
        self.event_router = event_router

    def validate(self, params: dict[str, Any]) -> ComputerActionParams:
        return ComputerActionParams(**params)

    def build(self, params: ComputerActionParams) -> ToolInvocation[ComputerActionParams]:
        return _ComputerActionInvocation(
            params=params,
            session_manager=self.session_manager,
            workspace_root=self.workspace_root,
            default_context=self.default_context,
            event_router=self.event_router,
        )


def build_desktop_tools(
    *,
    session_manager: ComputerSessionManager,
    workspace_root: Path,
    default_context: TenantContext | None = None,
    event_router: EventRouter | None = None,
) -> list[ToolBuilder[Any]]:
    return [
        ComputerScreenshotToolBuilder(
            session_manager=session_manager,
            workspace_root=workspace_root,
            default_context=default_context,
            event_router=event_router,
        ),
        ComputerActionToolBuilder(
            session_manager=session_manager,
            workspace_root=workspace_root,
            default_context=default_context,
            event_router=event_router,
        ),
    ]


__all__ = [
    "ComputerActionParams",
    "ComputerActionToolBuilder",
    "ComputerScreenshotParams",
    "ComputerScreenshotToolBuilder",
    "build_desktop_tools",
]
