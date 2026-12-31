"""Offline Tier 1 proposer. Sees only redacted trace data; never touches the workspace."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Awaitable, Callable

from multiclaw.context import estimate_tokens
from multiclaw.evolution.skill_codec import content_digest, frontmatter
from multiclaw.security.redaction import redact
from multiclaw.tenancy.context import TenantContext

# generate(context, prompt) -> model text. Supplied by the service so routing, secrets and
# accounting stay with the runtime; the proposer itself holds no credentials.
Generate = Callable[[TenantContext, str], Awaitable[str]]

_FENCE_RE = re.compile(r"^```[a-zA-Z]*\n(.*?)\n```\s*$", re.S)

PROMPT = """You maintain a compact agent Skill. A recent run failed.
Failure summary (redacted, JSON): {summary}
Existing evolved skill names: {existing}
Previously rejected approaches for this failure: {regrets}

Write ONE SKILL.md. Output only the file. Requirements:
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


class SkillProposer:
    def __init__(self, generate: Generate) -> None:
        self._generate = generate

    async def propose(self, context: TenantContext, summary: dict, *, existing: list[str], regrets: list[str]) -> Candidate | None:
        prompt = PROMPT.format(summary=json.dumps(redact(summary), sort_keys=True)[:2000],
                               existing=", ".join(existing[:30]) or "none",
                               regrets=", ".join(regrets[:10]) or "none")
        text = (await self._generate(context, prompt)).strip()
        fenced = _FENCE_RE.match(text)
        if fenced:
            text = fenced.group(1).strip()
        meta, _ = frontmatter(text)
        name = str(meta.get("name", "")).strip() if meta else ""
        if not name:
            return None
        return Candidate(name, text, content_digest(text), estimate_tokens(text) + estimate_tokens(prompt),
                         estimate_tokens(prompt))
