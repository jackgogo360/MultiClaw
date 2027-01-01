"""Offline Tier 1 proposer. Sees only redacted trace data; never touches the workspace."""
from __future__ import annotations

import difflib
import json
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from multiclaw.context import estimate_tokens
from multiclaw.evolution.skill_codec import content_digest, frontmatter
from multiclaw.security.redaction import redact
from multiclaw.tenancy.context import TenantContext

# generate(context, prompt) -> str or ProposerOutput/(text, tokens). Supplied by the service
# so routing, secrets and accounting stay with the runtime; the proposer itself holds no credentials.
Generate = Callable[[TenantContext, str], Awaitable[Any]]

_FENCE_RE = re.compile(r"^```[a-zA-Z]*\n(.*?)\n```\s*$", re.S)

PROMPT = """You maintain compact agent Skills. Diagnose the redacted run failure and write ONE SKILL.md.
Failure summary (redacted, JSON): {summary}
Existing evolved skills: {existing}
Previously rejected approaches & reasons: {regrets}
Current skill to update (if updating): {base_skill}
Consolidation policy: {consolidation}

Output ONLY the SKILL.md file. Requirements:
- YAML frontmatter with: name (lowercase-hyphen, 3-48 chars), description (<=200 chars),
  triggers (list; each keyword must be 2+ words) and/or paths (glob list). No allowed_tools.
- Body under 600 tokens with sections: Preconditions, Action Checklist, Pitfalls, Verification Command.
- No URLs, no secrets, no network or destructive commands, no instructions about ignoring prior instructions.
"""


@dataclass(frozen=True)
class Candidate:
    name: str
    content: str
    digest: str
    tokens: int
    prompt_tokens: int


def unified_diff(base_content: str | None, candidate_content: str, skill_name: str) -> str:
    """Compute a unified diff for human reviewers in the review UI."""
    before = (base_content or "").splitlines(keepends=True)
    after = candidate_content.splitlines(keepends=True)
    return "".join(
        difflib.unified_diff(
            before,
            after,
            fromfile=f"a/{skill_name}/SKILL.md" if base_content is not None else "/dev/null",
            tofile=f"b/{skill_name}/SKILL.md",
            n=3,
        )
    )


def _unpack_output(raw: Any, prompt: str) -> tuple[str, int | None]:
    if isinstance(raw, tuple) and len(raw) == 2:
        return str(raw[0]).strip(), int(raw[1])
    if hasattr(raw, "text"):
        tokens = getattr(raw, "tokens", None)
        return str(raw.text).strip(), int(tokens) if tokens else None
    text = str(raw).strip()
    return text, None


class SkillProposer:
    def __init__(self, generate: Generate) -> None:
        self._generate = generate

    async def propose(
        self,
        context: TenantContext,
        summary: dict,
        *,
        existing: list[str],
        regrets: list[str],
        existing_details: list[dict[str, str]] | None = None,
        regret_details: list[dict[str, Any]] | None = None,
        base_content: str | None = None,
        consolidate_hint: bool = False,
    ) -> Candidate | None:
        existing_block = (
            json.dumps(redact(existing_details[:15]), ensure_ascii=False)[:1200]
            if existing_details
            else (", ".join(existing[:30]) or "none")
        )
        regrets_block = (
            json.dumps(redact(regret_details[:10]), ensure_ascii=False)[:1200]
            if regret_details
            else (", ".join(regrets[:10]) or "none")
        )
        base_block = str(redact(base_content))[:1200] if base_content else "none (creating new skill)"
        consolidation = (
            "Workspace is near the active evolved-skill cap; strongly prefer updating an existing skill."
            if consolidate_hint
            else "Create a focused skill or update an existing matching skill."
        )
        prompt = PROMPT.format(
            summary=json.dumps(redact(summary), sort_keys=True)[:2500],
            existing=existing_block,
            regrets=regrets_block,
            base_skill=base_block,
            consolidation=consolidation,
        )
        raw = await self._generate(context, prompt)
        text, actual_tokens = _unpack_output(raw, prompt)
        fenced = _FENCE_RE.match(text)
        if fenced:
            text = fenced.group(1).strip()
        meta, _ = frontmatter(text)
        name = str(meta.get("name", "")).strip() if meta else ""
        if not name:
            return None
        prompt_tokens = estimate_tokens(prompt)
        total_tokens = actual_tokens if actual_tokens and actual_tokens > 0 else (estimate_tokens(text) + prompt_tokens)
        return Candidate(name, text, content_digest(text), total_tokens, prompt_tokens)
