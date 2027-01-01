from __future__ import annotations

import logging
import shlex
from collections.abc import Awaitable, Callable, Iterable, Sequence
from fnmatch import fnmatch
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from multiclaw.governance.models import PermissionDecision
from multiclaw.tenancy.context import TenantContext

logger = logging.getLogger(__name__)

_PATH_KEYS = ("file_path", "dir_path", "path", "target_path", "source_path", "cwd")
_SHELL_METACHAR_TOKENS = (";", "&&", "||", "|", "`", "$(", ">", "<", "\n", "\r")


def _extract_raw_paths(raw_params: dict[str, Any] | None) -> list[str]:
    if not raw_params:
        return []
    paths: list[str] = []
    for key in _PATH_KEYS:
        val = raw_params.get(key)
        if isinstance(val, str) and val.strip():
            paths.append(val.strip())
    return paths


def _is_protected_floor_path(raw_path: str, workspace_root: str | Path | None) -> bool:
    p = Path(raw_path)
    if workspace_root is not None:
        ws = Path(workspace_root).resolve()
        resolved = p.resolve() if p.is_absolute() else (ws / p).resolve()
        parts = resolved.parts
    else:
        parts = p.parts
    for part in parts:
        lowered = part.lower()
        if lowered == ".git" or lowered == ".env" or lowered.startswith(".env."):
            return True
    return False


def _has_protected_floor_target(
    tool_name: str,
    raw_params: dict[str, Any] | None,
    workspace_root: str | Path | None,
) -> bool:
    for val in _extract_raw_paths(raw_params):
        if _is_protected_floor_path(val, workspace_root):
            return True
    if tool_name == "browser_type" and raw_params and raw_params.get("secret_ref"):
        return True
    if tool_name == "shell" and raw_params:
        cmd = str(raw_params.get("command") or "")
        for token in cmd.split():
            stripped = token.strip("\"'")
            parts = Path(stripped).parts
            name = Path(stripped).name.lower()
            if ".git" in parts or name == ".env" or name.startswith(".env."):
                return True
    return False


def _contains_shell_metacharacters(command: str) -> bool:
    return any(tok in command for tok in _SHELL_METACHAR_TOKENS)


def _match_domain(hostname: str, allowed_pattern: str) -> bool:
    host = hostname.strip().lower().rstrip(".")
    pattern = allowed_pattern.strip().lower().rstrip(".")
    if not host or not pattern:
        return False
    if pattern.startswith("*."):
        suffix = pattern[2:]
        return host == suffix or host.endswith(f".{suffix}")
    return host == pattern


def _rule_matches(
    tool_name: str,
    pattern: dict[str, Any],
    raw_params: dict[str, Any] | None,
    workspace_root: str | Path | None,
) -> bool:
    params = raw_params or {}
    if not pattern:
        return True

    if tool_name == "shell":
        cmd = str(params.get("command") or "").strip()
        if not cmd:
            return False
        exact = pattern.get("exact_command")
        if isinstance(exact, str) and exact.strip() == cmd:
            return True
        if _contains_shell_metacharacters(cmd):
            return False
        try:
            argv = shlex.split(cmd)
        except ValueError:
            return False
        if not argv:
            return False
        exe_name = Path(argv[0]).name
        req_exe = pattern.get("executable")
        if isinstance(req_exe, str) and req_exe.strip():
            if exe_name != req_exe.strip() and argv[0] != req_exe.strip():
                return False
        prefix = pattern.get("prefix")
        if isinstance(prefix, list) and prefix:
            norm_prefix = [str(item) for item in prefix]
            if len(argv) < len(norm_prefix):
                return False
            if Path(argv[0]).name != Path(norm_prefix[0]).name and argv[0] != norm_prefix[0]:
                return False
            if argv[1 : len(norm_prefix)] != norm_prefix[1:]:
                return False
        cmd_prefix = pattern.get("command_prefix")
        if isinstance(cmd_prefix, str) and cmd_prefix.strip():
            try:
                norm_prefix = shlex.split(cmd_prefix.strip())
            except ValueError:
                return False
            if not norm_prefix or len(argv) < len(norm_prefix):
                return False
            if Path(argv[0]).name != Path(norm_prefix[0]).name and argv[0] != norm_prefix[0]:
                return False
            if argv[1 : len(norm_prefix)] != norm_prefix[1:]:
                return False
        return bool(req_exe or prefix or cmd_prefix)

    if tool_name in {"web_fetch", "browser_open"}:
        url = str(params.get("url") or "").strip()
        hostname = urlsplit(url).hostname or ""
        if not hostname:
            return False
        domain = pattern.get("domain")
        domains = pattern.get("domains")
        candidates: list[str] = []
        if isinstance(domain, str) and domain.strip():
            candidates.append(domain.strip())
        if isinstance(domains, list):
            candidates.extend(str(item).strip() for item in domains if str(item).strip())
        if not candidates:
            return False
        return any(_match_domain(hostname, candidate) for candidate in candidates)

    if tool_name == "computer_action":
        allowed_action = pattern.get("action")
        if isinstance(allowed_action, str) and allowed_action.strip():
            if params.get("action") != allowed_action.strip():
                return False
            allowed_app = pattern.get("app")
            if isinstance(allowed_app, str) and allowed_app.strip():
                return params.get("app") == allowed_app.strip()
            return True

    if tool_name in {
        "read_file",
        "list_dir",
        "grep",
        "glob",
        "find_dir",
        "write_file",
        "edit_file",
        "undo_edit",
    }:
        path_glob = pattern.get("path_glob")
        if not isinstance(path_glob, str) or not path_glob.strip():
            return False
        raw_paths = _extract_raw_paths(params)
        if not raw_paths:
            return False
        if workspace_root is None:
            return all(fnmatch(raw_path, path_glob.strip()) for raw_path in raw_paths)
        ws = Path(workspace_root).resolve()
        for raw_path in raw_paths:
            candidate = Path(raw_path)
            resolved = candidate.resolve() if candidate.is_absolute() else (ws / candidate).resolve()
            try:
                rel = resolved.relative_to(ws).as_posix()
            except ValueError:
                return False
            if not fnmatch(rel, path_glob.strip()):
                return False
        return True

    args_subset = pattern.get("args")
    if isinstance(args_subset, dict):
        return all(params.get(key) == val for key, val in args_subset.items())
    return False


def build_rule_pattern_from_tool_call(
    tool_name: str,
    canonical_input: dict[str, Any],
    workspace_root: str | Path | None = None,
) -> dict[str, Any] | None:
    """Derive a normalized, safe declarative permission rule pattern from an approved tool call."""
    clean_tool = PermissionChecker._canonicalize_tool_name(tool_name)
    if _has_protected_floor_target(clean_tool, canonical_input, workspace_root):
        return None
    if PermissionChecker._collect_external_roots(canonical_input, workspace_root):
        return None

    if clean_tool == "shell":
        cmd = str(canonical_input.get("command") or "").strip()
        if not cmd:
            return None
        if _contains_shell_metacharacters(cmd):
            return {"exact_command": cmd}
        try:
            argv = shlex.split(cmd)
        except ValueError:
            return None
        if not argv:
            return None
        exe = Path(argv[0]).name
        prefix = [exe, *argv[1 : min(2, len(argv))]]
        return {"executable": exe, "prefix": prefix}

    if clean_tool in {"web_fetch", "browser_open"}:
        url = str(canonical_input.get("url") or "").strip()
        hostname = urlsplit(url).hostname
        if not hostname:
            return None
        return {"domain": hostname.lower()}

    if clean_tool == "computer_action":
        action = str(canonical_input.get("action") or "").strip()
        if not action:
            return None
        pattern: dict[str, Any] = {"action": action}
        app = canonical_input.get("app")
        if isinstance(app, str) and app.strip():
            pattern["app"] = app.strip().lower()
        return pattern

    if clean_tool in {
        "read_file",
        "list_dir",
        "grep",
        "glob",
        "find_dir",
        "write_file",
        "edit_file",
        "undo_edit",
    }:
        raw_paths = _extract_raw_paths(canonical_input)
        if not raw_paths:
            return {}
        target = raw_paths[0]
        if workspace_root is not None:
            ws = Path(workspace_root).resolve()
            cand = Path(target)
            resolved = cand.resolve() if cand.is_absolute() else (ws / cand).resolve()
            try:
                target = resolved.relative_to(ws).as_posix()
            except ValueError:
                return None
        return {"path_glob": target}

    return {}


class PermissionChecker:
    def __init__(
        self,
        guarded_tools: Iterable[str] | None = None,
        *,
        rule_loader: Callable[[TenantContext, str], Awaitable[Sequence[Any]]] | None = None,
        static_rules: Sequence[Any] = (),
    ):
        self._guarded_tools = {
            self._canonicalize_tool_name(tool_name) for tool_name in (guarded_tools or ())
        }
        self._rule_loader = rule_loader
        self._static_rules = list(static_rules)

    async def check(
        self,
        tool_name: str,
        raw_params: dict | None = None,
        workspace_root: str | Path | None = None,
        *,
        context: TenantContext | None = None,
    ) -> PermissionDecision:
        clean_tool = self._canonicalize_tool_name(tool_name)
        protected_floor = _has_protected_floor_target(clean_tool, raw_params, workspace_root)
        approved_roots = self._collect_external_roots(raw_params or {}, workspace_root)

        rules = await self._load_matching_rules(clean_tool, raw_params, workspace_root, context)
        deny_rules = [rule for rule in rules if getattr(rule, "effect", None) == "deny"]
        if deny_rules:
            top_deny = deny_rules[0]
            return PermissionDecision(
                allow=False,
                requires_approval=False,
                reason=f"denied_by_rule:{getattr(top_deny, 'rule_id', 'policy')}",
            )

        ask_rules = [rule for rule in rules if getattr(rule, "effect", None) == "ask"]
        if ask_rules:
            top_ask = ask_rules[0]
            return PermissionDecision(
                allow=True,
                requires_approval=True,
                reason=f"approval_required_by_rule:{getattr(top_ask, 'rule_id', 'policy')}",
                approved_roots=approved_roots,
            )

        if approved_roots:
            return PermissionDecision(
                allow=True,
                requires_approval=True,
                reason="external_path_requires_approval",
                approved_roots=approved_roots,
            )

        allow_rules = [rule for rule in rules if getattr(rule, "effect", None) == "allow"]
        if allow_rules and not protected_floor:
            top_allow = allow_rules[0]
            return PermissionDecision(
                allow=True,
                requires_approval=False,
                reason=f"allowed_by_rule:{getattr(top_allow, 'rule_id', 'policy')}",
            )

        if clean_tool in self._guarded_tools:
            return PermissionDecision(
                allow=True,
                requires_approval=True,
                reason="approval_required",
            )

        return PermissionDecision(
            allow=True,
            requires_approval=False,
            reason="allowed",
        )

    async def _load_matching_rules(
        self,
        clean_tool: str,
        raw_params: dict | None,
        workspace_root: str | Path | None,
        context: TenantContext | None,
    ) -> list[Any]:
        candidates: list[Any] = [
            rule
            for rule in self._static_rules
            if self._canonicalize_tool_name(str(getattr(rule, "tool_name", ""))) == clean_tool
        ]
        if self._rule_loader is not None and context is not None:
            try:
                loaded = await self._rule_loader(context, clean_tool)
                candidates.extend(loaded)
            except Exception as exc:
                logger.warning("Failed loading permission rules for %s: %s", clean_tool, exc)

        matched = [
            rule
            for rule in candidates
            if _rule_matches(
                clean_tool,
                getattr(rule, "pattern", {}) or {},
                raw_params,
                workspace_root,
            )
        ]
        effect_rank = {"deny": 0, "ask": 1, "allow": 2}
        matched.sort(
            key=lambda rule: (
                -int(getattr(rule, "priority", 100)),
                effect_rank.get(str(getattr(rule, "effect", "ask")), 3),
                0 if getattr(rule, "session_id", None) is not None else 1,
            )
        )
        return matched

    @staticmethod
    def _canonicalize_tool_name(tool_name: str) -> str:
        return tool_name.strip().casefold()

    @staticmethod
    def _collect_external_roots(
        raw_params: dict,
        workspace_root: str | Path | None,
    ) -> list[str]:
        if workspace_root is None:
            return []

        workspace = Path(workspace_root).resolve()
        roots: list[str] = []
        for key in ("file_path", "dir_path", "path"):
            value = raw_params.get(key)
            if not isinstance(value, str) or not value:
                continue
            resolved = Path(value).resolve() if Path(value).is_absolute() else (workspace / value).resolve()
            try:
                resolved.relative_to(workspace)
            except ValueError:
                roots.append(str(resolved))
        return roots
