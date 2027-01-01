from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import json
from pathlib import Path
import re
import shutil
from typing import Any, Protocol

from multiclaw.computer.artifacts import ComputerArtifactStore
from multiclaw.computer.models import (
    ComputerPolicyError,
    ComputerRuntimeUnavailableError,
    SavedArtifact,
    redact_computer_text,
    wrap_untrusted_content,
)
from multiclaw.config.settings import ComputerUseSettings

_CONTAINER_WORKSPACE_ROOT = "/workspace"
_KEY_RE = re.compile(r"^[A-Za-z0-9_+\-.]{1,48}$")
ALLOWED_DESKTOP_ACTIONS: frozenset[str] = frozenset(
    {
        "left_click",
        "double_click",
        "right_click",
        "move",
        "drag",
        "type",
        "key",
        "scroll",
        "open_app",
    }
)
ALLOWED_DESKTOP_APPS: frozenset[str] = frozenset(
    {
        "chromium",
        "firefox",
        "libreoffice",
        "mousepad",
        "xfe",
    }
)


@dataclass(frozen=True, slots=True)
class DesktopContainerSpec:
    executable: str
    args: tuple[str, ...]
    image: str
    container_name: str
    viewport_width: int
    viewport_height: int
    network_isolated: bool


@dataclass(frozen=True, slots=True)
class DesktopObservation:
    action: str
    detail: str
    artifact: SavedArtifact
    window_title: str = ""

    def format_tool_output(self) -> str:
        safe_detail = redact_computer_text(self.detail)
        body = (
            f"Desktop action={self.action} detail={safe_detail} "
            f"screenshot={self.artifact.rel_path} ({self.artifact.width}x{self.artifact.height})"
        )
        if self.window_title:
            body += "\n" + wrap_untrusted_content(
                redact_computer_text(self.window_title),
                tag="UNTRUSTED_SCREEN_CONTENT",
            )
        return body


def build_desktop_container_spec(
    *,
    workspace_root: Path,
    settings: ComputerUseSettings,
    container_name: str,
    docker_binary: str | None = None,
    proxy_url: str | None = None,
) -> DesktopContainerSpec:
    if settings.backend != "container":
        raise ComputerPolicyError("desktop computer use requires backend='container'")
    resolved_bin = docker_binary or shutil.which("docker")
    if not resolved_bin:
        raise ComputerRuntimeUnavailableError("docker runtime executable not found")
    root = workspace_root.resolve()
    args: list[str] = [
        "run",
        "--rm",
        "-i",
        "--name",
        container_name,
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,size=256m",
        "--tmpfs",
        "/run:rw,noexec,nosuid,size=64m",
        "--pids-limit",
        str(settings.desktop_container_pids_limit),
        f"--memory={settings.desktop_container_memory}",
        f"--cpus={settings.desktop_container_cpus}",
        "-v",
        f"{root}:{_CONTAINER_WORKSPACE_ROOT}:rw",
        "-w",
        _CONTAINER_WORKSPACE_ROOT,
        "-e",
        f"MULTICLAW_DISPLAY_WIDTH={settings.viewport_width}",
        "-e",
        f"MULTICLAW_DISPLAY_HEIGHT={settings.viewport_height}",
    ]
    git_dir = root / ".git"
    if git_dir.exists():
        args.extend(["-v", f"{git_dir}:{_CONTAINER_WORKSPACE_ROOT}/.git:ro"])
    for env_candidate in sorted(root.glob(".env*")):
        if env_candidate.is_file():
            args.extend(["-v", f"/dev/null:{_CONTAINER_WORKSPACE_ROOT}/{env_candidate.name}:ro"])

    if settings.desktop_network_isolated or not proxy_url:
        network_isolated = True
        args.append("--network=none")
    else:
        network_isolated = False
        args.append("--add-host=host.docker.internal:host-gateway")
        container_proxy = proxy_url.replace("127.0.0.1", "host.docker.internal")
        args.extend(
            [
                "-e",
                f"HTTP_PROXY={container_proxy}",
                "-e",
                f"HTTPS_PROXY={container_proxy}",
                "-e",
                f"http_proxy={container_proxy}",
                "-e",
                f"https_proxy={container_proxy}",
            ]
        )

    args.extend([settings.container_image, "python3", "/opt/multiclaw/computer_daemon.py"])
    return DesktopContainerSpec(
        executable=resolved_bin,
        args=tuple(args),
        image=settings.container_image,
        container_name=container_name,
        viewport_width=settings.viewport_width,
        viewport_height=settings.viewport_height,
        network_isolated=network_isolated,
    )


class DesktopBackendProtocol(Protocol):
    async def start(self) -> None: ...

    async def screenshot(self) -> tuple[bytes, int, int, str]: ...

    async def perform_action(self, command: dict[str, Any]) -> tuple[bytes, int, int, str]: ...

    async def close(self) -> None: ...


class DockerDesktopBackend:
    """Line-delimited JSON-over-stdio driver communicating with isolated Xvfb container."""

    def __init__(self, spec: DesktopContainerSpec) -> None:
        self.spec = spec
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            return
        self._proc = await asyncio.create_subprocess_exec(
            self.spec.executable,
            *self.spec.args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        # Wait briefly for ready handshake.
        assert self._proc.stdout is not None
        try:
            raw = await asyncio.wait_for(self._proc.stdout.readline(), timeout=15.0)
        except asyncio.TimeoutError as exc:
            await self.close()
            raise ComputerRuntimeUnavailableError("desktop container startup timed out") from exc
        if not raw:
            stderr_bytes = b""
            if self._proc.stderr is not None:
                stderr_bytes = await self._proc.stderr.read()
            await self.close()
            raise ComputerRuntimeUnavailableError(
                f"desktop container failed to start: {stderr_bytes.decode('utf-8', 'replace')[:300]}"
            )
        payload = json.loads(raw.decode("utf-8"))
        if not payload.get("ok"):
            raise ComputerRuntimeUnavailableError(str(payload.get("error") or "startup failed"))

    async def _rpc(self, payload: dict[str, Any]) -> tuple[bytes, int, int, str]:
        async with self._lock:
            if self._proc is None or self._proc.returncode is not None:
                await self.start()
            assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
            line = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
            self._proc.stdin.write(line)
            await self._proc.stdin.drain()
            raw = await asyncio.wait_for(self._proc.stdout.readline(), timeout=20.0)
            if not raw:
                raise ComputerRuntimeUnavailableError("desktop container terminated unexpectedly")
            resp = json.loads(raw.decode("utf-8"))
            if not resp.get("ok"):
                raise ComputerPolicyError(str(resp.get("error") or "desktop action failed"))
            png_bytes = base64.b64decode(resp["screenshot_b64"])
            return (
                png_bytes,
                int(resp.get("width") or self.spec.viewport_width),
                int(resp.get("height") or self.spec.viewport_height),
                str(resp.get("window_title") or ""),
            )

    async def screenshot(self) -> tuple[bytes, int, int, str]:
        return await self._rpc({"op": "screenshot"})

    async def perform_action(self, command: dict[str, Any]) -> tuple[bytes, int, int, str]:
        return await self._rpc({"op": "action", **command})

    async def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.stdin is not None and not proc.stdin.is_closing():
                    proc.stdin.write(b'{"op":"quit"}\n')
                    await proc.stdin.drain()
            except Exception:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                proc.kill()
                try:
                    await proc.wait()
                except Exception:
                    pass
        # Belt-and-suspenders container cleanup if detached or hung.
        try:
            rm_proc = await asyncio.create_subprocess_exec(
                self.spec.executable,
                "rm",
                "-f",
                self.spec.container_name,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(rm_proc.wait(), timeout=5.0)
        except Exception:
            pass


class DesktopRuntime:
    """Validated Xvfb desktop action controller enforcing coordinates, app allowlist, and artifact bounds."""

    def __init__(
        self,
        *,
        artifacts: ComputerArtifactStore,
        settings: ComputerUseSettings,
        container_name: str,
        backend: DesktopBackendProtocol | None = None,
        proxy_url: str | None = None,
    ) -> None:
        self.artifacts = artifacts
        self.settings = settings
        self.container_name = container_name
        if backend is not None:
            self.backend: DesktopBackendProtocol = backend
        else:
            spec = build_desktop_container_spec(
                workspace_root=artifacts.workspace_root,
                settings=settings,
                container_name=container_name,
                proxy_url=proxy_url,
            )
            self.backend = DockerDesktopBackend(spec)
        self._closed = False
        self._started = False
        self._lock = asyncio.Lock()
        self.last_artifact: SavedArtifact | None = None
        self.last_window_title = ""

    def _validate_coords(self, x: int | None, y: int | None, *, label: str = "coordinate") -> tuple[int, int]:
        if x is None or y is None:
            raise ComputerPolicyError(f"{label} requires integer x and y")
        xi, yi = int(x), int(y)
        if not (0 <= xi < self.settings.viewport_width and 0 <= yi < self.settings.viewport_height):
            raise ComputerPolicyError(
                f"{label} ({xi}, {yi}) out of bounds for {self.settings.viewport_width}x{self.settings.viewport_height}"
            )
        return xi, yi

    def _validate_action_payload(
        self,
        *,
        action: str,
        x: int | None = None,
        y: int | None = None,
        end_x: int | None = None,
        end_y: int | None = None,
        text: str | None = None,
        key: str | None = None,
        direction: str | None = None,
        amount: int | None = None,
        app: str | None = None,
    ) -> tuple[dict[str, Any], str]:
        if action not in ALLOWED_DESKTOP_ACTIONS:
            raise ComputerPolicyError(f"unsupported desktop action: {action!r}")

        if action in {"left_click", "double_click", "right_click", "move"}:
            xi, yi = self._validate_coords(x, y)
            return {"action": action, "x": xi, "y": yi}, f"{action}({xi},{yi})"

        if action == "drag":
            sx, sy = self._validate_coords(x, y, label="drag start")
            ex, ey = self._validate_coords(end_x, end_y, label="drag end")
            return {
                "action": "drag",
                "x": sx,
                "y": sy,
                "end_x": ex,
                "end_y": ey,
            }, f"drag({sx},{sy}->{ex},{ey})"

        if action == "type":
            if text is None or len(text) == 0 or len(text) > 4000:
                raise ComputerPolicyError("desktop type text must be 1..4000 characters")
            return {"action": "type", "text": text}, f"type({len(text)} chars)"

        if action == "key":
            k = (key or "").strip()
            if not _KEY_RE.fullmatch(k):
                raise ComputerPolicyError(f"invalid desktop key sequence: {k!r}")
            return {"action": "key", "key": k}, f"key({k})"

        if action == "scroll":
            dir_val = (direction or "down").lower()
            if dir_val not in {"up", "down", "left", "right"}:
                raise ComputerPolicyError(f"invalid scroll direction: {dir_val!r}")
            amt = max(1, min(20, int(amount or 3)))
            coords = self._validate_coords(x, y) if x is not None and y is not None else None
            payload: dict[str, Any] = {"action": "scroll", "direction": dir_val, "amount": amt}
            if coords is not None:
                payload["x"], payload["y"] = coords
            return payload, f"scroll({dir_val},{amt})"

        # open_app
        app_name = (app or "").strip().lower()
        if app_name not in ALLOWED_DESKTOP_APPS:
            raise ComputerPolicyError(f"application {app_name!r} is not in ALLOWED_DESKTOP_APPS")
        return {"action": "open_app", "app": app_name}, f"open_app({app_name})"

    async def screenshot(self) -> DesktopObservation:
        async with self._lock:
            if self._closed:
                raise ComputerPolicyError("desktop session has been stopped")
            if not self._started:
                await self.backend.start()
                self._started = True
            png_bytes, width, height, title = await self.backend.screenshot()
            artifact = self.artifacts.save_screenshot(png_bytes, width=width, height=height)
            self.last_artifact = artifact
            self.last_window_title = title
            return DesktopObservation(
                action="computer_screenshot",
                detail="captured",
                artifact=artifact,
                window_title=title,
            )

    async def perform_action(
        self,
        *,
        action: str,
        x: int | None = None,
        y: int | None = None,
        end_x: int | None = None,
        end_y: int | None = None,
        text: str | None = None,
        key: str | None = None,
        direction: str | None = None,
        amount: int | None = None,
        app: str | None = None,
    ) -> DesktopObservation:
        command, detail = self._validate_action_payload(
            action=action,
            x=x,
            y=y,
            end_x=end_x,
            end_y=end_y,
            text=text,
            key=key,
            direction=direction,
            amount=amount,
            app=app,
        )
        async with self._lock:
            if self._closed:
                raise ComputerPolicyError("desktop session has been stopped")
            if not self._started:
                await self.backend.start()
                self._started = True
            png_bytes, width, height, title = await self.backend.perform_action(command)
            artifact = self.artifacts.save_screenshot(png_bytes, width=width, height=height)
            self.last_artifact = artifact
            self.last_window_title = title
            return DesktopObservation(
                action=action,
                detail=detail,
                artifact=artifact,
                window_title=title,
            )

    async def close(self) -> None:
        async with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                await self.backend.close()
            finally:
                self._started = False


__all__ = [
    "ALLOWED_DESKTOP_ACTIONS",
    "ALLOWED_DESKTOP_APPS",
    "DesktopBackendProtocol",
    "DesktopContainerSpec",
    "DesktopObservation",
    "DesktopRuntime",
    "DockerDesktopBackend",
    "build_desktop_container_spec",
]
