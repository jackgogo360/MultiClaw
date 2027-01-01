from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import importlib.util
from pathlib import Path
import shutil
import time
from typing import Any
from uuid import uuid4

from multiclaw.computer.artifacts import ComputerArtifactStore
from multiclaw.computer.browser_runtime import (
    BrowserDriverProtocol,
    BrowserObservation,
    BrowserRuntime,
    BrowserUrlPolicy,
)
from multiclaw.computer.desktop_runtime import (
    DesktopBackendProtocol,
    DesktopObservation,
    DesktopRuntime,
)
from multiclaw.computer.models import (
    ComputerActionLimitError,
    ComputerCapabilityStatus,
    ComputerFrameMetadata,
    ComputerMode,
    ComputerPolicyError,
    ComputerSessionInfo,
    ComputerSessionLimitError,
    ComputerSessionStatus,
)
from multiclaw.config.settings import ComputerUseSettings, Settings
from multiclaw.events import EventRouter, ScopedEvent
from multiclaw.tenancy.context import TenantContext

ComputerSessionKey = tuple[str, str, str]  # (tenant_id, workspace_id, session_id)


@dataclass
class _ManagedComputerSession:
    computer_session_id: str
    key: ComputerSessionKey
    workspace_root: Path
    artifacts: ComputerArtifactStore
    mode: ComputerMode
    status: ComputerSessionStatus = "starting"
    browser: BrowserRuntime | None = None
    desktop: DesktopRuntime | None = None
    last_url: str = ""
    last_title: str = ""
    last_sha256: str = ""
    last_rel_path: str = ""
    last_action: str = ""
    width: int = 1280
    height: int = 800
    run_actions: dict[str, int] = field(default_factory=dict)
    total_actions: int = 0
    created_at_monotonic: float = field(default_factory=time.monotonic)
    last_used_monotonic: float = field(default_factory=time.monotonic)
    updated_at_ms: int = field(default_factory=lambda: int(time.time() * 1000))
    error_detail: str | None = None
    stopped: bool = False

    def touch(self) -> None:
        self.last_used_monotonic = time.monotonic()
        self.updated_at_ms = int(time.time() * 1000)

    def screenshot_url(self) -> str:
        session_id = self.key[2]
        if not self.last_sha256:
            return ""
        return f"/api/computer/sessions/{session_id}/screenshot?sha256={self.last_sha256[:12]}"

    def to_info(self, *, max_actions_per_run: int) -> ComputerSessionInfo:
        return ComputerSessionInfo(
            computer_session_id=self.computer_session_id,
            session_id=self.key[2],
            mode=self.mode,
            status=self.status,
            url=self.last_url,
            title=self.last_title,
            action_count=self.total_actions,
            max_actions_per_run=max_actions_per_run,
            width=self.width,
            height=self.height,
            last_sha256=self.last_sha256,
            last_rel_path=self.last_rel_path,
            last_action=self.last_action,
            screenshot_url=self.screenshot_url(),
            updated_at=self.updated_at_ms,
            error_detail=self.error_detail,
        )


class ComputerSessionManager:
    """Server-owned registry managing Computer Use browser and desktop sandboxes per session."""

    def __init__(
        self,
        settings: Settings,
        *,
        browser_driver_factory: Callable[[], BrowserDriverProtocol] | None = None,
        desktop_backend_factory: Callable[[Path, ComputerUseSettings, str], DesktopBackendProtocol] | None = None,
        proxy_url_provider: Callable[[], str | None] | None = None,
        event_router: EventRouter | None = None,
    ) -> None:
        self._settings = settings
        self._browser_driver_factory = browser_driver_factory
        self._desktop_backend_factory = desktop_backend_factory
        self._proxy_url_provider = proxy_url_provider
        self._event_router = event_router
        self._sessions: dict[ComputerSessionKey, _ManagedComputerSession] = {}
        self._lock = asyncio.Lock()
        self._reaper_task: asyncio.Task[None] | None = None
        self._capability_status: ComputerCapabilityStatus | None = None

    @property
    def cu_settings(self) -> ComputerUseSettings:
        return self._settings.tools.computer_use

    def set_event_router(self, event_router: EventRouter | None) -> None:
        self._event_router = event_router

    def set_proxy_url_provider(self, provider: Callable[[], str | None] | None) -> None:
        self._proxy_url_provider = provider

    @staticmethod
    def _key_from_context(context: TenantContext) -> ComputerSessionKey:
        if not context.session_id:
            raise ComputerPolicyError("Computer Use requires an active session_id")
        return (context.tenant_id, context.workspace_id, context.session_id)

    def _active_tenant_sessions(self, tenant_id: str) -> list[_ManagedComputerSession]:
        return [
            item
            for key, item in self._sessions.items()
            if key[0] == tenant_id and not item.stopped
        ]

    def _start_reaper_if_needed(self) -> None:
        if self._reaper_task is not None and not self._reaper_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _reap_loop() -> None:
            while True:
                await asyncio.sleep(min(30.0, max(5.0, self.cu_settings.idle_ttl_seconds / 4)))
                await self.evict_idle()

        self._reaper_task = loop.create_task(_reap_loop())

    def _get_or_create_entry_locked(
        self,
        *,
        key: ComputerSessionKey,
        workspace_root: Path,
        mode: ComputerMode,
    ) -> _ManagedComputerSession:
        existing = self._sessions.get(key)
        if existing is not None and not existing.stopped:
            existing.mode = mode
            existing.touch()
            return existing

        active_count = len(self._active_tenant_sessions(key[0]))
        if active_count >= self.cu_settings.max_sessions_per_tenant:
            raise ComputerSessionLimitError(
                f"tenant reached max active Computer Use sessions ({self.cu_settings.max_sessions_per_tenant})"
            )

        cfg = self.cu_settings
        artifacts = ComputerArtifactStore(
            workspace_root,
            max_artifact_bytes=cfg.max_artifact_bytes_per_workspace,
            max_download_bytes=cfg.max_download_bytes,
        )
        entry = _ManagedComputerSession(
            computer_session_id=f"cu-{uuid4().hex[:12]}",
            key=key,
            workspace_root=workspace_root.resolve(),
            artifacts=artifacts,
            mode=mode,
            status="running",
            width=cfg.viewport_width,
            height=cfg.viewport_height,
        )
        entry.touch()
        self._sessions[key] = entry
        self._start_reaper_if_needed()
        return entry

    async def acquire_browser(
        self,
        context: TenantContext,
        *,
        workspace_root: Path,
    ) -> BrowserRuntime:
        cfg = self.cu_settings
        if not cfg.enabled:
            raise ComputerPolicyError("Computer Use is disabled")
        key = self._key_from_context(context)
        async with self._lock:
            entry = self._get_or_create_entry_locked(
                key=key,
                workspace_root=workspace_root,
                mode="browser",
            )
            if entry.browser is None or entry.browser._closed:
                policy = BrowserUrlPolicy(
                    allowed_domains=cfg.allowed_domains,
                    blocked_domains=cfg.blocked_domains,
                    allow_private_networks=cfg.allow_private_networks,
                )
                driver = self._browser_driver_factory() if self._browser_driver_factory else None
                entry.browser = BrowserRuntime(
                    artifacts=entry.artifacts,
                    url_policy=policy,
                    driver=driver,
                    viewport_width=cfg.viewport_width,
                    viewport_height=cfg.viewport_height,
                    executable_path=cfg.browser_executable_path,
                    allow_downloads=cfg.allow_downloads,
                )
            entry.status = "running"
            entry.touch()
            return entry.browser

    async def acquire_desktop(
        self,
        context: TenantContext,
        *,
        workspace_root: Path,
    ) -> DesktopRuntime:
        cfg = self.cu_settings
        if not cfg.enabled or not cfg.desktop_enabled:
            raise ComputerPolicyError("Desktop Computer Use mode is disabled")
        key = self._key_from_context(context)
        async with self._lock:
            entry = self._get_or_create_entry_locked(
                key=key,
                workspace_root=workspace_root,
                mode="desktop",
            )
            if entry.desktop is None or entry.desktop._closed:
                container_name = f"multiclaw-cu-{entry.computer_session_id}"
                backend = (
                    self._desktop_backend_factory(entry.workspace_root, cfg, container_name)
                    if self._desktop_backend_factory
                    else None
                )
                proxy_url = self._proxy_url_provider() if self._proxy_url_provider else None
                entry.desktop = DesktopRuntime(
                    artifacts=entry.artifacts,
                    settings=cfg,
                    container_name=container_name,
                    backend=backend,
                    proxy_url=proxy_url,
                )
            entry.status = "running"
            entry.touch()
            return entry.desktop

    async def check_and_increment_action(
        self,
        context: TenantContext,
        *,
        action: str,
        count_towards_limit: bool = True,
    ) -> int:
        key = self._key_from_context(context)
        run_bucket = context.run_id or "__default__"
        async with self._lock:
            entry = self._sessions.get(key)
            if entry is None or entry.stopped:
                raise ComputerPolicyError("no active Computer Use session")
            if count_towards_limit:
                used = entry.run_actions.get(run_bucket, 0)
                if used >= self.cu_settings.max_actions_per_run:
                    raise ComputerActionLimitError(
                        f"Computer Use action cap exceeded ({self.cu_settings.max_actions_per_run} actions per run)"
                    )
                entry.run_actions[run_bucket] = used + 1
                entry.total_actions += 1
            entry.last_action = action
            entry.touch()
            return entry.total_actions

    async def publish_browser_observation(
        self,
        context: TenantContext,
        observation: BrowserObservation,
        *,
        event_router: EventRouter | None = None,
    ) -> ComputerFrameMetadata:
        key = self._key_from_context(context)
        async with self._lock:
            entry = self._sessions.get(key)
            if entry is None:
                raise ComputerPolicyError("Computer Use session not found")
            entry.mode = "browser"
            entry.status = "running"
            entry.last_url = observation.url
            entry.last_title = observation.title
            entry.last_sha256 = observation.artifact.sha256
            entry.last_rel_path = observation.artifact.rel_path
            entry.width = observation.artifact.width
            entry.height = observation.artifact.height
            entry.last_action = observation.action
            entry.touch()
            frame = ComputerFrameMetadata(
                schema_version=1,
                tenant_id=context.tenant_id,
                workspace_id=context.workspace_id,
                session_id=key[2],
                run_id=context.run_id,
                computer_session_id=entry.computer_session_id,
                mode="browser",
                status="running",
                url=entry.last_url,
                title=entry.last_title,
                sha256=entry.last_sha256,
                width=entry.width,
                height=entry.height,
                screenshot_url=entry.screenshot_url(),
                action_count=entry.total_actions,
                last_action=entry.last_action,
                updated_at=entry.updated_at_ms,
            )
        await self._emit_frame_event(context, frame, event_router=event_router)
        return frame

    async def publish_desktop_observation(
        self,
        context: TenantContext,
        observation: DesktopObservation,
        *,
        event_router: EventRouter | None = None,
    ) -> ComputerFrameMetadata:
        key = self._key_from_context(context)
        async with self._lock:
            entry = self._sessions.get(key)
            if entry is None:
                raise ComputerPolicyError("Computer Use session not found")
            entry.mode = "desktop"
            entry.status = "running"
            entry.last_url = ""
            entry.last_title = observation.window_title
            entry.last_sha256 = observation.artifact.sha256
            entry.last_rel_path = observation.artifact.rel_path
            entry.width = observation.artifact.width
            entry.height = observation.artifact.height
            entry.last_action = observation.action
            entry.touch()
            frame = ComputerFrameMetadata(
                schema_version=1,
                tenant_id=context.tenant_id,
                workspace_id=context.workspace_id,
                session_id=key[2],
                run_id=context.run_id,
                computer_session_id=entry.computer_session_id,
                mode="desktop",
                status="running",
                url="",
                title=entry.last_title,
                sha256=entry.last_sha256,
                width=entry.width,
                height=entry.height,
                screenshot_url=entry.screenshot_url(),
                action_count=entry.total_actions,
                last_action=entry.last_action,
                updated_at=entry.updated_at_ms,
            )
        await self._emit_frame_event(context, frame, event_router=event_router)
        return frame

    async def _emit_frame_event(
        self,
        context: TenantContext,
        frame: ComputerFrameMetadata,
        *,
        event_router: EventRouter | None = None,
    ) -> None:
        router = event_router or self._event_router
        if router is None or context.run_id is None:
            return
        await router.publish(
            ScopedEvent.from_context(
                context,
                "computer.frame",
                frame.to_dict(),
            )
        )

    async def get_status(
        self,
        tenant_id: str,
        workspace_id: str,
        session_id: str,
    ) -> ComputerSessionInfo | None:
        key: ComputerSessionKey = (tenant_id, workspace_id, session_id)
        async with self._lock:
            entry = self._sessions.get(key)
            if entry is None:
                return None
            return entry.to_info(max_actions_per_run=self.cu_settings.max_actions_per_run)

    async def get_screenshot_bytes(
        self,
        tenant_id: str,
        workspace_id: str,
        session_id: str,
    ) -> tuple[bytes, str] | None:
        key: ComputerSessionKey = (tenant_id, workspace_id, session_id)
        async with self._lock:
            entry = self._sessions.get(key)
            if entry is None or not entry.last_rel_path:
                return None
            artifacts = entry.artifacts
            rel_path = entry.last_rel_path
            sha256 = entry.last_sha256 or None
        data = await asyncio.to_thread(
            artifacts.read_screenshot,
            rel_path,
            expected_sha256=sha256,
        )
        return data, entry.last_sha256

    async def _close_entry_runtimes(self, entry: _ManagedComputerSession) -> None:
        if entry.browser is not None:
            try:
                await entry.browser.close()
            except Exception:
                pass
            entry.browser = None
        if entry.desktop is not None:
            try:
                await entry.desktop.close()
            except Exception:
                pass
            entry.desktop = None
        entry.stopped = True
        entry.status = "stopped"
        entry.touch()

    async def stop_session(
        self,
        tenant_id: str,
        workspace_id: str,
        session_id: str,
        *,
        purge: bool = False,
        event_router: EventRouter | None = None,
        run_id: str | None = None,
    ) -> ComputerSessionInfo | None:
        key: ComputerSessionKey = (tenant_id, workspace_id, session_id)
        async with self._lock:
            entry = self._sessions.get(key)
            if entry is None:
                return None
            await self._close_entry_runtimes(entry)
            info = entry.to_info(max_actions_per_run=self.cu_settings.max_actions_per_run)
            if purge:
                self._sessions.pop(key, None)
        router = event_router or self._event_router
        if router is not None and run_id is not None:
            stopped_frame = ComputerFrameMetadata(
                schema_version=1,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                session_id=session_id,
                run_id=run_id,
                computer_session_id=info.computer_session_id,
                mode=info.mode,
                status="stopped",
                url=info.url,
                title=info.title,
                sha256=info.last_sha256,
                width=info.width,
                height=info.height,
                screenshot_url=info.screenshot_url,
                action_count=info.action_count,
                last_action="stop",
                updated_at=info.updated_at,
            )
            await router.publish(
                ScopedEvent(
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    session_id=session_id,
                    run_id=run_id,
                    event_type="computer.frame",
                    data=stopped_frame.to_dict(),
                )
            )
        return info

    async def revoke_tenant(self, tenant_id: str) -> int:
        async with self._lock:
            keys = [key for key in self._sessions if key[0] == tenant_id]
            entries = [self._sessions.pop(key) for key in keys]
        for entry in entries:
            await self._close_entry_runtimes(entry)
        return len(entries)

    async def evict_idle(self) -> int:
        ttl = float(self.cu_settings.idle_ttl_seconds)
        now = time.monotonic()
        stale: list[_ManagedComputerSession] = []
        async with self._lock:
            for key, entry in list(self._sessions.items()):
                if now - entry.last_used_monotonic >= ttl:
                    stale.append(self._sessions.pop(key))
        for entry in stale:
            await self._close_entry_runtimes(entry)
        return len(stale)

    async def close_all(self) -> None:
        task = self._reaper_task
        self._reaper_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        async with self._lock:
            entries = list(self._sessions.values())
            self._sessions.clear()
        for entry in entries:
            await self._close_entry_runtimes(entry)

    def probe_startup(self) -> ComputerCapabilityStatus:
        cfg = self.cu_settings
        reasons: list[str] = []

        # Self-probe SSRF fail-closed check (must always block loopback & cloud metadata).
        ssrf_policy = BrowserUrlPolicy(
            allowed_domains=(),
            blocked_domains=cfg.blocked_domains,
            allow_private_networks=False,
        )
        ssrf_ok = True
        for test_url in ("http://127.0.0.1/", "http://169.254.169.254/latest/meta-data/"):
            blocked = False
            try:
                ssrf_policy.validate_http_url(test_url)
            except ComputerPolicyError:
                blocked = True
            if not blocked:
                ssrf_ok = False
                reasons.append(f"SSRF probe failed to block {test_url}")

        if cfg.enabled and not ssrf_ok:
            raise ComputerPolicyError("; ".join(reasons))

        has_pw = importlib.util.find_spec("playwright") is not None
        browser_exe = cfg.browser_executable_path
        if not browser_exe:
            for candidate in (
                "/usr/bin/google-chrome",
                "/usr/bin/chromium",
                "/usr/bin/chromium-browser",
                shutil.which("google-chrome"),
                shutil.which("chromium"),
            ):
                if candidate and Path(candidate).exists():
                    browser_exe = candidate
                    break
        browser_ready = bool(ssrf_ok and (has_pw or self._browser_driver_factory is not None) and (browser_exe or has_pw))
        if cfg.enabled and not has_pw and self._browser_driver_factory is None:
            reasons.append("playwright Python package is not installed")

        docker_bin = shutil.which("docker")
        desktop_ready = bool(
            ssrf_ok
            and cfg.desktop_enabled
            and (bool(docker_bin) or self._desktop_backend_factory is not None)
        )
        if cfg.enabled and cfg.desktop_enabled and not desktop_ready:
            reasons.append("docker runtime is unavailable for desktop container mode")

        vision_models = tuple(
            sorted(
                model
                for model, tags in (self._settings.llm.capability_tags or {}).items()
                if "vision" in tags
            )
        )

        status = ComputerCapabilityStatus(
            enabled=cfg.enabled,
            mode=cfg.mode,
            browser_ready=browser_ready,
            desktop_enabled=cfg.desktop_enabled,
            desktop_ready=desktop_ready,
            ssrf_probe_ok=ssrf_ok,
            reason="; ".join(reasons),
            vision_models=vision_models,
        )
        self._capability_status = status
        return status

    def get_capability_status(self) -> ComputerCapabilityStatus:
        if self._capability_status is None:
            return self.probe_startup()
        return self._capability_status


__all__ = [
    "ComputerSessionKey",
    "ComputerSessionManager",
]
