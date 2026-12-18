"""Docker / Podman rootless container sandbox backend."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from multiclaw.governance.sandbox.errors import SandboxLaunchError, SandboxUnavailableError
from multiclaw.governance.sandbox.models import (
    SandboxedLaunchSpec,
    SandboxEnvironment,
    SandboxExecRequest,
    SandboxProbeResult,
    SandboxProfilePolicy,
)

_PROBE_CAPABILITIES = (
    "allowed_execution",
    "outside_workspace_write_denied",
    "network_denied",
    "hidden_env_read_denied",
    "protected_git_write_denied",
    "child_creation_denied",
)
_CONTAINER_WORKSPACE_ROOT = "/workspace"


class ContainerSandboxBackend:
    """Sandbox backend launching hardened rootless Docker or Podman containers."""

    name = "container"

    def __init__(
        self,
        *,
        binary: str | Path = "docker",
        image: str = "python:3.12-slim",
        network_mode: Literal["disabled", "allowlist", "inherit"] = "disabled",
        proxy_url_provider: Callable[[], str | None] | None = None,
        subprocess_run: Callable[..., Any] = subprocess.run,
    ) -> None:
        self._binary_spec = str(binary)
        self._image = image.strip() or "python:3.12-slim"
        self._network_mode = network_mode
        self._proxy_url_provider = proxy_url_provider
        self._subprocess_run = subprocess_run

    def _resolve_binary(self) -> Path | None:
        candidate = Path(self._binary_spec)
        if candidate.is_absolute():
            return candidate if candidate.exists() and candidate.is_file() else None
        located = shutil.which(self._binary_spec)
        return Path(located) if located else None

    def probe(
        self,
        workspace_root: Path,
        policies: tuple[SandboxProfilePolicy, ...],
    ) -> SandboxProbeResult:
        del workspace_root, policies
        binary_path = self._resolve_binary()
        if binary_path is None:
            return SandboxProbeResult(
                backend_name=self.name,
                available=False,
                capabilities={cap: False for cap in _PROBE_CAPABILITIES},
                reason=f"container runtime {self._binary_spec!r} not found",
            )

        try:
            info_proc = self._subprocess_run(
                [str(binary_path), "info", "--format", "{{.ServerVersion}}"],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
        except Exception as exc:
            return SandboxProbeResult(
                backend_name=self.name,
                available=False,
                capabilities={cap: False for cap in _PROBE_CAPABILITIES},
                reason=f"container runtime probe failed: {type(exc).__name__}",
            )

        if getattr(info_proc, "returncode", 1) != 0:
            err = (getattr(info_proc, "stderr", "") or getattr(info_proc, "stdout", "") or "").strip()
            return SandboxProbeResult(
                backend_name=self.name,
                available=False,
                capabilities={cap: False for cap in _PROBE_CAPABILITIES},
                reason=f"container daemon unavailable: {err or 'non-zero exit'}",
            )

        try:
            image_proc = self._subprocess_run(
                [str(binary_path), "image", "inspect", self._image],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
        except Exception as exc:
            return SandboxProbeResult(
                backend_name=self.name,
                available=False,
                capabilities={cap: False for cap in _PROBE_CAPABILITIES},
                reason=f"container image inspect failed: {type(exc).__name__}",
            )

        if getattr(image_proc, "returncode", 1) != 0:
            return SandboxProbeResult(
                backend_name=self.name,
                available=False,
                capabilities={cap: False for cap in _PROBE_CAPABILITIES},
                reason=f"container image {self._image!r} is not present locally",
            )

        return SandboxProbeResult(
            backend_name=self.name,
            available=True,
            capabilities={cap: True for cap in _PROBE_CAPABILITIES},
            reason="container runtime and image verified",
        )

    def build_launch_spec(
        self,
        request: SandboxExecRequest,
        policy: SandboxProfilePolicy,
        environment: SandboxEnvironment,
    ) -> SandboxedLaunchSpec:
        binary_path = self._resolve_binary()
        if binary_path is None:
            raise SandboxUnavailableError(f"container runtime {self._binary_spec!r} not found")

        workspace_root = request.workspace_root.resolve()
        cwd_resolved = request.cwd.resolve()
        try:
            rel_cwd = cwd_resolved.relative_to(workspace_root)
        except ValueError as exc:
            raise SandboxLaunchError("sandbox cwd must stay inside workspace_root") from exc
        container_cwd = (
            _CONTAINER_WORKSPACE_ROOT
            if str(rel_cwd) == "."
            else f"{_CONTAINER_WORKSPACE_ROOT}/{rel_cwd.as_posix()}"
        )

        mount_mode = "rw" if policy.workspace_mode == "rw" else "ro"
        args: list[str] = [
            "run",
            "--rm",
            "-i",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=64m",
            "--pids-limit",
            "64" if policy.allow_subprocesses else "16",
            "--memory=512m",
            "--cpus=1.0",
            "-v",
            f"{workspace_root}:{_CONTAINER_WORKSPACE_ROOT}:{mount_mode}",
            "-w",
            container_cwd,
        ]

        # Mask .git writes and .env* reads inside the container bind mount.
        git_dir = workspace_root / ".git"
        if git_dir.exists() and mount_mode == "rw":
            args.extend(["-v", f"{git_dir}:{_CONTAINER_WORKSPACE_ROOT}/.git:ro"])
        for env_candidate in sorted(workspace_root.glob(".env*")):
            if env_candidate.is_file():
                args.extend(["-v", f"/dev/null:{_CONTAINER_WORKSPACE_ROOT}/{env_candidate.name}:ro"])

        effective_network = request.network_mode or self._network_mode or policy.network_mode
        env_overrides = dict(environment.env)
        if effective_network == "disabled":
            args.append("--network=none")
        elif effective_network == "allowlist":
            args.append("--add-host=host.docker.internal:host-gateway")
            proxy_url = self._proxy_url_provider() if self._proxy_url_provider is not None else None
            if proxy_url:
                container_proxy = proxy_url.replace("127.0.0.1", "host.docker.internal")
                env_overrides["HTTP_PROXY"] = container_proxy
                env_overrides["HTTPS_PROXY"] = container_proxy
                env_overrides["http_proxy"] = container_proxy
                env_overrides["https_proxy"] = container_proxy
        else:
            args.append("--network=bridge")

        for key, val in sorted(env_overrides.items()):
            if key in {"PATH", "HOME", "TMPDIR", "TMP", "TEMP"}:
                continue
            args.extend(["-e", f"{key}={val}"])

        args.append(self._image)
        if request.mode == "shell_string":
            args.extend(["/bin/sh", "-lc", request.command or ""])
        else:
            assert request.argv is not None
            args.extend(str(part) for part in request.argv)

        return SandboxedLaunchSpec(
            executable=str(binary_path),
            args=tuple(args),
            cwd=cwd_resolved,
            env=environment.env,
            stdin_bytes=request.stdin_bytes,
            private_root=environment.private_root,
            backend_name=self.name,
            profile_name=policy.name,
            correlation_id=request.correlation_id,
            unsafe_fallback_used=False,
        )
