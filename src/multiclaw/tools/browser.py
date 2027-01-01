"""Stateful browser Computer Use tools with SSRF guard, DOM snapshots, and Vault secret injection."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from multiclaw.computer.models import (
    ComputerUseError,
    current_computer_context,
    redact_computer_text,
)
from multiclaw.computer.session_manager import ComputerSessionManager
from multiclaw.events import EventRouter
from multiclaw.runtime.inference import current_inference_budget
from multiclaw.runtime.run_control import current_run_control
from multiclaw.secrets.resolver import SecretResolver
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
    raise ComputerUseError("Browser tools require an active session context")


def parse_secret_reference(secret_ref: str) -> tuple[str, str, str]:
    """Parse ``provider_kind:provider_name:secret_name`` or ``provider_name/secret_name``."""
    raw = (secret_ref or "").strip()
    if not raw or any(ch.isspace() for ch in raw):
        raise ValueError("secret_ref must be a non-empty identifier without whitespace")
    if ":" in raw:
        parts = raw.split(":")
        if len(parts) == 3 and all(parts):
            return parts[0], parts[1], parts[2]
        if len(parts) == 2 and all(parts):
            return "browser", parts[0], parts[1]
    if "/" in raw:
        parts = raw.split("/")
        if len(parts) == 3 and all(parts):
            return parts[0], parts[1], parts[2]
        if len(parts) == 2 and all(parts):
            return "browser", parts[0], parts[1]
    raise ValueError("secret_ref must use 'kind:provider:name' or 'provider:name' format")


class BrowserOpenParams(BaseModel):
    url: str = Field(..., min_length=1, max_length=2048)


class BrowserSnapshotParams(BaseModel):
    pass


class BrowserClickParams(BaseModel):
    element_ref: str | None = Field(default=None, max_length=32)
    selector: str | None = Field(default=None, max_length=512)
    button: Literal["left", "right", "middle"] = "left"

    @model_validator(mode="after")
    def _validate_target(self) -> "BrowserClickParams":
        if not self.element_ref and not self.selector:
            raise ValueError("either element_ref or selector must be specified")
        return self


class BrowserTypeParams(BaseModel):
    element_ref: str | None = Field(default=None, max_length=32)
    selector: str | None = Field(default=None, max_length=512)
    text: str | None = Field(default=None, max_length=8000)
    secret_ref: str | None = Field(default=None, max_length=256)
    submit: bool = False

    @model_validator(mode="after")
    def _validate_input_and_target(self) -> "BrowserTypeParams":
        if not self.element_ref and not self.selector:
            raise ValueError("either element_ref or selector must be specified")
        if bool(self.text is not None) == bool(self.secret_ref is not None):
            raise ValueError("specify exactly one of 'text' or 'secret_ref'")
        if self.secret_ref is not None:
            parse_secret_reference(self.secret_ref)
        return self


class BrowserScrollParams(BaseModel):
    direction: Literal["up", "down", "left", "right"] = "down"
    amount: int = Field(default=500, ge=50, le=4000)


class BrowserWaitParams(BaseModel):
    timeout_ms: int = Field(default=1000, ge=50, le=15000)
    selector: str | None = Field(default=None, max_length=512)


class BrowserCloseParams(BaseModel):
    pass


class _BaseBrowserInvocation(ToolInvocation[Any]):
    def __init__(
        self,
        *,
        name: str,
        params: Any,
        session_manager: ComputerSessionManager,
        workspace_root: Path,
        default_context: TenantContext | None = None,
        event_router: EventRouter | None = None,
        secret_resolver: SecretResolver | None = None,
    ) -> None:
        super().__init__(name=name, params=params)
        self.session_manager = session_manager
        self.workspace_root = workspace_root
        self.default_context = default_context
        self.event_router = event_router
        self.secret_resolver = secret_resolver

    async def _publish_result(
        self,
        context: TenantContext,
        observation: Any,
        *,
        secrets: tuple[str, ...] = (),
        extra_note: str = "",
    ) -> ToolExecutionResult:
        frame = await self.session_manager.publish_browser_observation(
            context,
            observation,
            event_router=self.event_router,
        )
        content = observation.format_tool_output(secrets=secrets)
        if extra_note:
            content = f"{extra_note}\n{content}"
        return _success(
            content,
            data={
                "image_ref": observation.artifact.to_image_ref(),
                "frame": frame.to_dict(),
                "url": observation.url,
                "title": observation.title,
            },
        )


class _BrowserOpenInvocation(_BaseBrowserInvocation):
    async def execute(self) -> ToolExecutionResult:
        try:
            ctx = _resolve_active_context(self.default_context)
            runtime = await self.session_manager.acquire_browser(
                ctx, workspace_root=self.workspace_root
            )
            await self.session_manager.check_and_increment_action(ctx, action="browser_open")
            obs = await runtime.open(self.params.url)
            return await self._publish_result(ctx, obs)
        except Exception as exc:
            return _error(f"browser_open failed: {redact_computer_text(str(exc))}")


class _BrowserSnapshotInvocation(_BaseBrowserInvocation):
    async def execute(self) -> ToolExecutionResult:
        try:
            ctx = _resolve_active_context(self.default_context)
            runtime = await self.session_manager.acquire_browser(
                ctx, workspace_root=self.workspace_root
            )
            await self.session_manager.check_and_increment_action(
                ctx,
                action="browser_snapshot",
                count_towards_limit=False,
            )
            obs = await runtime.snapshot()
            return await self._publish_result(ctx, obs)
        except Exception as exc:
            return _error(f"browser_snapshot failed: {redact_computer_text(str(exc))}")


class _BrowserClickInvocation(_BaseBrowserInvocation):
    async def execute(self) -> ToolExecutionResult:
        try:
            ctx = _resolve_active_context(self.default_context)
            runtime = await self.session_manager.acquire_browser(
                ctx, workspace_root=self.workspace_root
            )
            await self.session_manager.check_and_increment_action(ctx, action="browser_click")
            obs = await runtime.click(
                element_ref=self.params.element_ref,
                selector=self.params.selector,
                button=self.params.button,
            )
            return await self._publish_result(ctx, obs)
        except Exception as exc:
            return _error(f"browser_click failed: {redact_computer_text(str(exc))}")


class _BrowserTypeInvocation(_BaseBrowserInvocation):
    async def execute(self) -> ToolExecutionResult:
        secret_text = ""
        try:
            ctx = _resolve_active_context(self.default_context)
            runtime = await self.session_manager.acquire_browser(
                ctx, workspace_root=self.workspace_root
            )
            await self.session_manager.check_and_increment_action(ctx, action="browser_type")

            if self.params.secret_ref is not None:
                if self.secret_resolver is None:
                    return _error("browser_type failed: Vault secret resolver is unavailable")
                kind, provider, name = parse_secret_reference(self.params.secret_ref)
                resolved = await self.secret_resolver.resolve(ctx, kind, provider, name)
                with resolved.reveal() as raw_secret:
                    secret_text = bytes(raw_secret).decode("utf-8")
                    obs = await runtime.type_text(
                        element_ref=self.params.element_ref,
                        selector=self.params.selector,
                        text=secret_text,
                        submit=self.params.submit,
                        secret_mask=True,
                    )
                return await self._publish_result(
                    ctx,
                    obs,
                    secrets=(secret_text,),
                    extra_note=(
                        f"Injected Vault secret reference {self.params.secret_ref!r} "
                        "(secret value masked and redacted)."
                    ),
                )

            obs = await runtime.type_text(
                element_ref=self.params.element_ref,
                selector=self.params.selector,
                text=self.params.text or "",
                submit=self.params.submit,
                secret_mask=False,
            )
            return await self._publish_result(ctx, obs)
        except Exception as exc:
            return _error(
                f"browser_type failed: {redact_computer_text(str(exc), secrets=(secret_text,))}"
            )
        finally:
            secret_text = ""


class _BrowserScrollInvocation(_BaseBrowserInvocation):
    async def execute(self) -> ToolExecutionResult:
        try:
            ctx = _resolve_active_context(self.default_context)
            runtime = await self.session_manager.acquire_browser(
                ctx, workspace_root=self.workspace_root
            )
            await self.session_manager.check_and_increment_action(ctx, action="browser_scroll")
            obs = await runtime.scroll(
                direction=self.params.direction,
                amount=self.params.amount,
            )
            return await self._publish_result(ctx, obs)
        except Exception as exc:
            return _error(f"browser_scroll failed: {redact_computer_text(str(exc))}")


class _BrowserWaitInvocation(_BaseBrowserInvocation):
    async def execute(self) -> ToolExecutionResult:
        try:
            ctx = _resolve_active_context(self.default_context)
            runtime = await self.session_manager.acquire_browser(
                ctx, workspace_root=self.workspace_root
            )
            await self.session_manager.check_and_increment_action(
                ctx,
                action="browser_wait",
                count_towards_limit=False,
            )
            obs = await runtime.wait(
                timeout_ms=self.params.timeout_ms,
                selector=self.params.selector,
            )
            return await self._publish_result(ctx, obs)
        except Exception as exc:
            return _error(f"browser_wait failed: {redact_computer_text(str(exc))}")


class _BrowserCloseInvocation(_BaseBrowserInvocation):
    async def execute(self) -> ToolExecutionResult:
        try:
            ctx = _resolve_active_context(self.default_context)
            assert ctx.session_id is not None
            info = await self.session_manager.stop_session(
                ctx.tenant_id,
                ctx.workspace_id,
                ctx.session_id,
                event_router=self.event_router,
                run_id=ctx.run_id,
            )
            if info is None:
                return _success("No active Computer Use browser session to close.")
            return _success(
                f"Closed Computer Use browser session {info.computer_session_id}.",
                data={"session": info.to_dict()},
            )
        except Exception as exc:
            return _error(f"browser_close failed: {redact_computer_text(str(exc))}")


class _BaseBrowserToolBuilder(ToolBuilder[Any]):
    def __init__(
        self,
        *,
        session_manager: ComputerSessionManager,
        workspace_root: Path,
        default_context: TenantContext | None = None,
        event_router: EventRouter | None = None,
        secret_resolver: SecretResolver | None = None,
    ) -> None:
        self.session_manager = session_manager
        self.workspace_root = workspace_root
        self.default_context = default_context
        self.event_router = event_router
        self.secret_resolver = secret_resolver

    def _build_invocation(self, cls: type[_BaseBrowserInvocation], params: Any) -> ToolInvocation[Any]:
        return cls(
            name=self.name,
            params=params,
            session_manager=self.session_manager,
            workspace_root=self.workspace_root,
            default_context=self.default_context,
            event_router=self.event_router,
            secret_resolver=self.secret_resolver,
        )


class BrowserOpenToolBuilder(_BaseBrowserToolBuilder):
    name = "browser_open"
    description = "Open an HTTP/HTTPS URL inside the isolated tenant browser sandbox and return the DOM snapshot and screenshot."
    parameters_schema = BrowserOpenParams
    recovery_strategy = RecoveryStrategy.MANUAL_UNCERTAIN
    read_only = False

    def validate(self, params: dict[str, Any]) -> BrowserOpenParams:
        return BrowserOpenParams(**params)

    def build(self, params: BrowserOpenParams) -> ToolInvocation[BrowserOpenParams]:
        return self._build_invocation(_BrowserOpenInvocation, params)


class BrowserSnapshotToolBuilder(_BaseBrowserToolBuilder):
    name = "browser_snapshot"
    description = "Capture a compact DOM interactive element snapshot ([e1], [e2], ...) and current screenshot from the active browser session."
    parameters_schema = BrowserSnapshotParams
    recovery_strategy = RecoveryStrategy.READ_ONLY_REPLAY
    read_only = True

    def validate(self, params: dict[str, Any]) -> BrowserSnapshotParams:
        return BrowserSnapshotParams(**params)

    def build(self, params: BrowserSnapshotParams) -> ToolInvocation[BrowserSnapshotParams]:
        return self._build_invocation(_BrowserSnapshotInvocation, params)


class BrowserClickToolBuilder(_BaseBrowserToolBuilder):
    name = "browser_click"
    description = "Click an interactive element in the active browser session by element_ref (e.g. 'e1') or CSS selector."
    parameters_schema = BrowserClickParams
    recovery_strategy = RecoveryStrategy.MANUAL_UNCERTAIN
    read_only = False

    def validate(self, params: dict[str, Any]) -> BrowserClickParams:
        return BrowserClickParams(**params)

    def build(self, params: BrowserClickParams) -> ToolInvocation[BrowserClickParams]:
        return self._build_invocation(_BrowserClickInvocation, params)


class BrowserTypeToolBuilder(_BaseBrowserToolBuilder):
    name = "browser_type"
    description = "Type text or inject a Vault secret reference (secret_ref) directly into an input in the active browser session."
    parameters_schema = BrowserTypeParams
    recovery_strategy = RecoveryStrategy.MANUAL_UNCERTAIN
    read_only = False

    def validate(self, params: dict[str, Any]) -> BrowserTypeParams:
        return BrowserTypeParams(**params)

    def build(self, params: BrowserTypeParams) -> ToolInvocation[BrowserTypeParams]:
        return self._build_invocation(_BrowserTypeInvocation, params)


class BrowserScrollToolBuilder(_BaseBrowserToolBuilder):
    name = "browser_scroll"
    description = "Scroll the current browser viewport up, down, left, or right."
    parameters_schema = BrowserScrollParams
    recovery_strategy = RecoveryStrategy.MANUAL_UNCERTAIN
    read_only = False

    def validate(self, params: dict[str, Any]) -> BrowserScrollParams:
        return BrowserScrollParams(**params)

    def build(self, params: BrowserScrollParams) -> ToolInvocation[BrowserScrollParams]:
        return self._build_invocation(_BrowserScrollInvocation, params)


class BrowserWaitToolBuilder(_BaseBrowserToolBuilder):
    name = "browser_wait"
    description = "Wait briefly for a selector to become visible or for a bounded duration in the active browser session."
    parameters_schema = BrowserWaitParams
    recovery_strategy = RecoveryStrategy.READ_ONLY_REPLAY
    read_only = True

    def validate(self, params: dict[str, Any]) -> BrowserWaitParams:
        return BrowserWaitParams(**params)

    def build(self, params: BrowserWaitParams) -> ToolInvocation[BrowserWaitParams]:
        return self._build_invocation(_BrowserWaitInvocation, params)


class BrowserCloseToolBuilder(_BaseBrowserToolBuilder):
    name = "browser_close"
    description = "Stop and tear down the current Computer Use browser session."
    parameters_schema = BrowserCloseParams
    recovery_strategy = RecoveryStrategy.MANUAL_UNCERTAIN
    read_only = False

    def validate(self, params: dict[str, Any]) -> BrowserCloseParams:
        return BrowserCloseParams(**params)

    def build(self, params: BrowserCloseParams) -> ToolInvocation[BrowserCloseParams]:
        return self._build_invocation(_BrowserCloseInvocation, params)


def build_browser_tools(
    *,
    session_manager: ComputerSessionManager,
    workspace_root: Path,
    default_context: TenantContext | None = None,
    event_router: EventRouter | None = None,
    secret_resolver: SecretResolver | None = None,
) -> list[ToolBuilder[Any]]:
    kwargs: dict[str, Any] = {
        "session_manager": session_manager,
        "workspace_root": workspace_root,
        "default_context": default_context,
        "event_router": event_router,
        "secret_resolver": secret_resolver,
    }
    return [
        BrowserOpenToolBuilder(**kwargs),
        BrowserSnapshotToolBuilder(**kwargs),
        BrowserClickToolBuilder(**kwargs),
        BrowserTypeToolBuilder(**kwargs),
        BrowserScrollToolBuilder(**kwargs),
        BrowserWaitToolBuilder(**kwargs),
        BrowserCloseToolBuilder(**kwargs),
    ]


__all__ = [
    "BrowserClickParams",
    "BrowserClickToolBuilder",
    "BrowserCloseParams",
    "BrowserCloseToolBuilder",
    "BrowserOpenParams",
    "BrowserOpenToolBuilder",
    "BrowserScrollParams",
    "BrowserScrollToolBuilder",
    "BrowserSnapshotParams",
    "BrowserSnapshotToolBuilder",
    "BrowserTypeParams",
    "BrowserTypeToolBuilder",
    "BrowserWaitParams",
    "BrowserWaitToolBuilder",
    "build_browser_tools",
    "parse_secret_reference",
]
